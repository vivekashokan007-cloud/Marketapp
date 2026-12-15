"""Offline fixed-entry comparison, using separate native Paper stores for the four policies.

The caller passes decision-time admission quotes, timestamped market observations and
the artifacts installed as of each poll. No live store or real order endpoints are used.
"""
from tempfile import TemporaryDirectory
from datetime import datetime, timedelta, time
import bnf_market_state_v1 as market
import ev_v12_calendar as trading_calendar

import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
import ev_v12_fees as fees
from extensions import ExtensionStore, offer
from pathlib import Path

POLICIES = ('installed', 'strict', 'close_at_outlook', 'barriers')


def missing_monitor_intervals(previous, current, expiry, cadence_ms, calendar):
    """Research coverage only. Missing polls must not turn into valid hold
    outcomes. Count each open-session segment separately so an overnight
    market closure is not a missing quote interval. Use dated derivative
    close (including late trading). Fixed tolerance: one cadence + 90s.
    """
    if current <= previous or type(cadence_ms) is not int or cadence_ms <= 0:
        raise ValueError("Invalid monitor interval")
    start, end = market.ms_to_ist(previous), market.ms_to_ist(current)
    gaps = []
    for day in calendar.sessions(start.date(), end.date()):
        if day.isoformat() > expiry:
            continue
        open_dt = datetime.combine(day, time(0), tzinfo=market.IST) + timedelta(seconds=trading_calendar.SESSION_OPEN_S)
        close_s, _ = trading_calendar.derivative_close_s(day, expiry)
        close_dt = datetime.combine(day, time(0), tzinfo=market.IST) + timedelta(seconds=close_s)
        a, b = max(previous, market.ist_to_ms(open_dt)), min(current, market.ist_to_ms(close_dt))
        if b - a > cadence_ms + 90_000:
            gaps.append({'session': day.isoformat(), 'from_ms': a, 'to_ms': b})
    return gaps


def run(policy, decision, admission_ms, admission_quotes, observations, calendar, *,
        open_risk=0., fresh_margin=None, admission_controls=None, confirmed_extensions=(),
        admission_fn=None, admission_sink=None):
    if policy not in POLICIES:
        raise ValueError('Unknown monitor policy')
    with TemporaryDirectory() as root:
        d = entry.store_dir(root)
        did = decision['decision_id']
        controls = {}
        if admission_controls is not None:
            settings = admission_controls['settings']
            available = entry.capital_state(settings, admission_controls['overview'], admission_ms)
            if available['status'] != 'OK':
                return dict(policy=policy, status='ENTRY_REFUSED', reason=available['status'])
            if (available.get('as_of_ms') or 0) > admission_ms:
                return dict(policy=policy, status='ENTRY_REFUSED', reason='FUTURE_CAPITAL')
            controls = dict(require_capital=True, require_fresh_margin=True,
                            current_budgets=settings['budgets'],
                            capital=dict(available, available_rupees=available['free_rupees']))
        try:
            adm = (admission_fn or plans.admit)(d, decision, now_ms=admission_ms, admission_quotes=admission_quotes,
                              fee_fn=fees.one_side_fee, external_open_risk_rupees=open_risk,
                              fresh_margin=fresh_margin, **controls)
        except plans.PlanError as error:
            return dict(policy=policy, status='ENTRY_REFUSED', reason=str(error))
        if adm.get('status') != 'ADMITTED':
            return dict(policy=policy, status='ENTRY_REFUSED', admission=adm)
        plan = plans.plan_overview(d)[0]
        if admission_sink is not None:
            a=plans.get_plan(d,did)['admission']
            # Evidence, not a reusable native admission record.
            admission_sink.update({k:a[k] for k in ('admission_hash','admitted_ms','fills','economics',
                                                    'capital','external_open_risk_rupees','exit_contract')})
        outlook = decision['exit_contract']['initial_outlook_ms']
        ledger = ExtensionStore(Path(root)/'research_extensions.sqlite')
        previous = admission_ms
        trace = []
        extensions = iter(confirmed_extensions if policy == 'close_at_outlook' else ())
        ext = next(extensions,None)
        seq = 0
        missing_marks=[]
        missing_intervals=[]
        for t, states, artifacts in observations:
            if t<=previous:
                raise ValueError('Unordered monitor observations')
            try:
                missing_intervals.extend(missing_monitor_intervals(previous, t, decision['exit_contract']['expiry'],
                                        decision['exit_contract']['monitor_cadence_ms'], calendar))
            except trading_calendar.CalendarUnavailable as error:
                return dict(policy=policy, status='INCOMPLETE_CALENDAR', reason=str(error), observations=trace)
            previous=t
            quotes = {k:dict(st['quote'],snapshot=st.get('_snapshot')) for k,st in states.items() if st.get('quote')}
            scenario, refusal = None, None
            if policy!='barriers':
                scenario, refusal = entry._continuation_scenario(artifacts,plan,t,calendar,
                    match_outlook_ms=None if policy=='installed' else outlook)
            m = plans.forecast_and_monitor(d,did,now_ms=t,states_by_key=states,scenario_set=scenario,
                                          fee_fn=fees.one_side_fee,calendar=calendar)
            step = dict(at=t, action=m['action'], trigger=m.get('trigger'), refusal=refusal or m.get('continuation_refusal'),
                        net=(m.get('close_now') or {}).get('net_rupees'),
                        horizon_end_ms=(m.get('continuation') or {}).get('horizon_end_ms'))
            trace.append(step)
            if m.get('close_now') is None and m['action']!='SETTLEMENT_PENDING':
                missing_marks.append(t)
            if m['action']=='SETTLEMENT_PENDING':
                return dict(policy=policy,status='AWAITING_SETTLEMENT',observations=trace, missing_intervals=missing_intervals)
            trigger = m.get('trigger')
            if not trigger and policy=='close_at_outlook':
                if ext and ext['verified_at_ms']<=t:
                    # Readbacks must already have been verified against the owner-scoped store.
                    if (ext['decision_id']!=did or ext['admission_hash']!=plan['admission']['admission_hash']
                        or ext['ext_seq']!=seq+1 or ext['prev_outlook_ms']!=outlook
                        or not previous_admission_window(admission_ms,ext,outlook,plan['deadline_ms'])
                        or not ext['as_of_ms'] <= ext['verified_at_ms'] <= t <= outlook
                        or m.get('close_now') is None):
                        raise ValueError('Conflicting extension receipt')
                    proposal = {key: value for key, value in ext.items() if key not in ('verified_at_ms', 'ext_seq')}
                    ledger.confirm(proposal, seq + 1, plan['admission'])
                    outlook=ext['new_outlook_ms']
                    seq+=1
                    ext=next(extensions,None)
                # Evaluate at the last planned check before the outlook. Hard exits above take precedence.
                if not confirmed_extensions and m.get('close_now') and 0 <= outlook-t < decision['exit_contract']['monitor_cadence_ms']:
                    next_scenario,_ = entry._continuation_scenario(artifacts,plan,t,calendar)
                    if next_scenario:
                        try:
                            continuation=plans.continuation_forecast(d,did,now_ms=t,states_by_key=states,
                                    scenario_set=next_scenario,fee_fn=fees.one_side_fee,calendar=calendar)
                        except (plans.PlanError,entry.forecast.EvidenceError):
                            continuation=None
                        proposal=offer(plan['admission'],did,outlook,t,continuation)
                        if proposal:
                            receipt=ledger.confirm(proposal,seq+1,plan['admission'])
                            outlook,seq=receipt['new_outlook_ms'],receipt['ext_seq']
                            step['extension']=receipt
                if t>=outlook:
                    trigger='EXIT_DEADLINE'
                    step['research_trigger']='OUTLOOK_ENDED'
            if trigger:
                closed=plans.close(d,did,close_id='replay_'+did,now_ms=t,leg_quotes=quotes,fee_fn=fees.one_side_fee,trigger=trigger)
                if closed['status']=='CLOSED':
                    return dict(policy=policy,status='INCOMPLETE_QUOTES' if missing_marks or missing_intervals else 'CLOSED',
                                missing_ms=missing_marks, missing_intervals=missing_intervals, observations=trace,close=closed['close'])
        return dict(policy=policy,status='INCOMPLETE_OBSERVATIONS',observations=trace,missing_ms=missing_marks,missing_intervals=missing_intervals)


def previous_admission_window(admission_ms, ext, outlook, deadline):
    return admission_ms<=ext['as_of_ms']<=outlook<ext['new_outlook_ms']<=deadline


if __name__=='__main__':
    import argparse
    import json
    from ev_v12_calendar import DEFAULT_CALENDAR
    from replay_inputs import installed_at, load_captures, states_at
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case',type=Path)
    parser.add_argument('report',type=Path)
    args=parser.parse_args()
    data=json.loads(args.case.read_text())
    decision=data['decision']
    plans.verify_decision(decision)
    captures=load_captures([args.case.parent / path for path in data['capture_files']])
    keys=[leg['instrument_key'] for leg in decision['exit_contract']['legs']]
    t0=data['admission_ms']
    entry_quotes=plans._exec_quotes_from_captures(captures,keys,t0,DEFAULT_CALENDAR)
    obs=[(t,states_at(captures,t,data['rate'],data['rate_provenance'],DEFAULT_CALENDAR,keys),
          installed_at(data['installed_artifacts'],t)) for t in data['monitor_ms']]
    result=[run(policy,decision,t0,entry_quotes,obs,DEFAULT_CALENDAR,open_risk=data['open_worst_case_rupees'],
                fresh_margin=data.get('fresh_margin'),admission_controls=data.get('admission_controls')) for policy in POLICIES]
    with args.report.open('x') as output:
        json.dump(result,output,separators=(',',':'),allow_nan=False)
