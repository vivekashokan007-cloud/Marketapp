"""Full offline direction-policy replay; use common installed continuation monitor.

Cases need authenticated decision/admission account snapshots and exact-contract
margin records, plus raw capture files. No phone, broker or database writes.
"""
import argparse
import json
from pathlib import Path

import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
import bnf_market_state_v1 as market
import bnf_action_selector_v1 as sel
from ev_v12_calendar import DEFAULT_CALENDAR
from replay_inputs import installed_at, load_captures, states_at
from monitor_comparison import run
import direction_surface as ds
import continuous_context as cc

NAMES=('control',*ds.ARMS)


def account(controls, now):
    if not isinstance(controls,dict) or type(controls.get('as_of_ms')) is not int or not 0<=now-controls['as_of_ms']<=90_000:
        raise ds.Unavailable('DATED_ACCOUNT_EVIDENCE_REQUIRED')
    overview=controls.get('overview')
    settings=controls.get('settings')
    if not isinstance(overview,list) or not isinstance(settings,dict):
        raise ds.Unavailable('ACCOUNT_SNAPSHOT_INCOMPLETE')
    for row in overview:
        for t in (row.get('admitted_ms'),(row.get('close') or {}).get('closed_ms')):
            if t is not None and (type(t) is not int or t>controls['as_of_ms']):
                raise ds.Unavailable('ACCOUNT_SNAPSHOT_HAS_LATER_POSITION')
    cap=entry.capital_state(settings,overview,now)
    if cap['status']!='OK' or type(cap.get('as_of_ms')) is not int or cap['as_of_ms']>controls['as_of_ms']:
        raise ds.Unavailable('CAPITAL_EVIDENCE_UNAVAILABLE')
    budgets,_=entry._owner_budgets(settings.get('budgets'))
    if sel.validate_budgets(budgets)[1]:
        raise ds.Unavailable('OWNER_BUDGETS_UNAVAILABLE')
    return entry._capital_clamp(budgets,cap)[0]


def exact_margin(records, decision, now):
    ec=decision['exit_contract']
    if all(l['side']=='LONG' for l in ec['legs']):
        return None
    row=(records or {}).get(decision['entry_provenance']['candidate_id'])
    identity=sorted((l['instrument_key'],l['side']) for l in ec['legs'])
    if not isinstance(row,dict) or row.get('units')!=ec['units']:
        raise ds.Unavailable('EXACT_MARGIN_REFRESH_REQUIRED')
    actual=sorted((l['instrument_key'],l['side']) for l in row.get('legs',[]))
    if actual!=identity or type(row.get('as_of_ms')) is not int or not 0<=now-row['as_of_ms']<=entry.MARGIN_MAX_AGE_MS:
        raise ds.Unavailable('EXACT_MARGIN_REFRESH_REQUIRED')
    if (not sel._finite_number(row.get('required_margin_rupees')) or row['required_margin_rupees']<0
            or type(row.get('includes_debit')) is not bool):
        raise ds.Unavailable('EXACT_MARGIN_REFRESH_REQUIRED')
    return {k:row[k] for k in ('required_margin_rupees','includes_debit','as_of_ms')}


def decision_margins(records,states,now):
    # A margin quote for another strike/lot or a later request cannot silently
    # finance any arm. All arms see exactly the same admitted evidence.
    anchors={exp:min(k[1] for k in states if k[0]==exp) for exp in {k[0] for k in states}}
    evidence={}
    for c in sel.candidate_structures(states,anchors,dynamic=True):
        legs=c['legs']
        if not any(l['side']=='SHORT' for l in legs):
            continue
        units={l['state']['lot']['lot_size'] for l in legs}
        if len(units)!=1:
            continue
        decision=dict(entry_provenance=dict(candidate_id=c['candidate_id']),
                      exit_contract=dict(units=next(iter(units)),legs=[
                          dict(instrument_key=l['state']['instrument_key'],side=l['side']) for l in legs]))
        try:
            evidence[c['candidate_id']]=exact_margin(records,decision,now)
        except ds.Unavailable:
            pass
    return evidence


def evaluate(case,captures,calendar=DEFAULT_CALENDAR, *, continuous=False):
    version=cc.VERSION if continuous else ds.VERSION
    cutoff,admission=case['cutoff_ms'],case['admission_ms']
    if type(cutoff) is not int or type(admission) is not int or admission<cutoff:
        raise ValueError('Invalid decision/admission clock')
    result=dict(cutoff_ms=cutoff,entries=[],monitors={},research_decisions={},research_admissions={},
                scope=cc.SCOPE if continuous else 'OFFLINE_DIRECTION_SURFACE_V1_NOT_LIVE')
    def unavailable(reason):
        result['entries']=[dict(arm=a,priority='single_leg_first',status=reason,choice=None) for a in NAMES]
        return result
    try:
        budgets=account(case.get('decision_controls'),cutoff)
        account(case.get('admission_controls'),admission)
        risk=case['decision_controls'].get('open_worst_case_rupees')
        arisk=case['admission_controls'].get('open_worst_case_rupees')
        if sel.validate_open_risk(risk)[1] or sel.validate_open_risk(arisk)[1]:
            raise ds.Unavailable('DATED_PORTFOLIO_RISK_REQUIRED')
    except ds.Unavailable as exc:
        return unavailable(str(exc))
    timeline=case['installed_artifacts']
    rate,source=case['rate'],case['rate_provenance']
    r=case.get('rate_evidence')
    if (not isinstance(r,dict) or r.get('rate')!=rate or r.get('source')!=source
            or type(r.get('available_ms')) is not int or not 0<r['available_ms']<=cutoff
            or not isinstance(r.get('source_ref'),str) or not r['source_ref']):
        return unavailable('DATED_DISCOUNT_RATE_EVIDENCE_REQUIRED')
    result['rate_evidence']=r
    result['opening_context_status']=('CONTINUOUS_CASH_CLOCK_BROKER_GAP_SEPARATE_BREADTH_NOT_USED' if continuous
                                       else 'GAP_AND_BREADTH_NOT_CONDITIONING_FEATURES_IN_DIRECTION_V1')
    raw=states_at(captures,cutoff,rate,source,calendar)
    states={(s['identity']['expiry'],s['identity']['strike'],s['identity']['option_type']):s
            for s in raw.values() if s['status']=='OK'}
    if not states:
        return unavailable('CURRENT_CONTRACT_STATES_UNAVAILABLE')
    artifacts=installed_at(timeline,cutoff)
    out=ds.compare(states,artifacts,captures,cutoff_ms=cutoff,calendar=calendar,budgets=budgets,
                   open_risk=risk,margin_evidence=decision_margins(case.get('margin_evidence'),states,cutoff),
                   allow_research_clock=case.get('allow_research_clock_forecast_artifacts') is True,
                   **(dict(context_provider=lambda ix,t:cc.context(ix,t,calendar),
                           context_match=cc.matches,version=version) if continuous else {}))
    result['context_evidence']=out['context_evidence']
    result['selection_coverage']={a:{k:v for k,v in o.items() if k!='record'} for a,o in out['arms'].items()}
    control=out['control']['selection']
    best=ds.choose(control)
    all_rows=control['candidates']
    if best:
        control_dec=plans.build_decision(dict(control,action='ENTER',chosen=best[0]),cutoff_ms=cutoff,
                                session_date=market.ms_to_ist(cutoff).date().isoformat())
        choices={'control':('ENTER',control_dec,None,None)}
    else:
        # An absent forecast/input is not an eligible WAIT.
        # Economic WAIT requires actual priced candidates and no evaluation errors.
        status=('WAIT' if all_rows and all(r.get('economics') and not any(
                    x.startswith(('FILL_EVIDENCE_MISSING','MARGIN_EVIDENCE','NOT_EVALUABLE','CANDIDATE_EVAL_ERROR'))
                    for x in r['refusals']) for r in all_rows)
                else 'CONTROL_MODEL_OR_INPUT_UNAVAILABLE')
        choices={'control':(status,None,None,None)}
    for arm,arm_result in out['arms'].items():
        rec=arm_result['record']
        if rec:
            decision,admit=ds.private_replay_decision(rec,version=version)
            result['research_decisions'][rec['research_hash']]=rec
            choices[arm]=('ENTER',decision,admit,rec['research_hash'])
        else:
            choices[arm]=(arm_result['status'],None,None,None)
    # Choices are finalized above before any later observations are built.
    for arm,(status,decision,admit,rec_hash) in choices.items():
        row=dict(arm=arm,priority='single_leg_first',status=status,choice=None)
        result['entries'].append(row)
        if status!='ENTER':
            if status=='WAIT':
                row['net_rupees']=0.
            continue
        ec=decision['exit_contract']; prov=decision['entry_provenance']
        identity=rec_hash or decision['decision_hash']
        row.update(choice=dict(candidate_id=prov['candidate_id'],horizon=prov['horizon'],kind=ec['structure']),
                   expiry=ec['expiry'],admission_ms=admission,decision_hash=identity)
        try:
            margin=exact_margin(case.get('fresh_margin_by_candidate'),decision,admission)
        except ds.Unavailable as exc:
            row['status']=str(exc)
            continue
        keys=[l['instrument_key'] for l in ec['legs']]
        quotes=plans._exec_quotes_from_captures(captures,keys,admission,calendar)
        obs=[(t,states_at(captures,t,rate,source,calendar,keys),installed_at(timeline,t)) for t in case['monitor_ms']]
        evidence={}
        outcome=run('installed',decision,admission,quotes,obs,calendar,open_risk=arisk,
                    fresh_margin=margin,admission_controls=case['admission_controls'],
                    admission_fn=admit,admission_sink=evidence)
        result['monitors'][identity]=[outcome]
        row['status']='ENTRY_REPLAY' if evidence else outcome.get('status','ENTRY_UNAVAILABLE')
        if rec_hash and evidence:
            result['research_admissions'][identity]=ds.sealed(dict(schema=version+'.admission',
                                  decision_research_hash=identity,**evidence))
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('case',type=Path);p.add_argument('report',type=Path)
    p.add_argument('--continuous',action='store_true',help='Separate expiry-continuity V2 research comparator')
    a=p.parse_args();case=json.loads(a.case.read_text())
    caps=load_captures([a.case.parent/path for path in case['capture_files']])
    result=evaluate(case,caps,continuous=a.continuous)
    with a.report.open('x') as f:
        json.dump(result,f,separators=(',',':'),allow_nan=False)
