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
# Only conclusive economic refusals can constitute a zero-return WAIT.
# Unknown quotes, margin, calendar, artifacts and uncertainty remain unknown.
ECONOMIC_REFUSALS = frozenset((
    'LCB_NOT_POSITIVE', 'TARGET_UNREACHED_IN_FORECAST',
    'VAR10_BREACHES_MAX_LOSS_BUDGET', 'PLANNED_STOP_BREACHES_MAX_LOSS_BUDGET',
    'WORST_CASE_BREACHES_BUDGET', 'PORTFOLIO_LOSS_BUDGET_BREACH',
    'AFFORDABILITY_EXCEEDS_CAPITAL', 'BOOTSTRAP_LCB_NOT_POSITIVE'))
STRUCTURAL_HORIZON_REFUSALS = frozenset(('HORIZON_AFTER_CLOSE_GUARD', 'EXIT_NOT_BEFORE_EXPIRY'))


def menu_evidence(out, raw, states):
    selection = out['selection']
    rows = selection['candidates']
    eligible = sel.rank_eligible(rows)
    chosen = eligible[0] if eligible else None
    if (selection['n_candidates'] != len(rows) or selection['n_eligible'] != len(eligible)
            or selection['chosen'] != chosen or selection['action'] != ('ENTER' if eligible else 'WAIT')
            or selection['policy_review'] != review.compare(rows, chosen)):
        raise ValueError('STRUCTURAL_SELECTION_INCONSISTENT')
    # Independently enumerate the supplied validated inventory. A missing wing
    # outside that inventory is not a listed structure; a missing side within
    # it, invalid state or absent expected horizon remains an incomplete menu.
    reasons = set()
    if not raw or any(s.get('status') != 'OK' for s in raw.values()):
        reasons.add('CURRENT_STATES_INCOMPLETE')
    expiries = {key[0] for key in states}
    expected = {}
    opportunities = out['holding_opportunities']
    if not expiries or set(opportunities) != expiries or set(selection['horizon_refusals']) != expiries:
        reasons.add('EXPIRY_MENU_INCOMPLETE')
    for expiry in expiries:
        subset = {k: v for k, v in states.items() if k[0] == expiry}
        strikes = {k[1] for k in subset}
        if any((expiry, k, side) not in subset for k in strikes for side in ('CE', 'PE')):
            reasons.add('CONTRACT_SIDE_MISSING')
        candidates = sel.candidate_structures(subset, {expiry: min(strikes)}, dynamic=True)
        horizons = opportunities.get(expiry, {})
        refusals = selection['horizon_refusals'].get(expiry, {})
        if not horizons or not set(refusals) <= set(horizons):
            reasons.add('HORIZON_MENU_INCOMPLETE')
        for name, horizon in horizons.items():
            if horizon.get('status') == 'OK':
                if name in refusals:
                    reasons.add('HORIZON_INPUT_UNAVAILABLE')
                else:
                    expected.update({(c['candidate_id'], name):c['kind'] for c in candidates})
            elif (horizon.get('reason') not in STRUCTURAL_HORIZON_REFUSALS
                  or refusals.get(name) != horizon.get('reason')):
                reasons.add('HORIZON_INPUT_UNAVAILABLE')
    identities = [(r['candidate_id'], r['horizon']) for r in rows]
    if not expected or len(set(identities)) != len(identities) or set(identities) != set(expected) or any(expected.get(key) != r.get('kind') for key,r in zip(identities,rows)):
        reasons.add('CANDIDATE_MENU_INCOMPLETE')
    if any(r.get('eligible') is not True and
           (not r.get('economics') or not r.get('refusals') or
            not set(r['refusals']) <= ECONOMIC_REFUSALS) for r in rows):
        reasons.add('CANDIDATE_EVALUATION_UNAVAILABLE')
    comparison = selection['policy_review']
    if comparison['policy_excluded'] != comparison['menu_excluded']:
        reasons.add('RISK_SCORE_UNAVAILABLE')
    return dict(version=1, scope='COMPLETE_SUPPLIED_VALIDATED_INVENTORY',
                candidate_count=len(rows), expected_count=len(expected),
                eligible_count=len(eligible), eligible_review=comparison['eligible_review'],
                menu_excluded=comparison['menu_excluded'], reasons=sorted(reasons))


def proven_wait(report, row):
    e = report.get('menu_evidence')
    comparison = report.get('selection_review')
    if not isinstance(e, dict) or not isinstance(comparison, dict):
        return False
    if (e.get('version') != 1 or e.get('scope') != 'COMPLETE_SUPPLIED_VALIDATED_INVENTORY'
            or e.get('reasons') != [] or row.get('choice') is not None
            or row.get('status') != 'COMPLETE_MENU_WAIT' or row.get('decision_hash') is not None):
        return False
    keys = ('candidate_count', 'expected_count', 'eligible_count', 'eligible_review', 'menu_excluded')
    if any(type(e.get(k)) is not int or e[k] < 0 for k in keys):
        return False
    if not (0 < e['candidate_count'] == e['expected_count'] == report.get('candidate_count')
            and e['eligible_count'] == report.get('eligible_count') <= e['candidate_count']
            and e['eligible_review'] == comparison.get('eligible_review')
            and e['menu_excluded'] == comparison.get('menu_excluded') == comparison.get('policy_excluded')
            and e['eligible_count'] == e['eligible_review'] + e['menu_excluded']):
        return False
    if row['arm'] == 'incumbent':
        return e['eligible_count'] == 0 and comparison.get('incumbent') is None and comparison.get('challenger') is None
    incumbent = comparison.get('incumbent')
    return (row['arm'] == 'structural_long_first' and e['eligible_review'] == 0
            and comparison.get('challenger') is None
            and ((e['eligible_count'] == 0 and incumbent is None) or
                 (e['eligible_count'] > 0 and isinstance(incumbent, dict)
                  and incumbent.get('kind') in ('BULL_CALL', 'BEAR_PUT'))))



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
    result['menu_evidence'] = menu_evidence(out, raw, states)
    decisions = select_decisions(selection, cutoff)
    # A no-choice arm is zero only for a complete evaluated menu.
    for arm in ARMS[:-1]:
        decision = decisions.get(arm)
        row = dict(arm=arm, priority=PRIORITY, status='INCOMPLETE_MENU', choice=None)
        result['entries'].append(row)
        if decision is None:
            row['status'] = 'COMPLETE_MENU_WAIT'
            if not proven_wait(result, row):
                row['status'] = 'INCOMPLETE_MENU'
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
        matched, reasons, waits = {}, {}, set()
        for arm in ARMS[:-1]:
            entries = [e for e in report['entries'] if e.get('arm') == arm and e.get('priority') == PRIORITY]
            if len(entries) == 1 and proven_wait(report, entries[0]):
                matched[arm] = 0.
                waits.add(arm)
                continue
            if waits or any(e.get('status') == 'COMPLETE_MENU_WAIT' for e in report['entries']):
                # The entering arm must match the same menu receipt, not a
                # different selected trade or the theoretical flat arm.
                ref = (report.get('selection_review') or {}).get('incumbent' if arm == 'incumbent' else 'challenger')
                if (len(entries) != 1 or not isinstance(ref, dict) or
                        entries[0].get('choice') != {k: ref.get(k) for k in ('candidate_id','horizon','kind')}):
                    reasons[arm] = 'ENTRY_MENU_IDENTITY_MISMATCH'
                    continue
            r, reason = read_entry(report, PRIORITY, (policy,), as_of_ms, arm=arm)
            if r is None:
                reasons[arm] = reason
            else:
                matched[arm] = r["values"][policy]
        if reasons:
            out[policy] = {"status": "UNMATCHED", "reasons": reasons}
        elif len(waits) == 2:
            out[policy] = {"status": "BOTH_WAIT_NO_ENTRY", "incumbent": 0., "structural_long_first": 0.}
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
