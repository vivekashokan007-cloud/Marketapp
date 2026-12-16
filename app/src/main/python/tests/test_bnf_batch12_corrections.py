"""New regressions for the review defects. All entries are local fixtures."""
import json
import threading
from unittest.mock import patch
from test_bnf_decision_plan_v1 import Plan, quotes_at, FEE, T0, shifted
from bnf_cp2_testlib import SYNTHETIC_BUDGETS
from test_bnf_targeted_protection_v1 import Protection
from test_bnf_capital_close_v1 import Base, settings
import bnf_decision_plan_v1 as dp
import bnf_action_selector_v1 as sel
import bnf_scenario_engine_v1 as se
import bnf_paper_entry_v1 as entry
import bnf_poll_evidence_v1 as pe

class Admission(Plan):
    def test_tightened_budget_survives_recover(self):
        a=self.admit(current_budgets=dict(SYNTHETIC_BUDGETS,max_loss_budget_rupees=12000.))
        pid=a['plan_id']
        self.assertEqual(dp._ec(dp.get_plan(self.d,pid))['remaining_risk_limit_rupees'],12000.)
        dp.recover(self.d,now_ms=T0+2000)
        restored=dp.get_plan(self.d,pid)
        self.assertEqual(dp._ec(restored)['remaining_risk_limit_rupees'],12000.)
        # An old sealed plan may have a stale outer limit; test the helper on
        # an in-memory copy, never modify the actual admitted hash chain.
        dp._ec(restored)['remaining_risk_limit_rupees']=20000.
        self.assertEqual(dp._effective_remaining_risk(restored),12000.)

    def test_unqualified_research_and_missing_identity_cannot_vote_or_block_stop(self):
        pid=self.admit()['plan_id']
        stats=dict(basis=dp.CONTINUATION_BASIS,mean=-1e5,p10_var10=-1e6,qualification="SHADOW_RESEARCH_ONLY_NOT_APPROVED")
        for i in range(1,4):
            t=T0+i*60000
            r=dp.monitor(self.d,pid,now_ms=t,leg_quotes=quotes_at(self.enter,t),fee_fn=FEE,remaining_stats=stats)
            self.assertEqual(r['action'],'HOLD')
        stats.pop('qualification');t=T0+480000
        r=dp.monitor(self.d,pid,now_ms=t,leg_quotes=quotes_at(self.enter,t),fee_fn=FEE,remaining_stats=stats)
        self.assertEqual(r['action'],'HOLD')
        t+=60000
        r=dp.monitor(self.d,pid,now_ms=t,leg_quotes=shifted(quotes_at(self.enter,t),-100.),fee_fn=FEE,remaining_stats=stats)
        self.assertEqual(r['trigger'],'EXIT_STOP')

    def test_positive_policy_tail_uses_structural_loss_for_score(self):
        ticks={str(i):[220.,-100. if i%8==0 else 200.] for i in range(64)}
        labels=[f'synthetic_{i//8}' for i in range(64)]
        s=se.stats([p[-1] for p in ticks.values()],sessions=labels)
        pol=sel.path_policy(ticks,labels,s)
        m,r=sel.gate(s,pol,crosses_close=False,worst=-3500.,afford=3500.,budgets=SYNTHETIC_BUDGETS,open_worst_case_rupees=0.,model_id=se.M2_MODEL_ID)
        self.assertFalse(r)
        self.assertAlmostEqual(m['score'],m['lcb_rupees']/3500.)
        ranked=pe.single_leg_first({'LONG_CE':dict(m,candidate_id='CE',kind='LONG_CE',horizon='fixture',eligible=True),'LONG_PE':{},'VERTICAL':{}})
        self.assertIsNotNone(ranked)
        self.assertIsNotNone(sel.vertical_price_refusal("BULL_PUT",100.,1.))
        self.assertIsNone(sel.vertical_price_refusal("BULL_PUT",100.,-1.))

class Collision(Protection):
    def test_protection_closes_while_scan_is_blocked(self):
        self.cycle(T0)
        p=self.overview()[0]
        start=T0+10000; end=start+10000
        started,release=threading.Event(),threading.Event()
        orig=entry.poll;results=[];errors=[]
        def pause(*args,**kw):
            started.set()
            if not release.wait(15):raise AssertionError("test scan timeout")
            return orig(*args,**kw)
        def scan():
            try: results.append(json.loads(entry.cycle_json(self.root,json.dumps(settings()),start)))
            except BaseException as e:errors.append(e)
        with patch.object(entry,"poll",side_effect=pause):
            th=threading.Thread(target=scan);th.start()
            try:
                self.assertTrue(started.wait(10))
                self.assertEqual(self.overview()[0]["status"],"OPEN")
                ids=self.moved(end,{p["instrument_keys"][0]:600.})
                outcome=self.tick(end,ids)
                self.assertEqual(outcome["status"],"MONITORED",outcome)
                self.assertEqual(outcome["actions"][0]["trigger"],"EXIT_TARGET")
                self.assertEqual(self.overview()[0]["status"],"CLOSED")
            finally:
                release.set();th.join(60)
        self.assertFalse(th.is_alive());self.assertFalse(errors,errors)
        self.assertEqual(results[0]["counts"]["scan_commit_refusal"],"POSITION_CHANGED_DURING_SCAN")
        self.assertEqual(results[0]["card"]["action"],"WAIT")
        self.assertEqual(len(self.overview()),1)
