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
        self.assertEqual('INCOMPLETE_MENU',result['entries'][0]['status'])
        self.assertEqual('UNMATCHED',p.paired_outcomes(result,T1)['installed']['status'])


    def test_complete_vs_incomplete_menu_and_inconsistent_selection(self):
        # Synthetic complete supplied two-side one-strike universe, one horizon.
        states={(EXP,60000.,cp):{'status':'OK'} for cp in ('CE','PE')}
        rows=[dict(candidate_id='LONG_'+cp+'_'+EXP+'_60000',kind='LONG_'+cp,
                   horizon='60m',eligible=False,refusals=['LCB_NOT_POSITIVE'],economics={'evaluated':True}) for cp in ('CE','PE')]
        selection=dict(candidates=rows,n_candidates=2,n_eligible=0,chosen=None,action='WAIT',
                       policy_review=p.review.compare(rows,None),horizon_refusals={EXP:{}})
        out=dict(selection=selection,holding_opportunities={EXP:{'60m':{'status':'OK'}}})
        evidence=p.menu_evidence(out,states,states)
        self.assertEqual(evidence['reasons'],[])
        report=dict(cutoff_ms=T0,candidate_count=2,eligible_count=0,selection_review=selection['policy_review'],
                    menu_evidence=evidence,entries=[dict(arm=a,priority=p.PRIORITY,status='COMPLETE_MENU_WAIT',choice=None) for a in p.ARMS[:-1]])
        self.assertTrue(p.proven_wait(report,report['entries'][0]))
        self.assertEqual('BOTH_WAIT_NO_ENTRY',p.paired_outcomes(report,T1)['installed']['status'])
        report['menu_evidence']['reasons']=['HORIZON_INPUT_UNAVAILABLE']
        self.assertEqual('UNMATCHED',p.paired_outcomes(report,T1)['installed']['status'])
        rows[0]['eligible']=True; rows[0]['score']=1
        rows[0]['lcb_rupees']=10; rows[0]['var10_rupees']=-4; rows[0]['worst_case_loss_rupees']=-8
        with self.assertRaisesRegex(ValueError,'SELECTION_INCONSISTENT'):
            p.menu_evidence(out,states,states)

    def test_complete_challenger_wait_can_match_mature_incumbent_entry(self):
        from test_prospective_policy_score import record, T
        t=T+60_000
        report=record()['report']
        # Synthetic matured debit comparator trace; not relabelled real returns.
        incumbent=dict(report['entries'][0],arm='incumbent',priority=p.PRIORITY,
                       choice=dict(candidate_id='BULL_CALL_test',horizon='60m',kind='BULL_CALL'))
        report['entries']=[incumbent,dict(arm=p.ARMS[1],priority=p.PRIORITY,status='COMPLETE_MENU_WAIT',choice=None)]
        report['candidate_count']=2; report['eligible_count']=1
        report['selection_review']=dict(incumbent=dict(incumbent['choice'],score=1),
                                      challenger=None,eligible_review=0,menu_excluded=1,policy_excluded=1)
        report['menu_evidence']=dict(version=1,scope='COMPLETE_SUPPLIED_VALIDATED_INVENTORY',
            candidate_count=2,expected_count=2,eligible_count=1,eligible_review=0,menu_excluded=1,reasons=[])
        paired=p.paired_outcomes(report,t,policies=('installed',))['installed']
        self.assertEqual(paired['status'],'MATCHED_COUNTERFACTUAL')
        self.assertEqual(paired['structural_long_first'],0.)
        self.assertGreater(paired['incumbent'],0.)
        report['menu_evidence']['expected_count']=3
        self.assertEqual(p.paired_outcomes(report,t,policies=('installed',))['installed']['status'],'UNMATCHED')
