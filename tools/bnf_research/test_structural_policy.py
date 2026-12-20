import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'app/src/main/python/tests'))
from bnf_cp2_testlib import caps, T0, T1, C, SYNTHETIC_BUDGETS
from test_direction_surface import artifact, EXP
from bnf_device_fixture import fixture_records, shifted_quote_records
import bnf_market_state_v1 as ms
import structural_policy as p


def controls(t):
    return dict(as_of_ms=t,open_worst_case_rupees=0.,settings=dict(
        paper_account=dict(balance_rupees=250000.,as_of_ms=t,source='SYNTHETIC_TEST'),
        budgets=SYNTHETIC_BUDGETS),overview=[])


def case():
    return dict(cutoff_ms=T0,admission_ms=T0,rate=0.,rate_provenance='SYNTHETIC_TEST',
                rate_evidence=dict(rate=0.,source='SYNTHETIC_TEST',available_ms=T0,source_ref='SYNTHETIC_TEST'),
                decision_controls=controls(T0),admission_controls=controls(T0),
                installed_artifacts=[dict(installed_ms=T0,artifacts={EXP:{'60m':artifact()}})],monitor_ms=[T1])


class StructuralLifecycle(unittest.TestCase):
    def test_real_capture_fixture_distinct_choices_incomplete_not_profit(self):
        # Real retained market marks, explicitly synthetic forecast and account.
        c=case()
        report=p.evaluate(c,caps(),C,policies=('installed',))
        a,b,flat=report['entries']
        self.assertEqual([a['status'],b['status']],['ENTRY_REPLAY','ENTRY_REPLAY'])
        self.assertNotEqual(a['choice']['candidate_id'],b['choice']['candidate_id'])
        self.assertEqual(b['choice']['candidate_id'],report['selection_review']['challenger']['candidate_id'])
        self.assertEqual(flat['net_rupees'],0)
        self.assertEqual('UNMATCHED',p.paired_outcomes(report,T1,policies=('installed',))['installed']['status'])
        # No future target influences either initial identity.
        shortened=[x for x in caps() if x['receipt_ms']<=T0]
        shorter=p.evaluate(dict(c,monitor_ms=[]),shortened,C,policies=('installed',))
        self.assertEqual([e.get('decision_hash') for e in report['entries']], [e.get('decision_hash') for e in shorter['entries']])

    def test_both_actual_admission_and_monitor_paths_on_synthetic_target(self):
        c=case(); t=T0+300_000
        c['monitor_ms']=[t]
        # Fabricated fresh +1000 point mark exercises real stop/target close;
        # never used in the historical performance report.
        shifted=shifted_quote_records(fixture_records(),T0,t,points=1000.)
        all_caps=caps()+[ms.normalize_capture(x['meta'],x['body']) for x in shifted]
        report=p.evaluate(c,all_caps,C,policies=p.POLICIES)
        for e in report['entries'][:2]:
            self.assertEqual('ENTRY_REPLAY',e['status'])
            for result in report['monitors'][e['decision_hash']]:
                self.assertEqual('CLOSED',result['status'],result)
                self.assertGreater(result['close']['net_rupees'],0)
        matched=p.paired_outcomes(report,t)
        self.assertTrue(all(r['status']=='MATCHED_COUNTERFACTUAL' for r in matched.values()),matched)
        tampered=copy.deepcopy(report)
        h=tampered['entries'][1]['decision_hash']
        tampered['monitors'][h][0]['close']['net_rupees']+=1.
        self.assertEqual('UNMATCHED',p.paired_outcomes(tampered,t)['installed']['status'])

    def test_missing_account_and_future_rate_do_not_become_wait(self):
        c=case(); c.pop('decision_controls')
        result=p.evaluate(c,caps(),C)
        self.assertEqual('DATED_ACCOUNT_EVIDENCE_REQUIRED',result['entries'][0]['status'])
        self.assertEqual('UNMATCHED',p.paired_outcomes(result,T1)['installed']['status'])
        c=case();c['rate_evidence']['available_ms']=T0+1
        self.assertEqual('DATED_DISCOUNT_RATE_EVIDENCE_REQUIRED',p.evaluate(c,caps(),C)['entries'][1]['status'])

    def test_no_artifact_is_unknown_not_model_wait(self):
        c=case();c['installed_artifacts']=[]
        result=p.evaluate(c,caps(),C)
        self.assertEqual('NO_ELIGIBLE_OR_INCOMPLETE_MENU',result['entries'][0]['status'])
        self.assertEqual('UNMATCHED',p.paired_outcomes(result,T1)['installed']['status'])
