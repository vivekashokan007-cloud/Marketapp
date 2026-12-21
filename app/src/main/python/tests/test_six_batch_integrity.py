from test_bnf_decision_plan_v1 import synthetic_monitor
import copy
import json
import os
import unittest
from datetime import timedelta
import test_bnf_decision_plan_v1 as fixture
import bnf_decision_plan_v1 as plans
import bnf_admit_request_v1 as requests
import session_evidence_v1 as evidence
from market_context_quality import qualified, training_ready

class Quality(unittest.TestCase):
    def test_old_zero_is_unknown_and_verified_zero_is_real(self):
        row = dict(dayRangeSigma=0.0)
        self.assertFalse(qualified(row, ['dayRangeSigma']))
        row.update(market_context_version=2,bnfDayRangeStatus='BROKER_SESSION_OHLC')
        self.assertTrue(qualified(row,['dayRangeSigma']))
        self.assertFalse(training_ready(row))

class HistoricalContext(unittest.TestCase):
    def test_c3_quarantines_historical_zero_without_source_status(self):
        from c3_percentile_finalizer import capture_frame
        frame=capture_frame(dict(context_json=dict(rangeSigma=0.0,snapshot_latest_poll=dict(dayRangeSigma=0.0))))
        self.assertIsNone(frame['values']['realized_day_range'])
        self.assertIsNone(frame['values']['realized_vs_implied_range_ratio'])

class LegacyTraining(unittest.TestCase):
    def test_trained_public_engine_rejects_unverified_bnf_context(self):
        import ml_engine
        engine=ml_engine.MLEngine();engine.trained=True
        with self.assertRaisesRegex(ValueError,'ML_MARKET_CONTEXT_UNAVAILABLE'):
            engine.predict(dict(index='BNF',gap_sigma=0,move_sigma=0,day_range_sigma=0))


    def test_old_model_metadata_is_not_assumed_to_match_new_context(self):
        import ml_engine
        engine=ml_engine.MLEngine();engine.trained=True
        row=dict(index='BNF',gap_sigma=0.0,move_sigma=0.0,day_range_sigma=0.0,market_context_version=2,bnfDayRangeStatus='BROKER_SESSION_OHLC',bnfPreviousCloseStatus='BROKER_LAST_PRICE_MINUS_NET_CHANGE')
        with self.assertRaisesRegex(ValueError,'ML_MODEL_CONTEXT_VERSION_UNVERIFIED'):engine.predict(row)
        ml_engine.record_training_context(engine,[row])
        self.assertEqual(engine.market_context_version,2)
        clone=ml_engine.MLEngine.from_dict(engine.to_dict())
        self.assertEqual(clone.market_context_version,2)
        old=engine.to_dict();old.pop('market_context_version')
        self.assertEqual(ml_engine.MLEngine.from_dict(old).market_context_version,0)

    def test_unqualified_bnf_snapshot_is_excluded(self):
        from ml_train import _snapshot_candidate_to_row
        self.assertIsNone(_snapshot_candidate_to_row(dict(type='BUY_CE',index='BNF'),dict(snapshot_latest_poll=dict(dayRangeSigma=0)),{},{}))

class Lifecycle(fixture.Plan):
    def test_attempt_details_do_not_overwrite_prior_attempt(self):
        ent = dict(history=[])
        for value in [10,20]:
            requests._attempt(ent, {}, fixture.T0, lambda d,n: dict(status='REFUSED',reason='ECONOMICS',detail=dict(fresh_entry_px=value)))
        self.assertEqual([x['detail']['fresh_entry_px'] for x in ent['history']], [10,20])
        requests._attempt(ent,{},fixture.T0,lambda d,n:dict(status='REFUSED',reason='NO_DETAIL'))
        self.assertIsNone(ent['history'][-1]['detail'])

    def test_corrupt_plan_does_not_hide_valid_plan_and_quiet_day_open_survives(self):
        self.admit()
        day = fixture.ms.ms_to_ist(fixture.T0).date()
        self.assertEqual(len(evidence._bnf_lifecycle_part(self.root,(day+timedelta(days=1)).isoformat())['plans']),1)
        path = os.path.join(self.d,plans.DOC)
        with open(path) as stream: doc = json.load(stream)
        damaged = copy.deepcopy(doc['plans'][0]); damaged['updates'][0]['hash']='damaged'
        doc['plans'].append(damaged)
        with open(path,'w') as stream: json.dump(doc,stream)
        part=evidence._bnf_lifecycle_part(self.root,day.isoformat())
        self.assertEqual(part['plan_store'],'PARTIAL')
        self.assertEqual(len(part['plans']),1)

    def test_model_switch_resets_confirmation_then_same_artifact_confirms(self):
        pid=self.admit()['plan_id']
        stats=dict(basis=plans.CONTINUATION_BASIS,mean=-10000.0,p10_var10=-12000.0,artifact_id='model-A',horizon_identity={'name':'60m'})
        now=fixture.T0+300000
        def tick(when):
            return synthetic_monitor(self.d,pid,now_ms=when,leg_quotes=fixture.quotes_at(self.enter,when),fee_fn=fixture.FEE,remaining_stats=stats)
        self.assertEqual(tick(now)['action'],'HOLD')
        stats['artifact_id']='model-B'
        self.assertEqual(tick(now+300000)['action'],'HOLD')
        self.assertEqual(tick(now+600000)['trigger'],'EXIT_THESIS_INVALIDATED')
