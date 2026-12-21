import unittest
from overnight_fixture import ist_ms, morning, evening, pair
import overnight_inputs as oi
import bnf_paper_entry_v1 as entry

class TimingFreshness(unittest.TestCase):
    def test_reference_observation_is_not_inferred_from_late_entry(self):
        session='2026-10-15'
        m=morning(session,ist_ms(2026,10,15,9,33),2,46300,61,25300)
        for hour,minute,expected in [(8,59,'OK'),(9,14,'OK'),(9,15,'REFERENCE_ENTERED_AFTER_OPEN'),(9,30,'REFERENCE_ENTERED_AFTER_OPEN')]:
            with self.subTest(hour=hour,minute=minute):
                e=evening(ist_ms(2026,10,15,hour,minute),1,46000,62.5,25200)
                r=oi.validate(pair(session,m,e),session,ist_ms(2026,10,15,9,35))
                self.assertEqual(r['reason'], None if expected=='OK' else expected)
                self.assertEqual(r['identity']['convention'], 'overnight_ref_convention_v2_preopen_entry')
                if expected!='OK':self.assertIsNone(r['values'])
    def test_refusal_has_denominator_and_exclusive_count(self):
        card={'candidates_evaluated':10,'binding_refusal_counts':{'LCB_NOT_POSITIVE':7},'exclusive_refusal_counts':{'LCB_NOT_POSITIVE':3}}
        r=entry._binding_reason(['LCB_NOT_POSITIVE'],card)
        self.assertEqual((r['count'],r['total_evaluated'],r['only_refusal_count'],r['unit']),(7,10,3,'candidate_horizon_rows'))
        self.assertIsNone(entry._binding_reason(['NO_INPUT'],{})['count'])
        self.assertIn('available Paper capital',entry._reason_text('AFFORDABILITY_EXCEEDS_CAPITAL'))
