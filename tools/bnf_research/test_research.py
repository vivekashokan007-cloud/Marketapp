import tempfile
import unittest
from pathlib import Path
from context_weights import weights
from extensions import ExtensionStore, offer
import bnf_decision_plan_v1 as plans


class ResearchChecks(unittest.TestCase):
    def test_unequal_paths_and_future_context(self):
        ids=[dict(instrument_key='f',t0_ms=i+1) for i in range(16)]
        history={('f',i+1):dict(x,cutoff_ms=i+1,source_receipts_ms=[i+1],features=[i,0,0]) for i,x in enumerate(ids)}
        days=list(range(14))+[0,0]
        paths=[1,2]*8
        r=weights(ids,days,paths,history,[0,0,0])
        self.assertAlmostEqual(sum(a*b for a,b in zip(r['per_path'],paths)),1)
        self.assertGreaterEqual(r['effective_sessions'],12-1e-10)
        history['f',1]['source_receipts_ms']=[2]
        self.assertEqual(weights(ids,days,paths,history,[0,0,0])['status'],'E0_INSUFFICIENT_CONTEXT')

    def test_reopen_two_extensions_conflict_and_failed_edge(self):
        adm=dict(admitted_ms=10,admission_hash='a'*64,exit_contract=dict(initial_outlook_ms=30,
                 deadline_ms=100,remaining_risk_limit_rupees=50))
        def proposal(start,end,t):
            return offer(adm,'p',start,t,dict(basis=plans.CONTINUATION_BASIS,mean=15,lcb_rupees=1,
                         var10_rupees=-10,as_of_ms=t,horizon_end_ms=end,artifact_id='model',scenario_set_id='scenario',
                         exit_fills_hash='fills',horizon_identity=dict(name='60m')))
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'test.sqlite'
            p=proposal(30,50,29)
            ExtensionStore(path).confirm(p,1,adm)
            self.assertEqual(ExtensionStore(path).confirm(p,1,adm)['ext_seq'],1)
            with self.assertRaises(ValueError):
                ExtensionStore(path).confirm(proposal(30,51,29),1,adm)
            ExtensionStore(path).confirm(proposal(50,90,49),2,adm)
            self.assertEqual([r['new_outlook_ms'] for r in ExtensionStore(path).history('p',adm)],[50,90])
            self.assertIsNone(proposal(90,110,89))
            self.assertIsNone(proposal(90,99,91))
