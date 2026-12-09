#!/usr/bin/env python3
"""Walk-forward M2X scoring on the legacy BNF panel, rebuilt for review findings F7 and F9.

RETRACTION. The v1 run (tools/legacy_fit_eval.py, commit e29d1d9) reported `sd_ratio_r/div` =
predicted SD of the artifact's cross-session draws divided by the realised SD WITHIN one
held-out session, and read the result ("3-6x too wide") as a width verdict. That metric is
invalid. The artifact's draws are a cross-session law and carry between-session variance; the
within-session realised SD does not, because the overnight/between-session component is a
constant shift inside one session and cancels out of the within-session spread. Dividing one
by the other does not measure predictive width. `sd_ratio` is not computed here. The headline
claim it supported is withdrawn.

What replaces it, all proper scoring rules on the SAME predictive draws:
  * pinball (quantile) loss at q = 0.10 / 0.50 / 0.75 / 0.90
  * Winkler interval score at 80% and 90% nominal, stratified by pre-entry ATM IV tercile
  * between-session standardized squared error: mean over sessions of
    (session outcome - predictive mean)^2 / predictive variance. Target is ~1.0; it is the
    width diagnostic the retracted ratio was trying to be, computed between sessions where
    the predictive law actually lives.
  * CRPS of r and div against the predictive draws
  * empirical coverage at both nominal levels, reported but never read as the width verdict

Fixes applied here:
  F7.1 the IV unit is determined PER FOLD from training-time snapshots only (strictly before
       that fold's decision cutoff). The v1 run determined it once over the whole panel,
       including the held-out session.
  F7.2 only folds the ENGINE's own support gate admits at the target DTE and moneyness are
       scored; gate-refused folds are counted and reported separately, never silently scored.
  F9   each held-out session collapses equal-per-ENTRY-SLOT first, then equal-per-SESSION.
       The v1 run averaged over all pairs in a session, which weighted slots by how many
       contracts happened to pair there.
  Support below PROVISIONAL_BELOW sessions is labelled PROVISIONAL.

SELECT-only upstream; this script performs no network or database access.

Usage: legacy_oos_score.py <raw_dir> <out_json> [--dte-half 5] [--k 64]
"""
from __future__ import annotations

import argparse, collections, glob, json, math, os, sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(HERE, '..', '..', '..', 'app', 'src', 'main', 'python')))

import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_calendar as cal                 # noqa: E402
import score_outcome_bounds as bounds         # noqa: E402

C = cal.DEFAULT_CALENDAR
HORIZONS = ('60m', '120m', 'next_session')
DECISION_IST = (9, 45)
PROVISIONAL_BELOW = 15
QUANTILES = (0.10, 0.50, 0.75, 0.90)
NOMINALS = (0.80, 0.90)
VERSION = 'legacy_m2x_oos_score_v2_proper_scoring_rules'
SCOPE = ('CHRONOLOGICAL_HELDOUT_WHOLE_PIPELINE_PER_FOLD_IV_UNIT_FROM_TRAINING_TIME_ONLY_'
         'ENGINE_SUPPORTED_FOLDS_ONLY_EQUAL_PER_SLOT_THEN_EQUAL_PER_SESSION')
RETRACTED = {'metric': 'sd_ratio_r / sd_ratio_div',
             'where': 'tools/legacy_fit_eval.py at commit e29d1d9',
             'why': ('divides cross-session predicted SD by within-session realised SD; the within-session '
                     'spread excludes the between-session component the numerator contains, so the quotient '
                     'is not a predictive-width measure'),
             'claim_withdrawn': 'M2X next_session intervals are 3-6x too wide'}


# ---------------------------------------------------------------- raw -> snapshots
def load_rows(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, 'batch_*.json'))):
        with open(f) as fh:
            rows += json.load(fh)
    rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))
    return rows


def normalize(rows):
    out = []
    for r in rows:
        s = leg.normalize_snapshot({
            'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'], 'poll_ms': r['poll_ms'],
            'saved_now_ms': r.get('saved_now_ms'), 'db_arrival_ms': r.get('db_arrival_ms'),
            'expiry': r.get('expiry'), 'atm': r.get('atm'), 'spot': r.get('spot'),
            'legs': r.get('legs')}, calendar=C)
        out.append(s)
    return out


def decision_cutoff_ms(session_date):
    y, m, d = (int(x) for x in session_date.split('-'))
    return ms.ist_to_ms(datetime(y, m, d, DECISION_IST[0], DECISION_IST[1], tzinfo=ms.IST))


def dte_of(expiry, session_date):
    return (date.fromisoformat(expiry) - date.fromisoformat(session_date)).days


def entry_slot_ist(t_ms):
    d = ms.ms_to_ist(t_ms)
    return '%02d:%02d' % (d.hour, d.minute - d.minute % 15)      # 15-minute slot label


# ---------------------------------------------------------------- scoring rules
def _q(v, p):
    s = sorted(v)
    return s[min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))]


def pinball(draws1d, y, q):
    f = _q(draws1d, q)
    return (q * (y - f)) if y >= f else ((1.0 - q) * (f - y))


def winkler(draws1d, y, nominal):
    """Winkler interval score: width + 2/alpha * exceedance. Lower is better; it rewards narrow
    intervals and penalises misses in proportion, so it cannot be gamed by widening."""
    alpha = 1.0 - nominal
    lo, hi = _q(draws1d, alpha / 2.0), _q(draws1d, 1.0 - alpha / 2.0)
    s = hi - lo
    if y < lo:
        s += (2.0 / alpha) * (lo - y)
    elif y > hi:
        s += (2.0 / alpha) * (y - hi)
    return s


def crps(draws1d, y):
    """CRPS of the empirical predictive distribution: mean|X-y| - 0.5*mean|X-X'| (energy form,
    computed exactly from the sorted sample)."""
    x = sorted(draws1d)
    n = len(x)
    t1 = math.fsum(abs(v - y) for v in x) / n
    # sum_{i<j} (x_j - x_i) = sum_i (2i - n + 1) x_i  for 0-based sorted x
    t2 = math.fsum((2 * i - n + 1) * v for i, v in enumerate(x)) / (n * n)
    return t1 - t2


def covered(draws1d, y, nominal):
    alpha = 1.0 - nominal
    return 1.0 if _q(draws1d, alpha / 2.0) <= y <= _q(draws1d, 1.0 - alpha / 2.0) else 0.0


def _mean(v):
    return math.fsum(v) / len(v)


def _var(v):
    if len(v) < 2:
        return None
    m = _mean(v)
    return math.fsum((x - m) ** 2 for x in v) / (len(v) - 1)


# ------------------------------------------------- F9 equal-per-slot -> equal-per-session
def collapse_session(art, pairs):
    """One score per held-out session. Pairs are grouped by ENTRY SLOT, each metric averaged
    within the slot, then averaged across slots with equal weight."""
    rd = [d[0] for d in art['draws']]
    dd = [d[1] for d in art['draws']]
    by_slot = collections.defaultdict(list)
    for p in pairs:
        by_slot[entry_slot_ist(p['t0_ms'])].append(p)

    slot_rows = []
    for slot, ps in sorted(by_slot.items()):
        row = {'slot': slot, 'n_pairs': len(ps),
               'n_contracts': len({p['instrument_key'] for p in ps})}
        for tag, draws in (('r', rd), ('div', dd)):
            ys = [p[tag] for p in ps]
            for q in QUANTILES:
                row['pinball_%s_q%02d' % (tag, int(q * 100))] = _mean([pinball(draws, y, q) for y in ys])
            for nom in NOMINALS:
                row['winkler_%s_%d' % (tag, int(nom * 100))] = _mean([winkler(draws, y, nom) for y in ys])
                row['coverage_%s_%d' % (tag, int(nom * 100))] = _mean([covered(draws, y, nom) for y in ys])
            row['crps_' + tag] = _mean([crps(draws, y) for y in ys])
            row['slot_mean_outcome_' + tag] = _mean(ys)
        slot_rows.append(row)

    keys = [k for k in slot_rows[0] if k not in ('slot', 'n_pairs', 'n_contracts')]
    out = {k: _mean([r[k] for r in slot_rows]) for k in keys}
    out.update({'n_slots': len(slot_rows), 'n_pairs': sum(r['n_pairs'] for r in slot_rows),
                'n_contracts': len({p['instrument_key'] for p in pairs}),
                'slots': slot_rows,
                'weighting': 'EQUAL_PER_ENTRY_SLOT_THEN_EQUAL_PER_SESSION'})
    # Predictive first two moments, for the between-session standardized error assembled later.
    out['pred_mean_r'], out['pred_var_r'] = _mean(rd), _var(rd)
    out['pred_mean_div'], out['pred_var_div'] = _mean(dd), _var(dd)
    return out


def gate_admits(art, target_expiry, target_session, log_moneyness=0.0, forward=57000.0):
    """Ask the engine's own support gate, at the target DTE and the given moneyness (F7.2)."""
    sup = art.get('surface_support')
    if not sup:
        return 'SURFACE_SUPPORT_ABSENT'
    legs = [{'state': {'identity': {'strike': forward * math.exp(log_moneyness)},
                       'forward': {'forward': forward}}}]
    return se.surface_refusal(sup, legs, target_expiry, target_session) or None


def run_horizon(snaps, horizon, *, dte_half, k):
    sessions_all = sorted({s['session_date'] for s in snaps})
    folds, refusals, gate_refused = [], collections.Counter(), []

    for target in sessions_all:
        cutoff = decision_cutoff_ms(target)

        # ---- F7.1 the unit is determined from training-time snapshots only --------------
        train_snaps = [s for s in snaps if s['status'] == 'OK' and s['t_ms'] < cutoff]
        if not train_snaps:
            refusals['NO_TRAINING_TIME_SNAPSHOTS'] += 1
            continue
        try:
            verdict = leg.iv_unit_verdict(train_snaps, calendar=C)
        except Exception as exc:                                     # pragma: no cover
            refusals['IV_UNIT_ERROR'] += 1
            continue
        if verdict['status'] != 'VERIFIED':
            refusals['IV_UNIT_UNVERIFIED_AT_TRAINING_TIME'] += 1
            folds.append({'target_session': target, 'status': 'IV_UNIT_UNVERIFIED',
                          'iv_unit_verdict': verdict})
            continue

        # Observations are built twice on purpose: training-time rows under the training-time
        # unit, and the target session's own rows under that SAME unit, so the held-out
        # outcomes are never scaled by a constant the fold could not have known.
        train_obs, _ = leg.observations(train_snaps, iv_verdict=verdict,
                                        repeated_mark_scan=False, calendar=C)
        # The OUTCOME side needs every session the horizon can reach: a next_session pair
        # enters on the target and exits on the following session, so restricting the outcome
        # snapshots to the target session alone would leave that horizon with no pairs at all.
        # This is not leakage: the model is fitted strictly pre-cutoff above, and these rows
        # are only ever used as the realised outcome the forecast is scored against.
        try:
            outcome_sessions = bounds.outcome_dates(target, horizon, C)
        except cal.CalendarUnavailable:
            refusals['OUTCOME_CALENDAR_UNAVAILABLE'] += 1
            continue
        tgt_snaps = [s for s in snaps
                     if s['status'] == 'OK' and s['session_date'] in outcome_sessions]
        if not tgt_snaps:
            refusals['TARGET_SESSION_NO_OK_SNAPSHOTS'] += 1
            continue
        tgt_obs, _ = leg.observations(tgt_snaps, iv_verdict=verdict,
                                      repeated_mark_scan=False, calendar=C)

        # Pairs: training pairs from training observations; outcome pairs from the target's own.
        train_pairs = [p for p in se.m2_pairs_from_observations(train_obs, horizon_name=horizon, calendar=C)
                       if bounds.eligible_pair(p)]
        tgt_pairs_all = se.m2_pairs_from_observations(tgt_obs, horizon_name=horizon, calendar=C)
        tgt_pairs = [p for p in tgt_pairs_all if p['session_date'] == target and bounds.eligible_pair(p, cutoff)]
        if not tgt_pairs:
            refusals['TARGET_SESSION_NO_PAIRS'] += 1
            continue

        exps = {p['expiry'] for p in tgt_pairs}
        if len(exps) != 1:
            refusals['TARGET_SESSION_MIXED_EXPIRY'] += 1
            continue
        tgt_expiry = exps.pop()
        tgt_dte = dte_of(tgt_expiry, target)
        lo, hi = tgt_dte - dte_half, tgt_dte + dte_half
        dte_ix = {(o['instrument_key'], o['t_ms']): o['dte_days'] for o in train_obs}
        cond = [p for p in train_pairs if lo <= dte_ix.get((p['instrument_key'], p['t0_ms']), -1) <= hi]

        art = se.fit_m2_cross_expiry(cond, cutoff_ms=cutoff, session_date=target,
                                     horizon_name=horizon, expiry=tgt_expiry,
                                     expiry_regime='MONTHLY', k=k, calendar=C,
                                     evidence_time_basis=leg.CLOCK_BASIS)

        fold = {'target_session': target, 'target_expiry': tgt_expiry, 'target_dte': tgt_dte,
                'decision_cutoff_ms': cutoff, 'dte_window': [lo, hi],
                'iv_unit_training_time': {kk: verdict[kk] for kk in
                                          ('status', 'unit', 'scale_to_decimal', 'n_samples')},
                'n_training_snapshots': len(train_snaps),
                'n_pairs_conditioned_available': len(cond), 'status': art.get('status')}

        if art.get('status') != 'OK':
            for r in art.get('reasons', []):
                refusals[str(r).split(':')[0]] += 1
            fold['reasons'] = art.get('reasons')
            fold['n_pairs_used'] = art.get('n_pairs')
            fold['n_independent_sessions'] = art.get('n_independent_sessions')
            folds.append(fold)
            continue

        assert art['model_cutoff_ms'] < cutoff, (art['model_cutoff_ms'], cutoff)
        assert all(s < target for s in art['sessions_used']), art['sessions_used']
        se.validate_artifact(art, cutoff_ms=cutoff, horizon_name=horizon)

        # ---- F7.2 the engine's support gate decides whether this fold may be scored ------
        gate = gate_admits(art, tgt_expiry, target)
        fold['engine_gate'] = gate or 'SUPPORTED'
        fold.update({'artifact_id': art['artifact_id'], 'n_pairs_used': art['n_pairs'],
                     'n_contracts': art['n_contracts'],
                     'n_independent_sessions': art['n_independent_sessions'],
                     'sessions_used': art['sessions_used'],
                     'evidence_expiries': art['evidence_expiries'],
                     'surface_support': art['surface_support']})
        if gate is not None:
            fold['status'] = 'GATE_REFUSED'
            gate_refused.append({'target_session': target, 'target_dte': tgt_dte, 'reason': gate})
            refusals['ENGINE_GATE_REFUSED:' + str(gate).split(':')[0]] += 1
            folds.append(fold)
            continue

        fold['heldout'] = collapse_session(art, tgt_pairs)
        folds.append(fold)

    scored = [f for f in folds if f.get('status') == 'OK' and 'heldout' in f]
    return {'horizon': horizon, 'n_folds': len(folds), 'n_folds_scored': len(scored),
            'gate_refused_folds': gate_refused, 'refusal_reasons': dict(refusals),
            'folds': folds, 'heldout_aggregate': aggregate(scored),
            'between_session_standardized_error': standardized_error(scored),
            'stratified_winkler': stratified(scored, snaps),
            'support_status': ('PROVISIONAL' if len(scored) < PROVISIONAL_BELOW else 'SUPPORTED'),
            'note': ('One score per held-out SESSION, collapsed equal-per-entry-slot then '
                     'equal-per-session; the session is the independent unit.')}


def aggregate(scored):
    if not scored:
        return {}
    keys = [k for k in scored[0]['heldout']
            if isinstance(scored[0]['heldout'][k], float) and not k.startswith('slot_mean_outcome')
            and not k.startswith('pred_')]
    agg = {}
    for m in sorted(keys):
        vals, labs = [], []
        for f in scored:
            v = f['heldout'].get(m)
            if v is not None and fc.is_finite_number(v):
                vals.append(v); labs.append(f['target_session'])
        if not vals:
            continue
        st = se.stats(vals, sessions=labs)
        if st.get('se_session') == 0:
            st['uncertainty_status'] = 'DEGENERATE_ZERO_BETWEEN_SESSION_SPREAD_METRIC_SATURATED'
        agg[m] = st
    return agg


def standardized_error(scored):
    """Between-session standardized squared error: the width diagnostic the retracted sd_ratio
    was reaching for, computed where the predictive law lives. Target is ~1.0; >1 means the
    predictive distribution is too NARROW between sessions, <1 means too wide."""
    out = {'target': 1.0,
           'definition': 'MEAN_OVER_HELDOUT_SESSIONS_OF_SQUARED_STANDARDIZED_SESSION_OUTCOME',
           'why': ('each held-out session contributes ONE outcome (its equal-per-slot mean) '
                   'standardized by the predictive variance of the same fold, so the '
                   'between-session component is on both sides of the ratio')}
    for tag in ('r', 'div'):
        zs, labs = [], []
        for f in scored:
            h = f['heldout']
            y, mu, var = h.get('slot_mean_outcome_' + tag), h.get('pred_mean_' + tag), h.get('pred_var_' + tag)
            if None in (y, mu, var) or var <= 0:
                continue
            zs.append((y - mu) ** 2 / var); labs.append(f['target_session'])
        if len(zs) < 2:
            out[tag] = {'status': 'INSUFFICIENT_SUPPORT', 'n': len(zs)}
            continue
        st = se.stats(zs, sessions=labs)
        m = st['session_mean']
        out[tag] = {'standardized_mse': m, 'n_sessions': st['n_sessions'],
                    'se_session': st['se_session'], 't_crit': st['t_crit'],
                    # sd_new = sqrt(mse) * sd_pred makes the standardized MSE equal 1. mse < 1
                    # means the predictive law is too WIDE, so the factor is below 1. Writing
                    # 1/sqrt(mse) here would invert the direction.
                    'implied_width_factor': math.sqrt(m) if m > 0 else None,
                    'reading': ('TOO_NARROW' if m > 1.6 else 'TOO_WIDE' if m < 0.4
                                else 'CONSISTENT_WITH_NOMINAL'),
                    'implied_width_factor_note': ('multiply predictive SD by this to make the '
                                                  'between-session standardized MSE equal 1; '
                                                  'reported as a measurement, not applied, and '
                                                  'NOT used as a corrective multiplier anywhere')}
    return out


def stratified(scored, snaps):
    """Winkler score stratified by PRE-ENTRY ATM IV tercile, so a single average cannot hide a
    quiet-regime fit failing in a volatile one. The tercile edges come from training-time
    sessions only; the stratum label of a held-out session uses that session's own entry IV."""
    # The stratum label is the PRE-ENTRY ATM IV of the held-out session: the snapshot nearest
    # the decision cutoff, averaged over its band (which is already +/-700 of the forward).
    # Normalized legs carry the vendor value as `iv_raw`; the engine-convention re-solve lives
    # on the observations, not here. Terciles are rank-based and the two conventions differ by
    # a near-constant ~0.7% (median ratio 1.0069), so the ranking -- all this uses -- is the
    # same under either. The basis is named so no one reads these as engine IVs.
    best = {}
    for s in snaps:
        if s['status'] != 'OK' or not s.get('legs'):
            continue
        ivs = [lg.get('iv_raw') for lg in s['legs'] if lg.get('iv_raw')]
        if not ivs:
            continue
        cutoff = decision_cutoff_ms(s['session_date'])
        if s['t_ms'] > cutoff:
            continue
        gap = cutoff - s['t_ms']
        cur = best.get(s['session_date'])
        if cur is None or gap < cur[0]:
            best[s['session_date']] = (gap, _mean(ivs))
    sess_iv = {k: v[1] for k, v in best.items()}
    labelled = []
    for f in scored:
        target = f['target_session']
        v = sess_iv.get(target)
        prior = sorted(value for day, value in sess_iv.items() if day < target)
        if v is None or len(prior) < 6:
            continue
        e1, e2 = _q(prior, 1 / 3.0), _q(prior, 2 / 3.0)
        label = 'low' if v <= e1 else 'mid' if v <= e2 else 'high'
        labelled.append((f, label))
    if not labelled:
        return {'status': 'INSUFFICIENT_CAUSAL_IV_SUPPORT', 'n': 0}
    out = {'basis': 'PRE_CUTOFF_IV_WITH_EDGES_FROM_PRIOR_SESSIONS_ONLY',
           'unclassified_folds': len(scored) - len(labelled), 'terciles': {}}
    for name in ('low', 'mid', 'high'):
        grp = [(f, label) for f, label in labelled if label == name]
        if not grp:
            out['terciles'][name] = {'n_sessions': 0}
            continue
        row = {'n_sessions': len(grp), 'sessions': [f['target_session'] for f, _ in grp]}
        for tag in ('r', 'div'):
            for nom in NOMINALS:
                kk = 'winkler_%s_%d' % (tag, int(nom * 100))
                ck = 'coverage_%s_%d' % (tag, int(nom * 100))
                row[kk] = _mean([f['heldout'][kk] for f, _ in grp])
                row[ck] = _mean([f['heldout'][ck] for f, _ in grp])
        out['terciles'][name] = row
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('raw_dir'); ap.add_argument('out_json')
    ap.add_argument('--dte-half', type=int, default=5)
    ap.add_argument('--k', type=int, default=fc.M1_K)
    ap.add_argument('--horizons', nargs='+', default=list(HORIZONS), help='e.g. 60m 120m next_session sessions_2')
    a = ap.parse_args()
    try:
        horizons = bounds.validate_horizons(a.horizons)
    except (ValueError, fc.EvidenceError) as exc:
        ap.error(str(exc))

    snaps = normalize(load_rows(a.raw_dir))
    results = {h: run_horizon(snaps, h, dte_half=a.dte_half, k=a.k) for h in horizons}

    out = {'version': VERSION, 'scope': SCOPE, 'retracted_metric': RETRACTED,
           'evidence': {'source': leg.SOURCE_ID, 'clock_basis': leg.CLOCK_BASIS,
                        'execution_evidence': leg.EXECUTION_EVIDENCE,
                        'iv_basis': leg.IV_BASIS_RESOLVED,
                        'n_snapshots': len(snaps),
                        'n_snapshots_ok': sum(1 for s in snaps if s['status'] == 'OK'),
                        'sessions': sorted({s['session_date'] for s in snaps})},
           'settings': {'dte_half_width': a.dte_half, 'k_draws': a.k,
                        'decision_cutoff_ist': '%02d:%02d' % DECISION_IST,
                        'quantiles': list(QUANTILES), 'nominals': list(NOMINALS),
                        'provisional_below_sessions': PROVISIONAL_BELOW,
                        'min_pairs': se.M2_MIN_PAIRS, 'min_sessions': se.M2_MIN_SESSIONS},
           'uncertainty': {'method': se.UNCERTAINTY_METHOD,
                           'm1_status': se.M1_UNCERTAINTY_STATUS},
           'results': {h: {k: v for k, v in results[h].items() if k != 'folds'} for h in horizons},
           'folds': {h: results[h]['folds'] for h in horizons}}
    with open(a.out_json, 'w') as fh:
        json.dump(out, fh, indent=1, sort_keys=True, default=str)

    print('snapshots %d (%d OK)  sessions %d  clock %s'
          % (len(snaps), out['evidence']['n_snapshots_ok'], len(out['evidence']['sessions']),
             leg.CLOCK_BASIS))
    for h in horizons:
        r = results[h]
        print('\n%-13s folds %2d  scored %2d  [%s]  gate_refused %d'
              % (h, r['n_folds'], r['n_folds_scored'], r['support_status'], len(r['gate_refused_folds'])))
        if r['refusal_reasons']:
            print('   refusals %s' % r['refusal_reasons'])
        for m in sorted(r['heldout_aggregate']):
            if not (m.startswith('winkler') or m.startswith('coverage') or m.startswith('crps')
                    or m.startswith('pinball_r_q50') or m.startswith('pinball_div_q50')):
                continue
            st = r['heldout_aggregate'][m]
            print('   %-22s session_mean %10.6f  S=%d' % (m, st['session_mean'], st['n_sessions']))
        for tag in ('r', 'div'):
            v = r['between_session_standardized_error'].get(tag, {})
            if 'standardized_mse' in v:
                print('   STD_ERR %-4s mse %.3f  (%s)  implied sd factor x%.2f  S=%d'
                      % (tag, v['standardized_mse'], v['reading'], v['implied_width_factor'],
                         v['n_sessions']))
            else:
                print('   STD_ERR %-4s %s' % (tag, v.get('status')))
    print('\nwrote', a.out_json)


if __name__ == '__main__':
    main()
