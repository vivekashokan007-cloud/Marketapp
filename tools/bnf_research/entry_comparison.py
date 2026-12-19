"""Offline unpruned five-arm replay. Inputs are decision-cutoff states, artifacts and recorded risk settings."""
import hashlib
import json
import math
import random
from collections import Counter
from pathlib import Path

import numpy as np
from scipy.special import ndtr
from scipy.stats import t as student

import bnf_market_state_v1 as ms
import bnf_paper_entry_v1 as pe
import bnf_scenario_engine_v1 as se
from ev_v12_fees import one_side_fee as fee
import bnf_action_selector_v1 as sel

M = 64
BATCH = 4
VERSION = "market-radar-m2-control-v2"
KINDS = ("control", "seed_only", "mirrored_only", "threshold_only", "mirrored_threshold")


def stable_draws(artifact, sset):
    identities = artifact["draw_identity"]
    assert len(identities) == len(sset["scenarios"])
    draws = [se.strict_dumps((s["session"], x["instrument_key"], x["t0_ms"], x["t1_ms"], s["r"], s["div"]))
             for x, s in zip(identities, sset["scenarios"])]
    counts = Counter(draws)
    seen = Counter()

    def occurrence(identity):
        position = seen[identity]
        seen[identity] += 1
        return identity if counts[identity] == 1 else se.strict_dumps([identity, position])

    def digest(seq):
        return hashlib.sha256(se.strict_dumps(sorted(seq)).encode()).hexdigest()
    assert digest(draws) == digest(reversed(draws))
    return [occurrence(identity) for identity in draws], digest(draws)


class Paths:
    def __init__(self, sset, artifact, expiry, rate, cal, budgets, open_risk):
        self.expiry, self.budgets, self.open_risk = expiry, budgets, open_risk
        self.sset = sset
        self.ticks = se._tick_times(sset["cutoff_ms"], sset["horizon"]["t1_ms"], sset["horizon_identity"], cal)
        self.times = [tm for tm, _ in self.ticks]
        self.weights = se._variance_weights(sset["cutoff_ms"], self.ticks, sset["horizon_identity"],
                                           sset.get("overnight_variance_share"), sset.get("overnight_boundary_ratio"))
        self.scenarios = sset["scenarios"]
        self.sids = [x["sid"] for x in self.scenarios]
        self.labs = [x["session"] for x in self.scenarios]
        self.draw_ids, self.draw_hash = stable_draws(artifact, sset)
        self.r = np.array([x["r"] for x in self.scenarios])
        self.div = np.array([x["div"] for x in self.scenarios])
        self.rs_sd = np.std(self.r, ddof=1)
        self.frac = np.minimum(1., np.cumsum(self.weights)); self.frac[-1] = 1.
        self.time_scale = np.sqrt(self.weights)
        self.tau_sqrt = np.sqrt([ms.tau_years(t, expiry, cal) for t in self.times])
        self.discount = np.array([math.exp(-rate * (ms.expiry_close(expiry) - ms.ms_to_ist(t)).total_seconds()
                                          / 86400. / 365.) for t in self.times])
        self.dates = [str(ms.ms_to_ist(t).date()) for t in self.times]

    def random_return(self, pair):
        stream = [VERSION, self.sset["horizon_identity"]["name"], self.expiry, self.draw_hash, pair]
        normals = []
        for identity in self.draw_ids:
            seed = hashlib.sha256(se.strict_dumps([*stream, identity]).encode()).digest()
            rng = random.Random(int.from_bytes(seed[:8], "big"))
            normals.append([rng.gauss(0., 1.) for _ in self.times])
        cum = np.cumsum(np.array(normals) * self.rs_sd * self.time_scale, axis=-1)
        noise = cum - cum[:, -1:] * self.frac
        noise[:, -1] = 0.
        return noise

    def batch(self, start, count=BATCH):
        drift = self.r[:, None] * self.frac
        noise = {pair: self.random_return(pair) for pair in range(start//2, (start+count-1)//2+1)}
        spot = np.array([drift + (-1 if i%2 else 1)*noise[i//2] for i in range(start,start+count)])
        assert np.array_equal(spot[:, :, -1], np.broadcast_to(self.r, (count, len(self.r))))
        return spot, self.div[:, None]*self.frac

    def original(self):
        paths = se.scenario_paths(self.sset, self.ticks, self.weights)
        arr = np.array([paths[s] for s in self.sids])
        return arr[None, :, :, 0], arr[:, :, 1]


class Pricing:
    def __init__(self, paths, sample, state_by_key):
        self.paths = paths
        self.r, self.dv = sample
        self.state_by_key = state_by_key
        self.return_factors = np.exp(self.r)
        self.model_cache = {}
        self.fees = {}
        self.forward_cache = {}

    def leg_prices(self, leg):
        key = leg["instrument_key"]
        if key not in self.model_cache:
            f0 = self.state_by_key[key]["forward"]["forward"]
            if f0 not in self.forward_cache:
                self.forward_cache[f0] = self.return_factors*f0
            forward = self.forward_cache[f0]
            k = leg["strike"]
            vol = np.maximum(se.IV_FLOOR, leg["iv0"] + self.dv)
            st = vol*self.paths.tau_sqrt
            d1 = (np.log(forward/k)+.5*st*st)/st
            d2 = d1-st
            if leg["option_type"] == "CE":
                model = forward*ndtr(d1)-k*ndtr(d2)
            else:
                model = k*ndtr(-d2)-forward*ndtr(-d1)
            self.model_cache[key] = model*self.paths.discount
        haircut = (leg["ask"]-leg["bid"])*.5
        model = self.model_cache[key]
        return np.maximum(0.,model-haircut) if leg["side"] == "LONG" else model+haircut

    def pnl(self, ev, *, verify_terminal=True):
        units, legs = ev["units"], ev["legs"]
        sell = buy = cash = 0.
        for leg in legs:
            px = self.leg_prices(leg)
            if leg["side"] == "LONG":
                sell = sell + px
                cash = cash + (px-leg["entry_px"])
            else:
                buy = buy + px
                cash = cash + (leg["entry_px"]-px)
        key = (len(legs), units)
        if key not in self.fees:
            by_date = {}
            for day in set(self.paths.dates):
                base = fee(0.,0.,len(legs),units,day)
                by_date[day] = (base,fee(1.,0.,len(legs),units,day)-base,fee(0.,1.,len(legs),units,day)-base)
            self.fees[key] = np.array([by_date[d] for d in self.paths.dates]).T
        base, fs, fb = self.fees[key]
        exit_fee = np.where(sell+buy>0,base+sell*fs+buy*fb,0.)
        pnl = units*cash - ev["entry_fee_rupees"] - exit_fee
        exact_terminal = np.array([ev["pnl_by_sid"][sid] for sid in self.paths.sids])
        err = float(np.max(np.abs(pnl[:, :, -1] - exact_terminal)))
        if verify_terminal:
            if err >= 1e-7:
                raise ValueError(f'Terminal prices differ from the scorer by {err} rupees')
            pnl[:, :, -1] = exact_terminal
        return pnl, float(np.max(sell)), float(np.max(buy)), err


def stop_rows(pnl, stop, target):
    crossed = (pnl<=stop)|(pnl>=target)
    crossed[:, :, -1] = True
    tick = crossed.argmax(axis=-1)
    values = np.take_along_axis(pnl,tick[...,None],axis=-1)[...,0]
    kinds = np.where(values<=stop,0,np.where(values>=target,1,2))
    return values, kinds


def gate(candidate, paths, aggregate, *, more_paths, adjusted, active):
    ev = candidate["economics"]
    take = slice(None) if more_paths else slice(0,1)
    values, kinds, maxima = aggregate
    vals = values[take].ravel()
    kinds = kinds[take].ravel()
    counts = dict(zip(("EXIT_STOP","EXIT_TARGET","EXIT_DEADLINE"), map(int,np.bincount(kinds,minlength=3))))
    ps = se.stats(vals.tolist(), sessions=paths.labs * (M if more_paths else 1))
    if adjusted:
        ps["t_crit"] = float(student.ppf(1-.05/active,ps["n_sessions"]-1))
    stop = candidate["planned_stop_rupees"]
    stopped = vals[kinds==0]
    avg_stop = min(stop,math.fsum(stopped)/len(stopped)) if len(stopped) else stop
    pol = {"stats":ps,"planned_stop_rupees":stop,"planned_target_rupees":candidate["planned_target_rupees"],
           "realized_stop_rupees":avg_stop,"exit_counts":counts}
    sell = max(t[0] for t in maxima) if more_paths else maxima[0][0]
    buy = max(t[1] for t in maxima) if more_paths else maxima[0][1]
    worst,_ = sel._worst_case(candidate,dict(ev,max_exit_sell_premium_points=sell,max_exit_buy_premium_points=buy),fee)
    margin = candidate["required_margin_rupees"]
    if margin is not None and candidate.get('margin_includes_debit') is not None:
        margin = dict(required_margin_rupees=margin, includes_debit=candidate['margin_includes_debit'])
    afford = sel.affordability(ev["net_debit_points"],ev["units"],ev["entry_fee_rupees"],margin)
    dynamic = {"TARGET_STOP_UNSUPPORTED","TARGET_UNREACHED_IN_FORECAST","LCB_NOT_POSITIVE",
               "VAR10_BREACHES_MAX_LOSS_BUDGET","PLANNED_STOP_BREACHES_MAX_LOSS_BUDGET","WORST_CASE_BREACHES_BUDGET",
               "PORTFOLIO_LOSS_BUDGET_BREACH","AFFORDABILITY_EXCEEDS_CAPITAL","BOOTSTRAP_LCB_NOT_POSITIVE"}
    fixed = [r for r in candidate["refusals"] if r not in dynamic and not r.startswith(("BOOTSTRAP_","UNCERTAINTY_UNAVAILABLE:"))]
    metrics, refusals = sel.gate(ev["stats"],pol,crosses_close=paths.sset["crosses_close"],worst=worst,afford=afford,
                                 budgets=paths.budgets,open_worst_case_rupees=paths.open_risk,model_id=candidate["model_id"])
    metrics["refusals"] = fixed+refusals
    return metrics


def candidate_paths(candidate, paths, state_by_key, more_paths):
    ev = candidate["economics"]
    # Re-use the b562 bootstrap stream and retain source-session blocks. The mirrored
    # branch has more paths per historical draw, preserving the same day and draw membership.
    n = M if more_paths else 1
    sample = {}
    max_sell = max_buy = 0.
    for start in range(0, n, BATCH):
        pnl, sell, buy, _ = Pricing(paths, paths.batch(start, min(BATCH, n-start)), state_by_key).pnl(ev)
        max_sell, max_buy = max(max_sell, sell), max(max_buy, buy)
        for j,row in enumerate(pnl,start):
            for index,ticks in enumerate(row):
                sample[f"p{j:02d}_d{index:05d}"] = ticks.tolist()
    return sample, paths.labs*n, max_sell, max_buy


def bootstrap(candidate, paths, state_by_key, more_paths):
    sample, sessions, _, _ = candidate_paths(candidate, paths, state_by_key, more_paths)
    return sel.policy_bootstrap(sample, sessions, paths.sset["scenario_set_id"]+"|"+candidate["candidate_id"])


def research_decision(selection, candidate, arm, metrics, paths, market_states, cutoff):
    from bnf_decision_plan_v1 import build_decision

    many = arm in ('mirrored_only', 'mirrored_threshold')
    states = {s['instrument_key']:s for s in market_states.values()}
    ticks, sessions, max_sell, max_buy = candidate_paths(candidate, paths, states, many)
    economics = dict(candidate['economics'], tick_pnl_by_sid=ticks, pnl_by_sid={key:p[-1] for key,p in ticks.items()},
                     scenario_sessions=sessions, max_exit_sell_premium_points=max_sell, max_exit_buy_premium_points=max_buy)
    # Persist the precise selection-time path law in the private replay. All arms use the same
    # installed admission policy at actual fills, including its independent admission bootstrap.
    research_notes = dict(selection.get('model_notes', {}), offline_entry_arm=arm, research_path_version=VERSION,
                          replay_admission_policy='INSTALLED_COMMON_GATE')
    selected = dict(candidate, economics=economics, **{key:metrics[key] for key in (
        'affordability_capital_rupees', 'worst_case_loss_rupees', 'realized_stop_rupees')})
    return build_decision(dict(selection, chosen=selected, action='ENTER', model_notes=research_notes),
        cutoff_ms=cutoff, session_date=ms.ms_to_ist(cutoff).date().isoformat())


def tests_at_horizon(paths, market_states, rows, active):
    by_key = {x["instrument_key"]:x for x in market_states.values()}
    n_rows = len(rows)
    value = np.empty((n_rows,M,len(paths.labs))); kind = np.empty(value.shape,dtype=np.uint8)
    maxima = [[] for _ in rows]
    err = 0.
    orig_price = Pricing(paths,paths.original(),by_key)
    for c in rows:
        pnl,*_,dev = orig_price.pnl(c["economics"])
        v,ex = stop_rows(pnl,c["planned_stop_rupees"],c["planned_target_rupees"])
        assert abs(v.mean()-c["policy_mean_rupees"]) < 1e-7,(c["candidate_id"],v.mean(),c["policy_mean_rupees"])
        assert list(map(int,np.bincount(ex.ravel(),minlength=3))) == [c["exit_counts"][k] for k in ("EXIT_STOP","EXIT_TARGET","EXIT_DEADLINE")]
        err = max(err,dev)
    del orig_price
    # Price every row, including verticals with missing margin, for a genuine unpruned comparison.
    single = Pricing(paths,paths.batch(0,1),by_key)
    for start in range(0,M,BATCH):
        prices = Pricing(paths,paths.batch(start),by_key)
        for i,c in enumerate(rows):
            pnl,sell,buy,dev = prices.pnl(c["economics"])
            vals,kinds = stop_rows(pnl,c["planned_stop_rupees"],c["planned_target_rupees"])
            value[i,start:start+BATCH] = vals;kind[i,start:start+BATCH] = kinds
            maxima[i].append((sell,buy))
            if start==0:
                # The seed-only arm needs its own premium maxima for spread fees.
                _,single_sell,single_buy,_ = single.pnl(c["economics"])
                maxima[i].insert(0,(single_sell,single_buy))
                assert vals.shape[0] == BATCH
            err = max(err,dev)
    out = {k:[] for k in KINDS}
    for i,c in enumerate(rows):
        control = {k:c.get(k) for k in ("refusals","score","lcb_rupees","policy_mean_rupees","var10_rupees",
                                         "planned_stop_rupees","planned_target_rupees")}
        control["bootstrap_lcb"] = (c.get("bootstrap") or {}).get("lcb_rupees")
        variants = {"control":control}
        same = {}
        for key, m, a in [("seed_only",False,False),("mirrored_only",True,False),("threshold_only",False,True),
                           ("mirrored_threshold",True,True)]:
            v = gate(c,paths,(value[i],kind[i],maxima[i]),more_paths=m,adjusted=a,active=active)
            if not v["refusals"]:
                if m not in same:same[m] = bootstrap(c,paths,by_key,m)
                boot = same[m]
                v["bootstrap_lcb"] = boot.get("lcb_rupees")
                why = sel.bootstrap_refusal(boot)
                if why:v["refusals"].append(why)
            variants[key] = v
        for key,v in variants.items():
            v.update({"candidate_id":c["candidate_id"],"kind":c["kind"],"horizon":c["horizon"],
                      "eligible":not v["refusals"],"scenario_set_id":paths.sset["scenario_set_id"]})
            out[key].append(v)
    return out,err


def context_study(paths, art, states, rows, evidence):
    from context_weights import aligned_point, weights
    index = {}
    for item in evidence.get('historical', []):
        key = (item['instrument_key'],item['cutoff_ms'])
        if key in index and index[key] != item:
            raise ValueError('Conflicting historical context')
        index[key]=item
    by_key = {s['instrument_key']:s for s in states.values()}
    result=[]
    for c in rows:
        ev=c['economics']
        first_key=ev['legs'][0]['instrument_key']
        current=aligned_point(evidence.get('current',{}).get(first_key),
                              dict(instrument_key=first_key,t0_ms=paths.sset['cutoff_ms']))
        aligned=weights(art['draw_identity'],paths.labs,[M]*len(paths.labs),index,current)
        counts=Counter(paths.labs)
        base=np.array([1/(len(counts)*counts[d]*M) for d in paths.labs])
        contextual=np.array(aligned['per_path'])
        stop,target=c['planned_stop_rupees'],c['planned_target_rupees']
        totals=dict(E0=0.,E1=0.,constant_iv=0.,straight_futures=0.)
        for start in range(0,M,BATCH):
            spots,ivs=paths.batch(start)
            pnl=Pricing(paths,(spots,ivs),by_key).pnl(ev)[0]
            v,_=stop_rows(pnl,stop,target)
            totals['E0']+=float(np.sum(v*base))
            totals['E1']+=float(np.sum(v*contextual))
            flat_iv=Pricing(paths,(spots,np.zeros_like(ivs)),by_key).pnl(ev,verify_terminal=False)[0]
            totals['constant_iv']+=float(np.sum(stop_rows(flat_iv,stop,target)[0]*base))
        straight=(paths.r[:,None]*paths.frac)[None,:,:]
        pnl=Pricing(paths,(straight,paths.div[:,None]*paths.frac),by_key).pnl(ev)[0]
        totals['straight_futures']=float(np.sum(stop_rows(pnl,stop,target)[0]*(base*M)))
        result.append(dict(candidate_id=c['candidate_id'],horizon=c['horizon'],mean_after_costs=totals,
                           context_support=aligned['status'],effective_sessions=aligned['effective_sessions']))
    return result


def compare(states, artifacts, *, cutoff_ms, calendar, budgets, open_risk, margin_evidence=None, allow_research_clock=False, context_evidence=None, decision_sink=None):
    with se.pricing_cache():
        control = pe.projection.project(states,artifacts,cutoff_ms=cutoff_ms,calendar=calendar,fee_fn=fee,
            budgets=budgets,open_worst_case_rupees=open_risk,margin_evidence=margin_evidence,
            allow_research_clock_forecast_artifacts=allow_research_clock)
    groups = {}
    structural = []
    for c in control['selection']['candidates']:
        ev = c.get('economics')
        if not ev or c.get('planned_stop_rupees') is None or c.get('planned_target_rupees') is None:
            structural.append({k:c.get(k) for k in ('candidate_id','horizon','kind','refusals')})
        else:
            groups.setdefault((ev['expiry'],c['horizon']),[]).append(c)
    arms = {name:[] for name in KINDS}
    context_rows = []
    paths_by_group = {}
    for (expiry,horizon),rows in groups.items():
        h=control['holding_opportunities'][expiry][horizon]
        art=artifacts[expiry][horizon]
        sset=se.scenario_set(art,cutoff_ms=cutoff_ms,horizon=dict(h,name=horizon),calendar=calendar)
        rates={s['discount']['rate'] for s in states.values() if s['identity']['expiry']==expiry}
        if len(rates)!=1:
            raise ValueError('Inconsistent discount rates at cutoff')
        paths=Paths(sset,art,expiry,rates.pop(),calendar,budgets,open_risk)
        if decision_sink is not None:
            paths_by_group[expiry, horizon] = paths
        if context_evidence is not None:
            context_rows.extend(context_study(paths,art,states,rows,context_evidence))
        variants,_=tests_at_horizon(paths,states,rows,len(groups))
        for name,entries in variants.items():
            arms[name].extend(entries)
    choices={}
    for name,entries in arms.items():
        eligible=sorted((r for r in entries if r['eligible']),key=lambda r:(-r['score'],r['candidate_id'],r['horizon']))
        singles=[r for r in eligible if r['kind'] in ('LONG_CE','LONG_PE')]
        def choice(rows):
            return {k:rows[0][k] for k in ('candidate_id','horizon','kind','score')} if rows else None
        choices[name]=dict(all_structures=choice(eligible),single_leg_first=choice(singles or eligible))
    original=control['selection']['chosen']
    chosen=choices['control']['all_structures']
    if (None if chosen is None else (chosen['candidate_id'],chosen['horizon'])) != (
            None if original is None else (original['candidate_id'],original['horizon'])):
        raise ValueError('Control did not reproduce installed selection')
    if decision_sink is not None:
        from bnf_decision_plan_v1 import build_decision
        selection = control['selection']
        candidates = {(row['candidate_id'], row['horizon']):row for row in selection['candidates']}
        for arm, priorities in choices.items():
            by_identity = {(row['candidate_id'], row['horizon']):row for row in arms[arm]}
            sealed = {}
            for priority, choice in priorities.items():
                if choice is None:
                    continue
                key = (choice['candidate_id'], choice['horizon'])
                if key not in sealed:
                    selected = candidates[key]
                    if arm == 'control':
                        sealed[key] = control['decision'] if choice == chosen else build_decision(
                            dict(selection, chosen=selected, action='ENTER'), cutoff_ms=cutoff_ms,
                            session_date=ms.ms_to_ist(cutoff_ms).date().isoformat())
                    else:
                        paths = paths_by_group[selected['economics']['expiry'], selected['horizon']]
                        sealed[key] = research_decision(selection, selected, arm, by_identity[key], paths, states, cutoff_ms)
                decision_sink[arm, priority] = sealed[key]
    return dict(cutoff_ms=cutoff_ms, choices=choices, arms=arms, structural_refusals=structural, context_comparison=context_rows)


if __name__=='__main__':
    import argparse
    from ev_v12_calendar import DEFAULT_CALENDAR
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot',type=Path)
    parser.add_argument('output',type=Path)
    args=parser.parse_args()
    doc=json.loads(args.snapshot.read_text())
    if 'capture_files' in doc:
        from replay_inputs import installed_at, load_captures, states_at
        captures=load_captures([args.snapshot.parent / p for p in doc['capture_files']])
        usable=states_at(captures,doc['cutoff_ms'],doc['rate'],doc['rate_provenance'],DEFAULT_CALENDAR)
        doc['states']=[s for s in usable.values() if s['status']=='OK']
        doc['artifacts']=installed_at(doc['installed_artifacts'],doc['cutoff_ms'])
    states={(s['identity']['expiry'],s['identity']['strike'],s['identity']['option_type']):s for s in doc['states']}
    result=compare(states,doc['artifacts'],cutoff_ms=doc['cutoff_ms'],calendar=DEFAULT_CALENDAR,budgets=doc['budgets'],
                   open_risk=doc['open_worst_case_rupees'],margin_evidence=doc.get('margin_evidence'),
                   context_evidence=doc.get('context_evidence'),
                   allow_research_clock=doc.get('allow_research_clock_forecast_artifacts') is True)
    with args.output.open('x') as out:
        json.dump(result,out,separators=(',',':'),allow_nan=False)
