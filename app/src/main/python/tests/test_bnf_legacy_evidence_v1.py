"""bnf_legacy_evidence_v1: the legacy `context_json.bnfChain` producer of the ONE normalized evidence schema.

Covers the acceptance list for this adapter: IV units DETERMINED (not assumed) in both directions and refused when
ambiguous; exact-contract identity conflicts; missing / crossed / non-positive / stale / repeated marks; the clock
separation this source can actually support; causal cutoff and the single label-availability field; and schema parity
with the raw-capture producer, including the engine pairing the two interchangeably.

All inputs here are SYNTHETIC and Black-76-consistent so that the IV-unit re-solve has a known answer. The real
extracted panel is exercised separately by research/bnf_legacy_panel_20261205.
"""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))

import bnf_legacy_evidence_v1 as leg  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402

C = cal.DEFAULT_CALENDAR
EXPIRY = '2026-06-30'                       # a real legacy monthly series
SESSION = '2026-06-03'
TOKEN0 = 75560                              # synthetic but prefix-correct NSE_FO tokens


def ist_ms(y, m, d, hh, mm, ss=0):
    from datetime import datetime
    return ms.ist_to_ms(datetime(y, m, d, hh, mm, ss, tzinfo=ms.IST))


def chain_row(*, poll_ms, session_date=SESSION, expiry=EXPIRY, forward=53500.0, iv=0.19,
              strikes=(53300, 53400, 53500, 53600, 53700), snapshot_id=1, iv_scale=100.0,
              half_spread=1.0, saved_now_ms=None, token0=TOKEN0):
    """A synthetic legacy chain row whose mids are exactly Black-76 at (forward, iv), so the stored `iv` field is a
    known multiple of the true decimal IV. iv_scale=100 mimics percent storage, 1.0 decimal storage."""
    tau = ms.tau_years(poll_ms, expiry, C)
    legs = []
    for i, k in enumerate(strikes):
        row = [float(k)]
        for ot in ('CE', 'PE'):
            mid = fc.black76(forward, k, tau, iv, ot, leg.DISCOUNT_DF)
            row += [round(mid - half_spread, 2), round(mid + half_spread, 2), round(iv * iv_scale, 4),
                    token0 + 2 * i + (0 if ot == 'CE' else 1)]
        legs.append(row)
    return {'snapshot_id': snapshot_id, 'session_date': session_date, 'poll_ms': poll_ms,
            'saved_now_ms': poll_ms if saved_now_ms is None else saved_now_ms,
            'db_arrival_ms': poll_ms + 4000, 'expiry': expiry, 'atm': float(strikes[len(strikes) // 2]),
            'spot': forward - 10.0, 'legs': legs}


def snaps_series(*, n=6, step_ms=1800000, start=None, iv_scale=100.0, session_date=SESSION, expiry=EXPIRY,
                 forward0=53500.0, iv0=0.19, drift=8.0, div=0.0005, sid0=1, token0=TOKEN0):
    """A session's worth of snapshots on a 30-minute grid with a moving forward and IV."""
    t0 = start if start is not None else ist_ms(2026, 6, 3, 9, 45)
    out = []
    for i in range(n):
        out.append(leg.normalize_snapshot(chain_row(
            poll_ms=t0 + i * step_ms, session_date=session_date, expiry=expiry, token0=token0,
            forward=forward0 + drift * i, iv=iv0 + div * i, snapshot_id=sid0 + i, iv_scale=iv_scale)))
    return out


def _panel_verdict(iv_scale):
    v = leg.iv_unit_verdict(snaps_series(n=8, iv_scale=iv_scale), calendar=C)
    assert v['status'] == 'VERIFIED', v
    return v


_PANEL = {}


def verified(snaps, iv_scale=100.0):
    """The IV-unit verdict is a PANEL-level determination: the harness settles the stored unit once for the whole
    source and reuses it, which is why `observations` takes a verdict rather than deriving one per snapshot. Short
    fixtures here deliberately fall below IV_UNIT_MIN_SAMPLES, so they reuse a verdict determined from a sufficient
    series of the same generator. Tests that are *about* the verdict call iv_unit_verdict directly instead."""
    v = leg.iv_unit_verdict(snaps, calendar=C)
    if v['status'] == 'VERIFIED':
        return v
    assert v['reason'].startswith('IV_UNIT_SAMPLES_BELOW_MIN'), v
    return _PANEL.setdefault(iv_scale, _panel_verdict(iv_scale))


# --------------------------------------------------------------------------------------------------- IV units
class IvUnits(unittest.TestCase):
    def test_percent_storage_is_determined_not_assumed(self):
        v = verified(snaps_series(iv_scale=100.0))
        self.assertEqual((v['unit'], v['scale_to_decimal']), ('PERCENT', 0.01))
        self.assertAlmostEqual(v['median_ratio'], 100.0, delta=1.0)
        self.assertEqual(v['agreement']['PERCENT'], 1.0)
        self.assertEqual(v['agreement']['DECIMAL'], 0.0)
        self.assertEqual(v['skipped'], {'solver_refused': 0, 'tau_refused': 0, 'vendor_iv_absent': 0})
        self.assertIn('SAME_FORWARD_TAU_DF', v['method'])

    def test_decimal_storage_is_determined_the_other_way(self):
        v = verified(snaps_series(iv_scale=1.0))
        self.assertEqual((v['unit'], v['scale_to_decimal']), ('DECIMAL', 1.0))
        self.assertAlmostEqual(v['median_ratio'], 1.0, delta=0.05)
        self.assertEqual(v['agreement']['DECIMAL'], 1.0)
        self.assertEqual(v['agreement']['PERCENT'], 0.0)

    def test_unit_the_scan_cannot_place_stays_unverified_and_yields_no_observations(self):
        # stored iv is 7x the true IV: neither 1 nor 100, so no candidate scale reaches the agreement floor.
        snaps = snaps_series(iv_scale=7.0)
        v = leg.iv_unit_verdict(snaps, calendar=C)
        self.assertEqual(v['status'], 'UNVERIFIED')
        self.assertIsNone(v['scale_to_decimal'])
        self.assertEqual(v['reason'], 'IV_UNIT_AMBIGUOUS_NO_SCALE_REACHED_MIN_AGREEMENT')
        with self.assertRaises(leg.LegacyEvidenceError) as cm:
            leg.observations(snaps, iv_verdict=v)
        self.assertIn('IV_UNIT_UNVERIFIED', str(cm.exception))

    def test_too_few_samples_is_unverified_rather_than_a_guess(self):
        v = leg.iv_unit_verdict(snaps_series(n=1), calendar=C)
        self.assertEqual(v['status'], 'UNVERIFIED')
        self.assertLess(v['n_samples'], leg.IV_UNIT_MIN_SAMPLES)
        self.assertTrue(v['reason'].startswith('IV_UNIT_SAMPLES_BELOW_MIN'))

    def test_no_verdict_at_all_is_refused(self):
        with self.assertRaises(leg.LegacyEvidenceError):
            leg.observations(snaps_series(), iv_verdict=None)


# ------------------------------------------------------------------------------------- exact-contract identity
class ContractIdentity(unittest.TestCase):
    def test_same_strike_and_type_with_two_different_keys_is_a_counted_conflict(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        dup = list(row['legs'][2])
        dup[4] = row['legs'][2][4] + 10000          # same strike/type, different CE token
        row['legs'] = row['legs'] + [dup]
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'OK')
        self.assertEqual(s['diagnostics']['leg_key_conflict'], 1)
        keys = [l['instrument_key'] for l in s['legs'] if l['strike'] == 53500.0 and l['option_type'] == 'CE']
        self.assertEqual(keys, [leg.KEY_PREFIX + str(row['legs'][2][4])])   # first identity wins, clash dropped

    def test_a_repeated_identical_identity_is_not_a_conflict(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'] = row['legs'] + [list(row['legs'][2])]
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_key_conflict'], 0)

    def test_missing_and_non_numeric_keys_are_dropped_not_synthesised(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'][0][4] = None
        row['legs'][1][4] = 'NSE_FO|not-a-token'
        row['legs'][3][8] = '   '
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_missing_key'], 3)
        self.assertEqual(s['diagnostics']['legs_out'], s['diagnostics']['legs_in'] - 3)

    def test_prefixed_and_bare_tokens_normalise_to_the_same_identity(self):
        a = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        b = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        for l in b['legs']:
            l[4], l[8] = leg.KEY_PREFIX + str(l[4]), leg.KEY_PREFIX + str(l[8])
        self.assertEqual([l['instrument_key'] for l in leg.normalize_snapshot(a)['legs']],
                         [l['instrument_key'] for l in leg.normalize_snapshot(b)['legs']])

    def test_one_instrument_key_carrying_two_expiries_is_refused_by_the_engine(self):
        snaps = snaps_series(n=6)
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        obs[3]['expiry'] = '2026-07-28'
        with self.assertRaises(fc.EvidenceError) as cm:
            se.m2_pairs_from_observations(obs, horizon_name='60m', calendar=C)
        self.assertEqual(str(cm.exception), 'M2_OBS_EXPIRY_IDENTITY_CONFLICT')


# ---------------------------------------------------------------------------- missing / stale / repeated marks
class QuoteQuality(unittest.TestCase):
    def test_missing_and_zero_filled_quotes_are_dropped_and_counted(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'][0][1] = None            # CE bid absent
        row['legs'][1][2] = 0.0             # CE ask zero-filled
        row['legs'][2][5] = 0.0             # PE bid zero-filled
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_missing_quote'], 3)

    def test_crossed_and_locked_books_are_dropped_separately_from_missing(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'][0][1], row['legs'][0][2] = 100.0, 90.0      # crossed
        row['legs'][1][5], row['legs'][1][6] = 80.0, 80.0       # locked
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_crossed_or_locked'], 2)
        self.assertEqual(s['diagnostics']['leg_missing_quote'], 0)

    def test_non_positive_iv_is_dropped_and_never_floored(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'][0][3] = 0.0
        row['legs'][1][7] = -4.0
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_nonpositive_iv'], 2)
        self.assertTrue(all(l['iv_raw'] > 0 for l in s['legs']))

    def test_repeated_marks_are_reported_not_dropped(self):
        t0 = ist_ms(2026, 6, 3, 9, 45)
        first = chain_row(poll_ms=t0, snapshot_id=1)
        # A true repeated mark is the SAME stored quote carried forward to a later poll, so the legs are copied
        # verbatim rather than re-priced (re-pricing at the later tau would move every mid slightly).
        later = dict(first, poll_ms=t0 + 1800000, saved_now_ms=t0 + 1800000,
                     db_arrival_ms=t0 + 1800000 + 4000, snapshot_id=2,
                     legs=[list(l) for l in first['legs']])
        snaps = [leg.normalize_snapshot(first), leg.normalize_snapshot(later)]
        obs, diag = leg.observations(snaps, iv_verdict=verified(snaps))
        rep = diag['repeated_marks']
        self.assertEqual(rep['identical_bid_ask_iv'], rep['consecutive_pairs'])
        self.assertEqual(rep['share'], 1.0)
        self.assertEqual(rep['policy'], 'REPORTED_NOT_DROPPED_INDISTINGUISHABLE_ON_DEVICE_POLL_CLOCK')
        self.assertEqual(len(obs), sum(s['diagnostics']['legs_out'] for s in snaps))   # nothing removed

    def test_a_moving_series_reports_no_repeated_marks(self):
        snaps = snaps_series()
        _, diag = leg.observations(snaps, iv_verdict=verified(snaps))
        self.assertEqual(diag['repeated_marks']['identical_bid_ask_iv'], 0)

    def test_degraded_capture_with_empty_expiry_is_refused_whole(self):
        s = leg.normalize_snapshot({'snapshot_id': 9, 'session_date': SESSION,
                                    'poll_ms': ist_ms(2026, 6, 3, 10, 15), 'saved_now_ms': ist_ms(2026, 6, 3, 10, 15),
                                    'expiry': '', 'atm': 0.0, 'spot': 53500.0, 'legs': None})
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('CHAIN_EXPIRY_MISSING', s['reasons'])
        self.assertEqual(s['legs'], [])

    def test_empty_strike_map_is_refused_as_strikes_empty(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'] = []
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('STRIKES_EMPTY', s['reasons'])

    def test_refused_snapshots_are_tallied_and_excluded_from_observations(self):
        good = snaps_series(n=6)
        bad = leg.normalize_snapshot({'snapshot_id': 99, 'session_date': SESSION,
                                      'poll_ms': ist_ms(2026, 6, 3, 14, 45),
                                      'saved_now_ms': ist_ms(2026, 6, 3, 14, 45),
                                      'expiry': '', 'atm': 0.0, 'spot': 1.0, 'legs': None})
        obs, diag = leg.observations(good + [bad], iv_verdict=verified(good))
        self.assertEqual(diag['snapshots_in'], 7)
        self.assertEqual(diag['snapshots_ok'], 6)
        self.assertEqual(diag['snapshot_refusals'], {'CHAIN_EXPIRY_MISSING': 1})
        self.assertTrue(all(o['snapshot_id'] != 99 for o in obs))


# --------------------------------------------------------------------------------------------------- clocks
class Clocks(unittest.TestCase):
    def test_the_four_clocks_this_source_lacks_are_named_not_substituted(self):
        s = leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15)))
        self.assertEqual(set(s['absent_clocks']),
                         {'exchange_quote_ts_ms', 'feed_server_ts_ms', 'last_trade_ts_ms', 'http_receipt_ms'})
        for reason in s['absent_clocks'].values():
            self.assertTrue(reason and reason.isupper())

    def test_device_clock_disagreement_is_reported_and_refuses_under_strict(self):
        t = ist_ms(2026, 6, 3, 10, 15)
        row = chain_row(poll_ms=t, saved_now_ms=t - 120000)
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertTrue(any(r.startswith('DEVICE_CLOCK_DISAGREEMENT') for r in s['reasons']))
        self.assertEqual(s['poll_vs_saved_now_ms_delta'], 120000)
        self.assertEqual(leg.normalize_snapshot(row, strict=False)['status'], 'OK')   # still usable if declared

    def test_a_sub_minute_device_clock_delta_is_recorded_without_refusing(self):
        t = ist_ms(2026, 6, 3, 10, 15)
        s = leg.normalize_snapshot(chain_row(poll_ms=t, saved_now_ms=t - 400))
        self.assertEqual(s['status'], 'OK')
        self.assertEqual(s['poll_vs_saved_now_ms_delta'], 400)

    def test_db_arrival_is_kept_only_as_a_lag_diagnostic(self):
        t = ist_ms(2026, 6, 3, 10, 15)
        s = leg.normalize_snapshot(chain_row(poll_ms=t))
        self.assertEqual(s['db_arrival_lag_ms'], 4000)
        self.assertEqual(s['t_ms'], t)        # availability is the device poll clock, never DB arrival
        snaps = [s]
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        self.assertTrue(all(o['t_ms'] == t for o in obs))
        self.assertTrue(all('db_arrival_ms' not in o for o in obs))   # the lag never leaks into the schema

    def test_a_poll_outside_its_own_session_date_is_flagged(self):
        s = leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 4, 10, 15), session_date=SESSION))
        self.assertIn('POLL_CLOCK_NOT_IN_SESSION_DATE', s['reasons'])
        self.assertEqual(s['status'], 'REFUSED')

    def test_a_missing_poll_clock_is_refused_before_anything_else(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['poll_ms'] = None
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['reasons'], ['POLL_CLOCK_INVALID'])

    def test_every_observation_is_stamped_as_not_execution_evidence(self):
        snaps = snaps_series()
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        self.assertTrue(obs)
        for o in obs:
            self.assertIs(o['execution_evidence'], False)
            self.assertEqual(o['clock_basis'], 'DEVICE_POLL_CLOCK_RESEARCH_PROXY')
            self.assertEqual(o['source'], leg.SOURCE_ID)

    def test_paper_admission_still_refuses_this_source(self):
        self.assertIs(leg.EXECUTION_EVIDENCE, False)
        self.assertNotEqual(leg.CLOCK_BASIS, ms.QUOTE_BASIS_EXEC)


# -------------------------------------------------------------------------------------------------- forward
class ParityForward(unittest.TestCase):
    def test_forward_recovers_the_generating_forward(self):
        s = leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15), forward=53512.5))
        self.assertAlmostEqual(s['forward'], 53512.5, delta=1.0)
        self.assertEqual(s['forward_detail']['forward_source'], leg.FORWARD_SOURCE)
        self.assertEqual(s['forward_detail']['discount_df'], 1.0)
        self.assertEqual(len(s['forward_detail']['parity_strikes']), leg.PARITY_MIN_STRIKES)

    def test_fewer_than_three_two_sided_strikes_refuses_rather_than_extrapolating(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15), strikes=(53400, 53500, 53600))
        row['legs'][0][5] = None            # kill one PE -> only 2 two-sided strikes remain
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('NO_PARITY_FORWARD', s['reasons'])
        self.assertIsNone(leg.parity_forward(s['legs']))


# ------------------------------------------------------------------------------------------- expiry regime
class ExpiryRegime(unittest.TestCase):
    def test_the_three_legacy_monthly_series_are_monthly(self):
        for e in ('2026-06-30', '2026-07-28', '2026-08-25'):
            self.assertEqual(leg.expiry_regime_of(e), 'MONTHLY')

    def test_a_mid_month_expiry_is_not_labelled_monthly(self):
        self.assertIsNone(leg.expiry_regime_of('2026-06-09'))
        s = leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15), expiry='2026-06-09'))
        self.assertEqual(s['status'], 'REFUSED')
        self.assertTrue(any(r.startswith('EXPIRY_NOT_MONTHLY_SERIES') for r in s['reasons']))

    def test_a_session_after_its_expiry_is_refused(self):
        # Built by hand: a post-expiry poll cannot be Black-76 priced at all (tau_years refuses AT_OR_AFTER_EXPIRY),
        # so the row carries the legs it would have had and the adapter must still refuse on DTE alone.
        t = ist_ms(2026, 7, 1, 10, 15)
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row.update(poll_ms=t, saved_now_ms=t, db_arrival_ms=t + 4000,
                   session_date='2026-07-01', expiry='2026-06-30')
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('SESSION_AFTER_EXPIRY', s['reasons'])
        self.assertEqual(s['dte_days'], -1)
        self.assertEqual(s['legs'], [])          # refused before any leg is admitted

    def test_dte_is_calendar_days_to_the_chain_expiry(self):
        s = leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15)))
        self.assertEqual(s['dte_days'], 27)


# ------------------------------------------------------------------- schema parity with the raw-capture producer
RAW_ENGINE_KEYS = ('instrument_key', 'expiry', 'session_date', 't_ms', 'forward', 'iv', 'strike',
                   'option_type', 'expiry_regime', 'iv_unit')


class SchemaParity(unittest.TestCase):
    def test_legacy_observations_carry_every_engine_consumed_key(self):
        snaps = snaps_series()
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        for o in obs:
            for k in RAW_ENGINE_KEYS:
                self.assertIn(k, o)
                self.assertIsNotNone(o[k])
            self.assertEqual(o['iv_unit'], 'DECIMAL_ANNUALIZED')
            self.assertEqual(o['expiry_regime'], 'MONTHLY')
            self.assertGreater(o['iv'], 0.0)
            self.assertLess(o['iv'], 2.0)                 # decimal annualised, not percent
            # F2: `iv` is the engine-convention re-solve, NOT the scaled vendor value. These synthetic legs are
            # generated at exactly that convention, so here the two agree; the vendor value is kept alongside.
            self.assertEqual(o['iv_basis'], leg.IV_BASIS_RESOLVED)
            self.assertAlmostEqual(o['iv_vendor_decimal'], o['iv_raw'] * 0.01, places=12)
            self.assertAlmostEqual(o['iv'], o['iv_vendor_decimal'], places=4)

    def test_provenance_keys_are_additive_and_do_not_disturb_pairing(self):
        snaps = snaps_series()
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        bare = [{k: o[k] for k in RAW_ENGINE_KEYS} for o in obs]
        a = se.m2_pairs_from_observations(obs, horizon_name='60m', calendar=C)
        b = se.m2_pairs_from_observations(bare, horizon_name='60m', calendar=C)
        self.assertTrue(a)
        self.assertEqual(len(a), len(b))
        for x, y in zip(a, b):
            for f in ('instrument_key', 't0_ms', 't1_ms', 'r', 'div', 'iv0', 'iv1',
                      'label_available_ms', 'expiry', 'expiry_regime'):
                self.assertEqual(x[f], y[f])

    def test_legacy_and_raw_shaped_rows_pair_side_by_side_in_one_call(self):
        """Both producers emit the same schema, so one mixed observation list must pair per contract without the
        engine being told which producer a row came from. Distinct instrument keys keep them separable."""
        snaps = snaps_series()
        legacy, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        raw = []
        for o in legacy:
            r = {k: o[k] for k in RAW_ENGINE_KEYS}
            r['instrument_key'] = o['instrument_key'] + '9'      # a different contract, same shape
            raw.append(r)
        mixed = se.m2_pairs_from_observations(legacy + raw, horizon_name='60m', calendar=C)
        only_legacy = se.m2_pairs_from_observations(legacy, horizon_name='60m', calendar=C)
        self.assertEqual(len(mixed), 2 * len(only_legacy))
        self.assertEqual({p['expiry'] for p in mixed}, {EXPIRY})


# ------------------------------------------------------------------ pairing, label availability, causal cutoff
class PairingAndCausality(unittest.TestCase):
    def pairs(self, horizon='60m', **kw):
        snaps = snaps_series(**kw)
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        return obs, se.m2_pairs_from_observations(obs, horizon_name=horizon, calendar=C)

    def test_same_day_pairs_are_exactly_one_horizon_apart_on_the_same_contract(self):
        _, pairs = self.pairs('60m')
        self.assertTrue(pairs)
        for p in pairs:
            self.assertEqual(p['t1_ms'] - p['t0_ms'], 3600000)
            self.assertEqual(p['session_date'], p['t1_session_date'])
            self.assertEqual(p['horizon']['name'], '60m')

    def test_div_is_the_contracts_own_iv_change_and_r_its_own_forward_return(self):
        obs, pairs = self.pairs('60m')
        at = {(o['instrument_key'], o['t_ms']): o for o in obs}
        for p in pairs:
            a, b = at[(p['instrument_key'], p['t0_ms'])], at[(p['instrument_key'], p['t1_ms'])]
            self.assertAlmostEqual(p['div'], b['iv'] - a['iv'], places=12)
            self.assertAlmostEqual(p['r'], math.log(b['forward'] / a['forward']), places=12)
            self.assertAlmostEqual(p['iv0'], a['iv'], places=12)

    def test_label_available_ms_is_the_exit_observation_time_and_the_only_such_field(self):
        _, pairs = self.pairs('60m')
        for p in pairs:
            self.assertEqual(p['label_available_ms'], p['t1_ms'])
            self.assertNotIn('label_matured_ms', p)

    def test_a_second_label_field_is_refused_outright(self):
        _, pairs = self.pairs('60m')
        p = dict(pairs[0], label_matured_ms=pairs[0]['t1_ms'])
        with self.assertRaises(fc.EvidenceError) as cm:
            se.fit_m2_cross_expiry([p], cutoff_ms=p['t1_ms'] + 1, session_date='2026-06-05',
                                   horizon_name='60m', expiry=EXPIRY, expiry_regime='MONTHLY')
        self.assertEqual(str(cm.exception), 'M2X_LABEL_FIELD_AMBIGUOUS')

    def test_a_label_not_yet_available_at_the_cutoff_is_excluded(self):
        _, pairs = self.pairs('60m')
        latest = max(p['label_available_ms'] for p in pairs)
        early = se.fit_m2_cross_expiry(pairs, cutoff_ms=min(p['label_available_ms'] for p in pairs),
                                       session_date='2026-06-05', horizon_name='60m',
                                       expiry=EXPIRY, expiry_regime='MONTHLY', min_pairs=1, min_sessions=1)
        full = se.fit_m2_cross_expiry(pairs, cutoff_ms=latest + 1, session_date='2026-06-05', horizon_name='60m',
                                      expiry=EXPIRY, expiry_regime='MONTHLY', min_pairs=1, min_sessions=1)
        self.assertLess(early.get('n_pairs', 0), full['n_pairs'])

    def test_the_target_session_itself_never_contributes_its_own_evidence(self):
        _, pairs = self.pairs('60m')
        art = se.fit_m2_cross_expiry(pairs, cutoff_ms=max(p['label_available_ms'] for p in pairs) + 1,
                                     session_date=SESSION, horizon_name='60m', expiry=EXPIRY,
                                     expiry_regime='MONTHLY', min_pairs=1, min_sessions=1)
        self.assertNotEqual(art.get('status'), 'OK')      # all evidence is same-session, so nothing is usable

    def fit(self, pairs, **kw):
        kw.setdefault('min_pairs', 1)
        kw.setdefault('min_sessions', 1)
        return se.fit_m2_cross_expiry(pairs, cutoff_ms=max(p['label_available_ms'] for p in pairs) + 1,
                                      session_date='2026-06-05', horizon_name='60m', expiry=EXPIRY,
                                      expiry_regime='MONTHLY', **kw)

    def test_legacy_evidence_must_declare_its_weaker_clock_not_inherit_http_receipt(self):
        _, pairs = self.pairs('60m')
        default = self.fit(pairs)
        self.assertEqual(default['evidence_time_basis'], se.M2X_EVIDENCE_TIME_BASIS_DEFAULT)
        declared = self.fit(pairs, evidence_time_basis=leg.CLOCK_BASIS)
        self.assertEqual(declared['evidence_time_basis'], 'DEVICE_POLL_CLOCK_RESEARCH_PROXY')
        # Same evidence, different declared availability clock -> a different sealed artifact, never a silent relabel.
        self.assertNotEqual(declared['artifact_id'], default['artifact_id'])
        self.assertEqual(declared['draws'], default['draws'])

    def test_an_unset_evidence_time_basis_is_refused_rather_than_defaulted(self):
        _, pairs = self.pairs('60m')
        for bad in ('', None, 0):
            with self.assertRaises(fc.EvidenceError) as cm:
                self.fit(pairs, evidence_time_basis=bad)
            self.assertEqual(str(cm.exception), 'M2X_EVIDENCE_TIME_BASIS_UNSET')

    def test_mixed_expiry_regimes_in_one_fit_are_refused(self):
        _, pairs = self.pairs('60m')
        bad = [dict(p) for p in pairs]
        bad[0]['expiry_regime'] = 'WEEKLY'
        with self.assertRaises(fc.EvidenceError) as cm:
            se.fit_m2_cross_expiry(bad, cutoff_ms=max(p['t1_ms'] for p in pairs) + 1,
                                   session_date='2026-06-05', horizon_name='60m',
                                   expiry=EXPIRY, expiry_regime='MONTHLY', min_pairs=1, min_sessions=1)
        self.assertEqual(str(cm.exception), 'M2X_EXPIRY_REGIME_MIXED')

    def test_next_session_needs_an_observation_at_the_exit_time(self):
        """The real panel loses 2026-05-29 and 2026-06-01 next-session pairs because the following session's nearest
        poll to 09:45 IST is 169 s / 1326 s away. That is a property of the recorded data, reproduced here."""
        d1 = snaps_series(n=4, session_date='2026-06-03', start=ist_ms(2026, 6, 3, 9, 45), sid0=1)
        near = snaps_series(n=1, session_date='2026-06-04', start=ist_ms(2026, 6, 4, 9, 46), sid0=50)
        far = snaps_series(n=1, session_date='2026-06-04', start=ist_ms(2026, 6, 4, 10, 15), sid0=60)
        for tail, expect in ((near, True), (far, False)):
            snaps = d1 + tail
            obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
            pairs = se.m2_pairs_from_observations(obs, horizon_name='next_session', calendar=C)
            self.assertEqual(bool(pairs), expect)
            for p in pairs:
                self.assertEqual(p['t1_session_date'], '2026-06-04')
                self.assertEqual(p['session_date'], '2026-06-03')


# ------------------------------------------------------------------------------------- declared DTE conditioning
class DteConditioning(unittest.TestCase):
    def obs(self):
        out = []
        for sd, start in (('2026-06-03', ist_ms(2026, 6, 3, 9, 45)), ('2026-06-05', ist_ms(2026, 6, 5, 9, 45))):
            snaps = snaps_series(n=3, session_date=sd, start=start)
            o, _ = leg.observations(snaps, iv_verdict=verified(snaps))
            out += o
        return out

    def test_the_window_narrows_support_and_records_what_it_kept(self):
        obs = self.obs()
        keep, rec = leg.dte_window_filter(obs, target_dte=27, half_width=0)
        self.assertEqual(rec['dte_window'], [27, 27])
        self.assertEqual(rec['sessions_kept'], ['2026-06-03'])
        self.assertTrue(all(o['dte_days'] == 27 for o in keep))
        self.assertLess(rec['obs_kept'], rec['obs_in'])
        self.assertEqual(rec['basis'], 'CALENDAR_DTE_ABS_WINDOW_v1')

    def test_a_wide_window_keeps_both_sessions_without_widening_any_model_bound(self):
        obs = self.obs()
        keep, rec = leg.dte_window_filter(obs, target_dte=26, half_width=2)
        self.assertEqual(rec['sessions_kept'], ['2026-06-03', '2026-06-05'])
        self.assertEqual(rec['obs_kept'], len(obs))
        self.assertEqual(rec['expiries_kept'], [EXPIRY])
        self.assertEqual(len(keep), len(obs))

    def test_invalid_window_arguments_are_refused_not_coerced(self):
        obs = self.obs()
        for kw in ({'target_dte': -1, 'half_width': 2}, {'target_dte': 25, 'half_width': -1},
                   {'target_dte': 25.0, 'half_width': 2}, {'target_dte': True, 'half_width': 2}):
            with self.assertRaises(leg.LegacyEvidenceError):
                leg.dte_window_filter(obs, **kw)


# ------------------------------------------------------------------------------------------------- coverage
class Coverage(unittest.TestCase):
    def test_coverage_is_reported_per_expiry_series(self):
        snaps = snaps_series(n=4)
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        cov = leg.coverage(obs)
        self.assertEqual(cov['source'], leg.SOURCE_ID)
        self.assertEqual(cov['clock_basis'], leg.CLOCK_BASIS)
        e = cov['by_expiry'][EXPIRY]
        self.assertEqual(e['n_sessions'], 1)
        self.assertEqual(e['sessions'], [SESSION])
        self.assertEqual(e['dte_days'], [27, 27])
        self.assertEqual(e['n_contracts'], 10)
        lo, hi = e['log_moneyness']
        self.assertLess(lo, 0.0)
        self.assertGreater(hi, 0.0)
        self.assertEqual(cov['n_obs'], len(obs))

    def test_coverage_separates_two_expiry_series(self):
        a = snaps_series(n=3, session_date='2026-06-03', start=ist_ms(2026, 6, 3, 9, 45))
        b = snaps_series(n=3, session_date='2026-07-02', start=ist_ms(2026, 7, 2, 9, 45),
                         expiry='2026-07-28', sid0=40, token0=61880)
        snaps = a + b
        obs, _ = leg.observations(snaps, iv_verdict=verified(snaps))
        self.assertEqual(sorted(leg.coverage(obs)['by_expiry']), ['2026-06-30', '2026-07-28'])


# ================================================================= Gemini review F1-F11 regressions (2026-12-06)
class F2ResolvedTradingTimeIv(unittest.TestCase):
    """`iv` must be the engine-convention re-solve, with the vendor value retained and refusals counted."""

    def test_vendor_iv_on_a_different_convention_does_not_reach_the_schema(self):
        # Build legs whose mids are Black-76 at iv=0.19 but whose STORED iv is 1.5x that, i.e. a vendor using a
        # different clock/rate. The verdict still places the unit (percent), but `iv` must follow the re-solve.
        snaps = [leg.normalize_snapshot(chain_row(poll_ms=ist_ms(2026, 6, 3, 9, 45) + i * 1800000,
                                                 snapshot_id=i, iv=0.19, iv_scale=150.0), calendar=C)
                 for i in range(8)]
        v = leg.iv_unit_verdict(snaps, calendar=C)
        self.assertEqual(v['status'], 'UNVERIFIED')       # 1.5x is neither 1 nor 100 -> no scale is placed
        # With a genuine percent store, the verdict passes and the re-solve is what is emitted.
        snaps = snaps_series(n=8, iv_scale=100.0)
        v = verified(snaps)
        res, dres = leg.observations(snaps, iv_verdict=v, calendar=C, iv_basis=leg.IV_BASIS_RESOLVED)
        ven, dven = leg.observations(snaps, iv_verdict=v, calendar=C, iv_basis=leg.IV_BASIS_VENDOR)
        self.assertEqual(dres['iv_basis'], leg.IV_BASIS_RESOLVED)
        self.assertEqual(dven['iv_basis'], leg.IV_BASIS_VENDOR)
        self.assertEqual(len(res), len(ven))
        for a, b in zip(res, ven):
            self.assertEqual(a['iv_raw'], b['iv_raw'])            # same provenance either way
            self.assertAlmostEqual(b['iv'], b['iv_vendor_decimal'], places=12)

    def test_solver_and_tau_refusals_are_counted_and_the_leg_is_dropped(self):
        snaps = snaps_series(n=8)
        v = verified(snaps)
        # A mid above the Black-76 upper bound cannot be inverted; solve_iv must refuse and the leg must vanish.
        snaps[0]['legs'][0]['mid'] = snaps[0]['forward'] * 10.0
        obs, diag = leg.observations(snaps, iv_verdict=v, calendar=C)
        self.assertEqual(diag['iv_solver_refused'], 1)
        self.assertTrue(diag['solver_refusal_reasons'])
        self.assertEqual(diag['obs_out'], sum(s['diagnostics']['legs_out'] for s in snaps) - 1)

    def test_vendor_over_resolved_ratio_is_reported_as_a_diagnostic(self):
        snaps = snaps_series(n=8)
        _, diag = leg.observations(snaps, iv_verdict=verified(snaps), calendar=C)
        r = diag['vendor_over_resolved_iv']
        self.assertEqual(r['n'], diag['obs_out'])
        self.assertAlmostEqual(r['median'], 1.0, delta=0.02)      # this generator IS on the engine convention
        self.assertIn('conventions agree', r['note'])

    def test_an_unsupported_iv_basis_is_refused(self):
        snaps = snaps_series(n=8)
        with self.assertRaises(leg.LegacyEvidenceError) as cm:
            leg.observations(snaps, iv_verdict=verified(snaps), calendar=C, iv_basis='SOMETHING_ELSE')
        self.assertIn('IV_BASIS_UNSUPPORTED', str(cm.exception))


class MissingVendorIv(unittest.TestCase):
    """Production ml_option_chain_snapshots has NO vendor iv for 2026-08-15..2026-11-26 (100% null) and a full one from 2026-11-27. The engine's
    IV is re-solved from the executable mid, so an absent vendor value must neither discard a valid quote nor be invented."""

    @staticmethod
    def _null_iv(row):
        for lg in row['legs']:
            lg[3] = None
            lg[7] = None
        return row

    def test_a_null_vendor_iv_keeps_the_leg_counts_it_and_resolves_iv_from_the_mid(self):
        row = self._null_iv(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15), iv=0.19))
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['status'], 'OK')
        self.assertEqual(s['diagnostics']['leg_vendor_iv_missing'], 10)
        self.assertEqual(s['diagnostics']['leg_nonpositive_iv'], 0)
        self.assertEqual(s['diagnostics']['legs_out'], 10)
        self.assertTrue(all(l['iv_raw'] is None for l in s['legs']))
        obs, diag = leg.observations([s], iv_verdict=_panel_verdict(100.0))
        self.assertEqual(len(obs), 10)
        self.assertEqual(diag['iv_vendor_missing'], 10)
        for o in obs:
            self.assertIsNone(o['iv_raw']); self.assertIsNone(o['iv_vendor_decimal'])
            self.assertAlmostEqual(o['iv'], 0.19, delta=0.002)            # the re-solve recovers the IV the mids were generated from
            self.assertEqual(o['iv_basis'], leg.IV_BASIS_RESOLVED)

    def test_the_resolved_iv_is_identical_with_or_without_the_vendor_value(self):
        t = ist_ms(2026, 6, 3, 10, 15)
        with_v = leg.normalize_snapshot(chain_row(poll_ms=t))
        without = leg.normalize_snapshot(self._null_iv(chain_row(poll_ms=t)))
        v = _panel_verdict(100.0)
        a, _ = leg.observations([with_v], iv_verdict=v)
        b, _ = leg.observations([without], iv_verdict=v)
        self.assertEqual([x['iv'] for x in a], [x['iv'] for x in b])

    def test_a_present_but_nonpositive_vendor_iv_is_still_dropped(self):
        row = self._null_iv(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15)))
        row['legs'][0][3] = 0.0
        s = leg.normalize_snapshot(row)
        self.assertEqual(s['diagnostics']['leg_nonpositive_iv'], 1)
        self.assertEqual(s['diagnostics']['leg_vendor_iv_missing'], 9)

    def test_the_unit_verdict_uses_only_legs_that_carry_a_vendor_value_and_is_never_guessed(self):
        mixed = snaps_series(n=8, iv_scale=100.0) + [leg.normalize_snapshot(self._null_iv(chain_row(
            poll_ms=ist_ms(2026, 6, 4, 10, 15) + i * 1800000, session_date='2026-06-04', snapshot_id=100 + i))) for i in range(8)]
        v = leg.iv_unit_verdict(mixed, calendar=C)
        self.assertEqual(v['status'], 'VERIFIED')
        self.assertEqual(v['skipped']['vendor_iv_absent'], 80)
        allnull = [leg.normalize_snapshot(self._null_iv(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15) + i * 1800000, snapshot_id=i))) for i in range(8)]
        u = leg.iv_unit_verdict(allnull, calendar=C)
        self.assertEqual(u['status'], 'UNVERIFIED')                      # a window with NO vendor value cannot settle the unit
        self.assertTrue(u['reason'].startswith('IV_UNIT_SAMPLES_BELOW_MIN'))
        with self.assertRaises(leg.LegacyEvidenceError):
            leg.observations(allnull, iv_verdict=u)

    def test_the_diagnostic_vendor_basis_drops_a_leg_with_no_vendor_value(self):
        s = leg.normalize_snapshot(self._null_iv(chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))))
        obs, diag = leg.observations([s], iv_verdict=_panel_verdict(100.0), iv_basis=leg.IV_BASIS_VENDOR)
        self.assertEqual(obs, []); self.assertEqual(diag['iv_vendor_missing'], 10)


class F5InputValidation(unittest.TestCase):
    def test_only_a_positive_integral_token_becomes_an_identity(self):
        for bad in (True, False, -42, 0, 12345.9, '-42', '12345.9', '', '   ', None, [1, 2], {'a': 1}, object()):
            self.assertIsNone(leg._instrument_key(bad), repr(bad))
        for good, want in ((12345, 'NSE_FO|12345'), (12345.0, 'NSE_FO|12345'), ('75567', 'NSE_FO|75567'),
                           ('NSE_FO|75567', 'NSE_FO|75567'), ('  75567 ', 'NSE_FO|75567')):
            self.assertEqual(leg._instrument_key(good), want)

    def test_a_structured_token_is_dropped_without_raising(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['legs'][0][4] = [1, 2]
        row['legs'][1][8] = {'x': 1}
        s = leg.normalize_snapshot(row, calendar=C)         # must not raise TypeError
        self.assertEqual(s['diagnostics']['leg_missing_key'], 2)

    def test_an_impossible_expiry_date_is_refused_not_raised(self):
        row = chain_row(poll_ms=ist_ms(2026, 6, 3, 10, 15))
        row['expiry'] = '2026-99-99'
        s = leg.normalize_snapshot(row, calendar=C)         # must not raise ValueError
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('CHAIN_EXPIRY_UNPARSEABLE:2026-99-99', s['reasons'])

    def test_polls_outside_session_hours_are_refused(self):
        for hh, mm, expect in ((9, 45, None), (15, 30, None), (15, 40, 'POLL_OUTSIDE_SESSION_HOURS:15:40'),
                               (8, 55, 'POLL_OUTSIDE_SESSION_HOURS:08:55'),
                               (16, 30, 'POLL_OUTSIDE_SESSION_HOURS:16:30')):
            t = ist_ms(2026, 6, 3, hh, mm)
            s = leg.normalize_snapshot(chain_row(poll_ms=t, saved_now_ms=t), calendar=C)
            if expect is None:
                self.assertEqual(s['status'], 'OK', '%02d:%02d' % (hh, mm))
            else:
                self.assertEqual(s['status'], 'REFUSED')
                self.assertIn(expect, s['reasons'])

    def test_a_poll_on_a_non_trading_day_is_refused(self):
        t = ist_ms(2026, 6, 6, 10, 15)                      # Saturday
        s = leg.normalize_snapshot(chain_row(poll_ms=t, saved_now_ms=t, session_date='2026-06-06'), calendar=C)
        self.assertEqual(s['status'], 'REFUSED')
        self.assertIn('POLL_NOT_ON_TRADING_SESSION', s['reasons'])


class F10DatedExpiryCalendar(unittest.TestCase):
    def test_the_monthly_expiry_of_every_2026_month_comes_from_the_calendar(self):
        want = {1: 27, 2: 24, 3: 30, 4: 28, 5: 26, 6: 30, 7: 28, 8: 25, 9: 29, 10: 27, 11: 23, 12: 29}
        for m, day in want.items():
            self.assertEqual(leg.month_monthly_expiry(2026, m, calendar=C).day, day, 'month %d' % m)

    def test_the_holiday_shifted_november_monthly_is_recognised(self):
        # The fixed `last_day - day > 6` rule had this exactly backwards: it called 11-24 monthly and 11-23 not.
        self.assertEqual(leg.expiry_regime_of('2026-11-23', calendar=C), 'MONTHLY')
        self.assertIsNone(leg.expiry_regime_of('2026-11-24', calendar=C))

    def test_the_live_december_monthly_does_not_need_an_uncovered_year(self):
        # month_monthly_expiry(2026, 12) must not probe into 2027, or the live expiry becomes unverifiable.
        self.assertEqual(leg.expiry_regime_of('2026-12-29', calendar=C), 'MONTHLY')

    def test_the_three_legacy_monthlies_still_read_monthly_and_weeklies_do_not(self):
        for e in ('2026-06-30', '2026-07-28', '2026-08-25'):
            self.assertEqual(leg.expiry_regime_of(e, calendar=C), 'MONTHLY')
        for e in ('2026-06-09', '2026-06-23', '2026-08-24', '2026-08-18'):
            self.assertIsNone(leg.expiry_regime_of(e, calendar=C))

    def test_an_uncovered_year_fails_closed_rather_than_guessing(self):
        self.assertIsNone(leg.expiry_regime_of('2027-05-25', calendar=C))

    def test_a_malformed_expiry_is_none_not_an_exception(self):
        for bad in ('not-a-date', '', None, '2026-99-99', 12345):
            self.assertIsNone(leg.expiry_regime_of(bad, calendar=C))


class F11MaxSamples(unittest.TestCase):
    def test_max_samples_stops_scanning_snapshots_not_just_legs(self):
        snaps = snaps_series(n=8)
        v = leg.iv_unit_verdict(snaps, calendar=C, max_samples=12)
        self.assertEqual(v['n_samples'], 12)               # exactly the cap, from the first snapshots only


if __name__ == '__main__':
    unittest.main()
