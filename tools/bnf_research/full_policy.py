"""Compare an entry-time menu and subsequent Paper exits from the same dated captures.

One input is one opportunity. Account settings and positions at each cutoff come
from the supplied evidence. Unknowns are retained in the report.
"""
import argparse
import json
import math
from pathlib import Path

import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
from ev_v12_calendar import DEFAULT_CALENDAR
from entry_comparison import compare
from monitor_comparison import POLICIES, run
from replay_inputs import installed_at, load_captures, states_at


def exact_margin(decision, evidence, admission_ms):
    """Accept only a causal quote for these contracts, sides and quantities."""
    contract = decision['exit_contract']
    if not any(leg['side'] == 'SHORT' for leg in contract['legs']):
        return None
    candidate = decision['entry_provenance']['candidate_id']
    quote = evidence.get(candidate) or {}
    stamp = quote.get('as_of_ms')
    amount = quote.get('required_margin_rupees')
    legs = [{'instrument_key':leg['instrument_key'], 'side':leg['side']} for leg in contract['legs']]
    if (type(stamp) is not int or not 0 <= admission_ms-stamp <= entry.MARGIN_MAX_AGE_MS
        or type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0
        or type(quote.get('includes_debit')) is not bool
        or quote.get('quantity') != contract['units'] or quote.get('legs') != legs):
        return None
    return {'required_margin_rupees':amount, 'includes_debit':quote['includes_debit']}


def replay_position(policy, decision, data, captures, calendar):
    plans.verify_decision(decision)
    admission = data['admission_ms']
    keys = [leg['instrument_key'] for leg in decision['exit_contract']['legs']]
    quotes = plans._exec_quotes_from_captures(captures, keys, admission, calendar)
    observations = ((t, states_at(captures, t, data['rate'], data['rate_provenance'], calendar, keys),
                     installed_at(data['installed_artifacts'], t)) for t in data['monitor_ms'])
    margin = exact_margin(decision, data.get('admission_margin_evidence', {}), admission)
    return run(policy, decision, admission, quotes, observations, calendar,
               open_risk=data['admission_open_worst_case_rupees'], fresh_margin=margin,
               admission_controls=data['admission_controls'])


def evaluate(data, captures, calendar):
    cutoff = data['cutoff_ms']
    admission = data['admission_ms']
    if admission < cutoff:
        raise ValueError('Admission precedes decision')
    rate, source = data['rate'], data['rate_provenance']
    timeline = data['installed_artifacts']
    market = states_at(captures, cutoff, rate, source, calendar)
    states = {(s['identity']['expiry'], s['identity']['strike'], s['identity']['option_type']): s
              for s in market.values() if s['status'] == 'OK'}
    risk = data['open_worst_case_rupees']
    decisions = {}
    result = compare(states, installed_at(timeline, cutoff), cutoff_ms=cutoff, calendar=calendar,
                     budgets=data['budgets'], open_risk=risk, margin_evidence=data.get('margin_evidence'),
                     allow_research_clock=data.get('allow_research_clock_forecast_artifacts') is True,
                     decision_sink=decisions)
    outcomes = {}
    risk_at_admission = data.get('admission_open_worst_case_rupees')
    entries = []
    for arm, priorities in result['choices'].items():
        for priority, choice in priorities.items():
            row = dict(arm=arm, priority=priority, choice=choice)
            entries.append(row)
            if choice is None:
                row.update(status='WAIT', net_rupees=0)
                continue
            if 'admission_controls' not in data or risk_at_admission is None:
                row['status'] = 'ACCOUNT_EVIDENCE_REQUIRED'
                continue
            decision = decisions[arm, priority]
            plans.verify_decision(decision)
            identity = decision['decision_hash']
            row['decision_hash'] = identity
            if identity not in outcomes:
                outcomes[identity] = [replay_position(policy, decision, data, captures, calendar) for policy in POLICIES]
            first = outcomes[identity][0]
            if first['status'] == 'ENTRY_REFUSED':
                row.update(status='ENTRY_REFUSED', reason=first.get('reason'))
            else:
                row['status'] = 'ADMITTED'
    return dict(cutoff_ms=cutoff, admission_policy='INSTALLED_COMMON_GATE', entries=entries, monitors=outcomes,
                structural_refusals=result['structural_refusals'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', type=Path)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    data = json.loads(args.case.read_text())
    captures = load_captures([args.case.parent / path for path in data['capture_files']])
    report = evaluate(data, captures, DEFAULT_CALENDAR)
    with args.report.open('x') as output:
        json.dump(report, output, separators=(',', ':'), allow_nan=False)
