"""Lean local Daily review (Delivery A, WP7a reduced) + durable bounded local stores.

- Deterministic, no model, no network, no Supabase.  Local files only (app filesDir), exported via the
  existing PWA bridge / file picker.  No production write path.
- Separate statuses: report_status here is independent of the teacher status; there is NO
  learning_complete flag and nothing here claims model training.
- Label target 'daily_label_target_v1' (cover s2):
    forecast availability ts = the decision poll's availability time (authority decision_poll_ts, or the
    recorded availability ts if later);  start = availability + 4 min;  the entry observation is the first
    valid spot observation at/after start (never before availability) within MAX_START_DELAY_MIN;
    endpoint = 15:05:00 IST observation within [15:05:00, 15:05:00 + ENDPOINT_TOLERANCE_MIN].
    start >= 15:05 (scheduled or observed) or remaining horizon < MIN_HORIZON_MIN -> TARGET_NOT_APPLICABLE.
    Late/missing start observation never reverses/collapses the horizon (late start beyond tolerance ->
    UNRESOLVED_START).  Missing endpoint -> UNRESOLVED.  |ln(S_end/S_start)| < 1 bp -> TIE.
    NEUTRAL -> ABSTAIN, UNAVAILABLE -> UNAVAILABLE.  BULL/BEAR -> MATCH / MISMATCH (descriptive).
  Underlying labels use the index spot series; option execution marks (Paper) use bid/ask only.
- DIRECTION_LATE is not implemented (withdrawn from v1).  No gate is ever called defective from outcomes:
  outcome labels are BLOCKED_POSITIVE_OUTCOME / ADMITTED_NEGATIVE_OUTCOME (descriptive only).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from datetime import datetime, timedelta

from index_authority_v1 import IST, parse_ts, poll_time, poll_spot, POLICY_VERSION

REPORT_SCHEMA = 'mr.daily_review.v1'
LABEL_TARGET_VERSION = 'daily_label_target_v1'
EVALUATOR_VERSION = 'daily_review_evaluator_v1'
START_DELAY_MIN = 4.0
MAX_START_DELAY_MIN = 5.0
ENDPOINT_HMS = (15, 5, 0)
ENDPOINT_TOLERANCE_MIN = 2.0
MIN_HORIZON_MIN = 10.0
TIE_BP = 1.0
# budgets (proposals; measured in tests)
MAX_REPORT_BYTES = 64 * 1024
MAX_SESSIONS_RETAINED = 30
MAX_DECISIONS_PER_INDEX = 400        # bounded work per run
MAX_TIMELINE_ROWS = 40
STATE_DIR_NAME = 'self_study_v1'


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def _sha(obj):
    return hashlib.sha256(_canon(obj).encode()).hexdigest()


# ---------------------------------------------------------------------------------------------
# labels
def _at(d, hms):
    return datetime(d.year, d.month, d.day, hms[0], hms[1], hms[2], tzinfo=IST)


def label_decision(decision, spot_series):
    """decision: {index, direction, decision_poll_ts, available_ts?}; spot_series: [(dt, spot)] sorted (same index)."""
    direction = (decision.get('direction') if isinstance(decision.get('direction'), str)
                 else (decision.get('direction') or {}).get('value'))
    # R5 R1: forecast availability = actual publication time (never the source poll's own timestamp)
    avail = parse_ts(decision.get('published_at')) or parse_ts(decision.get('available_ts'))
    out = {'target_version': LABEL_TARGET_VERSION, 'index': decision.get('index'), 'direction': direction,
           'forecast_available_ts': avail.isoformat() if avail else None, 'entry_observation_ts': None,
           'endpoint_ts': None, 'label': None, 'move_bp': None,
           'decision_poll_ts': decision.get('decision_poll_ts'), 'decision_id': decision.get('decision_id')}
    if avail is None:
        return dict(out, label='UNPUBLISHED', reason='PUBLICATION_TS_MISSING')
    end = _at(avail.date(), ENDPOINT_HMS)
    start_sched = avail + timedelta(minutes=START_DELAY_MIN)
    if start_sched >= end or (end - start_sched).total_seconds() / 60.0 < MIN_HORIZON_MIN:
        return dict(out, label='TARGET_NOT_APPLICABLE', reason='START_AT_OR_AFTER_ENDPOINT_OR_SHORT_HORIZON')
    if direction == 'UNAVAILABLE' or direction is None:
        return dict(out, label='UNAVAILABLE', reason='DIRECTION_UNAVAILABLE')
    if direction == 'NEUTRAL':
        # the abstention is a decision fact of its own, independent of outcome data availability
        return dict(out, label='ABSTAIN', reason=None)
    start = next(((t, s) for t, s in spot_series if t >= start_sched and t >= avail), None)
    if start is None or (start[0] - start_sched).total_seconds() / 60.0 > MAX_START_DELAY_MIN:
        return dict(out, label='UNRESOLVED', reason='START_OBSERVATION_MISSING_OR_LATE')
    out['entry_observation_ts'] = start[0].isoformat()
    if start[0] >= end or (end - start[0]).total_seconds() / 60.0 < MIN_HORIZON_MIN:
        return dict(out, label='TARGET_NOT_APPLICABLE', reason='OBSERVED_START_TOO_LATE')
    endpoint = next(((t, s) for t, s in spot_series
                     if end <= t <= end + timedelta(minutes=ENDPOINT_TOLERANCE_MIN)), None)
    if endpoint is None:
        return dict(out, label='UNRESOLVED', reason='ENDPOINT_MISSING')
    out['endpoint_ts'] = endpoint[0].isoformat()
    mv = math.log(endpoint[1] / start[1]) * 1e4
    out['move_bp'] = round(mv, 3)
    if direction == 'NEUTRAL':
        return dict(out, label='ABSTAIN', reason=None)
    if abs(mv) < TIE_BP:
        return dict(out, label='TIE', reason=None)
    ok = (mv > 0) == (direction == 'BULL')
    return dict(out, label='MATCH' if ok else 'MISMATCH', reason=None)


def outcome_label(admitted, outcome_value):
    """Descriptive outcome label for a gate decision; never a claim the gate was defective."""
    if outcome_value is None:
        return 'UNRESOLVED'
    if not admitted and outcome_value > 0:
        return 'BLOCKED_POSITIVE_OUTCOME'
    if admitted and outcome_value < 0:
        return 'ADMITTED_NEGATIVE_OUTCOME'
    return 'OBSERVED'


# ---------------------------------------------------------------------------------------------
# report
class BudgetExceeded(Exception):
    pass


class ObsoleteWorker(Exception):
    pass


class Budget:
    """Cooperative work budget: wall-clock deadline + obsolete-generation check, polled between units."""
    def __init__(self, deadline_monotonic=None, is_obsolete=None, every=25):
        self.deadline = deadline_monotonic
        self.is_obsolete = is_obsolete
        self.every = max(1, int(every))
        self.n = 0

    def tick(self):
        import time as _t
        self.n += 1
        if self.deadline is not None and _t.monotonic() > self.deadline:
            raise BudgetExceeded()
        if self.is_obsolete is not None and self.n % self.every == 0 and self.is_obsolete():
            raise ObsoleteWorker()


def expected_slots(schedule):
    """Expected decision slots from an explicit poll schedule {interval_s, start 'HH:MM', end 'HH:MM'};
    'UNKNOWN' when no schedule contract is supplied (never equal to 'recorded' by construction)."""
    try:
        iv = float(schedule['interval_s'])
        sh, sm = (int(x) for x in str(schedule['start']).split(':')[:2])
        eh, em = (int(x) for x in str(schedule['end']).split(':')[:2])
        span = (eh * 60 + em - sh * 60 - sm) * 60.0
        if iv <= 0 or span < 0:
            return 'UNKNOWN'
        return int(span // iv) + 1
    except Exception:
        return 'UNKNOWN'


POLICY_GROUPS = ('index_managed_v1', 'index_single_leg_v1', 'bnf_paper_entry_v1', 'manual_or_legacy')


def _trade_session(t):
    # `review_session` is an explicit assignment by a store that knows the as-of state (bnf_paper_entry_v1.review_outcomes): a
    # position still open at the end of session S is an unresolved row of S even when it was entered earlier.
    for k in ('review_session', 'exit_ts', 'exit_date', 'closed_at', 'entry_ts', 'entry_date', 'created_at'):
        v = t.get(k)
        if v:
            dt = parse_ts(v)
            if dt is not None:
                return dt.date().isoformat()
            if isinstance(v, str) and len(v) >= 10:
                return v[:10]
    return None


def partition_outcomes(session_date, index, paper_trades):
    """Observed Paper outcomes for ONE session and index, partitioned by policy and maturity."""
    out = {g: {'resolved': [], 'unresolved': []} for g in POLICY_GROUPS}
    excluded_other_session = 0
    for t in paper_trades or []:
        if not isinstance(t, dict):
            continue
        ix = str(t.get('index_key') or t.get('index') or '').upper()
        if ix != index:
            continue
        if _trade_session(t) != str(session_date)[:10]:
            excluded_other_session += 1
            continue
        pol = t.get('policy_id') or t.get('managed_policy_id')
        grp = pol if pol in POLICY_GROUPS else 'manual_or_legacy'
        pnl = t.get('net_pnl')
        pnl = pnl if isinstance(pnl, (int, float)) and not isinstance(pnl, bool) and math.isfinite(pnl) else None
        status = str(t.get('status') or '').upper()
        mature = pnl is not None and status in ('CLOSED', 'EXITED', '')
        row = {'id': t.get('id') or t.get('position_id'), 'structure': t.get('strategy_type') or t.get('type') or t.get('action'),
               'policy_id': pol, 'entry_decision_id': t.get('entry_decision_id'), 'status': status or None,
               'entry_session_date': t.get('entry_session_date'), 'cross_day_exit': t.get('cross_day_exit'),
               'entry_ts': t.get('entry_ts'), 'exit_ts': t.get('exit_ts'),
               'recorded_net_pnl': pnl if mature else None,
               'exit_reason': t.get('exit_reason'), 'net_basis': t.get('net_basis'),
               'action': t.get('action'),
               'fees': _fin(next((t.get(k) for k in ('fees', 'charges', 'total_charges') if t.get(k) is not None), None)),
               'policy_version': t.get('policy_version') or t.get('managed_policy_version') or pol,
               'capital_required': _fin(t.get('capital_required')), 'capital_basis': t.get('capital_basis'),
               'source': 'HYPOTHETICAL' if t.get('hypothetical') or t.get('source') == 'HYPOTHETICAL' else
                         ('ACTUAL_PAPER' if t.get('source') in (None, 'ACTUAL_PAPER') else str(t.get('source'))),
               'provenance': t.get('provenance') or t.get('origin') or t.get('source_tag')}
        out[grp]['resolved' if mature else 'unresolved'].append(row)
    return out, excluded_other_session


def _fin(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


SINGLE_LEG_SIDES = {'SINGLE_LEG_BUY': ('BUY_CE', 'BUY_PE'), 'SINGLE_LEG_SELL': ('SELL_CE', 'SELL_PE')}


def _group_key(grp, row):
    st = str(row.get('action') or row.get('structure') or '').upper()
    if grp == 'index_single_leg_v1':
        if st in SINGLE_LEG_SIDES['SINGLE_LEG_BUY']:
            return 'SINGLE_LEG_BUY'
        if st in SINGLE_LEG_SIDES['SINGLE_LEG_SELL']:
            return 'SINGLE_LEG_SELL'
        return 'SINGLE_LEG_UNKNOWN_ACTION'
    if grp == 'manual_or_legacy':
        return 'MANUAL_OR_LEGACY'
    if grp == 'bnf_paper_entry_v1':
        return 'BNF_PAPER:' + (st or 'UNKNOWN_STRUCTURE')
    return 'MULTI_LEG:' + (st or 'UNKNOWN_STRATEGY')


def _summ(rows):
    res = [r for r in rows if r['_resolved']]
    unres = [r for r in rows if not r['_resolved']]
    # a net claim needs every resolved row to carry a finite recorded net; any unknown -> total unknown
    # unknown costs -> unknown net (never a positive claim from an unpriced trade)
    net_known = [r['recorded_net_pnl'] for r in res if r['recorded_net_pnl'] is not None and r['fees'] is not None]
    fees_known = [r['fees'] for r in res if r['fees'] is not None]
    unknown_net = len(res) - len(net_known)
    unknown_fee = len(res) - len(fees_known)
    reasons = {}
    for r in res:
        k = r.get('exit_reason') or 'UNKNOWN'
        reasons[k] = reasons.get(k, 0) + 1
    caps = {}
    for r in rows:
        b = r.get('capital_basis') or 'UNKNOWN'
        c = caps.setdefault(b, {'n': 0, 'capital_known': 0, 'capital_sum': 0.0})
        c['n'] += 1
        if r.get('capital_required') is not None:
            c['capital_known'] += 1
            c['capital_sum'] = round(c['capital_sum'] + r['capital_required'], 2)
    net = round(sum(net_known), 2) if (res and unknown_net == 0) else None
    return {'entries': len(rows), 'exits': len(res), 'resolved': len(res), 'unresolved': len(unres),
            'fees_total': round(sum(fees_known), 2) if (res and unknown_fee == 0) else None,
            'fees_unknown': unknown_fee,
            'net_pnl_after_costs': net, 'net_unknown': unknown_net,
            'net_status': 'NO_OBSERVATIONS' if not rows else ('NO_RESOLVED' if not res else
                          ('KNOWN' if net is not None else 'UNKNOWN')),
            'exit_reasons': dict(sorted(reasons.items())),
            'coverage': {'resolved_of_entries': f"{len(res)}/{len(rows)}",
                         'net_known_of_resolved': f"{len(net_known)}/{len(res)}"},
            # long premium and short broker margin are different denominators: never pooled
            'denominators': dict(sorted(caps.items()))}


def group_outcomes(partitioned):
    """R7 review s3: per index (caller) and per policy/version segment: SINGLE_LEG_BUY (BUY_CE/BUY_PE visible),
    SINGLE_LEG_SELL (SELL_CE/SELL_PE visible), MULTI_LEG:<exact strategy>, MANUAL_OR_LEGACY (provenance kept).
    Actual Paper and hypothetical rows are separate.  Empty single-leg groups show zero observations."""
    if partitioned is None:
        return None
    seg = {}
    for grp, parts in partitioned.items():
        for kind in ('resolved', 'unresolved'):
            for r in parts[kind]:
                rr = dict(r, _resolved=(kind == 'resolved'))
                src = rr.get('source') or 'ACTUAL_PAPER'
                key = f"{src}|{rr.get('policy_version') or grp}"
                seg.setdefault(key, {}).setdefault(_group_key(grp, rr), []).append(rr)
    # the single-leg segment always shows both sides, even with zero observations
    seg.setdefault('ACTUAL_PAPER|index_single_leg_v1', {})
    out = {}
    for key, groups in sorted(seg.items()):
        if key.endswith('|index_single_leg_v1'):
            for g in SINGLE_LEG_SIDES:
                groups.setdefault(g, [])
        o = {}
        for g, rows in sorted(groups.items()):
            s_ = _summ(rows)
            if g in SINGLE_LEG_SIDES:
                s_['by_action'] = {a: _summ([r for r in rows if str(r.get('action') or r.get('structure') or '').upper() == a])
                                   for a in SINGLE_LEG_SIDES[g]}
            if g == 'MANUAL_OR_LEGACY':
                prov = {}
                for r in rows:
                    k = str(r.get('provenance') or r.get('policy_id') or 'UNKNOWN')
                    prov[k] = prov.get(k, 0) + 1
                s_['provenance'] = dict(sorted(prov.items()))
            o[g] = s_
        src, ver = key.split('|', 1)
        out[key] = {'source': src, 'policy_version': ver, 'groups': o}
    return out


def build_report(session_date, decisions_by_index, polls, paper_trades=None, *, schema_ids=None, budget=None,
                 schedule=None, state_coverage=None):
    """Deterministic per-index daily review.  decisions_by_index: {NF: [records...], BNF: [...]}"""
    rep = {'schema': REPORT_SCHEMA, 'session_date': str(session_date), 'policy_version': POLICY_VERSION,
           'label_target_version': LABEL_TARGET_VERSION, 'evaluator_version': EVALUATOR_VERSION,
           'identity': dict(schema_ids or {}), 'by_index': {}, 'report_status': 'COMPLETE',
           'learning_status': 'NOT_APPLICABLE_NO_MODEL_TRAINING', 'x1_excluded': True}
    sc = state_coverage or {}
    for ix in ('NF', 'BNF'):
        decs = list((decisions_by_index or {}).get(ix) or [])
        truncated = len(decs) > MAX_DECISIONS_PER_INDEX
        decs = decs[:MAX_DECISIONS_PER_INDEX]
        series = []
        for p in polls or []:
            t, s = poll_time(p, session_date), poll_spot(p, ix)
            if t is not None and s is not None:
                series.append((t, s))
        series.sort(key=lambda r: r[0])
        labels = []
        for d in decs:
            if budget is not None:
                budget.tick()
            labels.append(label_decision(dict(d, index=ix), series))
        counts = {}
        for l in labels:
            counts[l['label']] = counts.get(l['label'], 0) + 1
        timeline = []
        prev = None
        for d in decs:
            v = (d.get('direction') or {}).get('value') if isinstance(d.get('direction'), dict) else d.get('direction')
            if v != prev:
                timeline.append({'ts': d.get('decision_poll_ts'), 'published_at': d.get('published_at'), 'direction': v,
                                 'reasons': list(d.get('reason_codes') or [])[:3]})
                prev = v
        data_issues = {}
        for d in decs:
            for r in d.get('reason_codes') or []:
                if r not in ('WEAK', 'PULLBACK', 'SESSION_CLOSED'):
                    data_issues[r] = data_issues.get(r, 0) + 1
        outcomes, other = partition_outcomes(session_date, ix, paper_trades) if paper_trades is not None else (None, 0)
        mature = sum(counts.get(k, 0) for k in ('MATCH', 'MISMATCH', 'TIE'))
        dropped = int((sc.get('dropped') or {}).get(ix) or 0)
        rep['by_index'][ix] = {
            'timeline': timeline[:MAX_TIMELINE_ROWS], 'timeline_truncated': len(timeline) > MAX_TIMELINE_ROWS,
            'label_counts': counts,
            'coverage': {'scheduled': expected_slots(schedule) if schedule else 'UNKNOWN',
                         'recorded': len(decs), 'mature': mature,
                         'unresolved': counts.get('UNRESOLVED', 0), 'abstained': counts.get('ABSTAIN', 0),
                         'unavailable': counts.get('UNAVAILABLE', 0), 'unpublished': counts.get('UNPUBLISHED', 0),
                         'target_not_applicable': counts.get('TARGET_NOT_APPLICABLE', 0),
                         'decisions_truncated': truncated, 'state_records_dropped': dropped,
                         'status': 'INCOMPLETE' if (dropped or truncated) else 'COMPLETE'},
            'data_issues': dict(sorted(data_issues.items())),
            'paper_outcomes': outcomes,
            'paper_outcome_groups': group_outcomes(outcomes),
            'paper_outcomes_other_session_excluded': other,
            'paper_trades_supplied': paper_trades is not None,
            'findings': {'observed_outcome': [], 'verified_defect': [], 'policy_hypothesis': [],
                         'insufficient_evidence': ['single session; no inference']},
        }
    if any(v['coverage']['status'] == 'INCOMPLETE' for v in rep['by_index'].values()):
        rep['report_status'] = 'COMPLETE_WITH_INCOMPLETE_COVERAGE'
    rep['input_hash'] = _sha({'d': decisions_by_index, 'p': polls, 't': paper_trades, 's': schedule})
    return rep


# ---------------------------------------------------------------------------------------------
# durable store: locked single flight, atomic protected commit, retry idempotency, revisions, caps
class StoreError(Exception):
    pass


def _atomic_write(path, raw: bytes):
    from cloud_archive_v1 import preserve
    preserve(path)
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix='.tmp_', dir=d)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


KEPT_RICHER_REVISION = 'KEPT_RICHER_REVISION'
FINISHED_STATUSES = ('WRITTEN', 'ALREADY_COMPLETE', KEPT_RICHER_REVISION)


def richer_guard(existing, report):
    """PM1-2 poorer-input overwrite guard.  Returns a dict (keep the existing revision) or None (write).
    * new manual input MALFORMED or UNREADABLE -> never replaces any existing valid report;
    * new manual input MISSING -> never replaces a revision whose manual input was supplied;
    * any SUPPLIED input (including an explicit []) may replace: legitimate corrections stay possible.
    A kept revision whose local single-leg outcomes differ is reported (stale_single_leg) -- never silent.
    Reports without 'inputs' (2.6.85 callers / revisions) are not guarded and stay identifiable."""
    new = (report or {}).get('inputs')
    if not isinstance(new, dict):
        return None
    st = new.get('manual_status')
    old = ((existing or {}).get('latest') or {}).get('inputs')
    old = old if isinstance(old, dict) else None
    if st in ('MALFORMED', 'UNREADABLE'):
        reason = 'NEW_MANUAL_INPUT_' + st
    elif st == 'MISSING' and old is not None and old.get('manual_trades_supplied') is True:
        reason = 'NEW_MANUAL_INPUT_MISSING'
    else:
        return None
    return {'reason': reason, 'kept_manual_status': (old or {}).get('manual_status', 'LEGACY_NO_PROVENANCE'),
            'new_manual_status': st,
            'stale_single_leg': (old or {}).get('single_leg_outcomes_sha') != new.get('single_leg_outcomes_sha')}


class ReportStore:
    _before_replace = None   # test hook (interleaving tests); never set in production

    def __init__(self, directory):
        if not isinstance(directory, str) or not os.path.isabs(directory) \
                or os.path.basename(os.path.normpath(directory)) != STATE_DIR_NAME:
            raise StoreError('INPUT_INVALID')
        self.dir = directory
        os.makedirs(directory, exist_ok=True)

    def _path(self, session):
        return os.path.join(self.dir, f'{session}.json')

    def _lease_path(self):
        return os.path.join(self.dir, 'lease.json')

    def _lock(self):
        from local_lock_v1 import FileLock
        return FileLock(os.path.join(self.dir, '.lock'), timeout_s=10.0)

    def read(self, session):
        try:
            with open(self._path(session), 'rb') as f:
                return json.loads(f.read().decode())
        except FileNotFoundError:
            return None
        except Exception:
            return {'corrupt': True}

    def _gen_unlocked(self):
        try:
            with open(self._lease_path(), 'rb') as f:
                return int(json.loads(f.read().decode()).get('generation') or 0)
        except Exception:
            return 0

    # single flight: acquisition is a locked read/increment/write; a newer acquisition obsoletes older workers
    def acquire(self, session):
        with self._lock():
            gen = self._gen_unlocked() + 1
            _atomic_write(self._lease_path(), _canon({'generation': gen, 'session': session}).encode())
            return gen

    def current_generation(self):
        return self._gen_unlocked()

    def commit(self, session, report, generation):
        """Protected atomic commit: the generation check AND the replace happen under one exclusive lock, so no
        newer generation can be acquired between them.  Same input_hash -> no rewrite.  Obsolete -> refused."""
        with self._lock():
            if generation != self._gen_unlocked():
                return {'status': 'OBSOLETE_WORKER_REFUSED', 'written': False}
            existing = self.read(session)
            if isinstance(existing, dict) and not existing.get('corrupt'):
                revs = existing.get('revisions') or []
                if revs and revs[-1].get('input_hash') == report.get('input_hash'):
                    return {'status': 'ALREADY_COMPLETE', 'written': False, 'revision': len(revs)}
                kept = richer_guard(existing, report)
                if kept:
                    return dict(kept, status=KEPT_RICHER_REVISION, written=False, revision=len(revs))
            else:
                revs = []
            rev = dict(report, revision=len(revs) + 1, generation=generation)
            doc = {'schema': REPORT_SCHEMA, 'session_date': session,
                   'revisions': [{k: r.get(k) for k in ('revision', 'input_hash', 'manual_status') if k in r}
                                 for r in revs] +
                                [{'revision': rev['revision'], 'input_hash': rev.get('input_hash'),
                                  'manual_status': (rev.get('inputs') or {}).get('manual_status', 'LEGACY_NO_PROVENANCE')}],
                   'latest': rev}
            raw = _canon(doc).encode()
            if len(raw) > MAX_REPORT_BYTES:
                for ix in (doc['latest'].get('by_index') or {}).values():
                    ix['timeline'] = ix.get('timeline', [])[:10]
                    for grp in (ix.get('paper_outcomes') or {}).values():
                        grp['resolved'] = grp['resolved'][:10]
                        grp['unresolved'] = grp['unresolved'][:10]
                    ix['truncated_for_size'] = True
                raw = _canon(doc).encode()
                if len(raw) > MAX_REPORT_BYTES:
                    return {'status': 'SIZE_LIMIT', 'written': False}
            if self._before_replace is not None:
                self._before_replace()
            _atomic_write(self._path(session), raw)
            self._enforce_retention()
            return {'status': 'WRITTEN', 'written': True, 'revision': rev['revision'], 'bytes': len(raw),
                    'generation': generation}

    def _enforce_retention(self):
        files = sorted(f for f in os.listdir(self.dir) if f.endswith('.json') and f != 'lease.json')
        for f in files[:-MAX_SESSIONS_RETAINED]:
            try:
                os.unlink(os.path.join(self.dir, f))
            except OSError:
                pass

    def total_bytes(self):
        return sum(os.path.getsize(os.path.join(self.dir, f)) for f in os.listdir(self.dir))


def run_daily_review(directory, session_date, decisions_by_index, polls, paper_trades=None, schema_ids=None,
                     teacher_status=None, budget_s=None, schedule=None, state_coverage=None, inputs=None):
    """Independent of the teacher: teacher status is only recorded; a failure here never alters it.
    budget_s: cooperative wall-clock budget; the worker also stops as soon as a newer generation exists."""
    import time as _t
    try:
        store = ReportStore(directory)
        gen = store.acquire(session_date)
        budget = Budget(_t.monotonic() + float(budget_s) if budget_s else None,
                        lambda: store.current_generation() != gen)
        rep = build_report(session_date, decisions_by_index, polls, paper_trades, schema_ids=schema_ids,
                           budget=budget, schedule=schedule, state_coverage=state_coverage)
        rep['teacher_status_observed'] = teacher_status
        if isinstance(inputs, dict):
            rep['inputs'] = dict(inputs)      # PM1-2 provenance; added AFTER input_hash (never hashed)
        if store.current_generation() != gen:
            return {'status': 'OBSOLETE_WORKER_ABORTED', 'written': False, 'generation': gen}
        res = store.commit(session_date, rep, gen)
        return dict(res, report_status=rep['report_status'])
    except BudgetExceeded:
        return {'status': 'BUDGET_EXCEEDED', 'written': False}
    except ObsoleteWorker:
        return {'status': 'OBSOLETE_WORKER_ABORTED', 'written': False}
    except StoreError as exc:
        return {'status': 'STORE_UNAVAILABLE', 'reason': str(exc), 'written': False}
    except Exception as exc:  # never raises into the caller
        return {'status': 'REPORT_ERROR', 'reason': type(exc).__name__, 'written': False}
