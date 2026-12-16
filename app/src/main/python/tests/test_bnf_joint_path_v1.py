"""SYNTHETIC path transport; real capture identities and canonical lifecycle."""
import copy,json,struct,unittest
from bnf_cp2_testlib import T0,key,state,SYNTHETIC_BUDGETS
from test_bnf_rolling_projection_v1 import packet as projection_packet,reseal
import bnf_joint_path_v1 as joint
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

class HeldLifecycle(Base):
    def test_existing_paper_card_routes_joint_candidate_to_same_gate(self):
        import bnf_joint_cache_v1 as cache
        import bnf_rolling_projection_v1 as rolling
        p,_,_=fixture()
        self.assertEqual(rolling.install(self.root,json.dumps(p['projection']),T0,p['projection']['session'])['status'],'INSTALLED')
        ack=json.loads(entry.install_joint_projection_json(self.root,joint.canon(p),T0,p['projection']['session']))
        self.assertEqual(ack['status'],'INSTALLED')
        result=self.cycle(T0,joint_path_candidate=True)
        self.assertEqual(result['card']['action'],'WAIT')
        self.assertEqual(self.overview(),[])
        self.assertTrue(any(k.startswith('UNCERTAINTY_UNAVAILABLE') for k in result['card']['binding_refusal_counts']))
        # A mismatched primary issue must immediately make cached paths unusable.
        p['source_projection_sha256']='f'*64;p['sha256']=joint.digest({k:v for k,v in p.items() if k!='sha256'})
        self.assertEqual(cache.install(self.root,joint.canon(p),p['projection']['session'],T0)['status'],'REFUSED')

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
        self.assertEqual(rolling.install(self.root,json.dumps(p['projection']),T0,p['projection']['session'])['status'],'INSTALLED')
        self.assertEqual(json.loads(entry.install_joint_projection_json(self.root,joint.canon(p),T0,p['projection']['session']))['status'],'INSTALLED')
        held=self.cycle(T0+1000,joint_path_candidate=True)
        self.assertEqual(held['card']['state'],'HOLD')
        self.synth(T0,T0+STEP,points=-100.)
        stop=self.cycle(T0+STEP,joint_path_candidate=True)
        self.assertEqual(stop['actions'][0]['trigger'],'EXIT_STOP')
        self.assertEqual(self.overview()[0]['status'],'CLOSED')

if __name__=='__main__':unittest.main()
