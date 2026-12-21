"""Research core: exact identity, causal quotes, bounded IV and economic direction."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import bnf_premium_forecaster_v1 as m


def state(cp='CE'):
    f, k, t, sigma = 60000., 60000., .035, .20
    mid = m.black76(f, k, t, sigma, cp, 1.)
    return dict(index_key='BNF', instrument_key='NSE_FO|12345', expiry='2026-12-29',
                forward_expiry='2026-12-29', forward=f, strike=k, entry_tau=t,
                option_type=cp, bid=mid - 1, ask=mid + 1, bid_qty=60,
                ask_qty=60, lot_size=30, quote_receipt_ms=990000,
                forward_receipt_ms=990000)


def run(s, **kwargs):
    args = dict(decision_ms=1000000, max_quote_age_ms=90000,
                exit_tau=.034, discount_entry=1., discount_exit=1.,
                exit_spread_multiplier=1., entry_fee_rupees=50., exit_fee_rupees=50.)
    args.update(kwargs)
    return m.forecast_long(s, **args)


class Forecaster(unittest.TestCase):
    def test_black_parity_and_iv_roundtrip(self):
        c = m.black76(60050, 60000, .035, .23, 'CE', .997)
        p = m.black76(60050, 60000, .035, .23, 'PE', .997)
        self.assertAlmostEqual(c - p, .997 * 50, places=7)
        self.assertAlmostEqual(m.solve_iv(c, 60050, 60000, .035, 'CE', .997), .23, places=8)
        self.assertAlmostEqual(m.solve_iv(p, 60050, 60000, .035, 'PE', .997), .23, places=8)

    def test_baselines_pay_spread_fees_and_theta(self):
        out = run(state())
        self.assertAlmostEqual(out['solved_iv_decimal'], .20, places=8)
        self.assertEqual(out['m0a']['net_rupees'], -160.)
        self.assertLess(out['m0b']['net_rupees'], out['m0a']['net_rupees'])
        self.assertNotIn('m1', out)
        self.assertEqual(out['authority'], 'RESEARCH_ONLY')

    def test_directional_m1_changes_ce_and_pe_differently(self):
        args = dict(return_draws=(.004, .006, .008), model_cutoff_ms=900000)
        ce, pe = run(state('CE'), **args), run(state('PE'), **args)
        self.assertGreater(ce['m1']['mean_net_rupees'], ce['m0b']['net_rupees'])
        self.assertLess(pe['m1']['mean_net_rupees'], pe['m0b']['net_rupees'])
        self.assertEqual(ce['m1']['draw_count'], 3)

    def test_no_missing_stale_or_wrong_expiry_evidence(self):
        for field, value, code in (
            ('bid', 0, 'INVALID_BID'), ('ask_qty', None, 'INVALID_ASK_QTY'),
            ('forward_expiry', '2027-01-25', 'FORWARD_EXPIRY_MISMATCH'),
            ('quote_receipt_ms', 1000001, 'STALE_OR_FUTURE_QUOTE_RECEIPT_MS'),
            ('forward_receipt_ms', 800000, 'STALE_OR_FUTURE_FORWARD_RECEIPT_MS')):
            s = state(); s[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(m.EvidenceError, code):
                run(s)

    def test_no_future_model_or_missing_costs(self):
        with self.assertRaisesRegex(m.EvidenceError, 'NONCAUSAL_MODEL_CUTOFF'):
            run(state(), return_draws=(0., .01), model_cutoff_ms=1000000)
        with self.assertRaisesRegex(m.EvidenceError, 'INVALID_ENTRY_FEE'):
            run(state(), entry_fee_rupees=None)
        with self.assertRaisesRegex(m.EvidenceError, 'EXIT_NOT_BEFORE_EXPIRY'):
            run(state(), exit_tau=.035)
        with self.assertRaisesRegex(m.EvidenceError, 'MID_OUTSIDE_BLACK_BOUNDS'):
            m.solve_iv(100000., 60000., 60000., .035, 'CE', 1.)


if __name__ == '__main__':
    unittest.main()
