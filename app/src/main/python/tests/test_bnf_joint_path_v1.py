"""SYNTHETIC path transport; real capture identities and canonical lifecycle."""
import copy,json,os,struct,unittest
from unittest.mock import patch
from bnf_cp2_testlib import T0,key,state,SYNTHETIC_BUDGETS
from test_bnf_rolling_projection_v1 import packet as projection_packet,reseal
import bnf_joint_path_v1 as joint
import bnf_joint_cache_v1 as cache
import bnf_scenario_engine_v1 as se
import bnf_action_selector_v1 as sel
import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
import ev_v12_fees as fees
from test_bnf_capital_close_v1 import Base,STEP

def fixture(strike=64500,now=T0):
    states={cp:state(strike,cp,keep_snapshot=True) for cp in ('CE','PE')}
    p=projection_packet(now-1000,now-2000);p['pairs']=[[strike,states['CE']['instrument_key'],states['PE']['instrument_key']]]
    p['clocks']=[[now+60000,[[1,2,3,1,2,3]]],[now+180000,[[1,2,3,1,2,3]]]];reseal(p)
    paths={st['instrument_key']:[[st['quote']['mid']+delta,st['quote']['mid']+2*delta] for delta in (-20.,5.,15.)] for st in states.values()}
    return joint.build(p,paths,[now+60000,now+180000],[.5,.3,.2]),states,paths

class Transport(unittest.TestCase):
    def test_exact_double_roundtrip_and_bound_contract(self):
        packet,states,paths=fixture();raw=joint.validate(packet);K,N,T=packet['shape']
        for index,k in enumerate(packet['keys']):
            for i,row in enumerate(paths[k]):self.assertEqual(tuple(row),struct.unpack_from('>'+str(T)+'d',raw,(index*N+i)*T*8))
        changed=copy.deepcopy(packet);changed['encoded']=changed['encoded'][:-8]
        with self.assertRaises(ValueError):joint.validate(changed)
        s=joint.scenario_set(packet,T0,T0+180000)
        states['CE']['identity']['strike']+=100
        with self.assertRaisesRegex(ValueError,'contract mismatch'):se.evaluate_structure([dict(state=states['CE'],side='LONG')],s,fee_fn=fees.one_side_fee)

    def test_weights_preserved_and_no_independent_sessions_invented(self):
        p,states,_=fixture();s=joint.scenario_set(p,T0,T0+180000)
        ev=se.evaluate_structure([dict(state=states['CE'],side='LONG')],s,fee_fn=fees.one_side_fee)
        expected=sum(w*v[-1] for w,v in zip(p['weights'],ev['tick_pnl_by_sid'].values()))
        self.assertAlmostEqual(ev['stats']['mean'],expected)
        self.assertIsNone(ev['scenario_sessions']);self.assertEqual(ev['stats']['n_sessions'],0)
        self.assertIsNone(ev['stats']['se_session'])
        policy=sel.path_policy(ev['tick_pnl_by_sid'],None,ev['stats'],p['weights'])
        self.assertIsNone(policy['stats']['se_session'])
        candidate=dict(candidate_id='JOINT_SYNTHETIC',kind='LONG_CE',legs=[dict(state=states['CE'],side='LONG')])
        rec=sel.evaluate_candidate(candidate,s,fee_fn=fees.one_side_fee,budgets=SYNTHETIC_BUDGETS)
        self.assertFalse(rec['eligible']);self.assertIsNone(rec['lcb_rupees'])
        self.assertTrue(any(x.startswith('UNCERTAINTY_UNAVAILABLE') for x in rec['refusals']))

    def test_stale_clock_wrong_key_and_oversize_refused(self):
        p,_,paths=fixture()
        with self.assertRaisesRegex(ValueError,'stale'):joint.scenario_set(p,T0+300000,T0+180000)
        paths['NSE_FO|987654321']=paths[next(iter(paths))]
        with self.assertRaisesRegex(ValueError,'identity dimensions'):joint.build(p['projection'],paths,p['times'],p['weights'])
        corrupt=copy.deepcopy(p);corrupt['shape']=[64,256,512];corrupt['sha256']=joint.digest({k:v for k,v in corrupt.items() if k!='sha256'})
        with self.assertRaisesRegex(ValueError,'dimensions'):joint.validate(corrupt)

    def test_zero_weight_paths_do_not_set_quantiles(self):
        self.assertEqual(joint.quantile([-1000,5,9],[0,.8,.2],.1),5)

    def test_discounted_vertical_uses_clock_specific_width_and_zero_exit_costs_a_fee(self):
        base, states, _ = fixture()
        high, _, _ = fixture(strike=64600)
        source = copy.deepcopy(base["projection"])
        source["pairs"] += high["projection"]["pairs"]
        for clock in source["clocks"]:
            clock[1].append(clock[1][0].copy())
        reseal(source)
        low_state = states["CE"]
        high_state = state(64600, "CE", keep_snapshot=True)
        keys = [low_state["instrument_key"], high_state["instrument_key"]]
        legs = [dict(side="SHORT",state=low_state),dict(side="LONG",state=high_state)]
        paths = {keys[0]: [[200.,200.]],keys[1]:[[100.5,100.5]]}
        missing = joint.build(source,paths,base["times"],[1.0],contract_subset=True)
        with self.assertRaisesRegex(ValueError,"discount curve missing"):
            cache.attach(source,[missing])
        packet = joint.build(source,paths,base["times"],[1.0],contract_subset=True,
                             discounts=[.99,.99],rate_source="SYNTHETIC")
        scenario = joint.scenario_set(packet,T0,base["times"][-1])
        with self.assertRaisesRegex(ValueError,"vertical path inconsistency"):
            se.evaluate_structure(legs,scenario,fee_fn=fees.one_side_fee)
        zero = joint.build(base["projection"],{keys[0]:[[0.,0.]]},base["times"],[1.0],contract_subset=True)
        scenario = joint.scenario_set(zero,T0,base["times"][-1])
        ev = se.evaluate_structure([dict(side="LONG",state=low_state)],scenario,fee_fn=fees.one_side_fee)
        exit_cost = fees.one_side_fee(0.,0.,1,ev["units"],source["session"])
        self.assertAlmostEqual(ev["pnl_by_sid"]["0"],-ev["units"]*ev["net_debit_points"]-ev["entry_fee_rupees"]-exit_cost)

    def test_exact_shortlist_prefix_retains_original_issue(self):
        p,states,paths=fixture();k=states['CE']['instrument_key']
        sliced={k:[row[:1] for row in paths[k]]}
        smaller=joint.build(p['projection'],sliced,p['times'][:1],p['weights'],contract_subset=True)
        self.assertEqual(smaller['source_projection_sha256'],p['projection_sha256'])
        self.assertEqual(smaller['times'],p['times'][:1])
        self.assertEqual(smaller['weights'],p['weights'])
        self.assertEqual(struct.unpack('>3d',joint.validate(smaller)),tuple(row[0] for row in paths[k]))
        with self.assertRaisesRegex(ValueError,'clock prefix'):
            joint.build(p['projection'],sliced,p['times'][1:],p['weights'],contract_subset=True)

class MobileIssue(unittest.TestCase):
    def test_refresh_four_capsules_to_fifth_and_readback_after_lost_ack(self):
        import tempfile
        from bnf_rolling_projection_v1 import install
        from test_bnf_research_publisher import FakeRest, pub
        old, _, paths = fixture()
        q = old["projection"]
        shortlist = [joint.build(q, {k: [r[:n] for r in paths[k]]}, old["times"][:n],
                                 old["weights"], contract_subset=True)
                     for k in paths for n in (1,2)]
        issue = cache.attach(q, shortlist)
        later, _, _ = fixture(strike=64600, now=T0+STEP)
        replacement = cache.attach(later["projection"], [later])
        with tempfile.TemporaryDirectory() as folder:
            rest = FakeRest()
            pub.publish(rest, issue, folder, T0, enabled=True)
            ack = install(folder, joint.canon(rest.packet), T0, q["session"])
            self.assertEqual(ack["capsule_sha256"], [p["sha256"] for p in shortlist])
            self.assertEqual(len(cache.available(folder,q["session"],T0)), 4)
            self.assertEqual(pub.publish(rest, issue, folder, T0+150000, enabled=True)["status"], "VERIFIED_READBACK")
            self.assertEqual(rest.calls, 1)
            pub.publish(rest, replacement, folder, T0+STEP, enabled=True)
            ack = install(folder, joint.canon(rest.packet), T0+STEP, q["session"])
            self.assertEqual(ack["capsule_sha256"], [later["sha256"]])
            self.assertEqual(cache.install(folder,joint.canon(shortlist[0]),q["session"],T0+STEP)["status"], "REFUSED")
            self.assertEqual(len(cache.available(folder,q["session"],T0+STEP)), 1)
            with patch.object(cache, "available", wraps=cache.available), patch.object(plans,"_ec",
                    return_value={"legs":[{"instrument_key":k} for k in later["keys"]],"deadline_ms":later["times"][-1]+1}):
                self.assertEqual(cache.continuation(folder,{},q["session"],T0+STEP)[1], "JOINT_DEADLINE_NOT_COVERED")

    def test_zero_mass_has_no_support_and_decode_limit_precedes_inflation(self):
        p, _, _ = fixture()
        paths = {"0": [999.0], "1": [5.0], "2": [6.0], "3": [-999.0]}
        weights = [0., .5, .5, 0.]
        summary = joint.stats([row[0] for row in paths.values()], weights)
        self.assertEqual((summary["min"],summary["max"],summary["effective_draws"]), (5.,6.,2.))
        summary.update(p75=10.,p10_var10=-10.)
        result = sel.path_policy(paths,None,summary,weights)
        self.assertEqual(result["exit_counts"], {"EXIT_TARGET":0,"EXIT_STOP":0,"EXIT_DEADLINE":2})
        self.assertIsNone(result["worst_stop_exit_rupees"])
        with patch.object(cache,"MAX_RAW_BYTES",1), patch.object(joint,"validate",side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError,"decoded mobile limit"):
                cache.attach(p["projection"], [p])


class HeldLifecycle(Base):
    @patch.dict(os.environ, {"BNF_ALLOW_JOINT_RESEARCH": "0"})
    def test_persisted_joint_setting_preserves_control_entry_and_continuation(self):
        with patch("bnf_joint_cache_v1.project", side_effect=AssertionError("joint entry")), \
             patch("bnf_joint_cache_v1.continuation", side_effect=AssertionError("joint continuation")):
            first = self.cycle(T0, joint_path_candidate=True)
            self.assertTrue(first["card"]["positions"])
            with patch.object(entry, "_continuation_scenario", wraps=entry._continuation_scenario) as control:
                self.cycle(T0+1000, joint_path_candidate=True)
                self.assertTrue(control.called)

    @patch.dict(os.environ, {"BNF_ALLOW_JOINT_RESEARCH": "1"})
    def test_existing_paper_card_routes_joint_candidate_to_same_gate(self):
        import bnf_joint_cache_v1 as cache
        import bnf_rolling_projection_v1 as rolling
        p, states, paths = fixture()
        k = states["CE"]["instrument_key"]
        p = joint.build(p["projection"], {k: paths[k]}, p["times"], p["weights"], contract_subset=True)
        self.assertEqual(rolling.install(self.root,json.dumps(cache.attach(p['projection'],[p])),T0,p['projection']['session'])['status'],'INSTALLED')
        ack=json.loads(entry.install_joint_projection_json(self.root,joint.canon(p),T0,p['projection']['session']))
        self.assertEqual(ack['status'],'ALREADY_INSTALLED')
        result=self.cycle(T0,joint_path_candidate=True)
        self.assertEqual(result['card']['action'],'WAIT')
        self.assertEqual(self.overview(),[])
        self.assertTrue(any(k.startswith('UNCERTAINTY_UNAVAILABLE') for k in result['card']['binding_refusal_counts']))
        # A mismatched primary issue must immediately make cached paths unusable.
        p['source_projection_sha256']='f'*64;p['sha256']=joint.digest({k:v for k,v in p.items() if k!='sha256'})
        self.assertEqual(cache.install(self.root,joint.canon(p),p['projection']['session'],T0)['status'],'REFUSED')

    @patch.dict(os.environ, {"BNF_ALLOW_JOINT_RESEARCH": "1"})
    def test_same_joint_evaluator_reaches_continuation_and_stop_keeps_priority(self):
        result=self.cycle(T0);pos=result['card']['positions'][0];plan=plans.get_plan(entry.store_dir(self.root),pos['plan_id'])
        p,states,_=fixture(pos['legs'][0]['strike'])
        s=joint.scenario_set(p,T0,T0+180000)
        by_key={st['instrument_key']:st for st in states.values()}
        remaining=plans.continuation_forecast(entry.store_dir(self.root),plan['plan_id'],now_ms=T0,states_by_key=by_key,scenario_set=s,fee_fn=fees.one_side_fee)
        self.assertEqual(remaining['model_id'],joint.MODEL)
        self.assertEqual(remaining['session_statistics']['n_sessions'],0)
        self.assertIsNone(remaining['lcb_rupees'])
        quotes={k:dict(v['quote'],snapshot=v.get('_snapshot')) for k,v in by_key.items()}
        action=plans.monitor(entry.store_dir(self.root),plan['plan_id'],now_ms=T0,leg_quotes=quotes,fee_fn=fees.one_side_fee,remaining_stats=remaining)
        self.assertEqual(action['action'],'HOLD')
        import bnf_rolling_projection_v1 as rolling
        self.assertEqual(rolling.install(self.root,json.dumps(cache.attach(p['projection'],[p])),T0,p['projection']['session'])['status'],'INSTALLED')
        self.assertEqual(json.loads(entry.install_joint_projection_json(self.root,joint.canon(p),T0,p['projection']['session']))['status'],'ALREADY_INSTALLED')
        held=self.cycle(T0+1000,joint_path_candidate=True)
        self.assertEqual(held['card']['state'],'HOLD')
        self.synth(T0,T0+STEP,points=-100.)
        stop=self.cycle(T0+STEP,joint_path_candidate=True)
        self.assertEqual(stop['actions'][0]['trigger'],'EXIT_STOP')
        self.assertEqual(self.overview()[0]['status'],'CLOSED')

if __name__=='__main__':unittest.main()
