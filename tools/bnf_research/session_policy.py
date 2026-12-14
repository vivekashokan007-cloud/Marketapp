"""Replay ordered Paper opportunities with independent balances for each policy.

Inputs are hashed captures, a dated artifact installation timeline, an opening Paper
account snapshot, and an explicit decision/monitor schedule. This is offline research.
"""
import argparse
import json
import math
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path

import bnf_paper_entry_v1 as entry
from entry_comparison import KINDS, compare
from ev_v12_calendar import DEFAULT_CALENDAR
from full_policy import replay_position
from monitor_comparison import POLICIES
from replay_inputs import installed_at, load_captures, states_at


@dataclass
class Portfolio:
    positions: list = field(default_factory=list)
    entries: list = field(default_factory=list)
    peak_reserved: float = 0.
    peak_concurrent: int = 0

    def overview(self, now):
        # A position worker can finish its replay early. Its proceeds are visible to
        # later entries only once the replay clock reaches the executable close.
        visible = []
        for result in self.positions:
            if result['admission']['admitted_ms'] > now:
                continue
            close = result.get('close')
            if close and close['closed_ms'] <= now:
                visible.append(dict(status='CLOSED', close=close))
            else:
                visible.append(dict(status='OPEN', reserved_capital_rupees=result['admission']['reserved_rupees'],
                                    open_worst_case_rupees=result['admission']['worst_case_rupees']))
        return visible

    def add(self, result):
        self.positions.append(result)
        active = self.overview(result['admission']['admitted_ms'])
        self.peak_reserved = max(self.peak_reserved, math.fsum(row.get('reserved_capital_rupees', 0.) for row in active))
        self.peak_concurrent = max(self.peak_concurrent, sum(row['status'] == 'OPEN' for row in active))

    def summary(self, end):
        closed = sorted((r['close'] for r in self.positions if r.get('close') and r['close']['closed_ms'] <= end),
                        key=lambda r: r['closed_ms'])
        booked = high = drawdown = 0.
        for _, closes in groupby(closed, key=lambda row: row['closed_ms']):
            booked += math.fsum(close['net_rupees'] for close in closes)
            high = max(high, booked)
            drawdown = max(drawdown, high-booked)
        missing = sum(bool(row.get('missing_ms')) for row in self.positions)
        open_count = len(self.positions)-len(closed)
        unknown_entries = sum(row['status'] == 'MISSING_INPUTS' or (
            row['status'] == 'ENTRY_REFUSED' and (row.get('reason') or '').startswith('ADMISSION_EVIDENCE_INVALID:'))
            for row in self.entries)
        return dict(realized_net_rupees=booked,
                    complete_net_rupees=None if missing or open_count or unknown_entries else booked,
                    realized_drawdown_rupees=drawdown, peak_reserved_rupees=self.peak_reserved,
                    peak_concurrent=self.peak_concurrent, open_at_end=open_count,
                    positions_with_quote_gaps=missing, entries_with_missing_inputs=unknown_entries, entries=self.entries,
                    positions=[{k:v for k,v in row.items() if k != 'observations'} for row in self.positions])


def checked_schedule(data):
    first, end = data['start_ms'], data['end_ms']
    opened = data['account']
    if type(first) is not int or type(end) is not int or first >= end:
        raise ValueError('Invalid session bounds')
    if type(opened.get('as_of_ms')) is not int or opened['as_of_ms'] >= first:
        raise ValueError('Opening account must be dated before the session')
    if opened.get('opening_positions') != []:
        raise ValueError('Opening positions require a separate replay of their admission and monitor history')
    last_admission = first-1
    if not data['opportunities']:
        raise ValueError('Decision schedule is empty')
    for point in data['opportunities']:
        cutoff, admit = point['cutoff_ms'], point['admission_ms']
        if type(cutoff) is not int or type(admit) is not int or not first <= cutoff <= admit <= end or cutoff <= last_admission:
            raise ValueError('Decisions must follow the previous admission in timestamp order')
        for name in ('external_risk_at_cutoff', 'external_risk_at_admission',
                     'external_reserved_at_cutoff', 'external_reserved_at_admission'):
            value = point[name]
            if type(value) not in (int,float) or not math.isfinite(value) or value < 0:
                raise ValueError(f'Invalid recorded exposure: {name}')
        last_admission = admit
    monitor = data['monitor_ms']
    if not monitor or any(type(t) is not int or not first <= t <= end for t in monitor) or sorted(set(monitor)) != monitor:
        raise ValueError('Monitor times must be in-session, ordered and unique')


def capital_overview(positions, external_reserved):
    # Include existing Paper reservations alongside simulated ones in the shared capital calculation.
    return positions + [dict(status='OPEN', reserved_capital_rupees=external_reserved)]


def evaluate_session(data, captures, calendar):
    checked_schedule(data)
    settings = {'paper_account':data['account'], 'budgets':data['budgets']}
    policies = {}
    for config in data['policies']:
        key = config['arm'], config['priority'], config['monitor']
        if (key in policies or key[0] not in KINDS or key[1] not in ('all_structures', 'single_leg_first')
            or key[2] not in POLICIES):
            raise ValueError('Invalid or duplicate policy')
        policies[key] = Portfolio()
    if not policies:
        raise ValueError('Choose at least one policy')
    if type(data['account'].get('balance_rupees')) not in (int,float) or not math.isfinite(data['account']['balance_rupees']) or data['account']['balance_rupees'] < 0:
        raise ValueError('Invalid opening balance')
    entry_horizons = data.get('entry_horizons')
    for point in data['opportunities']:
        cutoff, admit = point['cutoff_ms'], point['admission_ms']
        artifacts = installed_at(data['installed_artifacts'], cutoff)
        if entry_horizons is not None:
            artifacts = {expiry: {name: artifact for name, artifact in horizons.items() if name in entry_horizons}
                         for expiry, horizons in artifacts.items()}
            artifacts = {expiry: horizons for expiry, horizons in artifacts.items() if horizons}
        market = states_at(captures, cutoff, data['rate'], data['rate_provenance'], calendar)
        states = {(s['identity']['expiry'], s['identity']['strike'], s['identity']['option_type']):s
                  for s in market.values() if s['status'] == 'OK'}
        memo = {}
        for (arm, priority, monitor), portfolio in policies.items():
            overview = capital_overview(portfolio.overview(cutoff), point['external_reserved_at_cutoff'])
            funds = entry.capital_state(settings, overview, cutoff)
            row = dict(cutoff_ms=cutoff, as_of_ms=admit, free_at_cutoff_rupees=funds['free_rupees'])
            portfolio.entries.append(row)
            if not states or not artifacts or funds['status'] != 'OK':
                row.update(status='MISSING_INPUTS', missing=[name for name, available in (
                    ('contract_states', bool(states)), ('forecast_artifacts', bool(artifacts)),
                    ('opening_account', funds['status'] == 'OK')) if not available])
                continue
            # The installed recommendation tests external exposure. Admission checks
            # external plus still-open Paper exposure in the current scenario.
            risk = point['external_risk_at_cutoff']
            key = funds['free_rupees'], risk
            if key not in memo:
                sink = {}
                budgets = entry._capital_clamp(entry._owner_budgets(data['budgets'])[0], funds)[0]
                comparison = compare(states, artifacts, cutoff_ms=cutoff, calendar=calendar, budgets=budgets,
                                     open_risk=risk, margin_evidence=point.get('margin_evidence'),
                                     allow_research_clock=data.get('allow_research_clock_forecast_artifacts') is True,
                                     decision_sink=sink)
                memo[key] = comparison, sink
            comparison, sink = memo[key]
            row['choice'] = comparison['choices'][arm][priority]
            if row['choice'] is None:
                row['status'] = 'WAIT'
                continue
            at_admission = portfolio.overview(admit)
            risk = point['external_risk_at_admission'] + math.fsum(
                p.get('open_worst_case_rupees', 0.) for p in at_admission)
            controls = dict(settings=settings, overview=capital_overview(at_admission,
                            point['external_reserved_at_admission']))
            case = dict(data, admission_ms=admit, admission_controls=controls, admission_open_worst_case_rupees=risk,
                        admission_margin_evidence=point.get('admission_margin_evidence', {}),
                        monitor_ms=[t for t in data['monitor_ms'] if t > admit])
            result = replay_position(monitor, sink[arm, priority], case, captures, calendar)
            if result['status'] == 'ENTRY_REFUSED':
                row.update(status='ENTRY_REFUSED', reason=result.get('reason'))
                continue
            portfolio.add(result)
            row.update(status='ADMITTED', free_at_admission_rupees=entry.capital_state(
                controls['settings'], controls['overview'], admit)['free_rupees'],
                reserved_rupees=result['admission']['reserved_rupees'], open_worst_case_before_rupees=risk)
    return dict(start_ms=data['start_ms'], end_ms=data['end_ms'], coverage=data['coverage'],
                monitor_ticks=len(data['monitor_ms']), opportunities=len(data['opportunities']), entry_horizons=entry_horizons,
                policies=[dict(arm=key[0], priority=key[1], monitor=key[2], **portfolio.summary(data['end_ms']))
                          for key, portfolio in policies.items()])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text())
    captures = load_captures([args.input.parent / path for path in data['capture_files']])
    report = evaluate_session(data, captures, DEFAULT_CALENDAR)
    with args.report.open('x') as output:
        json.dump(report, output, separators=(',', ':'), allow_nan=False)
