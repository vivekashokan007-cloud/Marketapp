"""b560 display regression checks. Synthetic inputs; selection/pricing formulas are not changed."""
import copy
import json
import math
import os
import tempfile
import unittest
from unittest.mock import patch
import bnf_display_v1 as display
import bnf_poll_evidence_v1 as journal
import bnf_paper_entry_v1 as entry
import bnf_decision_plan_v1 as plans
import test_bnf_cp2_corrections_v1 as corrections


class EvidenceSummary(unittest.TestCase):
    def test_long_enter_paths_stay_in_original_and_eighty_polls_fit(self):
        paths = {str(s): [math.sin(s + t / 10) * 1000 for t in range(761)] for s in range(72)}
        dec = {'decision_id': 'bnfd1_' + 'a' * 24, 'decision_hash': 'hash', 'action': 'ENTER',
               'entry_provenance': {'horizon': 'sessions_10', 'economics_basis': {'scenario_tick_pnl_by_sid': paths}}}
        original = copy.deepcopy(dec)
        with tempfile.TemporaryDirectory() as root:
            for i in range(80):
                journal.record(root, '2026-12-11', i, {'state': 'ENTER', 'inputs': {}}, {'elapsed_ms': 35000, 'poll_progress': {'native_pricing': {'status':'READY'}, 'horizons':[{'horizon':'sessions_'+str(h),'completed':128,'expected':128,'through_last_ms':4830,'expiries':['2026-12-29']} for h in range(1,13)]}}, dec)
            p = os.path.join(root, 'bnf_poll_evidence_v1', '2026-12-11.json')
            self.assertLess(os.path.getsize(p), journal.MAX_BYTES)
            with open(p) as f: rows = json.load(f)['records']
            self.assertEqual(len(rows), 80)
            self.assertEqual(rows[0]['decision']['decision_hash'], 'hash')
            self.assertIn('NOT_ADMISSION_DECISION', rows[0]['decision']['representation'])
            self.assertIn('sealed_decision_ref', rows[0]['decision'])
        self.assertEqual(dec, original)

    def test_wait_retains_full_metadata_without_a_fictitious_enter_reference(self):
        dec = {'action':'WAIT','decision_id':'d','entry_provenance':{'budgets':{'max_loss_budget_rupees':8000}},'review':{'n_candidates':1536}}
        self.assertEqual(journal.decision_summary(dec),dec)

    def test_real_enter_metadata_and_ten_session_clock_fit_a_full_day(self):
        corrections.C2ActualAdmissionFills.setUpClass()
        dec = copy.deepcopy(corrections.C2ActualAdmissionFills.dec)
        basis = dec['entry_provenance']['economics_basis']
        basis['path_model']['tick_ms'] = [1796961929815 + 300000*i for i in range(761)]
        basis['path_model']['n_ticks'] = 761
        counts = {'elapsed_ms':35000,'candidates':1536,'poll_progress':{'native_pricing':{'status':'READY'},
            'horizons':[{'horizon':'sessions_'+str(h),'completed':128,'expected':128,'through_last_ms':4830,'expiries':['2026-12-29']} for h in range(1,13)]}}
        before=copy.deepcopy(dec)
        with tempfile.TemporaryDirectory() as root:
            for i in range(80): journal.record(root,'2026-12-11',i,{'state':'ENTER','evaluation':{'status':'COMPLETE','contract_states_built':16},'inputs':{**{name:{'status':'OK'} for name in ('broker_captures','discount_rate','available_funds','loss_limits','existing_paper_exposure','selected_trade_margin','spread_margin_coverage')},'forecast_artifacts':{'status':'OK','bundles':[{'session_date':'2026-12-10','payload_sha256':'a'*64}]}}},counts,dec)
            self.assertLess(os.path.getsize(os.path.join(root,'bnf_poll_evidence_v1','2026-12-11.json')),journal.MAX_BYTES)
        self.assertEqual(dec,before)

    def test_actual_outcomes_and_provisional_closes_are_separate(self):
        with tempfile.TemporaryDirectory() as root:
            journal.record(root, '2026-12-11', 1, {'state':'WAIT','inputs':{}}, {'elapsed_ms': 35000})
            display.write_status(root,'2026-12-11',1,{'inputs':{}},{},'RECORDED',[],
                ([{'status':'CLOSED'}, {'status':'CLOSE_PENDING_CONFIRMATION'}, {'status':'OPEN'}], 'READ'))
            with open(os.path.join(root,display.FILE)) as f: out=json.load(f)
            self.assertEqual(out['outcomes'],{'status':'READ','rows':3,'resolved':1,'unresolved':2})
            self.assertEqual(out['calibration'],'IMPLEMENTATION_PENDING')


class RefusalView(unittest.TestCase):
    def test_only_matching_unheld_card_changes(self):
        r={'decision_id':'old','status':'REFUSED','reason':'LCB_NOT_POSITIVE','detail':{'recalculated_lcb_rupees':-12.3}}
        c={'decision_id':'old','state':'ENTER','positions':[]}
        entry._apply_request_display(c,r)
        self.assertEqual(c['state'],'ENTRY_REFUSED')
        self.assertEqual(c['admission']['detail'],r['detail'])
        for c in ({'decision_id':'new','state':'ENTER'}, {'decision_id':'old','state':'HOLD'},
                  {'decision_id':'old','state':'EXIT'}, {'decision_id':'old','state':'SETTLEMENT'},
                  {'decision_id':'old','state':'ENTER','positions':[{'status':'OPEN'}]}):
            before=copy.deepcopy(c);entry._apply_request_display(c,r);self.assertEqual(c,before)
        c={'decision_id':'old','state':'ENTER'}
        entry._apply_request_display(c,dict(r,status='PENDING'))
        self.assertEqual(c['state'],'ENTER')

    def test_refusal_detail_is_the_actual_gate_value(self):
        corrections.C2ActualAdmissionFills.setUpClass()
        case=corrections.C2ActualAdmissionFills();case.setUp()
        try:
            q=corrections.shifted(case.q0,500)
            with self.assertRaises(plans.PlanError) as caught: case.admit(q)
            detail=caught.exception.detail
            self.assertIn('LCB_NOT_POSITIVE',detail['refusal_codes'])
            self.assertLess(detail['recalculated_lcb_rupees'],0)
            self.assertEqual(detail['extra_entry_cost_rupees'],15000)
            self.assertEqual(plans.recover(case.d,now_ms=1)['n_plans'],0)
        finally: case.tearDown()
