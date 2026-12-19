"""Compare an entry-time menu and subsequent Paper exits from the same dated captures.

One input is one opportunity. Account settings and positions at each cutoff come
from the supplied evidence. Unknowns are retained in the report.
"""
import argparse
import json
from pathlib import Path

import bnf_decision_plan_v1 as plans
from ev_v12_calendar import DEFAULT_CALENDAR
from entry_comparison import compare
from monitor_comparison import POLICIES, run
from replay_inputs import installed_at, load_captures, states_at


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
    entries = []
    for arm, priorities in result['choices'].items():
        for priority, choice in priorities.items():
            row = dict(arm=arm, priority=priority, choice=choice)
            entries.append(row)
            if choice is None:
                row.update(status='WAIT', net_rupees=0)
                continue
            if arm != 'control':
                row['status'] = 'CHALLENGER_ADMISSION_BASIS_REQUIRED'
                continue
            if 'admission_controls' not in data:
                row['status'] = 'ACCOUNT_EVIDENCE_REQUIRED'
                continue
            decision = decisions[priority]
            plans.verify_decision(decision)
            identity = decision['decision_hash']
            row.update(status='ENTRY_REPLAY', decision_hash=identity,
                       expiry=decision['exit_contract']['expiry'], admission_ms=admission,
                       monitor_cadence_ms=decision['exit_contract']['monitor_cadence_ms'])
            if identity in outcomes:
                continue
            keys = [leg['instrument_key'] for leg in decision['exit_contract']['legs']]
            quotes = plans._exec_quotes_from_captures(captures, keys, admission, calendar)
            observations = [(t, states_at(captures, t, rate, source, calendar, keys), installed_at(timeline, t))
                            for t in data['monitor_ms']]
            outcomes[identity] = [run(policy, decision, admission, quotes, observations, calendar,
                                     open_risk=risk, fresh_margin=data.get('fresh_margin'),
                                     admission_controls=data['admission_controls']) for policy in POLICIES]
    return dict(cutoff_ms=cutoff, entries=entries, monitors=outcomes,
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
