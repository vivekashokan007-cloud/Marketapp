import unittest
import issued_band_journal as j


class BandJournalTest(unittest.TestCase):
    def forecast(self, **kw):
        x=dict(model_id='m',expiry='2026-12-29',instrument_key='NSE_FO|1',side='CE',
               origin_ms=1000,target_ms=2000,lower=90,upper=110)
        return j.issue(**dict(x,**kw))

    def test_delayed_feedback_scores_original_not_newer_band(self):
        original=self.forecast()
        newer=self.forecast(origin_ms=1500,target_ms=2500,lower=80,upper=120)
        ledger,applied=j.mature({},original,actual=110.3,observation_ms=2000,receipt_ms=2100,
                                asof_ms=3000,capture_id='cap')
        self.assertTrue(applied)
        self.assertEqual(ledger[original['issue_id']]['tail'],'UPPER')
        self.assertFalse(ledger[original['issue_id']]['covered'])
        self.assertNotIn(newer['issue_id'],ledger)
        ledger2,applied=j.mature(ledger,original,actual=110.3,observation_ms=2000,receipt_ms=2100,
                                asof_ms=4000,capture_id='cap')
        self.assertFalse(applied); self.assertEqual(ledger,ledger2)
        with self.assertRaisesRegex(ValueError,'CONFLICTING_MATURITY'):
            j.mature(ledger,original,actual=111,observation_ms=2000,receipt_ms=2100,asof_ms=4000,capture_id='cap')

    def test_rejects_late_availability_and_mutated_issue(self):
        f=self.forecast()
        with self.assertRaisesRegex(ValueError,'OUTCOME_CLOCK_INVALID'):
            j.mature({},f,actual=100,observation_ms=2000,receipt_ms=2100,asof_ms=2099,capture_id='cap')
        f['upper']=120
        with self.assertRaisesRegex(ValueError,'ISSUE_INVALID'):
            j.mature({},f,actual=100,observation_ms=2000,receipt_ms=2100,asof_ms=3000,capture_id='cap')

    def test_contract_expiry_side_are_bound_into_identity(self):
        f=self.forecast()
        self.assertNotEqual(f['issue_id'],self.forecast(side='PE')['issue_id'])
        self.assertNotEqual(f['issue_id'],self.forecast(expiry='2027-01-25')['issue_id'])
        self.assertNotEqual(f['issue_id'],self.forecast(instrument_key='NSE_FO|2')['issue_id'])


if __name__=='__main__': unittest.main()
