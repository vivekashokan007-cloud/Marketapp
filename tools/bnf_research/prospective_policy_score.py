"""Score matched full-policy Paper replay reports, not live trades.

Input JSON: {"as_of_ms": ..., "opportunities": [{"registered_ms": ...,
"cutoff_ms": ..., "report": <full_policy.evaluate output or null>}, ...]}.
Registry/capture receipts require independent review. No live imports of this
module, and no inference that a supplied timestamp proves preregistration.
"""
from collections import Counter, defaultdict
from pathlib import Path
import argparse
import hashlib
import json
import math

import bnf_market_state_v1 as market
from monitor_comparison import POLICIES

SPEC = Path(__file__).with_name("PROSPECTIVE_POLICY_V1.md")
SPEC_SHA256 = "ece175bb8c517517e21ff2f9111efaedb62d084d215f407078cdce547e17c5e0"
START_DAY = "2026-12-16"


def mean(xs):
    return math.fsum(xs) / len(xs) if xs else None


def integer(x):
    return type(x) is int


def finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def opportunity_window(t):
    clock = market.ms_to_ist(t)
    minute = 60 * clock.hour + clock.minute
    return "OPENING" if minute < 9*60+45 else "REGULAR" if minute < 15*60+30 else "LATE"


def read_entry(report, priority, policies, as_of):
    found = [e for e in report.get('entries', []) if e.get('arm') == 'control' and e.get('priority') == priority]
    if len(found) != 1:
        return None, "ENTRY_RECORD_MISSING_OR_AMBIGUOUS"
    ent = found[0]
    if ent.get('status') == 'WAIT' and ent.get('choice') is None:
        return None, "NO_ELIGIBLE_CHOICE"  # separate from matched admitted trades
    if ent.get('status') != 'ENTRY_REPLAY':
        return None, str(ent.get('status') or 'ENTRY_UNAVAILABLE')
    admission = ent.get('admission_ms')
    expiry = ent.get('expiry')
    choice = ent.get('choice')
    if not integer(admission) or not report['cutoff_ms'] <= admission <= as_of or not isinstance(expiry, str) or not isinstance(choice, dict):
        return None, "ENTRY_IDENTITY_OR_CLOCK_MISSING"
    outcomes = report.get('monitors', {}).get(ent.get('decision_hash'), [])
    values = {}
    for policy in policies:
        matches = [r for r in outcomes if r.get('policy') == policy]
        if len(matches) != 1:
            return None, policy + ":RESULT_MISSING_OR_AMBIGUOUS"
        row = matches[0]
        if row.get('status') != 'CLOSED':
            return None, policy + ":" + str(row.get('status') or 'UNKNOWN')
        if row.get('missing_ms') or row.get('missing_intervals'):
            return None, policy + ":INCOMPLETE_MONITOR_COVERAGE"
        close = row.get('close') or {}
        at, net = close.get('closed_ms'), close.get('net_rupees')
        trace = row.get('observations')
        if not (integer(at) and admission < at <= as_of and finite(net) and isinstance(trace, list) and trace):
            return None, policy + ":UNMATURED_OR_INVALID_CLOSE"
        ticks = [t.get('at') for t in trace]
        if not all(integer(t) for t in ticks) or ticks[-1] != at or any(b <= a for a, b in zip([admission, *ticks[:-1]], ticks)):
            return None, policy + ":UNORDERED_CLOSE_TRACE"
        if any(t.get('net') is None for t in trace):
            return None, policy + ":MISSING_MARK"
        values[policy] = net
    return {'values': values, 'expiry': expiry, 'horizon': choice.get('horizon')}, None


def summarize(rows, eligible_names, reference, exclusions, registered):
    by_day = defaultdict(list)
    for row in rows:
        by_day[row['day']].append(row)
    days = sorted(by_day)
    expiries = sorted({e for r in rows for e in r['expiries']})
    arms = {}
    for name in eligible_names:
        vals = [r['values'][name] for r in rows]
        per_day = {d: mean([r['values'][name] for r in by_day[d]]) for d in days}
        paired = {d: mean([r['values'][name]-r['values'][reference] for r in by_day[d]]) for d in days}
        best = max(days, key=lambda d: paired[d]) if days else None
        arms[name] = dict(mean_day_opportunity_rupees=mean(list(per_day.values())),
                          losing_opportunity_fraction=mean([v < 0 for v in vals]),
                          worst_opportunity_rupees=min(vals, default=None),
                          mean_paired_delta_vs_control=mean(list(paired.values())),
                          paired_delta_without_best_session=mean([v for d, v in paired.items() if d != best]),
                          paired_by_session=paired)
    return dict(registered=registered, matched=len(rows), matched_sessions=len(days), expiries=expiries,
                exclusions=dict(exclusions), windows=dict(Counter(r['window'] for r in rows)),
                horizons=dict(Counter(h for r in rows for h in r['horizons'] if h is not None)), arms=arms,
                review_threshold_reached=len(days)>=40 and len(expiries)>=2,
                matched_rows=rows)


def score(doc):
    if hashlib.sha256(SPEC.read_bytes()).hexdigest() != SPEC_SHA256:
        raise ValueError("FROZEN_SPEC_CHANGED")
    as_of = doc['as_of_ms']
    if not integer(as_of):
        raise ValueError("Invalid evaluation clock")
    records = doc['opportunities']
    cutoffs = [r['cutoff_ms'] for r in records]
    if not all(integer(t) for t in cutoffs) or len(set(cutoffs)) != len(cutoffs):
        raise ValueError("Duplicate or invalid opportunity cutoff")
    monitors, entries = [], []
    mon_excluded, ent_excluded = Counter(), Counter()
    for rec in sorted(records, key=lambda r: r['cutoff_ms']):
        t, reg = rec['cutoff_ms'], rec.get('registered_ms')
        day = market.ms_to_ist(t).date().isoformat()
        report = rec.get('report')
        reason = None
        if day < START_DAY:
            reason = "DEVELOPMENT_SESSION"
        elif not integer(reg) or not 0 < reg < t:
            reason = "REGISTRATION_CLOCK_INVALID"
        elif t > as_of:
            reason = "OPPORTUNITY_NOT_YET_MATURE"
        elif not isinstance(report, dict) or report.get('cutoff_ms') != t:
            reason = "REPORT_MISSING_OR_MISMATCHED"
        if reason:
            mon_excluded[reason] += 1
            ent_excluded[reason] += 1
            continue
        window = opportunity_window(t)
        fixed, why = read_entry(report, "single_leg_first", POLICIES, as_of)
        if fixed is None:
            mon_excluded[why] += 1
        else:
            monitors.append(dict(day=day, cutoff_ms=t, window=window, expiries=[fixed['expiry']],
                                 horizons=[fixed['horizon']], values=dict(fixed['values'], WAIT=0.0)))
        single, swhy = read_entry(report, "single_leg_first", ("installed",), as_of)
        all_legs, awhy = read_entry(report, "all_structures", ("installed",), as_of)
        if single is None or all_legs is None:
            ent_excluded["single:" + swhy if single is None else "all:" + awhy] += 1
        else:
            entries.append(dict(day=day, cutoff_ms=t, window=window,
                                expiries=[single['expiry'], all_legs['expiry']],
                                horizons=[single['horizon'], all_legs['horizon']],
                                values=dict(single_leg_first=single['values']['installed'],
                                            all_structures=all_legs['values']['installed'], WAIT=0.0)))
    return dict(scope="RESEARCH_REPLAY_REQUIRES_INDEPENDENT_PROVENANCE_REVIEW",
                frozen_spec_sha256=SPEC_SHA256, as_of_ms=as_of, prospective_start_day=START_DAY,
                fixed_entry_monitors=summarize(monitors, (*POLICIES, 'WAIT'), 'installed', mon_excluded, len(records)),
                entry_priority=summarize(entries, ('single_leg_first','all_structures','WAIT'), 'all_structures', ent_excluded, len(records)),
                direction_challenger_status="FULL_SEALED_PREMIUM_SELECTION_AND_ADMISSION_BASIS_NOT_AVAILABLE",
                limitations="Descriptive matched counterfactuals, potentially overlapping; not actual fills, aggregate account profits or proof of skill.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    report = score(json.loads(args.registry.read_text()))
    with args.output.open("x") as out:
        json.dump(report, out, indent=2, allow_nan=False)
