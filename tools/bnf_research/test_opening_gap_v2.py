import copy
import datetime as dt
import unittest
from opening_gap_v2 import derive


class OpeningGapTest(unittest.TestCase):
    def setUp(self):
        self.record = {'instrument_token': 'NSE_INDEX|Nifty Bank', 'timestamp': '2026-12-11T09:15:01.037+05:30',
                       'ohlc': {'open': 63536.35, 'close': 63483.95}, 'last_price': 63483.95, 'net_change': -385.6}
        self.feed = round(dt.datetime.fromisoformat(self.record['timestamp']).timestamp() * 1000)
        self.kw = dict(receipt_ms=self.feed - 8, decision_ms=self.feed + 2000,
                       expected_session='2026-12-11', hash_verified=True)

    def test_realistic_quote_uses_previous_close_inferred_from_net_change(self):
        out = derive(self.record, **self.kw)
        self.assertEqual(out['status'], 'AVAILABLE')
        self.assertAlmostEqual(out['reference'], 63869.55)
        self.assertAlmostEqual(out['gap_points'], -333.20)
        self.assertLess(out['gap_pct'], -0.5)
        self.assertEqual(out['feed_minus_receipt_ms'], 8)

    def test_late_or_unverified_sources_do_not_become_features(self):
        for kwargs in (dict(hash_verified=False), dict(decision_ms=self.feed - 1),
                       dict(receipt_ms=self.feed + 3000), dict(expected_session='2026-12-10'),
                       dict(decision_ms=self.feed + 91_000)):
            self.assertEqual(derive(self.record, **dict(self.kw, **kwargs))['status'], 'MISSING')
        bad = copy.deepcopy(self.record); bad['net_change'] = float('nan')
        self.assertEqual(derive(bad, **self.kw)['status'], 'MISSING')
        bad = copy.deepcopy(self.record); bad['instrument_token'] = 'other'
        self.assertEqual(derive(bad, **self.kw)['status'], 'MISSING')


if __name__ == '__main__':
    unittest.main()
