"""Checkpoint 1 corrections (Vivek 14:50 IST, 5 Dec 2026; reproduced by Codex):
1. refusals enforced at the evaluate_arms() boundary, before any pricing or fee call;
2. fit_m1() rejects degenerate evidence with a specific EvidenceError instead of ZeroDivisionError;
3. supported_horizons() validates the entry against the exchange session calendar before planning any horizon."""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, '..'))
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

FIX = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1')
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=ms.IST))
C = cal.DEFAULT_CALENDAR


def at(y, mo, d, h, mi, s=0):
    return ms.ist_to_ms(datetime(y, mo, d, h, mi, s, tzinfo=ms.IST))


def state(**kw):
    caps = [ms.normalize_capture(c['meta'], c['body']) for c in json.load(open(os.path.join(FIX, 'captures_20261204.json')))]
    m = ms.option_master(caps, T0)
    k = next(k for k, v in m.items() if (v['expiry'], v['strike'], v['option_type']) == ('2026-12-29', 64500.0, 'CE'))
    st = ms.build_state(caps, instrument_key=k, cutoff_ms=T0, rate=0.0, rate_provenance='SYNTHETIC_ZERO_RATE', **kw)
    st.pop('_snapshot', None)
    return st


def flat_or_trending(days, n=25, step=1.0):
    rows = []
    for d in days:
        s0 = ms.ist_to_ms(datetime.fromisoformat(d + 'T09:15:00+05:30'))
        for i in range(n):
            rows.append({'session_date': d, 'slot_ms': s0 + i * 300000, 'spot': 64000.0 * step ** i})
    return rows


PRIOR5 = ['2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03']


class EvaluatorBoundary(unittest.TestCase):
    def setUp(self):
        self.ok = state()
        self.h = fc.supported_horizons(T0, '2026-12-29', C)['60m']
        self.fee_calls = []

    def fee(self, *a):
        self.fee_calls.append(a)
        return fees.one_side_fee(*a)

    def refused(self, st, h, pattern):
        with mock.patch.object(fc, 'solve_iv', side_effect=AssertionError('priced')) as iv, \
                mock.patch.object(fc, 'black76', side_effect=AssertionError('priced')) as b76:
            with self.assertRaisesRegex(fc.EvidenceError, pattern):
                fc.evaluate_arms(st, h, fee_fn=self.fee, calendar=C)
            self.assertEqual((iv.call_count, b76.call_count), (0, 0))
        self.assertEqual(self.fee_calls, [])

    def test_populated_refused_state_is_rejected_before_pricing_or_fees(self):
        # Codex reproduction: a REFUSED state whose quote/forward/lot fields are populated used to return M0a -228.47.
        bad = dict(self.ok, status='REFUSED', reasons=['QUOTE:TICK_UNITS_UNVERIFIED'])
        self.assertEqual(self.ok['status'], 'OK')
        self.refused(bad, self.h, r'^STATE_NOT_EVALUABLE:REFUSED$')

    def test_unknown_missing_or_inconsistent_states_are_rejected(self):
        no_status = {k: v for k, v in self.ok.items() if k != 'status'}
        self.refused(no_status, self.h, r'^STATE_NOT_EVALUABLE:UNKNOWN$')
        self.refused(dict(self.ok, status='MAYBE'), self.h, r'^STATE_NOT_EVALUABLE:MAYBE$')
        self.refused(dict(self.ok, reasons=['QUOTE:TICK_UNITS_UNVERIFIED']), self.h,
                     r'^STATE_NOT_EVALUABLE:REASONS_PRESENT:QUOTE:TICK_UNITS_UNVERIFIED$')
        research_basis = dict(self.ok, quote=dict(self.ok['quote'], quote_basis=ms.QUOTE_BASIS_RESEARCH))
        self.refused(research_basis, self.h, r'^STATE_NOT_EVALUABLE:QUOTE_BASIS_MISMATCH$')
        self.refused(None, self.h, r'^STATE_NOT_EVALUABLE:NOT_A_STATE$')

    def test_refused_or_unknown_horizon_is_rejected(self):
        h120 = fc.supported_horizons(T0, '2026-12-29', C)['120m']
        self.assertEqual(h120['status'], 'REFUSED')
        self.refused(self.ok, h120, r'^HORIZON_NOT_EVALUABLE:HORIZON_AFTER_CLOSE_GUARD$')
        self.refused(self.ok, dict(h120, t1_ms=T0 + 3600000), r'^HORIZON_NOT_EVALUABLE:HORIZON_AFTER_CLOSE_GUARD$')
        self.refused(self.ok, {'t1_ms': T0 + 3600000}, r'^HORIZON_NOT_EVALUABLE:UNKNOWN$')
        self.refused(self.ok, dict(self.h, t1_ms=T0), r'^HORIZON_NOT_EVALUABLE:EXIT_NOT_AFTER_ENTRY$')

    def test_ok_and_labelled_research_only_states_still_evaluate(self):
        ev = fc.evaluate_arms(self.ok, self.h, fee_fn=self.fee, calendar=C)
        self.assertEqual((ev['state_status'], round(ev['m0a']['net_rupees'], 2)), ('OK', -228.47))
        rs = state(use_research_quote=True)
        self.assertEqual((rs['status'], rs['quote']['quote_basis']), ('RESEARCH_ONLY', ms.QUOTE_BASIS_RESEARCH))
        ev2 = fc.evaluate_arms(rs, self.h, fee_fn=fees.one_side_fee, calendar=C)
        self.assertEqual((ev2['state_status'], ev2['authority']), ('RESEARCH_ONLY', 'RESEARCH_ONLY'))
        self.assertEqual(ms.admission_evidence(rs['quote'], T0, 30), (False, 'RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE'))


class DegenerateM1(unittest.TestCase):
    H = {'status': 'OK', 't1_ms': T0 + 3600000, 'trading_minutes': 60.0, 'crosses_close': False}

    def test_flat_history_raises_evidence_error_not_zero_division(self):
        flat = flat_or_trending(PRIOR5)                       # Codex reproduction: 5 sessions x 25 flat polls
        with self.assertRaisesRegex(fc.EvidenceError, r'^M1_DEGENERATE_REALIZED_VARIANCE:2026-11-27$'):
            fc.fit_m1(flat, cutoff_ms=T0, session_date='2026-12-04', horizon=self.H)

    def test_one_flat_session_among_valid_ones_is_rejected(self):
        rows = flat_or_trending(PRIOR5[:4], step=1.0005) + flat_or_trending(PRIOR5[4:])
        with self.assertRaisesRegex(fc.EvidenceError, r'^M1_DEGENERATE_REALIZED_VARIANCE:2026-12-03$'):
            fc.fit_m1(rows, cutoff_ms=T0, session_date='2026-12-04', horizon=self.H)

    def test_identical_standardized_returns_are_rejected(self):
        # constant growth per 5-min step: RV > 0 but every standardized return equals 1 -> zero dispersion
        trend = flat_or_trending(PRIOR5, step=1.0005)
        with self.assertRaisesRegex(fc.EvidenceError, r'^M1_DEGENERATE_STANDARDIZED_RETURNS$'):
            fc.fit_m1(trend, cutoff_ms=T0, session_date='2026-12-04', horizon=self.H)

    def test_m1_unavailable_keeps_valid_m0_rows(self):
        st = state()
        h = fc.supported_horizons(T0, '2026-12-29', C)['60m']
        try:
            m1 = fc.fit_m1(flat_or_trending(PRIOR5), cutoff_ms=T0, session_date='2026-12-04', horizon=h)
        except fc.EvidenceError:
            m1 = None
        ev = fc.evaluate_arms(st, h, fee_fn=fees.one_side_fee, m1=m1, calendar=C)
        self.assertNotIn('m1', ev)
        self.assertIn('net_rupees', ev['m0a']); self.assertIn('net_rupees', ev['m0b'])


class EntrySession(unittest.TestCase):
    def hz(self, t):
        return fc.supported_horizons(t, '2026-12-29', C)

    def test_pre_open_entry_on_a_session_day_plans_nothing(self):
        h = self.hz(at(2026, 12, 4, 8, 0))                    # Codex: used to accept 60m with 0 trading minutes
        self.assertEqual({k: v['status'] for k, v in h.items()}, {'60m': 'REFUSED', '120m': 'REFUSED', 'next_session': 'REFUSED'})
        self.assertTrue(all(v['reason'] == 'ENTRY_BEFORE_SESSION_OPEN' for v in h.values()))

    def test_weekend_and_holiday_entry_plans_nothing(self):
        for t in (at(2026, 12, 5, 10, 0), at(2026, 12, 25, 10, 0)):   # Sat 5 Dec (Codex), Christmas holiday
            h = self.hz(t)
            self.assertTrue(all(v == {'status': 'REFUSED', 'reason': 'ENTRY_NOT_A_SESSION_DAY'} for v in h.values()), h)

    def test_open_boundary(self):
        self.assertEqual(self.hz(at(2026, 12, 4, 9, 14, 59))['60m']['reason'], 'ENTRY_BEFORE_SESSION_OPEN')
        h = self.hz(at(2026, 12, 4, 9, 15, 0))
        self.assertEqual((h['60m']['status'], h['60m']['trading_minutes']), ('OK', 60.0))
        self.assertEqual((h['120m']['status'], h['120m']['trading_minutes']), ('OK', 120.0))
        self.assertEqual(h['next_session']['t1_ist'], '2026-12-07T09:45:00+05:30')

    def test_close_boundary_without_blanket_entry_cutoff(self):
        h = self.hz(at(2026, 12, 4, 14, 15, 0))               # exit 15:15 == close guard: allowed
        self.assertEqual(h['60m']['status'], 'OK')
        h = self.hz(at(2026, 12, 4, 15, 29, 59))              # in session: intraday exits infeasible, next_session OK
        self.assertEqual(h['60m'], {'status': 'REFUSED', 'reason': 'HORIZON_AFTER_CLOSE_GUARD'})
        self.assertEqual(h['next_session']['status'], 'OK')
        self.assertGreater(h['next_session']['trading_minutes'], 30.0)
        h = self.hz(at(2026, 12, 4, 15, 30, 0))
        # 15:30 on 2026-12-04: the 2026-12-29 contract still trades to 15:40 (R1) but the variance clock ends at 15:30
        self.assertTrue(all(v['reason'] == 'ENTRY_AFTER_CASH_CLOSE_VARIANCE_CLOCK_UNSUPPORTED' for v in h.values()))
        h = self.hz(at(2026, 12, 4, 15, 40, 0))
        self.assertTrue(all(v['reason'] == 'ENTRY_AFTER_DERIVATIVES_CLOSE' for v in h.values()))

    def test_pre_expiry_rule_and_2027_still_fail_closed(self):
        self.assertEqual(self.hz(at(2026, 12, 29, 14, 0))['next_session']['reason'], 'EXIT_NOT_BEFORE_EXPIRY')
        y27 = fc.supported_horizons(at(2027, 1, 4, 10, 0), '2027-01-25', C)
        self.assertTrue(all(v['reason'] == 'CALENDAR_UNAVAILABLE:CALENDAR_YEAR_NOT_COVERED' for v in y27.values()))


if __name__ == '__main__':
    unittest.main()
