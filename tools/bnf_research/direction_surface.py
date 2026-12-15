"""Offline-only full-surface direction challengers; never an installable artifact/decision.

Rebind a few native numeric functions to private globals, rather than monkeypatch
the application or copy its contract, fee, margin, risk and admission logic. The
temporary native decision exists only inside the offline replay. Exported decision
and admission envelopes use research schemas and strict content hashes.
"""
from collections import Counter, defaultdict
from bisect import bisect_right,bisect_left
from datetime import time
import hashlib
import math
import random
from types import FunctionType

import bnf_action_selector_v1 as sel
import bnf_decision_plan_v1 as plans
import bnf_market_state_v1 as market
import bnf_premium_forecaster_v1 as fc
import bnf_projection_v1 as projection
import bnf_scenario_engine_v1 as se
import ev_v12_fees as fees

ARMS = ('direction_mass', 'conditional_location_scale')
VERSION = 'BNF_DIRECTION_SURFACE_RESEARCH_V1'
SCHEMA = VERSION + '.decision'
ADMISSION_SCHEMA = VERSION + '.admission'
FEE = fees.one_side_fee


def digest(obj):
    # Full precision content seal for research evidence (not a signature).
    return hashlib.sha256(se.strict_dumps(obj).encode()).hexdigest()


def sealed(body):
    return dict(body, research_hash=digest(body))


def verify(record, schema):
    if (not isinstance(record, dict) or record.get('schema') != schema
            or record.get('research_hash') != digest({k:v for k,v in record.items() if k != 'research_hash'})):
        raise ValueError('RESEARCH_RECORD_INVALID')
    return record


class Unavailable(ValueError):
    pass


class View:
    def __init__(self, base, **overrides):
        self.base, self.overrides = base, overrides

    def __getattr__(self, name):
        return self.overrides[name] if name in self.overrides else getattr(self.base, name)


def private(fn, **overrides):
    """No changes to module globals, public interfaces, or installed model."""
    copied = FunctionType(fn.__code__, dict(fn.__globals__, **overrides),
                          fn.__name__, fn.__defaults__, fn.__closure__)
    copied.__kwdefaults__ = fn.__kwdefaults__
    return copied


class SpotIndex:
    """Index the authenticated raw index captures once for all horizons/draws."""
    def __init__(self,captures):
        self.rows=sorted((c for c in captures if c.get('endpoint')=='/v3/market-quote/quotes'
                          and any(isinstance(v,dict) and v.get('instrument_token')==market.INDEX_KEY
                                  for v in ((c.get('body') or {}).get('data') or {}).values())),
                         key=lambda c:c['receipt_ms'])
        self.receipts=[c['receipt_ms'] for c in self.rows]

    def at(self,t):
        i=bisect_right(self.receipts,t)
        if not i:
            raise market.StateRefused('NO_CAUSAL_SPOT')
        start=bisect_left(self.receipts,self.receipts[i-1])
        if i-start!=1:
            raise market.StateRefused('AMBIGUOUS_SIMULTANEOUS_SPOT_CAPTURES')
        c=self.rows[i-1]
        mark=market.spot([c],t)
        if (not isinstance(c.get('sha256'),str) or len(c['sha256'])!=64
                or c['request_started_ms']>c['receipt_ms']):
            raise market.StateRefused('SPOT_CAPTURE_PROVENANCE_MISSING')
        return dict(mark,raw_sha256=c['sha256'],request_started_ms=c['request_started_ms'])


def spot_context(captures, cutoff):
    """Exactly one hour earlier in the SAME session; both V3 marks causal/fresh.
    At the opening there is deliberately no invented same-session signal.
    """
    previous = cutoff - 60*60_000
    a,b = market.ms_to_ist(previous),market.ms_to_ist(cutoff)
    if a.date() != b.date() or a.time() < time(9,15):
        return None
    try:
        index=captures if isinstance(captures,SpotIndex) else SpotIndex(captures)
        older,newer=index.at(previous),index.at(cutoff)
    except market.StateRefused:
        return None
    for mark, t in ((older,previous),(newer,cutoff)):
        clocks=mark['times']
        if not 0 < clocks['feed_server_ts_ms'] <= clocks['http_receipt_ms'] <= t:
            return None
    if older['capture_id']==newer['capture_id']:
        return None
    value = (newer['spot'] > older['spot']) - (newer['spot'] < older['spot'])
    return dict(cutoff_ms=cutoff, previous_ms=previous, direction=value, previous=older, current=newer)


def mean(values, mass):
    w = math.fsum(mass)
    return math.fsum(x*m for x,m in zip(values,mass))/w


def quantile(vals, mass, p):
    pairs=sorted(zip(vals,mass))
    target=p*math.fsum(mass)
    accumulated=0.
    for x,w in pairs:
        accumulated+=w
        if accumulated >= target-1e-14*max(1.,target):
            return x
    return pairs[-1][0]


def weighted_stats(values, sessions, mass):
    """Self-normalized weighted mean, weighted empirical quantiles and
    session-cluster ratio SE. Uniform equal-count sessions reduce to native SE.
    This is descriptive uncertainty, not calibrated challenger coverage.
    """
    if len(values)!=len(mass) or len(values)!=len(sessions) or not values:
        raise ValueError('WEIGHT_ALIGNMENT')
    if any(not fc.is_finite_number(x) for x in values+mass) or min(mass)<=0:
        raise ValueError('INVALID_WEIGHTED_VALUES')
    norm=math.fsum(mass)
    m=mean(values,mass)
    cluster=defaultdict(list); by_day=defaultdict(float)
    for x,w,d in zip(values,mass,sessions):
        cluster[d].append(w*(x-m)/norm)
        by_day[d]+=w/norm
    S=len(cluster)
    var=math.fsum(w*(x-m)**2 for x,w in zip(values,mass))/norm
    eff=1/math.fsum(w*w for w in by_day.values())
    return dict(n=len(values),mean=m,sd=math.sqrt(var),median=quantile(values,mass,.5),
                p10_var10=quantile(values,mass,.1),p25=quantile(values,mass,.25),
                p75=quantile(values,mass,.75),p90=quantile(values,mass,.9),
                prob_positive=mean([float(x>0) for x in values],mass),min=min(values),max=max(values),
                uncertainty_method='WEIGHTED_SESSION_CLUSTER_RATIO_SE_RESEARCH_PROXY',
                session_mean=m, se_session=(math.sqrt(S/(S-1)*math.fsum(math.fsum(xs)**2 for xs in cluster.values()))
                                            if S>1 else None),
                t_crit=se.t95_one_sided(S-1),n_sessions=S,effective_sessions=eff,
                uncertainty_status='OK' if S>1 else 'UNAVAILABLE_FEWER_THAN_2_SESSIONS')


def specification(artifact, base, histories, current, arm, *, version=VERSION, context_match=None):
    if arm not in ARMS:
        raise ValueError('Unknown challenger')
    se.validate_artifact(artifact,cutoff_ms=base['cutoff_ms'],horizon_name=base['horizon_identity']['name'])
    identities=artifact.get('draw_identity')
    scenarios=base['scenarios']
    labs=artifact['draw_sessions']
    if artifact['model_id']!=se.M2X_MODEL_ID or not isinstance(identities,list) or len(identities)!=len(scenarios):
        raise Unavailable('M2X_DRAW_IDENTITY_UNAVAILABLE')
    if len(set(Counter(labs).values()))!=1:
        raise Unavailable('BASE_NOT_EQUAL_SESSION_DRAWS')
    if not current or current['cutoff_ms']!=base['cutoff_ms'] or current['direction'] not in (-1,1):
        raise Unavailable('CURRENT_SAME_SESSION_DIRECTION_UNAVAILABLE' if version==VERSION else 'CURRENT_CONTINUOUS_DIRECTION_UNAVAILABLE')
    by_day=defaultdict(list)
    r=[x['r'] for x in scenarios]
    for i,(ident,day) in enumerate(zip(identities,labs)):
        t0,t1=ident['t0_ms'],ident['t1_ms']
        if (not type(t0) is int or not type(t1) is int or not 0<t0<t1<=artifact['model_cutoff_ms']<base['cutoff_ms']
                or market.ms_to_ist(t0).date().isoformat()!=day):
            raise Unavailable('MODEL_DRAW_CLOCK_INVALID')
        h=histories.get(t0)
        if not h or h['cutoff_ms']!=t0 or h['direction'] not in (-1,0,1):
            raise Unavailable('HISTORICAL_DIRECTION_EVIDENCE_UNAVAILABLE')
        if (h['direction']==current['direction'] if context_match is None else context_match(h,current)):
            by_day[day].append(r[i])
    if len(by_day)<5 or any(x==0 for x in r):
        raise Unavailable('DIRECTION_CONTEXT_SUPPORT_INSUFFICIENT')
    n=len(r); m0=math.fsum(r)/n
    p0=sum(x>0 for x in r)/n
    v0=math.fsum((x-m0)**2 for x in r)/n
    m1=math.fsum(math.fsum(v)/len(v) for v in by_day.values())/len(by_day)
    p1=math.fsum(sum(x>0 for x in v)/len(v) for v in by_day.values())/len(by_day)
    v1=math.fsum(math.fsum((x-m1)**2 for x in v)/len(v) for v in by_day.values())/len(by_day)
    if not 0<p0<1 or v0<=0:
        raise Unavailable('TWO_SIDED_NONDEGENERATE_DRAWS_REQUIRED')
    target=(p0+p1)/2
    scale=math.sqrt(((v0+v1)/2+(m0-m1)**2/4)/v0)
    location=(m0+m1)/2-scale*m0
    if arm=='direction_mass':
        mass=[(target/p0 if x>0 else (1-target)/(1-p0))/n for x in r]
        scale, location=1.,0.
    else:
        mass=[1/n]*n
    shifted=[scale*x+location for x in r]
    effective=1/math.fsum(w*w for w in
                    [math.fsum(m for m,d in zip(mass,labs) if d==lab) for lab in sorted(set(labs))])
    if effective+1e-12<sel.POLICY['min_independent_sessions']:
        raise Unavailable('EFFECTIVE_SESSION_SUPPORT_BELOW_NATIVE_MINIMUM')
    return dict(version=version, arm=arm, base_scenario_set_id=base['scenario_set_id'],
                artifact_id=artifact['artifact_id'], cutoff_ms=base['cutoff_ms'],
                draw_identity_hash=digest(identities), original_draws=r,
                original_iv_changes=[x['div'] for x in scenarios],
                sessions=labs, scenario_ids=[x['sid'] for x in scenarios], probability_mass=mass,
                baseline_probability_up=p0, matched_probability_up=p1,
                modeled_probability_up=mean([float(x>0) for x in shifted],mass),
                location=location,scale=scale,matching_sessions=len(by_day),
                effective_sessions=effective,
                current_context=current, historical_context_hash=digest({str(t):histories[t] for t in
                                                          sorted({i['t0_ms'] for i in identities})}))


class Economics:
    """Own pricing, path statistics and bootstrap functions privately bound to one sealed research basis."""
    def __init__(self, base, spec):
        self.base, self.spec = base, spec
        self.mass=spec['probability_mass']; self.labs=spec['sessions']; self.ids=spec['scenario_ids']
        if self.ids!=[x['sid'] for x in base['scenarios']] or self.labs!=[x['session'] for x in base['scenarios']]:
            raise ValueError('SCENARIO_IDENTITY_MISMATCH')
        # Distinct seal for transformed paths; no derived artifact can be published.
        body={k:v for k,v in base.items() if k!='scenario_set_id'}
        body.update(scenarios=[dict(x,r=spec['scale']*x['r']+spec['location']) for x in base['scenarios']],
                    research_basis_hash=digest(spec))
        self.sset=dict(body,scenario_set_id=se.canon_hash(body))
        self.engine=View(se, stats=self.stats, evaluate_structure=private(se.evaluate_structure,
                         scenario_paths=self.paths,stats=self.stats))
        self.selector=View(sel,path_policy=self.policy,policy_bootstrap=self.bootstrap,gate=self.gate)
        self.evaluate=private(sel.evaluate_candidate,se=self.engine,path_policy=self.policy,
                              policy_bootstrap=self.bootstrap,gate=self.gate)
        self.select=private(sel.select,evaluate_candidate=self.candidate)

    def aligned(self, ids, labs):
        if list(ids)!=self.ids or list(labs)!=self.labs:
            raise ValueError('RESEARCH_PATH_IDENTITY_MISMATCH')

    def paths(self,sset,ticks,weights):
        if sset['scenario_set_id']!=self.sset['scenario_set_id']:
            raise ValueError('RESEARCH_SCENARIO_MISMATCH')
        base=se.scenario_paths(self.base,ticks,weights)
        scale, location=self.spec['scale'],self.spec['location']
        if scale==1. and location==0.:
            return base
        out={}
        for sid,path in base.items():
            w_tot=0.; edited=[]
            for w,(r,dv) in zip(weights,path):
                w_tot+=w; edited.append((scale*r+location*min(1.,w_tot),dv))
            edited[-1]=(scale*path[-1][0]+location,path[-1][1])
            out[sid]=edited
        return out

    def stats(self,values,*,sessions=None,n_sessions=None):
        self.aligned(self.ids,sessions or [])
        if self.spec['arm']=='conditional_location_scale':
            result=se.stats(values,sessions=sessions)
            result['effective_sessions']=self.spec['effective_sessions']
            return result
        return weighted_stats(values,sessions,self.mass)

    def policy(self,ticks,sessions,terminal):
        self.aligned(ticks,sessions)
        target,stop=terminal['p75'],terminal['p10_var10']
        outcomes=se.policy_outcomes(ticks,target,stop)
        vals=[outcomes[k][0] for k in self.ids]
        exits=[outcomes[k][1] for k in self.ids]
        s=self.stats(vals,sessions=sessions)
        stopped=[(v,w) for v,w,e in zip(vals,self.mass,exits) if e=='EXIT_STOP']
        return dict(stats=s,planned_target_rupees=target,planned_stop_rupees=stop,
                    realized_stop_rupees=min(stop,mean([v for v,w in stopped],[w for v,w in stopped])) if stopped else stop,
                    worst_stop_exit_rupees=min((v for v,w in stopped),default=None),
                    exit_counts={k:exits.count(k) for k in ('EXIT_STOP','EXIT_TARGET','EXIT_DEADLINE')},
                    exit_probability={k:mean([float(e==k) for e in exits],self.mass) for k in
                                      ('EXIT_STOP','EXIT_TARGET','EXIT_DEADLINE')},
                    outcome_by_sid={sid:dict(net_rupees=outcomes[sid][0],exit=outcomes[sid][1],tick=outcomes[sid][2])
                                    for sid in self.ids})

    def bootstrap(self,ticks,sessions,seed):
        self.aligned(ticks,sessions)
        # The base scenario identity, candidate and admission/selection phase,
        # not the alternative's digest, choose the common block resamples.
        common=seed.replace(self.sset['scenario_set_id'],self.base['scenario_set_id'])
        blocks=defaultdict(list)
        for i,d in enumerate(sessions):
            blocks[d].append(i)
        days=sorted(blocks)
        if len(days)<2:
            return dict(method='RESEARCH_WEIGHTED_BLOCK_BOOTSTRAP',status='UNAVAILABLE_FEWER_THAN_2_SESSIONS',lcb_rupees=None)
        rng=random.Random(int(hashlib.sha256(common.encode()).hexdigest()[:16],16))
        paths=[ticks[sid] for sid in self.ids]
        indices=[sel._policy_index(path) for path in paths]; reps=[]
        for _ in range(sel.BOOTSTRAP_REPLICATES):
            draw=[i for _ in days for i in blocks[rng.choice(days)]]
            w=[self.mass[i] for i in draw]
            terminal=[paths[i][-1] for i in draw]
            target,stop=quantile(terminal,w,.75),quantile(terminal,w,.10)
            reps.append(mean([sel._indexed_fill(paths[i],indices[i],target,stop) for i in draw],w))
        reps.sort()
        return dict(method='RESEARCH_WEIGHTED_BLOCK_BOOTSTRAP',scope='FIXED_MODEL_WEIGHTS_AND_PATHS_REFIT_THRESHOLDS_ONLY',
                    status='OK',replicates=len(reps),n_sessions=len(days),
                    lcb_rupees=reps[int(.05*len(reps))],median_rupees=reps[len(reps)//2])

    def gate(self,*args,**kwargs):
        metrics,refusals=sel.gate(*args,**kwargs)
        metrics['uncertainty_calibration']=dict(status='RESEARCH_PROXY_NOT_OOS_CALIBRATED',
                                                basis='SAME_GATE_FORMULA_NOT_A_VALIDATED_CONFIDENCE_BOUND')
        return metrics,refusals

    def candidate(self,cand,sset,*,fee_fn,budgets,margin_evidence=None,open_worst_case_rupees=0.,calendar=None):
        row=self.evaluate(cand,sset,fee_fn=fee_fn,budgets=budgets,margin_evidence=margin_evidence,
                          open_worst_case_rupees=open_worst_case_rupees,calendar=calendar)
        ev=row.get('economics')
        if ev and 'thesis' in row:
            ts=row['thesis']; f0=ts['entry_forward']; dist=self.sset['scenarios']
            if f0:
                ts['expected_forward_move_pts']=f0*math.expm1(mean([x['r'] for x in dist],self.mass))
            ts['expected_iv_change_volpts']=mean([x['div'] for x in dist],self.mass)
            ts['initial_prob_target_first']=row['policy']['exit_probability']['EXIT_TARGET']
            # The native kernel prices every premium at every tick. For mass
            # only, replace its equal-weight terminal per-leg summary as well.
            if self.spec['arm']=='direction_mass':
                for g,leg,src in zip(ev['forecast_exit_legs'],ev['legs'],cand['legs']):
                    st=src['state']; t=ev['t1_ms']; exp=ev['expiry']
                    tau=market.tau_years(t,exp,calendar)
                    df=math.exp(-st['discount']['rate']*(market.expiry_close(exp)-market.ms_to_ist(t)).total_seconds()/86400./365.)
                    hc=(leg['ask']-leg['bid'])/2
                    prices=[fc.black76_prevalidated(st['forward']['forward']*math.exp(x['r']),leg['strike'],
                        tau,max(se.IV_FLOOR,leg['iv0']+x['div']),leg['option_type'],df) for x in dist]
                    prices=[max(0.,x-hc) if leg['side']=='LONG' else x+hc for x in prices]
                    g.update(forecast_exit_mean_points=mean(prices,self.mass),
                             **{f'forecast_exit_p{p}_points':quantile(prices,self.mass,p/100) for p in (10,50,90)})
            row['research_probability_mass_hash']=digest(self.mass)
        return row

    def admission_function(self,decision):
        """Bound to one private replay decision and the exact original scenario weights."""
        seed=self.base['scenario_set_id']+'|'+decision['entry_provenance']['candidate_id']+'|ADMISSION'
        selector=View(self.selector,policy_bootstrap=lambda ticks,labs,_seed:self.bootstrap(ticks,labs,seed))
        rebase=private(plans.admission_economics,se=self.engine,sel=selector)
        return private(plans.admit,admission_economics=rebase)


def choose(selection, priority='single_leg_first'):
    yes=sorted((r for r in selection['candidates'] if r['eligible']),
               key=lambda r:(-r['score'],r['candidate_id'],r['horizon']))
    single=[r for r in yes if r['kind'] in ('LONG_CE','LONG_PE')]
    return ((single or yes) if priority=='single_leg_first' else yes)[:1]


def summary(row):
    return {k:row.get(k) for k in ('candidate_id','horizon','kind','eligible','refusals','score',
                                  'lcb_rupees','var10_rupees','planned_stop_rupees','planned_target_rupees',
                                  'policy_mean_rupees','uncertainty_calibration')}


def compare(states, artifacts, captures, *, cutoff_ms, calendar, budgets, open_risk,
            margin_evidence=None, allow_research_clock=False, control=None,
            context_provider=None, context_match=None, version=VERSION):
    """Common complete menu; missing any supported challenger horizon is UNKNOWN
    for that opportunity, not a lower-coverage candidate selection or WAIT.
    """
    if control is None:
        with se.pricing_cache():
            control=projection.project(states,artifacts,cutoff_ms=cutoff_ms,calendar=calendar,fee_fn=FEE,
                        budgets=budgets,open_worst_case_rupees=open_risk,margin_evidence=margin_evidence,
                        allow_research_clock_forecast_artifacts=allow_research_clock)
    original=control['selection']; groups=defaultdict(set); priced=defaultdict(set)
    for row in original['candidates']:
        if row.get('scenario_set_id'):
            exp=row['candidate_id'].split('_')[2]
            groups[exp,row['horizon']].add(row['candidate_id'])
            if row.get('economics'):
                priced[exp,row['horizon']].add(row['candidate_id'])
    index=SpotIndex(captures)
    context_provider=context_provider or spot_context
    current=context_provider(index,cutoff_ms)
    history={}
    for exp,h in groups:
        art=artifacts.get(exp,{}).get(h,{})
        for identity in art.get('draw_identity',[]):
            t=identity.get('t0_ms')
            if type(t) is int and 0<t<cutoff_ms and t not in history:
                history[t]=context_provider(index,t)
    arms={}
    for arm in ARMS:
        rows=[]; bases={}; missing=[]
        for (exp,h),ids in sorted(groups.items()):
            art=artifacts.get(exp,{}).get(h)
            horizon=control['holding_opportunities'][exp][h]
            try:
                base=se.scenario_set(art,cutoff_ms=cutoff_ms,horizon=dict(horizon,name=h),calendar=calendar)
                spec=specification(art,base,history,current,arm,version=version,context_match=context_match)
                economics=Economics(base,spec)
            except (Unavailable,fc.EvidenceError) as exc:
                missing.append(dict(expiry=exp,horizon=h,reason=str(exc)))
                continue
            subset={k:v for k,v in states.items() if k[0]==exp}
            f0=next(iter(subset.values()))['forward']['forward']
            anchor=min((k[1] for k in subset),key=lambda k:(abs(k-f0),k))
            with se.pricing_cache():
                out=economics.select(subset,{exp:anchor},{h:economics.sset},fee_fn=FEE,budgets=budgets,
                            margin_evidence=margin_evidence,open_worst_case_rupees=open_risk,
                            calendar=calendar,dynamic=True)
            if {r['candidate_id'] for r in out['candidates']}!=ids:
                raise ValueError('CHALLENGER_MENU_MISMATCH')
            # Hard pricing errors are not an economic refusal or a valid WAIT.
            if ({r['candidate_id'] for r in out['candidates'] if r.get('economics')}!=priced[exp,h]
                    or any(any(x.startswith('CANDIDATE_EVAL_ERROR:') for x in r['refusals']) for r in out['candidates'])):
                missing.append(dict(expiry=exp,horizon=h,reason='CHALLENGER_CANDIDATE_ERROR'))
            # Retain full tick matrices only for the best single and best
            # overall in each group. Every candidate is priced and summarized;
            # no rejected or lower-ranked path is needed for later admission.
            keep={r['candidate_id'] for priority in ('single_leg_first','all_structures')
                  for r in choose(out,priority)}
            for r in out['candidates']:
                if r['candidate_id'] not in keep and r.get('economics'):
                    r['economics'].pop('tick_pnl_by_sid',None)
            rows.extend(out['candidates'])
            bases[economics.sset['scenario_set_id']]=(base,spec)
        arm_result=dict(status='DIRECTION_EVIDENCE_UNAVAILABLE' if missing or not groups else 'COMPLETE',
                        missing=missing or ([] if groups else [dict(reason='NO_SUPPORTED_CONTROL_HORIZON')]),
                        candidate_count=len(rows),expected_candidate_count=sum(map(len,groups.values())),
                        candidates=[summary(r) for r in rows],record=None)
        if arm_result['status']=='COMPLETE':
            selected=choose(dict(candidates=rows))
            if selected:
                c=selected[0]; base,spec=bases[c['scenario_set_id']]
                # Preserve the complete original candidate economics for the
                # winner; the exported schema cannot pass native verify_decision.
                selection={k:original[k] for k in ('version','policy','budgets','horizon_refusals')}
                counts=Counter(reason for r in rows for reason in r['refusals'])
                selection.update(action='ENTER',chosen=c,n_candidates=len(rows),
                                 n_eligible=sum(r['eligible'] for r in rows),binding_refusal_counts=dict(counts),
                                 model_notes={'forecast_model':version,'arm':arm,
                                              'calibration':'RESEARCH_ONLY_NOT_OOS_CALIBRATED'})
                record=sealed(dict(schema=version+'.decision',authority='OFFLINE_ONLY_NOT_INSTALLABLE',
                                   cutoff_ms=cutoff_ms,arm=arm,base=base,basis=spec,selection=selection))
                arm_result.update(status='ENTER', record=record)
            else:
                arm_result['status']=('WAIT' if rows and all(r.get('economics') and not
                    any(x.startswith(('FILL_EVIDENCE_MISSING','MARGIN_EVIDENCE','NOT_EVALUABLE')) for x in r['refusals'])
                    for r in rows) else 'DIRECTION_MENU_OR_INPUT_UNAVAILABLE')
        arms[arm]=arm_result
    return dict(cutoff_ms=cutoff_ms,control=control,arms=arms,context_evidence={
        'current':current,'historical':{str(t):v for t,v in sorted(history.items())}})


def private_replay_decision(record, *, version=VERSION):
    verify(record,version+'.decision')
    if record['basis'].get('version')!=version:
        raise ValueError('RESEARCH_VERSION_MISMATCH')
    ec=Economics(record['base'],record['basis'])
    chosen=record['selection']['chosen']
    if record['arm']!=record['basis']['arm'] or chosen['scenario_set_id']!=ec.sset['scenario_set_id']:
        raise ValueError('RESEARCH_SELECTION_BASIS_MISMATCH')
    cutoff=record['cutoff_ms']
    decision=plans.build_decision(record['selection'],cutoff_ms=cutoff,
                    session_date=market.ms_to_ist(cutoff).date().isoformat(),
                    input_provenance={'offline_research_record_hash':record['research_hash']})
    return decision,ec.admission_function(decision)
