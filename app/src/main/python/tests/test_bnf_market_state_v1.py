"""Forecast step 1: exact-instrument market-state adapter on the real 4 Dec raw-capture fixture (REPLAY subset)."""
import copy
import json
import os
import sys
import unittest
from datetime import datetime

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, '..'))
import bnf_market_state_v1 as ms  # noqa: E402

FIX = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1')
RAW = json.load(open(os.path.join(FIX, 'captures_20261204.json')))
SNAP = json.load(open(os.path.join(FIX, 'b554_snapshot_9780.json')))
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=ms.IST))


def caps():
    return [ms.normalize_capture(c['meta'], copy.deepcopy(c['body'])) for c in RAW]


def key(expiry, strike, cp, c=None):
    m = ms.option_master(c or caps(), T0)
    return next(k for k, v in m.items() if (v['expiry'], v['strike'], v['option_type']) == (expiry, strike, cp))


def state(k, cutoff=T0, **kw):
    kw.setdefault('rate', 0.0); kw.setdefault('rate_provenance', 'SYNTHETIC_ZERO_RATE')
    return ms.build_state(kw.pop('c', None) or caps(), instrument_key=k, cutoff_ms=cutoff, **kw)


class MarketState(unittest.TestCase):
    def test_valid_state_keeps_four_clocks_distinct(self):
        s = state(key('2026-12-29', 64500.0, 'CE'))
        self.assertEqual(s['status'], 'OK', s['reasons'])
        t = s['quote']['times']
        self.assertIsNone(t['exchange_quote_ts_ms'])
        self.assertEqual(t['exchange_quote_ts_reason'], 'EXCHANGE_QUOTE_TIME_NOT_IN_SOURCE')
        self.assertTrue(t['last_trade_ts_ms'] and t['feed_server_ts_ms'] and t['http_receipt_ms'])
        self.assertLessEqual(t['http_receipt_ms'], T0)
        self.assertNotEqual(t['feed_server_ts_ms'], t['http_receipt_ms'])
        self.assertEqual(s['quote']['quote_basis'], ms.QUOTE_BASIS_EXEC)
        self.assertEqual(s['authority'], 'NONE_RESEARCH_ONLY')
        self.assertEqual(s['lot']['lot_size'], 30)
        self.assertAlmostEqual(s['tick_points'], 0.05)
        self.assertEqual(s['fees']['stt_rate_version'], 'stt_from_2026-04-01')

    def test_parity_forward_uses_strike_k_with_paired_two_sided_ce_pe(self):
        s = state(key('2026-12-29', 64500.0, 'PE'), use_futures_master=False)
        f = s['forward']
        self.assertEqual(f['forward_source'], 'SAME_STRIKE_PARITY_TWO_SIDED_MID')
        self.assertEqual(f['forward'], f['parity_strike'] + (f['ce_mid'] - f['pe_mid']))
        self.assertIn('FUTURES:FUTURES_MASTER_WITHHELD', f['fallback_reasons'])
        self.assertNotEqual(f['forward'], s['spot']['spot'] + f['ce_mid'] - f['pe_mid'])

    def test_one_sided_parity_leg_refuses_forward_instead_of_using_ltp(self):
        c = caps()
        k = key('2026-12-29', 64500.0, 'PE', c)
        for cap in c:
            for row in ((cap['body'] or {}).get('data') or {}).values() if isinstance((cap['body'] or {}).get('data'), dict) else []:
                if row.get('instrument_token') == k:
                    row['depth']['sell'] = []
        s = state(key('2026-12-29', 64500.0, 'CE', c), c=c, use_futures_master=False)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertTrue(any(r.startswith('FORWARD:MISSING_FORWARD') and 'PARITY:PARITY_LEG_QUOTE_NOT_TWO_SIDED' in r for r in s['reasons']), s['reasons'])

    def test_futures_bbo_is_forward_and_ltp_is_kept_separate(self):
        s = state(key('2026-12-29', 64500.0, 'CE'))
        f = s['forward']
        self.assertEqual(f['futures_key'], 'NSE_FO|58872')
        self.assertEqual(f['futures_trading_symbol'], 'BANKNIFTY FUT 29 DEC 26')
        self.assertLess(abs(f['parity_crosscheck']['futures_minus_parity_points']), 50)
        self.assertEqual(f['forward_source'], 'MATCHING_EXPIRY_FUTURES_BBO_MID')
        self.assertEqual(f['forward'], (f['futures_bid'] + f['futures_ask']) / 2)
        self.assertEqual(f['futures_ltp_role'], 'DIAGNOSTIC_ONLY_NOT_FORWARD')
        self.assertIsNotNone(f['futures_ltp'])
        self.assertEqual(f['futures_identity_source'], 'BNF_REFERENCE_INSTRUMENT_MASTER')

    def test_futures_month_symbol_or_wrong_expiry_is_not_identity(self):
        FUT = ms.futures_master_rows(caps(), T0)
        self.assertEqual(ms.futures_identity(FUT, '2026-12-29', T0)['instrument_key'], 'NSE_FO|58872')
        self.assertEqual(ms.futures_identity(FUT, '2027-01-25', T0)['instrument_key'], 'NSE_FO|54746')
        dec = next(r for r in FUT if r['instrument_key'] == 'NSE_FO|58872')
        with self.assertRaisesRegex(ms.StateRefused, 'FUTURES_EXPIRY_IDENTITY_UNVERIFIED'):
            ms.futures_identity([], '2026-12-29', T0)
        wrong = [dict(dec, expiry='2027-01-25')]
        with self.assertRaisesRegex(ms.StateRefused, 'FUTURES_EXPIRY_IDENTITY_UNVERIFIED'):
            ms.futures_identity(wrong, '2026-12-29', T0)
        late = [dict(dec, receipt_ms=T0 + 1)]
        with self.assertRaisesRegex(ms.StateRefused, 'FUTURES_EXPIRY_IDENTITY_UNVERIFIED'):
            ms.futures_identity(late, '2026-12-29', T0)
        two = [dec, dict(dec, instrument_key='NSE_FO|99999')]
        with self.assertRaisesRegex(ms.StateRefused, 'FUTURES_IDENTITY_AMBIGUOUS'):
            ms.futures_identity(two, '2026-12-29', T0)

    def test_noncausal_receipt_after_cutoff_is_refused(self):
        b554 = ms.b554_bnf_decision(SNAP)
        cutoff = ms.ist_to_ms(datetime.fromisoformat(b554['analysis_ts']))
        s = state(key('2026-12-29', 64500.0, 'CE'), cutoff=cutoff)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('QUOTE:NO_CAUSAL_QUOTE:LATEST_RECEIPT_AFTER_CUTOFF', s['reasons'])
        self.assertIn('SPOT:NO_CAUSAL_SPOT:LATEST_RECEIPT_AFTER_CUTOFF', s['reasons'])

    def test_stale_quote_and_spot_are_refused(self):
        s = state(key('2026-12-29', 64500.0, 'CE'), cutoff=T0 + 120000)
        self.assertIn('QUOTE:SNAPSHOT_STALE', s['reasons'])
        self.assertIn('SPOT:STALE_SPOT', s['reasons'])

    def test_2027_expiry_fails_closed(self):
        s = state(key('2027-01-25', 64500.0, 'CE'))
        self.assertEqual(s['reasons'], ['CALENDAR_UNAVAILABLE:CALENDAR_YEAR_NOT_COVERED'])
        with self.assertRaisesRegex(ms.StateRefused, 'FEES_UNAVAILABLE:FEE_DATE_OUTSIDE_RATE_TABLE'):
            ms.fee_identity('2027-01-04')

    def test_wide_spread_and_insufficient_quantity_refused(self):
        self.assertIn('QUOTE:WIDE_SPREAD', state(key('2026-12-29', 54800.0, 'CE'))['reasons'])
        c = caps()
        k = key('2026-12-29', 64600.0, 'CE', c)
        for cap in c:
            d = (cap['body'] or {}).get('data')
            if isinstance(d, dict):
                for row in d.values():
                    if row.get('instrument_token') == k:
                        row['depth']['buy'][0]['quantity'] = 15
        self.assertIn('QUOTE:QUANTITY_SHORTFALL', state(k, c=c)['reasons'])

    def test_research_quote_is_labelled_and_never_execution_evidence(self):
        k = key('2026-12-29', 64500.0, 'CE')
        s = state(k, use_research_quote=True)
        self.assertEqual(s['status'], 'RESEARCH_ONLY')
        self.assertEqual(s['quote']['quote_basis'], ms.QUOTE_BASIS_RESEARCH)
        self.assertIsNone(s['quote']['times']['feed_server_ts_ms'])
        self.assertEqual(ms.admission_evidence(s['quote'], T0, 30), (False, 'RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE'))

    def test_admission_needs_fresh_exact_broker_snapshot(self):
        c = caps()
        k = key('2026-12-29', 64500.0, 'CE', c)
        q = ms.exec_quote(c, k, T0, units=30)
        self.assertEqual(ms.admission_evidence(q, T0, 30), (True, None))
        self.assertEqual(ms.admission_evidence(q, T0 + 120000, 30), (False, 'SNAPSHOT_STALE'))
        self.assertEqual(ms.admission_evidence(dict(q, instrument_key='NSE_FO|1'), T0, 30), (False, 'SNAPSHOT_INSTRUMENT_MISMATCH'))

    def test_multi_expiry_identity_verified_from_raw(self):
        c = caps()
        rep = ms.verify_multi_expiry_identity(ms.option_master(c, T0), c)
        self.assertEqual(rep['mismatch_count'], 0)
        self.assertEqual(set(rep['by_expiry']), {'2026-12-29', '2027-01-25'})
        self.assertEqual(rep['v3_rows'], rep['v3_matched'])
        bad = copy.deepcopy(c)
        for cap in bad:
            d = (cap['body'] or {}).get('data')
            if isinstance(d, dict):
                for row in d.values():
                    if row.get('symbol', '').startswith('BANKNIFTY26DEC64500CE'):
                        row['symbol'] = 'BANKNIFTY27JAN64500CE'
        rep2 = ms.verify_multi_expiry_identity(ms.option_master(bad, T0), bad)
        self.assertGreater(rep2['mismatch_count'], 0)
        self.assertEqual(rep2['mismatches'][0]['reason'], 'SYMBOL_IDENTITY_MISMATCH')

    def test_tick_units_verified_against_quotes(self):
        ident = {'tick_size_raw': 5.0}
        self.assertAlmostEqual(ms.tick_points(ident, [1092.95, 1096.4]), 0.05)
        with self.assertRaisesRegex(ms.StateRefused, 'TICK_UNITS_UNVERIFIED'):
            ms.tick_points(ident, [1092.97])

    def test_b554_reads_per_index_authority_not_top_level_wait(self):
        d = ms.b554_bnf_decision(SNAP)
        self.assertEqual(SNAP['top_level_action'], 'WAIT')
        self.assertEqual((d['source'], d['action'], d['direction'], d['direction_strength']), ('by_index.BNF', 'CANDIDATES', 'BULL', 'STRONG'))
        with self.assertRaisesRegex(ms.StateRefused, 'B554_PER_INDEX_AUTHORITY_MISSING'):
            ms.b554_bnf_decision({'top_level_action': 'WAIT', 'verdict': {'action': 'WAIT'}})

    def test_optional_context_carries_zero_weight(self):
        oc = ms.optional_context({'pcr_near_atm': 1.2, 'india_vix': 15.2})
        self.assertTrue(all(w == 0.0 for w in oc['weights'].values()))
        self.assertEqual(oc['status']['pcr_near_atm'], 'UNRECONCILED_ZERO_WEIGHT')
        self.assertEqual(oc['baseline'], 'core_price_iv_only')

    def test_missing_rate_input_is_refused_not_defaulted(self):
        s = ms.build_state(caps(), instrument_key=key('2026-12-29', 64500.0, 'CE'), cutoff_ms=T0)
        self.assertEqual(s['reasons'], ['RATE_INPUT_MISSING'])


if __name__ == '__main__':
    unittest.main()
