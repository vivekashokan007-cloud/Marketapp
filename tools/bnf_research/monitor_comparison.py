"""Offline fixed-entry comparison, using separate native Paper stores for the four policies.

The caller passes decision-time admission quotes, timestamped market observations and
the artifacts installed as of each poll. No live store or real order endpoints are used.
"""
from tempfile import TemporaryDirectory

import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
import ev_v12_fees as fees
from extensions import ExtensionStore, offer
from pathlib import Path

POLICIES = ('installed', 'strict', 'close_at_outlook', 'barriers')


def run(policy, decision, admission_ms, admission_quotes, observations, calendar, *,
        open_risk=0., fresh_margin=None, confirmed_extensions=()):
    if policy not in POLICIES:
        raise ValueError('Unknown monitor policy')
    with TemporaryDirectory() as root:
        d = entry.store_dir(root)
        did = decision['decision_id']
        adm = plans.admit(d, decision, now_ms=admission_ms, admission_quotes=admission_quotes,
                          fee_fn=fees.one_side_fee, external_open_risk_rupees=open_risk,
                          fresh_margin=fresh_margin)
        if adm.get('status') != 'ADMITTED':
            return dict(policy=policy, status='ENTRY_REFUSED', admission=adm)
        plan = plans.plan_overview(d)[0]
        outlook = decision['exit_contract']['initial_outlook_ms']
        ledger = ExtensionStore(Path(root)/'research_extensions.sqlite')
        previous = admission_ms
        trace = []
        extensions = iter(confirmed_extensions if policy == 'close_at_outlook' else ())
        ext = next(extensions,None)
        seq = 0
        for t, states, artifacts in observations:
            if t<=previous:
                raise ValueError('Unordered monitor observations')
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
            if m['action']=='SETTLEMENT_PENDING':
                return dict(policy=policy,status='AWAITING_SETTLEMENT',observations=trace)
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
                    return dict(policy=policy,status='CLOSED',observations=trace,close=closed['close'])
        return dict(policy=policy,status='INCOMPLETE_OBSERVATIONS',observations=trace)


def previous_admission_window(admission_ms, ext, outlook, deadline):
    return admission_ms<=ext['as_of_ms']<=outlook<ext['new_outlook_ms']<=deadline
