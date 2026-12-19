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
from monitor_comparison import POLICIES, missing_monitor_intervals
from ev_v12_calendar import DEFAULT_CALENDAR, CalendarUnavailable
from bnf_scenario_engine_v1 import MONITOR_CADENCE_MS
import direction_surface as direction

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


def read_entry(report, priority, policies, as_of, *, arm='control'):
    found = [e for e in report.get('entries', []) if e.get('arm') == arm and e.get('priority') == priority]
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
    cadence = ent.get('monitor_cadence_ms')
    if not integer(cadence) or cadence != MONITOR_CADENCE_MS:
        return None, "FROZEN_MONITOR_CADENCE_UNVERIFIED"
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
        if not all(isinstance(t, dict) for t in trace):
            return None, policy + ":INVALID_MONITOR_TRACE"
        ticks = [t.get('at') for t in trace]
        if not all(integer(t) for t in ticks) or ticks[-1] != at or any(b <= a for a, b in zip([admission, *ticks[:-1]], ticks)):
            return None, policy + ":UNORDERED_CLOSE_TRACE"
        if not all(finite(t.get('net')) for t in trace):
            return None, policy + ":MISSING_MARK"
        # The frozen 5-minute monitor cadence and dated trading calendar are
        # checked against the recorded decision cadence, rather than trusting
        # its claimed missing-interval array. The calendar/gap helper is shared.
        if not math.isclose(trace[-1]['net'], net, rel_tol=0.0, abs_tol=1e-6):
            return None, policy + ":CLOSE_MARK_MISMATCH"
        try:
            if any(missing_monitor_intervals(a,b,expiry,MONITOR_CADENCE_MS,DEFAULT_CALENDAR)
                   for a,b in zip([admission,*ticks[:-1]],ticks)):
                return None, policy + ":INCOMPLETE_MONITOR_COVERAGE"
        except (CalendarUnavailable, ValueError, OverflowError):
            return None, policy + ":UNVERIFIED_MONITOR_CALENDAR"
        values[policy] = net
    return {'values': values, 'expiry': expiry, 'horizon': choice.get('horizon')}, None


def read_direction(report, arm, as_of):
    found=[r for r in report.get('entries',[]) if r.get('arm')==arm and r.get('priority')=='single_leg_first']
    if len(found)!=1:
        return None,'DIRECTION_ENTRY_MISSING_OR_AMBIGUOUS'
    row=found[0]
    if row.get('status')=='WAIT' and row.get('choice') is None and row.get('net_rupees')==0:
        if arm!='control' and (report.get('selection_coverage',{}).get(arm,{}).get('status')!='WAIT'):
            return None,'UNVERIFIED_CHALLENGER_WAIT'
        return dict(values={'installed':0.},expiry=None,horizon=None,wait=True),None
    if arm!='control' and row.get('status')=='ENTRY_REPLAY':
        try:
            ident=row['decision_hash']
            rec=direction.verify(report['research_decisions'][ident],direction.SCHEMA)
            adm=direction.verify(report['research_admissions'][ident],direction.ADMISSION_SCHEMA)
            selected=rec['selection']['chosen']
            if (rec['research_hash']!=ident or adm['decision_research_hash']!=ident
                or rec['arm']!=arm or rec['cutoff_ms']!=report['cutoff_ms']
                or adm['admitted_ms']!=row['admission_ms'] or adm['exit_contract']['expiry']!=row['expiry']
                or adm['exit_contract'].get('monitor_cadence_ms')!=row.get('monitor_cadence_ms')
                or (selected['candidate_id'],selected['horizon'],selected['kind']) !=
                    (row['choice']['candidate_id'],row['choice']['horizon'],row['choice']['kind'])):
                raise ValueError('Research identity mismatch')
        except (KeyError,TypeError,ValueError):
            return None,'SEALED_RESEARCH_DECISION_ADMISSION_UNAVAILABLE'
    value,why=read_entry(report,'single_leg_first',('installed',),as_of,arm=arm)
    if value is not None:
        value['wait']=False
    return value,why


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
    monitors, entries, directions = [], [], []
    mon_excluded, ent_excluded, dir_excluded, dir_waits = Counter(), Counter(), Counter(), Counter()
    for rec in sorted(records, key=lambda r: r['cutoff_ms']):
        t, reg = rec['cutoff_ms'], rec.get('registered_ms')
        day = market.ms_to_ist(t).date().isoformat()
        report = rec.get('report')
        drep=rec.get('direction_report')
        if day < START_DAY:
            dir_excluded['DEVELOPMENT_SESSION']+=1
        elif not integer(reg) or not 0<reg<t:
            dir_excluded['REGISTRATION_CLOCK_INVALID']+=1
        elif t>as_of:
            dir_excluded['OPPORTUNITY_NOT_YET_MATURE']+=1
        elif not isinstance(drep,dict) or drep.get('cutoff_ms')!=t or drep.get('scope')!='OFFLINE_DIRECTION_SURFACE_V1_NOT_LIVE':
            dir_excluded['DIRECTION_REPORT_MISSING_OR_MISMATCHED']+=1
        else:
            vals={}; excluded=None
            for arm in ('control',*direction.ARMS):
                v,why=read_direction(drep,arm,as_of)
                if v is None:
                    excluded=arm+':'+why
                    break
                vals[arm]=v
            if excluded:
                dir_excluded[excluded]+=1
            elif all(v['wait'] for v in vals.values()):
                dir_excluded['ALL_ARMS_WAIT']+=1
            else:
                for a,v in vals.items():
                    if v['wait']:
                        dir_waits[a]+=1
                directions.append(dict(day=day,cutoff_ms=t,window=opportunity_window(t),
                             expiries=[v['expiry'] for v in vals.values() if not v['wait']],
                             horizons=[v['horizon'] for v in vals.values() if not v['wait']],
                             values={**{a:v['values']['installed'] for a,v in vals.items()},'WAIT':0.}))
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
                direction_challengers=dict(summarize(directions,('control',*direction.ARMS,'WAIT'),'control',
                                             dir_excluded,len(records)),matched_waits=dict(dir_waits)),
                direction_challenger_status=("MATCHED_RESEARCH_COUNTERFACTUALS_REQUIRE_PROVENANCE_REVIEW"
                                             if directions else "NO_MATCHED_MATURED_DIRECTION_REPORTS"),
                limitations="Descriptive matched counterfactuals, potentially overlapping; not actual fills, aggregate account profits or proof of skill.")


DEC_REGISTRY=Path(__file__).with_name('PROSPECTIVE_DEC2026_REGISTRY.json')
DEC_REGISTRY_SHA256='2e375a083da4fc6e941295c1c9776bff67b0c3ec9163883e3d3001cd78e561a4'


def score_registered_december(doc):
    """Outer join reports to every predeclared sample, including missing records.
    Publication receipt is supplied for independent verification, not authenticated
    by the scorer. No opportunity can be silently added, moved or omitted.
    """
    raw=DEC_REGISTRY.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=DEC_REGISTRY_SHA256:
        raise ValueError('REGISTERED_MANIFEST_CHANGED')
    manifest=json.loads(raw)
    receipt=doc['publication_receipt']
    reg=receipt.get('registered_ms')
    schedule={r['cutoff_ms']:r for r in manifest['opportunities']}
    if (receipt.get('manifest_sha256')!=DEC_REGISTRY_SHA256 or not integer(reg)
            or not 0<reg<min(schedule) or reg>doc['as_of_ms']
            or not isinstance(receipt.get('source_ref'),str) or not receipt['source_ref']):
        raise ValueError('INVALID_REGISTRATION_RECEIPT')
    supplied={}
    for row in doc.get('reports',[]):
        t=row['cutoff_ms']
        if not integer(t) or t not in schedule or t in supplied:
            raise ValueError('UNREGISTERED_OR_DUPLICATE_CUTOFF')
        for name in ('report','direction_report'):
            report=row.get(name)
            if report is None:
                continue
            if report.get('cutoff_ms')!=t or any(
                'admission_ms' in e and e['admission_ms']!=schedule[t]['admission_ms'] for e in report.get('entries',[])):
                raise ValueError('REGISTERED_CLOCK_MISMATCH')
        supplied[t]=row
    records=[dict(cutoff_ms=t,registered_ms=reg,report=supplied.get(t,{}).get('report'),
                  direction_report=supplied.get(t,{}).get('direction_report')) for t in sorted(schedule)]
    out=score(dict(as_of_ms=doc['as_of_ms'],opportunities=records))
    out.update(registry_sha256=DEC_REGISTRY_SHA256,registration_receipt=receipt,
               registration_status='REQUIRES_INDEPENDENT_PUBLICATION_RECEIPT_VERIFICATION',
               reports_supplied=len(supplied))
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--registered-december", action="store_true",
                        help="Join all reports against immutable predeclared December schedule")
    args = parser.parse_args()
    doc=json.loads(args.registry.read_text())
    report = score_registered_december(doc) if args.registered_december else score(doc)
    with args.output.open("x") as out:
        json.dump(report, out, indent=2, allow_nan=False)
