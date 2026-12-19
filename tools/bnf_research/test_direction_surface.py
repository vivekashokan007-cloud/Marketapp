import copy
import math
import sys
import unittest
from pathlib import Path
from datetime import datetime
from collections import Counter

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app/src/main/python/tests'))
from bnf_cp2_testlib import C,T0,state,synthetic_artifact,SYNTHETIC_BUDGETS,ms
from test_bnf_decision_plan_v1 import quotes_at
from unittest.mock import patch
from monitor_comparison import run
from direction_policy import account,exact_margin
from prospective_policy_score import read_direction
import bnf_action_selector_v1 as selector
import bnf_scenario_engine_v1 as se
import bnf_decision_plan_v1 as plans
import bnf_projection_v1 as projection
import direction_surface as ds
from tempfile import TemporaryDirectory

EXP='2026-12-29'

def artifact():
    draws=[(.010,-.004)]*48+[(-.004,.002)]*16
    a=synthetic_artifact(se,draws,sessions=8)
    identity=[]
    for i,day in enumerate(a['draw_sessions']):
        t=ms.ist_to_ms(datetime.fromisoformat(day+'T12:00:00+05:30'))+(i//8)*60_000
        identity.append(dict(instrument_key='SYNTHETIC',t0_ms=t,t1_ms=t+3600_000))
    return se._seal(dict(a,model_id=se.M2X_MODEL_ID,draw_identity=identity))

def fixture():
    a=artifact()
    h=dict(projection.holding_opportunities({(EXP,64500.,'CE'):state(64500.,'CE')},
                                            cutoff_ms=T0,calendar=C)[EXP]['60m'],name='60m')
    base=se.scenario_set(a,cutoff_ms=T0,horizon=h,calendar=C)
    # Labelled synthetic contexts: 5+ matching source sessions; not captured market evidence.
    history={x['t0_ms']:dict(cutoff_ms=x['t0_ms'],direction=1 if i<40 or i>=56 else -1)
             for i,x in enumerate(a['draw_identity'])}
    current=dict(cutoff_ms=T0,direction=1)
    return a,base,history,current

class SurfaceTests(unittest.TestCase):
    def test_exact_mass_and_common_innovations(self):
        a,b,h,c=fixture()
        mass=ds.specification(a,b,h,c,'direction_mass')
        loc=ds.specification(a,b,h,c,'conditional_location_scale')
        self.assertAlmostEqual(mass['modeled_probability_up'],(mass['baseline_probability_up']+mass['matched_probability_up'])/2)
        self.assertAlmostEqual(sum(mass['probability_mass']),1)
        self.assertEqual(mass['original_draws'],loc['original_draws'])
        self.assertNotEqual(loc['scale'],1)
        ticks=se._tick_times(T0,b['t1_ms'],b['horizon_identity'],C)
        weights=se._variance_weights(T0,ticks,b['horizon_identity'],None)
        native=se.scenario_paths(b,ticks,weights)
        m=ds.Economics(b,mass); l=ds.Economics(b,loc)
        self.assertEqual(m.paths(m.sset,ticks,weights),native)
        actual=l.paths(l.sset,ticks,weights)
        for sid,path in native.items():
            self.assertEqual([p[1] for p in path],[p[1] for p in actual[sid]])
            self.assertAlmostEqual(actual[sid][-1][0],loc['scale']*path[-1][0]+loc['location'])
        self.assertEqual(se.scenario_paths(b,ticks,weights),native)

    def test_weighted_stats_equal_session_native_parity(self):
        vals=[1.,2.,3.,4.,5.,6.]
        labs=['a','a','b','b','c','c']
        n=se.stats(vals,sessions=labs); w=ds.weighted_stats(vals,labs,[1/6]*6)
        for key in ('mean','session_mean','se_session','p10_var10','p25','p75','p90','prob_positive'):
            self.assertAlmostEqual(n[key],w[key],msg=key)
        w=ds.weighted_stats([0.,100.],['a','b'],[.9,.1])
        self.assertAlmostEqual(w['mean'],10.)
        self.assertEqual(w['p75'],0.)

    def test_missing_future_context_is_not_wait(self):
        a,b,h,c=fixture(); h.pop(next(iter(h)))
        with self.assertRaisesRegex(ds.Unavailable,'HISTORICAL_DIRECTION'):
            ds.specification(a,b,h,c,'direction_mass')
        self.assertIsNone(ds.spot_context([],T0))

    def test_research_policy_rejects_foreign_scenario_weights(self):
        a,b,h,c=fixture()
        econ=ds.Economics(b,ds.specification(a,b,h,c,'direction_mass'))
        ticks={sid:[0.] for sid in econ.ids}
        with self.assertRaisesRegex(ValueError,'UNEXPECTED_EXTERNAL_SCENARIO_WEIGHTS'):
            econ.policy(ticks,econ.labs,{'p75':1.,'p10_var10':-1.},weights=[1.])

    def test_index_context_receipt_feed_provenance_and_ambiguity(self):
        def cap(t,price,cid):
            return dict(capture_id=cid,endpoint='/v3/market-quote/quotes',
                        receipt_ms=t,request_started_ms=t-10,sha256='a'*64,
                        body=dict(data={'INDEX':dict(instrument_token=ms.INDEX_KEY,last_price=price,
                            timestamp=ms.ms_to_ist(t-1000).isoformat())}))
        caps=[cap(T0-3600_000,64000.,'old'),cap(T0,64100.,'new')]
        c=ds.spot_context(caps,T0)
        self.assertEqual(c['direction'],1)
        self.assertEqual(c['current']['raw_sha256'],'a'*64)
        self.assertIsNone(ds.spot_context(caps+[cap(T0,64090.,'conflicting')],T0))
        future=[caps[0],cap(T0+1000,64100.,'future')]
        self.assertIsNone(ds.spot_context(future,T0))
        incomplete=copy.deepcopy(caps);incomplete[1]['sha256']=None
        self.assertIsNone(ds.spot_context(incomplete,T0))

    def test_compare_all_supported_horizons_and_missing_context(self):
        a,b,h,c=fixture()
        states={(EXP,k,cp):state(k,cp,keep_snapshot=True) for k in (64500.,64700.) for cp in ('CE','PE')}
        def context(_,t):
            return c if t==T0 else h.get(t)
        with patch.object(ds,'spot_context',side_effect=context):
            out=ds.compare(states,{EXP:{'60m':a}},[],cutoff_ms=T0,calendar=C,
                           budgets=SYNTHETIC_BUDGETS,open_risk=0.)
            for arm in ds.ARMS:
                self.assertEqual(out['arms'][arm]['status'],'ENTER')
                self.assertEqual(out['arms'][arm]['candidate_count'],8)
                self.assertEqual(out['arms'][arm]['expected_candidate_count'],8)
                ds.verify(out['arms'][arm]['record'],ds.SCHEMA)
            h.pop(next(iter(h)))
            unknown=ds.compare(states,{EXP:{'60m':a}},[],cutoff_ms=T0,calendar=C,
                               budgets=SYNTHETIC_BUDGETS,open_risk=0.)
            for arm in ds.ARMS:
                self.assertEqual(unknown['arms'][arm]['status'],'DIRECTION_EVIDENCE_UNAVAILABLE')
                self.assertIsNone(unknown['arms'][arm]['record'])

    def test_account_evidence_requires_dated_snapshot(self):
        with self.assertRaisesRegex(ds.Unavailable,'DATED_ACCOUNT'):
            account(dict(as_of_ms=T0+1),T0)
        with self.assertRaisesRegex(ds.Unavailable,'DATED_ACCOUNT'):
            account(dict(as_of_ms=T0-90001),T0)
        controls=dict(as_of_ms=T0,settings=dict(paper_account=dict(balance_rupees=250000.,as_of_ms=T0),
                      budgets=SYNTHETIC_BUDGETS),overview=[])
        self.assertEqual(account(controls,T0)['available_capital_rupees'],250000.)
        d=dict(entry_provenance=dict(candidate_id='vertical'),exit_contract=dict(units=30,
                legs=[dict(instrument_key='A',side='LONG'),dict(instrument_key='B',side='SHORT')]))
        with self.assertRaisesRegex(ds.Unavailable,'EXACT_MARGIN'):
            exact_margin({'other':dict(units=30)},d,T0)
        with self.assertRaisesRegex(ds.Unavailable,'EXACT_MARGIN'):
            exact_margin({'vertical':dict(units=30,legs=d['exit_contract']['legs'],as_of_ms=T0+1)},d,T0)

    def test_complete_full_menu_and_sealed_admission_not_runtime(self):
        a,b,h,c=fixture()
        states={(EXP,k,cp):state(k,cp,keep_snapshot=True) for k in (64500.,64700.) for cp in ('CE','PE')}
        original=selector.select(states,{EXP:64500},{'60m':b},fee_fn=ds.FEE,
                                budgets=SYNTHETIC_BUDGETS,calendar=C,dynamic=True)
        for arm in ds.ARMS:
            spec=ds.specification(a,b,h,c,arm); econ=ds.Economics(b,spec)
            with se.pricing_cache():
                result=econ.select(states,{EXP:64500},{'60m':econ.sset},fee_fn=ds.FEE,
                                 budgets=SYNTHETIC_BUDGETS,calendar=C,dynamic=True)
            self.assertEqual({r['candidate_id'] for r in result['candidates']},
                             {r['candidate_id'] for r in original['candidates']})
            self.assertEqual({r['kind'] for r in result['candidates']},
                             {'LONG_CE','LONG_PE','BULL_CALL','BEAR_PUT','BULL_PUT','BEAR_CALL'})
            self.assertTrue(all(r.get('economics') for r in result['candidates']))
            self.assertTrue(all(r['uncertainty_calibration']['status']=='RESEARCH_PROXY_NOT_OOS_CALIBRATED'
                                for r in result['candidates']))
            selected=ds.choose(result)
            self.assertTrue(selected,[(r['kind'],r['refusals']) for r in result['candidates']])
            selection=dict(result,chosen=selected[0],action='ENTER')
            selection.pop('candidates')
            rec=ds.sealed(dict(schema=ds.SCHEMA,authority='OFFLINE_ONLY_NOT_INSTALLABLE',
                               cutoff_ms=T0,arm=arm,base=b,basis=spec,selection=selection))
            with self.assertRaisesRegex(plans.PlanError,'DECISION_SCHEMA_INVALID'):
                plans.verify_decision(rec)
            changed=copy.deepcopy(rec);changed['basis']['probability_mass'][0]*=2
            with self.assertRaisesRegex(ValueError,'RESEARCH_RECORD_INVALID'):
                ds.private_replay_decision(changed)
            dec,admit=ds.private_replay_decision(rec)
            with TemporaryDirectory() as d:
                r=admit(str(Path(d)/plans.STATE_DIR_NAME),dec,now_ms=T0+1000,
                        admission_quotes=quotes_at(dec,T0),fee_fn=ds.FEE,external_open_risk_rupees=0.)
                self.assertEqual(r['status'],'ADMITTED')
                self.assertEqual(r['economics']['uncertainty_calibration']['status'],'RESEARCH_PROXY_NOT_OOS_CALIBRATED')
                self.assertAlmostEqual(r['economics']['planned_target_rupees'],selected[0]['planned_target_rupees'])
            close_ms=T0+60_000
            later=quotes_at(dec,close_ms)
            for q in later.values():
                q.update(bid=1.,ask=1.1)
                q['snapshot'].update(bid=1.,ask=1.1)
            marks={k:dict(quote=q,_snapshot=q['snapshot']) for k,q in later.items()}
            controls=dict(settings=dict(paper_account=dict(balance_rupees=250000.,as_of_ms=T0),
                          budgets=SYNTHETIC_BUDGETS),overview=[])
            sink={}
            close=run('installed',dec,T0+1000,quotes_at(dec,T0),[(close_ms,marks,{})],C,
                      open_risk=0.,admission_controls=controls,admission_fn=admit,admission_sink=sink)
            self.assertEqual(close['status'],'CLOSED',close)
            self.assertEqual(close['close']['trigger'],'EXIT_STOP')
            rh=rec['research_hash']
            evidence=ds.sealed(dict(schema=ds.ADMISSION_SCHEMA,decision_research_hash=rh,**sink))
            chosen=selected[0]
            rep=dict(cutoff_ms=T0,entries=[dict(arm=arm,priority='single_leg_first',status='ENTRY_REPLAY',
                choice=dict(candidate_id=chosen['candidate_id'],horizon=chosen['horizon'],kind=chosen['kind']),
                expiry=EXP,admission_ms=T0+1000,decision_hash=rh, monitor_cadence_ms=300_000)],monitors={rh:[close]},
                research_decisions={rh:rec},research_admissions={rh:evidence})
            valid,why=read_direction(rep,arm,close_ms)
            self.assertIsNone(why)
            self.assertLess(valid['values']['installed'],0.)
            rep['research_admissions'][rh]['economics']['planned_target_rupees']+=1.
            self.assertEqual(read_direction(rep,arm,close_ms)[1],'SEALED_RESEARCH_DECISION_ADMISSION_UNAVAILABLE')
        self.assertIs(selector.evaluate_candidate.__globals__['se'],se)
        self.assertIs(plans.admit.__globals__['admission_economics'],plans.admission_economics)

if __name__=='__main__':
    unittest.main()
