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

    def test_unavailable_gap_does_not_turn_into_flat_or_pcr_support(self):
        gap = {'type': 'UNKNOWN', 'status': 'UNAVAILABLE', 'reason': 'PREVIOUS_CLOSE_DISAGREEMENT', 'sigma': 0.0}
        missing = brain.get_institutional_pcr(1.4, 25, gap, [], None, None)
        actual = brain.get_institutional_pcr(1.4, 25, {'type': 'FLAT', 'sigma': 0.0}, [], None, None)
        self.assertEqual((missing['bias'], missing['gapSigma'], missing['gapStatus']), ('NEUTRAL', None, 'UNAVAILABLE'))
        self.assertEqual((actual['bias'], actual['gapSigma']), ('BULL', 0.0))
        compact = brain._compact_android_snapshot_context({'gap': gap})['gap']
        self.assertEqual((compact['status'], compact['reason']), ('UNAVAILABLE', 'PREVIOUS_CLOSE_DISAGREEMENT'))

    def test_gap_fill_counts_reversal_not_continuation(self):
        chain = {'strikes': {'63500': {'CE': {}, 'PE': {}}}, 'atm': 63500,
                 'allStrikes': [63500], 'dailySigma': 400, 'callWallStrike': 63500, 'putWallStrike': 63500}
        ohlc = {'open': 63500, 'high': 64000, 'low': 63000}
        for points, towards, away in ((-300, 63650, 63350), (300, 63350, 63650)):
            with self.subTest(points=points):
                gap = {'status': 'AVAILABLE', 'points': points, 'open': 63500}
                self.assertEqual(brain.chain_profile(chain, towards, ohlc, gap=gap)['gapFill'], 0.5)
                self.assertEqual(brain.chain_profile(chain, away, ohlc, gap=gap)['gapFill'], 0.0)
                self.assertIsNone(brain.chain_profile(chain, towards, ohlc,
                                    gap=dict(gap, status='UNAVAILABLE'))['gapFill'])

    def test_explicit_gap_unavailability_rejects_stale_numeric_poll_alias(self):
        from market_context_quality import qualified, training_ready
        p = dict(market_context_version=2, bnfDayRangeStatus='BROKER_SESSION_OHLC',
                 bnfPreviousCloseStatus='BROKER_LAST_PRICE_MINUS_NET_CHANGE', gapSigma=0.0,
                 moveSigma=0.1, dayRangeSigma=1.0, gapSigmaStatus='UNAVAILABLE')
        self.assertFalse(qualified(p, ('gapSigma',)))
        self.assertFalse(training_ready(p))
        self.assertTrue(qualified(p, ('moveSigma',)))
        self.assertTrue(training_ready(dict(p, gapSigmaStatus='AVAILABLE')))


if __name__ == '__main__':
    unittest.main()
