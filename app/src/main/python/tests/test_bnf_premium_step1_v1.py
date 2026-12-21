"""Forecast step 1: causal M1, supported horizons, one rupee P&L for M0a/M0b/M1, and the reproducible replay."""
import filecmp
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, '..'))
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

FIX = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1')
EXPECTED = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1_expected')
REPO = os.path.abspath(os.path.join(HERE, '..', '..', '..', '..', '..'))
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=ms.IST))
SPOT = [{'session_date': r['session_date'], 'slot_ms': ms.parse_db_ts_ms(r['poll_ts']), 'spot': r['spot']}
        for r in json.load(open(os.path.join(FIX, 'spot_path_20261105_20261204.json')))]
C = cal.DEFAULT_CALENDAR


def valid_state():
    caps = [ms.normalize_capture(c['meta'], c['body']) for c in json.load(open(os.path.join(FIX, 'captures_20261204.json')))]
    m = ms.option_master(caps, T0)
    k = next(k for k, v in m.items() if (v['expiry'], v['strike'], v['option_type']) == ('2026-12-29', 64500.0, 'CE'))
    return ms.build_state(caps, instrument_key=k, cutoff_ms=T0, rate=0.0, rate_provenance='SYNTHETIC_ZERO_RATE')


class Step1(unittest.TestCase):
    def test_horizons_respect_close_guard_expiry_and_2027(self):
        h = fc.supported_horizons(T0, '2026-12-29', C)
        self.assertEqual(h['60m']['status'], 'OK')
        self.assertEqual(h['120m'], {'status': 'REFUSED', 'reason': 'HORIZON_AFTER_CLOSE_GUARD'})
        self.assertEqual(h['next_session']['t1_ist'], '2026-12-07T09:45:00+05:30')
        self.assertTrue(h['next_session']['crosses_close'])
        late = fc.supported_horizons(ms.ist_to_ms(datetime(2026, 12, 29, 14, 0, tzinfo=ms.IST)), '2026-12-29', C)
        self.assertEqual(late['next_session']['reason'], 'EXIT_NOT_BEFORE_EXPIRY')
        y27 = fc.supported_horizons(ms.ist_to_ms(datetime(2026, 12, 31, 10, 0, tzinfo=ms.IST)), '2027-01-25', C)
        self.assertEqual(y27['next_session']['reason'], 'CALENDAR_UNAVAILABLE:CALENDAR_YEAR_NOT_COVERED')

    def test_m1_uses_prior_sessions_only(self):
        h = fc.supported_horizons(T0, '2026-12-29', C)['60m']
        m1 = fc.fit_m1(SPOT, cutoff_ms=T0, session_date='2026-12-04', horizon=h)
        self.assertTrue(all(d < '2026-12-04' for d in m1['sessions_used']))
        self.assertLess(m1['model_cutoff_ms'], T0)
        self.assertEqual(len(m1['draws']), fc.M1_K)
        poisoned = SPOT + [{'session_date': '2026-12-04', 'slot_ms': T0 + 60000, 'spot': 1.0},
                           {'session_date': '2026-12-03', 'slot_ms': T0 + 60000, 'spot': 1.0}]
        self.assertEqual(fc.fit_m1(poisoned, cutoff_ms=T0, session_date='2026-12-04', horizon=h)['draws'], m1['draws'])
        with self.assertRaisesRegex(fc.EvidenceError, 'M1_INSUFFICIENT_PRIOR_SESSIONS'):
            fc.fit_m1([r for r in SPOT if r['session_date'] >= '2026-12-01'], cutoff_ms=T0, session_date='2026-12-04', horizon=h)

    def test_arms_share_contract_horizon_and_costs(self):
        st = valid_state()
        h = fc.supported_horizons(T0, '2026-12-29', C)['60m']
        m1 = fc.fit_m1(SPOT, cutoff_ms=T0, session_date='2026-12-04', horizon=h)
        ev = fc.evaluate_arms(st, h, fee_fn=fees.one_side_fee, m1=m1, calendar=C)
        units, ask, bid = 30, st['quote']['ask'], st['quote']['bid']
        ef = fees.one_side_fee(0.0, ask, 1, units, '2026-12-04')
        xf = fees.one_side_fee(bid, 0.0, 1, units, '2026-12-04')
        self.assertAlmostEqual(ev['m0a']['net_rupees'], units * (bid - ask) - ef - xf, places=9)
        self.assertLess(ev['m0b']['net_rupees'], ev['m0a']['net_rupees'])     # theta + exit haircut
        self.assertEqual(ev['authority'], 'RESEARCH_ONLY')
        self.assertEqual(ev['m1']['n'], fc.M1_K)
        self.assertLessEqual(ev['m1']['p10_var10'], ev['m1']['median'])
        self.assertAlmostEqual(ev['planned_worst_case_loss_rupees'], -(units * ask + ef), places=9)
        with self.assertRaisesRegex(fc.EvidenceError, 'NONCAUSAL_MODEL_CUTOFF'):
            fc.evaluate_arms(st, h, fee_fn=fees.one_side_fee, m1=dict(m1, model_cutoff_ms=T0), calendar=C)

    def test_replay_is_reproducible_through_actual_pipeline(self):
        with tempfile.TemporaryDirectory() as out:
            subprocess.run([sys.executable, os.path.join(REPO, 'tools', 'bnf_premium_replay.py'), FIX, out], check=True,
                           stdout=subprocess.DEVNULL, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
            names = sorted(os.listdir(EXPECTED))
            self.assertEqual(names, sorted(os.listdir(out)))
            for n in names:
                self.assertTrue(filecmp.cmp(os.path.join(EXPECTED, n), os.path.join(out, n), shallow=False), n)
            score = json.load(open(os.path.join(out, 'step1_scorecard.json')))
            self.assertEqual(score['b554_decision_from_by_index_BNF']['action'], 'CANDIDATES')
            self.assertGreater(score['counts']['states_refused'], 0)
            self.assertGreater(score['counts']['realized_observed'], 0)


if __name__ == '__main__':
    unittest.main()
