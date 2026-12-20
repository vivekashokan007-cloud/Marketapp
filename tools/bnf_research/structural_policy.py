"""Offline replay of the exact structural-risk comparator recorded by the brain.

Separate from the registered direction and priority experiments. Reuse the
unchanged premium surface, eligible candidate rows, real Paper admission
checks and continuation monitor. No live files, publication or orders. Each
entry/monitor combination is an isolated counterfactual, not a capital book.
"""
import argparse
import json
from pathlib import Path

import bnf_action_selector_v1 as sel
import bnf_decision_plan_v1 as plans
import bnf_market_state_v1 as market
import bnf_projection_v1 as projection
import bnf_scenario_engine_v1 as scenarios
import bnf_selector_policy_review_v1 as review
import ev_v12_fees as fees
from ev_v12_calendar import DEFAULT_CALENDAR
from direction_policy import account, decision_margins, exact_margin
from direction_surface import Unavailable
from monitor_comparison import POLICIES, run
from prospective_policy_score import read_entry
from replay_inputs import installed_at, load_captures, states_at

VERSION = 'BNF_STRUCTURAL_LIFECYCLE_REVIEW_V1'
ARMS = ('incumbent', 'structural_long_first', 'flat_wait')
PRIORITY = 'structural_policy_review'


def select_decisions(selection, cutoff):
    """Select before reading any target quotes. The same comparator is called
    in the active brain only as evidence; it cannot replace its chosen trade.
    """
    comparison = selection['policy_review']
    candidates = selection['candidates']
    selected = {'incumbent': selection['chosen'], 'structural_long_first': None}
    ref = comparison['challenger']
    if ref is not None:
        matches = [r for r in candidates if (r['candidate_id'], r['horizon']) ==
                   (ref['candidate_id'], ref['horizon'])]
        if len(matches) != 1 or not matches[0]['eligible'] or matches[0]['kind'] != ref['kind'] or review.stable_score(matches[0]) != ref['score']:
            raise ValueError('STRUCTURAL_COMPARISON_IDENTITY_MISMATCH')
        selected['structural_long_first'] = matches[0]
    decisions = {}
    for arm, row in selected.items():
        if row is not None:
            decision = plans.build_decision(dict(selection, action='ENTER', chosen=row),
                    cutoff_ms=cutoff, session_date=market.ms_to_ist(cutoff).date().isoformat(),
                    input_provenance={'offline_policy_review': VERSION, 'comparison_arm': arm,
                                      'selection_ref': comparison['challenger' if arm == 'structural_long_first' else 'incumbent']})
            plans.verify_decision(decision)
            decisions[arm] = decision
    return decisions


def evaluate(case, captures, calendar=DEFAULT_CALENDAR, *, policies=POLICIES):
    cutoff, admission = case['cutoff_ms'], case['admission_ms']
    if type(cutoff) is not int or type(admission) is not int or admission < cutoff:
        raise ValueError('INVALID_REPLAY_CLOCK')
    if not policies or len(set(policies)) != len(policies) or any(p not in POLICIES for p in policies):
        raise ValueError('INVALID_REPLAY_POLICIES')
    result = dict(version=VERSION, authority='OFFLINE_COUNTERFACTUAL_NOT_ADMISSION', cutoff_ms=cutoff,
                  entries=[], monitors={}, promotion='NOT_QUALIFIED', economics='NO_ACCOUNT_PROFIT_CLAIM')
    def unavailable(reason):
        result['entries'] = [dict(arm=a, priority=PRIORITY, status=reason, choice=None) for a in ARMS[:-1]] + [dict(arm='flat_wait', status='WAIT', net_rupees=0)]
        return result
    try:
        budgets = account(case.get('decision_controls'), cutoff)
        account(case.get('admission_controls'), admission)
        risk = case['decision_controls'].get('open_worst_case_rupees')
        arisk = case['admission_controls'].get('open_worst_case_rupees')
        if sel.validate_open_risk(risk)[1] or sel.validate_open_risk(arisk)[1]:
            raise Unavailable('DATED_PORTFOLIO_RISK_REQUIRED')
    except Unavailable as exc:
        return unavailable(str(exc))
    rate, source = case['rate'], case['rate_provenance']
    r = case.get('rate_evidence')
    if (not isinstance(r, dict) or r.get('rate') != rate or r.get('source') != source or
            type(r.get('available_ms')) is not int or not 0 < r['available_ms'] <= cutoff or
            not isinstance(r.get('source_ref'), str) or not r['source_ref'].strip()):
        return unavailable('DATED_DISCOUNT_RATE_EVIDENCE_REQUIRED')
    timeline = case['installed_artifacts']
    raw = states_at(captures, cutoff, rate, source, calendar)
    states = {(s['identity']['expiry'], s['identity']['strike'], s['identity']['option_type']): s
              for s in raw.values() if s['status'] == 'OK'}
    if not states:
        return unavailable('CURRENT_CONTRACT_STATES_UNAVAILABLE')
    with scenarios.pricing_cache():
        out = projection.project(states, installed_at(timeline, cutoff), cutoff_ms=cutoff,
            calendar=calendar, fee_fn=fees.one_side_fee, budgets=budgets, open_worst_case_rupees=risk,
            margin_evidence=decision_margins(case.get('margin_evidence'), states, cutoff),
            allow_research_clock_forecast_artifacts=case.get('allow_research_clock_forecast_artifacts') is True)
    selection = out['selection']
    result.update(selection_review=selection['policy_review'], candidate_count=selection['n_candidates'],
                  eligible_count=selection['n_eligible'], horizon_refusals=selection['horizon_refusals'],
                  binding_refusals=selection['binding_refusal_counts'])
    decisions = select_decisions(selection, cutoff)
    # An incomplete forecast/menu must not become economic zero. The flat
    # comparator is the only unconditional WAIT arm here. Preserve uncertainty
    # for no-choice model arms until full eligibility evidence is established.
    for arm in ARMS[:-1]:
        decision = decisions.get(arm)
        row = dict(arm=arm, priority=PRIORITY, status='NO_ELIGIBLE_OR_INCOMPLETE_MENU', choice=None)
        result['entries'].append(row)
        if decision is None:
            continue
        ec, prov = decision['exit_contract'], decision['entry_provenance']
        identity = decision['decision_hash']
        row.update(choice=dict(candidate_id=prov['candidate_id'], horizon=prov['horizon'], kind=ec['structure']),
                   expiry=ec['expiry'], admission_ms=admission, decision_hash=identity,
                   monitor_cadence_ms=ec['monitor_cadence_ms'], initial_outlook_ms=ec['initial_outlook_ms'])
        try:
            margin = exact_margin(case.get('fresh_margin_by_candidate'), decision, admission)
        except Unavailable as exc:
            row['status'] = str(exc)
            continue
        keys = [l['instrument_key'] for l in ec['legs']]
        quotes = plans._exec_quotes_from_captures(captures, keys, admission, calendar)
        observations = [(t, states_at(captures, t, rate, source, calendar, keys), installed_at(timeline, t))
                        for t in case['monitor_ms']]
        outcomes = []
        for policy in policies:
            evidence = {}
            outcome = run(policy, decision, admission, quotes, observations, calendar, open_risk=arisk,
                          fresh_margin=margin, admission_controls=case['admission_controls'], admission_sink=evidence)
            outcomes.append(outcome)
            if evidence:
                row['status'] = 'ENTRY_REPLAY'
        result['monitors'][identity] = outcomes
        if row['status'] != 'ENTRY_REPLAY':
            row['status'] = 'ENTRY_REFUSED_OR_UNAVAILABLE'
    result['entries'].append(dict(arm='flat_wait', status='WAIT', net_rupees=0))
    return result


def paired_outcomes(report, as_of_ms, *, policies=POLICIES):
    """Only matched, fully observed, after-cost replay results. Reuse the
    established independent cadence, final trace and close checks; do not
    convert refused/unmatched trades into zero or sum overlapping positions.
    """
    if type(as_of_ms) is not int or as_of_ms < report["cutoff_ms"]:
        raise ValueError("INVALID_SCORE_CUTOFF")
    out = {}
    for policy in policies:
        matched, reasons = {}, {}
        for arm in ARMS[:-1]:
            r, reason = read_entry(report, PRIORITY, (policy,), as_of_ms, arm=arm)
            if r is None:
                reasons[arm] = reason
            else:
                matched[arm] = r["values"][policy]
        if reasons:
            out[policy] = {"status": "UNMATCHED", "reasons": reasons}
        else:
            out[policy] = {"status": "MATCHED_COUNTERFACTUAL", **matched,
                           "flat_wait": 0., "structural_minus_incumbent": matched["structural_long_first"]-matched["incumbent"],
                           "structural_minus_wait": matched["structural_long_first"]}
    return out


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('case', type=Path)
    p.add_argument('report', type=Path)
    a = p.parse_args()
    case = json.loads(a.case.read_text())
    captures = load_captures([a.case.parent / path for path in case['capture_files']])
    report = evaluate(case, captures)
    if "evaluation_asof_ms" in case:
        report["paired_outcomes"] = paired_outcomes(report, case["evaluation_asof_ms"])
    with a.report.open('x') as f:
        json.dump(report, f, sort_keys=True, allow_nan=False)
