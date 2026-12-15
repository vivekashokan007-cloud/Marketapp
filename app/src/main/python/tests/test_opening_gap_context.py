import unittest
import brain


class OpeningGapContextTest(unittest.TestCase):
    def test_source_values_survive_snapshot_compaction(self):
        gap = dict(type='GAP_DOWN', status='AVAILABLE', source='UPSTOX_V2_LAST_MINUS_NET_CHANGE',
                   open=63536.35, prevClose=63869.55, points=-333.2, pct=-0.521688,
                   sigma=-1.043376, feed_ms=10, receipt_ms=9, decision_ms=11,
                   session_date='2026-12-11', ignored='x' * 10000)
        result = brain._compact_android_snapshot_context(
            {'gap': {'type': gap['type']}, 'snapshot_latest_poll': {'bnf_opening_gap_at_poll': gap}})
        self.assertEqual(result['gap']['type'], 'GAP_DOWN')
        evidence = result['snapshot_latest_poll']['bnf_opening_gap_at_poll']
        self.assertEqual(evidence['prevClose'], 63869.55)
        self.assertEqual(evidence['receipt_ms'], 9)

    def test_legacy_candidate_context_score_observes_gap_direction(self):
        candidate = {'type': 'BULL_CALL', 'isCredit': False}
        down = brain._compute_context_score(candidate, 63500, 2, 15, {'gap': {'sigma': -1.04}})
        flat = brain._compute_context_score(candidate, 63500, 2, 15, {'gap': {'sigma': 0.0}})
        unknown = brain._compute_context_score(candidate, 63500, 2, 15,
                                                {'gap': {'status': 'UNAVAILABLE', 'type': 'UNKNOWN'}})
        self.assertAlmostEqual(down - flat, -0.4)
        self.assertEqual(unknown, flat)  # compatibility: abstain from this penalty; no Paper lock


if __name__ == '__main__':
    unittest.main()
