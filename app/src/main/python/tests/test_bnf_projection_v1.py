"""Regression checks for session-spanning projection mechanics, with synthetic forecasts."""
import math
import unittest
from datetime import datetime

from bnf_cp2_testlib import C, T0, state, synthetic_artifact
import bnf_action_selector_v1 as selector
import bnf_premium_forecaster_v1 as forecast
import bnf_projection_v1 as projection
import bnf_scenario_engine_v1 as scenarios
import ev_v12_fees as fees
import ev_v12_calendar as calendar


class Projection(unittest.TestCase):
    def test_unsupported_post_close_paths_are_explicitly_refused(self):
        ident = scenarios.horizon_identity('sessions_1')
        def stamp(day, hour, minute):
            return int(datetime(2026, 12, day, hour, minute, tzinfo=calendar.IST).timestamp() * 1000)
        with self.assertRaisesRegex(forecast.EvidenceError, 'PATH_AFTER_CASH_CLOSE_UNSUPPORTED'):
            scenarios._tick_times(stamp(8, 15, 35), stamp(9, 15, 35), ident, C)
        ticks = scenarios._tick_times(stamp(8, 15, 30), stamp(9, 15, 30), ident, C)
        self.assertTrue(all(stamp(8, 15, 30) < t <= stamp(9, 15, 30) for t, _ in ticks))
        self.assertEqual(ticks[-1][0], stamp(9, 15, 30))

    def test_holding_menu_spans_remaining_sessions_and_stops_before_expiry(self):
        horizons = forecast.projection_horizons(T0, '2026-12-29', C)
        self.assertIn('sessions_10', horizons)
        exits = [forecast._ist(h['t1_ms']) for h in horizons.values() if h['status'] == 'OK']
        self.assertTrue(all(exit.date().isoformat() < '2026-12-29' for exit in exits))
        self.assertEqual(forecast._ist(horizons['sessions_1']['t1_ms']).date().isoformat(), '2026-12-07')

    def test_multi_session_paths_include_every_gap_and_total_variance_is_one(self):
        h = forecast.projection_horizons(T0, '2026-12-29', C)['sessions_3']
        ident = scenarios.horizon_identity('sessions_3')
        ticks = scenarios._tick_times(T0, h['t1_ms'], ident, C)
        self.assertEqual(sum(gap for _, gap in ticks), 3)
        self.assertTrue(all(a[0] < b[0] for a, b in zip(ticks, ticks[1:])))
        weights = scenarios._variance_weights(T0, ticks, ident, .6)
        self.assertAlmostEqual(math.fsum(weights), 1.0)
        self.assertAlmostEqual(sum(w for w, (_, gap) in zip(weights, ticks) if gap), .6)
        self.assertEqual(ticks[-1][0], h['t1_ms'])

    def test_dynamic_widths_follow_available_contracts(self):
        states = {('2026-12-29', k, cp): state(k, cp) for k in (64300., 64700.) for cp in ('CE', 'PE')}
        candidates = selector.candidate_structures(states, {'2026-12-29': 64500}, dynamic=True)
        self.assertEqual({c['width'] for c in candidates if 'width' in c}, {400.})

    def test_projection_prices_multi_session_calls_puts_and_spreads(self):
        expiry = '2026-12-29'
        states = {(expiry, k, cp): state(k, cp) for k in (64500., 64700.) for cp in ('CE', 'PE')}
        artifact = synthetic_artifact(scenarios, [(0.01, -.002)] * 40 + [(-.005, .003)] * 24,
                                      horizon='sessions_3', overnight_variance_share=.6)
        out = projection.project(states, {expiry: {'sessions_3': artifact}}, cutoff_ms=T0, calendar=C,
                                 fee_fn=fees.one_side_fee)
        priced = out['premium_projections']
        self.assertEqual({p['horizon'] for p in priced}, {'sessions_3'})
        self.assertEqual({p['structure'] for p in priced},
                         {'LONG_CE', 'LONG_PE', 'BULL_CALL', 'BEAR_PUT', 'BULL_PUT', 'BEAR_CALL'})
        self.assertTrue(all(p['forecast_exit_legs'][0]['forecast_exit_mean_points'] >= 0 for p in priced))
        self.assertIsNone(out['selection']['policy']['min_reward_to_risk'])
        self.assertEqual(out['decision']['action'], 'WAIT')  # Actual budgets remain unset.

    def test_pairs_match_same_clock_three_trading_sessions_later(self):
        end = forecast.session_exit_ms(T0, 3, C)
        def obs(t, forward):
            return {'instrument_key': 'NSE_FO|123', 'expiry': '2026-12-29',
                    'session_date': forecast._ist(t).date().isoformat(), 't_ms': t, 'forward': forward, 'iv': .2}
        pairs = scenarios.m2_pairs_from_observations([obs(T0, 64000), obs(end, 65000)],
                                                    horizon_name='sessions_3', calendar=C)
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]['label_available_ms'], end)
