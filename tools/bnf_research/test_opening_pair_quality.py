import copy
import unittest
from opening_pair_quality import screen_pair


class OpeningPairQualityTest(unittest.TestCase):
    def setUp(self):
        self.start = dict(expiry='2026-12-29', instrument_key='NSE_FO|1', side='PE', strike=64000,
                          feed_ms=999, receipt_ms=1000, bid=100, ask=102, bid_qty=30, ask_qty=30)
        self.end = dict(self.start, feed_ms=3601000, receipt_ms=3601000, bid=120, ask=122)
        self.row = dict(decision_ms=1000, contract_provenance_verified=True, start=self.start, end=self.end)

    def test_depth_and_proxy_tiers_remain_distinct(self):
        self.assertEqual(screen_pair(self.row)['tier'], 'depth_screened')
        del self.end['bid_qty']
        self.assertEqual(screen_pair(self.row)['tier'], 'midpoint_proxy')

    def test_never_use_future_start_or_early_or_late_end(self):
        for field, value, expected in [('receipt_ms', 1001, 'start_not_available_at_decision'),
                                       ('feed_ms', 3600999, 'end_outside_strict_window'),
                                       ('receipt_ms', 3691001, 'end_outside_strict_window')]:
            row = copy.deepcopy(self.row)
            book = row['start'] if expected.startswith('start_') else row['end']
            book[field] = value
            self.assertIn(expected, screen_pair(row)['reasons'])

    def test_identity_clocks_and_price_are_required(self):
        for book, key, value, expected in [('end', 'instrument_key', 'other', 'contract_identity_missing_or_changed'),
                                          ('start', 'feed_ms', None, 'start_clock_missing'),
                                          ('end', 'ask', float('nan'), 'end_book_invalid')]:
            row = copy.deepcopy(self.row)
            row[book][key] = value
            self.assertIn(expected, screen_pair(row)['reasons'])
        self.row['contract_provenance_verified'] = False
        self.assertIn('contract_provenance_unverified', screen_pair(self.row)['reasons'])


if __name__ == '__main__':
    unittest.main()
