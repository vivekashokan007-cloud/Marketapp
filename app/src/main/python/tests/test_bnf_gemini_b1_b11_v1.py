"""Gemini B1-B11 (governing blueprint Checkpoint 1, Vivek 16:16 IST 5 Dec 2026): direct regressions.
Each reproduced defect (repro at 9d2c36a3) is a passing assertion here. SYNTHETIC inputs over the step-1 REPLAY fixture.
B10 is Android-only (B553TeacherReportPublicationTest); B3 and the corrected parts of B2-B6 stay covered by
test_bnf_cp2_corrections_v1 (C1-C3), which are kept unchanged in intent."""
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import (C, REMAINING_BASIS, SYNTHETIC_BUDGETS, T0, T1, caps, fc, grid_states, key, ms,  # noqa: E402
                             spot_path, state, synthetic_artifact, synthetic_m2_pairs)
import bnf_action_selector_v1 as sel  # noqa: E402
import bnf_decision_plan_v1 as dp  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

DEC = '2026-12-29'
FEE = fees.one_side_fee
HZ = fc.supported_horizons(T0, DEC, C)
H60 = dict(HZ['60m'], name='60m')
HNEXT = dict(HZ['next_session'], name='next_session')
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC (same draws as the C2 tests)


def sset(draws=BULL, **kw):
    return se.scenario_set(synthetic_artifact(se, draws, **kw), cutoff_ms=T0, horizon=kw.pop('horizon_dict', H60))


def quotes_at(decision, t, mutate=None):
    out = {}
    for lg in decision['exit_contract']['legs']:
        st = state(lg['strike'], lg['option_type'], cutoff=t, keep_snapshot=True)
        q = dict(st['quote'], snapshot=dict(st['_snapshot']))
        out[lg['instrument_key']] = mutate(q) if mutate else q
    return out


def restamped(decision, now, mutate=None):
    """Fixture quotes at T0 re-stamped to `now` (SYNTHETIC fresh broker timestamps, as in Codex's R3 reproduction)."""
    from datetime import datetime as _dt, timedelta as _td
    dt = now - T0

    def shift(q):
        sn = dict(q['snapshot'])
        g = _dt.fromisoformat(sn['generation_ts']) + _td(milliseconds=dt)
        sn.update(generation_ts=g.isoformat(timespec='microseconds'),
                  generation_ts_raw=g.isoformat(timespec='milliseconds'),
                  request_start_ms=sn['request_start_ms'] + dt, receipt_ms=sn['receipt_ms'] + dt)
        q = dict(q, snapshot=sn)
        return mutate(q) if mutate else q
    return quotes_at(decision, T0, shift)


def with_book(q, **kv):
    return dict(q, **{k: v for k, v in kv.items() if k in ('bid', 'ask')}, snapshot=dict(q['snapshot'], **kv))


class _Store(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.selection = sel.select(grid_states(), {DEC: 64500}, {'60m': sset()}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS,
                                   calendar=C)
        cls.dec = dp.build_decision(cls.selection, cutoff_ms=T0, session_date='2026-12-04')

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='gem_b_')
        self.d = os.path.join(self.root, dp.STATE_DIR_NAME)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def admit(self, now=T0 + 1000, quotes=None, **kw):
        kw.setdefault('external_open_risk_rupees', 0.0)
        return dp.admit(self.d, self.dec, now_ms=now, admission_quotes=quotes or quotes_at(self.dec, T0), fee_fn=FEE, **kw)


# ------------------------------------------------------------------------------------------------ B1
class B1RefusedCandidateIsolation(unittest.TestCase):
    def test_populated_refused_state_no_longer_raises_keyerror(self):
        st = grid_states()
        st[(DEC, 64500.0, 'CE')] = dict(st[(DEC, 64500.0, 'CE')], status='REFUSED', reasons=['X'])
        r = sel.select(st, {DEC: 64500}, {'60m': sset()}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        c = next(c for c in r['candidates'] if c['candidate_id'] == 'LONG_CE_%s_64500' % DEC)
        self.assertEqual((c['eligible'], c['refusals']), (False, ['NOT_EVALUABLE:STATE_NOT_EVALUABLE:REFUSED']))
        self.assertEqual(r['action'], 'ENTER')                       # the rest of the grid still competes
        self.assertTrue(all('eligible' in c for c in r['candidates']))

    def test_unexpected_error_in_one_candidate_is_a_typed_refusal(self):
        st = grid_states()
        st[(DEC, 64700.0, 'PE')] = dict(st[(DEC, 64700.0, 'PE')], lot={'lot_size': None})
        r = sel.select(st, {DEC: 64500}, {'60m': sset()}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        c = next(c for c in r['candidates'] if c['candidate_id'] == 'LONG_PE_%s_64700' % DEC)
        self.assertFalse(c['eligible'])
        self.assertEqual(c['refusals'], ['CANDIDATE_EVAL_ERROR:FeeUnavailable'])     # was an uncaught exception
        self.assertEqual(r['binding_refusal_counts']['CANDIDATE_EVAL_ERROR'], 1)
        self.assertEqual(r['action'], 'ENTER')


# ------------------------------------------------------------------------------------------------ B2
class B2FiniteTypeValidation(unittest.TestCase):
    def build(self, rate, prov='SYNTHETIC'):
        return ms.build_state(caps(), instrument_key=key(64500.0, 'CE'), cutoff_ms=T0, rate=rate, rate_provenance=prov,
                              calendar=C)

    def test_rate_must_be_finite_nonboolean_number_with_provenance(self):
        for bad in (float('nan'), float('inf'), -float('inf'), True, '0.06'):
            s = self.build(bad)
            self.assertEqual(s['status'], 'REFUSED', bad)
            self.assertIn('RATE_INVALID', json.dumps(s['reasons']), bad)
        self.assertIn('RATE_PROVENANCE_INVALID', json.dumps(self.build(0.0, prov='  ')))
        self.assertEqual(self.build(0.0)['status'], 'OK')
        self.assertEqual(self.build(0.065)['discount']['rate'], 0.065)
        self.assertEqual(self.build(0.061081)['discount']['rate'], 0.061081)       # the owner's live rate (6.1081 % p.a. as a decimal fraction)

    def test_rate_unit_boundary_refuses_an_undivided_percentage_and_a_negative_rate(self):
        # live review 2026-12-08: the unit is a decimal fraction per annum. 6.1081 (undivided "% p.a.") would be 610 % p.a.; negative makes DF > 1.
        for bad in (6.1081, 1.0, 100.0, -0.0001):
            s = self.build(bad)
            self.assertEqual(s['status'], 'REFUSED', bad)
            self.assertIn('RATE_OUT_OF_RANGE', json.dumps(s['reasons']), bad)
        self.assertEqual(self.build(0.0)['status'], 'OK')
        self.assertEqual(self.build(0.9999)['status'], 'OK')                       # the bound is the unit boundary, not an opinion about plausibility

    def test_pairs_stats_and_draws_must_be_finite_and_typed(self):
        p = synthetic_m2_pairs()
        for field, bad in (('r', float('nan')), ('div', float('inf')), ('t1_ms', True), ('t0_ms', 1.5)):
            q = [dict(p[0], **{field: bad})] + p[1:]
            with self.assertRaisesRegex(fc.EvidenceError, 'M2_PAIR_VALUE_INVALID'):
                se.fit_m2(q, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC, calendar=C)
        for bad in ([float('nan')], [1.0, float('inf')], [], [True]):
            with self.assertRaisesRegex(fc.EvidenceError, 'STATS_VALUES_INVALID'):
                se.stats(bad)
        a = synthetic_artifact(se, BULL)
        bad = se._seal(dict({k: v for k, v in a.items() if k != 'artifact_id'}, draws=[[True, 0.0]] + a['draws'][1:]))
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_DRAWS_INVALID'):
            se.validate_artifact(bad, cutoff_ms=T0)


# ------------------------------------------------------------------------------------------------ B3 (carried forward)
class B3IntegratedAdmissionCarriesActualFillsAndTheSamePolicy(_Store):
    def test_admission_reruns_the_identical_path_policy_at_actual_fills_and_monitor_uses_it(self):
        fav = quotes_at(self.dec, T0, lambda q: with_book(q, bid=q['bid'] - 20.0, ask=q['ask'] - 20.0))
        r = self.admit(quotes=fav)
        eco = r['economics']
        self.assertEqual(sum(eco['policy']['exit_counts'].values()), 64)
        f = r['fills'][0]
        self.assertEqual((f['fill_px'], f['decision_entry_px']), (f['ask'], self.dec['exit_contract']['legs'][0]['entry_px']))
        with open(os.path.join(self.d, dp.DOC)) as fh:
            ec = json.load(fh)['plans'][0]['admission']['exit_contract']
        self.assertEqual((ec['basis'], ec['planned_target_rupees'], ec['planned_stop_rupees'], ec['realized_stop_rupees']),
                         ('ACTUAL_PAPER_FILLS', eco['planned_target_rupees'], eco['planned_stop_rupees'],
                          eco['realized_stop_rupees']))
        self.assertEqual(ec['exit_policy'], sel.POLICY['exit_policy'])
        self.assertGreater(ec['planned_target_rupees'], self.dec['exit_contract']['planned_target_rupees'])  # better fill
        # the monitor executes exactly the admission thresholds (stop-first tick rule)
        pid = r['plan_id']
        hit = quotes_at(self.dec, T0, lambda q: with_book(q, bid=q['bid'] + 400.0, ask=q['ask'] + 400.0))
        m = dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=hit, fee_fn=FEE)
        self.assertEqual(m['trigger'], 'EXIT_TARGET')
        self.assertGreaterEqual(m['close_now']['net_rupees'], ec['planned_target_rupees'])


# ------------------------------------------------------------------------------------------------ B4
class B4EntryLiquidityExitRetry(_Store):
    def test_entry_refuses_locked_crossed_and_wide_books(self):
        lock = quotes_at(self.dec, T0, lambda q: with_book(q, bid=q['ask']))
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_EVIDENCE_INVALID:.*CROSSED_OR_LOCKED_QUOTE'):
            self.admit(quotes=lock)
        wide = quotes_at(self.dec, T0, lambda q: with_book(q, bid=round(q['ask'] * 0.9, 2)))
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_EVIDENCE_INVALID:.*WIDE_SPREAD'):
            self.admit(quotes=wide)
        self.assertEqual(dp.recover(self.d, now_ms=T0 + 2000)['n_plans'], 0)

    def test_selection_uses_side_specific_quantity_for_short_legs(self):
        st = state(64500.0, 'CE', keep_snapshot=True)
        st = dict(st, _snapshot=dict(st['_snapshot'], bid_qty=0))
        self.assertIn('QUANTITY_SHORTFALL', sel._fill_evidence([{'state': st, 'side': 'SHORT'}], T0)[0])
        self.assertEqual(sel._fill_evidence([{'state': st, 'side': 'LONG'}], T0), [])

    def test_exit_without_required_side_liquidity_stays_pending_and_retries(self):
        pid = self.admit()['plan_id']
        T1 = self.dec['exit_contract']['deadline_ms']
        dry = restamped(self.dec, T1, lambda q: with_book(q, bid_qty=0))
        r = dp.monitor(self.d, pid, now_ms=T1, leg_quotes=dry, fee_fn=FEE)
        self.assertEqual((r['action'], r['trigger'], r['plan_status']), ('EXIT_PENDING', 'EXIT_DEADLINE', 'EXIT_PENDING'))
        self.assertIn('QUANTITY_SHORTFALL', r['reason'])
        self.assertEqual(dp.close(self.d, pid, close_id='c1', now_ms=T1 + 1, leg_quotes=dry, fee_fn=FEE,
                                  trigger='EXIT_DEADLINE')['status'], 'EXIT_PENDING')
        done = dp.close(self.d, pid, close_id='c2', now_ms=T1 + 2, leg_quotes=restamped(self.dec, T1), fee_fn=FEE,
                        trigger='EXIT_DEADLINE')
        self.assertEqual((done['status'], done['close']['trigger']), ('CLOSED', 'EXIT_DEADLINE'))

    def test_exit_is_never_spread_capped(self):
        pid = self.admit()['plan_id']
        wide = quotes_at(self.dec, T1, lambda q: with_book(q, bid=round(q['bid'] * 0.9, 2)))
        r = dp.monitor(self.d, pid, now_ms=T1, leg_quotes=wide, fee_fn=FEE)
        self.assertEqual(r['action'], 'EXIT')


# ------------------------------------------------------------------------------------------------ B5
class B5Lifecycle(_Store):
    def test_admission_deadline_clock_and_external_risk(self):
        with self.assertRaisesRegex(dp.PlanError, 'DECISION_FROM_FUTURE'):
            self.admit(now=T0 - 1)
        with self.assertRaisesRegex(dp.PlanError, 'DECISION_EXPIRED'):
            self.admit(now=self.dec['exit_contract']['deadline_ms'])
        for bad in (float(T0 + 1000), True, None):
            with self.assertRaisesRegex(dp.PlanError, 'CLOCK_INVALID'):
                self.admit(now=bad)
        with self.assertRaisesRegex(dp.PlanError, 'EXTERNAL_OPEN_RISK_UNSET'):
            self.admit(external_open_risk_rupees=None)
        for bad in (float('nan'), -1.0, True, '0'):
            with self.assertRaisesRegex(dp.PlanError, 'EXTERNAL_OPEN_RISK_INVALID'):
                self.admit(external_open_risk_rupees=bad)
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_ECONOMICS_REFUSED:.*PORTFOLIO_LOSS_BUDGET_BREACH'):
            self.admit(external_open_risk_rupees=SYNTHETIC_BUDGETS['portfolio_max_loss_rupees'])
        self.assertEqual(dp.recover(self.d, now_ms=T0 + 2000)['n_plans'], 0)

    def test_exit_is_persisted_as_exit_pending_before_it_is_returned(self):
        pid = self.admit()['plan_id']
        T1 = self.dec['exit_contract']['deadline_ms']
        r = dp.monitor(self.d, pid, now_ms=T1, leg_quotes=restamped(self.dec, T1), fee_fn=FEE)
        self.assertEqual((r['action'], r['plan_status']), ('EXIT', 'EXIT_PENDING'))       # was persisted OPEN
        with open(os.path.join(self.d, dp.DOC)) as f:
            p = json.load(f)['plans'][0]
        self.assertEqual((p['status'], p['exit_intent']['trigger']), ('EXIT_PENDING', 'EXIT_DEADLINE'))

    def test_trigger_survives_forecast_updates_restart_and_price_changes(self):
        pid = self.admit()['plan_id']
        up = quotes_at(self.dec, T0, lambda q: with_book(q, bid=q['bid'] + 400.0, ask=q['ask'] + 400.0))
        self.assertEqual(dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=up, fee_fn=FEE)['trigger'], 'EXIT_TARGET')
        dp.append_forecast_update(self.d, pid, now_ms=T0 + 61000, model_version='M1',
                                  remaining_stats={'basis': REMAINING_BASIS, 'mean': 9.0, 'p10_var10': -1.0})
        self.assertEqual(dp.recover(self.d, now_ms=T0 + 62000)['exit_intents'], {pid: 'EXIT_TARGET'})
        r = dp.monitor(self.d, pid, now_ms=T0 + 63000, leg_quotes=quotes_at(self.dec, T0), fee_fn=FEE)
        self.assertEqual((r['action'], r['trigger']), ('EXIT', 'EXIT_TARGET'))             # not re-derived / lost
        c = dp.close(self.d, pid, close_id='k', now_ms=T0 + 64000, leg_quotes=quotes_at(self.dec, T0), fee_fn=FEE,
                     trigger='EXIT_PENDING_RETRY')
        self.assertEqual((c['close']['trigger'], c['close']['requested_trigger']), ('EXIT_TARGET', 'EXIT_PENDING_RETRY'))

    def test_clock_close_id_remaining_stats_and_intent_tamper(self):
        pid = self.admit()['plan_id']
        q = quotes_at(self.dec, T0)
        with self.assertRaisesRegex(dp.PlanError, 'CLOCK_REGRESSION'):
            dp.monitor(self.d, pid, now_ms=T0, leg_quotes=q, fee_fn=FEE)
        for bad in ({'mean': 1.0, 'p10_var10': -1.0}, {'basis': REMAINING_BASIS, 'mean': float('nan'), 'p10_var10': -1.0},
                    {'basis': REMAINING_BASIS, 'mean': 1.0, 'p10_var10': True}):
            # Malformed optional forecasts are refused; exact hard stop and target stay active.
            result = dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=q, fee_fn=FEE, remaining_stats=bad)
            self.assertIn(result['action'], ('HOLD', 'EXIT'))
            latest = dp.get_plan(self.d,pid)['updates'][-1]
            self.assertIn('REMAINING_STATS_INVALID', latest['continuation_refusal'])
        for bad in ('', '  ', None, 7):
            with self.assertRaisesRegex(dp.PlanError, 'CLOSE_ID_INVALID'):
                dp.close(self.d, pid, close_id=bad, now_ms=T0 + 60000, leg_quotes=q, fee_fn=FEE, trigger='EXIT_STOP')
        T1 = self.dec['exit_contract']['deadline_ms']
        dp.monitor(self.d, pid, now_ms=T1, leg_quotes=restamped(self.dec, T1), fee_fn=FEE)
        path = os.path.join(self.d, dp.DOC)
        with open(path) as f:
            doc = json.load(f)
        doc['plans'][0]['exit_intent']['trigger'] = 'EXIT_TARGET'
        with open(path, 'w') as f:
            f.write(json.dumps(doc))
        with self.assertRaisesRegex(dp.PlanError, 'EXIT_INTENT_INVALID'):
            dp.recover(self.d, now_ms=T1 + 1000)
        with self.assertRaisesRegex(dp.PlanError, 'EXIT_INTENT_INVALID'):
            dp.open_worst_case_rupees(self.d)                         # risk read is locked AND verified

    def test_restart_after_deadline_records_durable_intent(self):
        pid = self.admit()['plan_id']
        T1 = self.dec['exit_contract']['deadline_ms']
        r = dp.recover(self.d, now_ms=T1 + 60000)
        self.assertEqual((r['open'], r['exit_intents']), ([(pid, 'EXIT_PENDING')], {pid: 'EXIT_DEADLINE'}))
        self.assertLess(0, dp.open_worst_case_rupees(self.d))


# ------------------------------------------------------------------------------------------------ B6
class B6TypedArtifactRefusalAndSessionIdentity(unittest.TestCase):
    def reseal(self, a, **kv):
        return se._seal(dict({k: v for k, v in a.items() if k != 'artifact_id'}, **kv))

    def test_invalid_cutoffs_are_typed_refusals_not_typeerror(self):
        a = synthetic_artifact(se, BULL)
        for kv in ({'model_cutoff_ms': None}, {'model_cutoff_ms': '1'}, {'cutoff_ms': True}, {'cutoff_ms': float(T0)}):
            with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_TIMESTAMP_INVALID'):
                se.validate_artifact(self.reseal(a, **kv), cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_TIMESTAMP_INVALID'):
            se.validate_artifact(a, cutoff_ms=None)

    def test_session_identity_is_required_causal_and_counted(self):
        a = synthetic_artifact(se, BULL)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_SESSION_IDENTITY_MISSING'):
            se.validate_artifact(self.reseal(a, draw_sessions=None), cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_SESSION_IDENTITY_NONCAUSAL'):
            se.validate_artifact(self.reseal(a, draw_sessions=['2026-12-04'] * len(BULL)), cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_SESSION_COUNT_MISMATCH'):
            se.validate_artifact(self.reseal(a, n_independent_sessions=9), cutoff_ms=T0)
        s = se.scenario_set(a, cutoff_ms=T0, horizon=H60)
        self.assertEqual([x['session'] for x in s['scenarios']], a['draw_sessions'])
        self.assertEqual(s['n_independent_sessions'], 6)

    def test_m1_and_m2_draws_keep_source_sessions(self):
        fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=H60, calendar=C)
        art = se.m1_artifact(fit, session_date='2026-12-04', horizon_name='60m', cutoff_ms=T0)
        self.assertTrue(set(art['draw_sessions']) <= set(art['sessions_used']))
        self.assertEqual(art['uncertainty_basis'], 'M1_PROXY_POOLED_STANDARDIZED_RETURNS_SESSION_LABELLED')
        se.validate_artifact(art, cutoff_ms=T0)
        m2 = se.fit_m2(synthetic_m2_pairs(), cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC,
                       calendar=C)
        self.assertEqual(m2['status'], 'OK')
        self.assertTrue(set(m2['draw_sessions']) <= set(m2['sessions_used']))
        self.assertEqual(m2['n_independent_sessions'], len(set(m2['draw_sessions'])))


# ------------------------------------------------------------------------------------------------ B7
class B7SessionClusteredUncertainty(unittest.TestCase):
    def test_se_is_sd_of_session_means_over_sqrt_sessions_with_student_t(self):
        vals = [1.0, 3.0, 10.0, 14.0, -2.0, 2.0]
        labs = ['a', 'a', 'b', 'b', 'c', 'c']
        s = se.stats(vals, sessions=labs)
        means = [2.0, 12.0, 0.0]
        m = sum(means) / 3
        sd = math.sqrt(sum((x - m) ** 2 for x in means) / 2)
        self.assertAlmostEqual(s['se_session'], sd / math.sqrt(3), places=12)
        self.assertEqual((s['t_crit'], s['n_sessions'], s['uncertainty_status']), (2.920, 3, 'OK'))
        self.assertAlmostEqual(s['session_mean'], m)
        self.assertEqual(se.t95_one_sided(100), 1.697)                  # df > 30: conservative df = 30 value

    def test_one_session_or_missing_labels_is_explicitly_unavailable(self):
        self.assertEqual(se.stats([1.0, 2.0], sessions=['a', 'a'])['uncertainty_status'], 'UNAVAILABLE_FEWER_THAN_2_SESSIONS')
        self.assertEqual(se.stats([1.0, 2.0])['uncertainty_status'], 'SESSION_IDENTITY_MISSING')
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': sset(draw_sessions=['2026-11-20'] * len(BULL))}, fee_fn=FEE,
                       budgets=SYNTHETIC_BUDGETS, calendar=C)
        self.assertEqual(r['action'], 'WAIT')
        self.assertIn('UNCERTAINTY_UNAVAILABLE', r['binding_refusal_counts'])

    def test_clustered_draws_widen_the_interval_versus_the_old_proxy(self):
        draws = [(0.012, -0.004)] * 32 + [(-0.004, 0.002)] * 32                 # SYNTHETIC: two regimes by session
        labs = ['2026-11-2%d' % (i // 11) for i in range(64)]
        ev = se.evaluate_structure([{'state': state(64300.0, 'CE', keep_snapshot=True), 'side': 'LONG'}],
                                   sset(draws, draw_sessions=labs), fee_fn=FEE, calendar=C)
        s = ev['stats']
        old_proxy = s['sd'] / math.sqrt(s['n_sessions'])
        self.assertGreater(s['se_session'], old_proxy)


# ------------------------------------------------------------------------------------------------ B8
class B8PathDependentExitPolicy(unittest.TestCase):
    def test_tick_rule_gap_fill_stop_first_and_deadline(self):
        out = se.policy_outcomes({'gap': [10.0, -50.0, 90.0], 'tgt': [10.0, 25.0], 'dl': [1.0, 2.0], 'both': [-10.0]},
                                 target=20.0, stop=-10.0)
        self.assertEqual(out['gap'], (-50.0, 'EXIT_STOP', 1))                  # fills at the gapped value
        self.assertEqual(out['tgt'], (25.0, 'EXIT_TARGET', 1))
        self.assertEqual(out['dl'], (2.0, 'EXIT_DEADLINE', 1))
        self.assertEqual(out['both'], (-10.0, 'EXIT_STOP', 0))

    def test_paths_are_deterministic_pinned_to_the_paired_terminal_and_at_monitor_cadence(self):
        legs = [{'state': state(64300.0, 'CE', keep_snapshot=True), 'side': 'LONG'}]
        s = sset()
        a = se.evaluate_structure(legs, s, fee_fn=FEE, calendar=C)
        b = se.evaluate_structure(legs, s, fee_fn=FEE, calendar=C)
        self.assertEqual(a['tick_pnl_by_sid'], b['tick_pnl_by_sid'])
        self.assertEqual(a['path_model']['n_ticks'], 12)                       # 60 min / 5-min monitor cadence
        self.assertEqual({k: v[-1] for k, v in a['tick_pnl_by_sid'].items()}, a['pnl_by_sid'])
        self.assertEqual(a['path_model']['tick_ms'][-1], H60['t1_ms'])

    def test_next_session_needs_a_declared_overnight_share_and_has_a_gap_tick(self):
        legs = [{'state': state(64300.0, 'CE', keep_snapshot=True), 'side': 'LONG'}]
        no_share = se.scenario_set(synthetic_artifact(se, BULL, horizon='next_session'), cutoff_ms=T0, horizon=HNEXT)
        with self.assertRaisesRegex(fc.EvidenceError, 'PATH_OVERNIGHT_SHARE_UNDECLARED'):
            se.evaluate_structure(legs, no_share, fee_fn=FEE, calendar=C)
        s = se.scenario_set(synthetic_artifact(se, BULL, horizon='next_session', overnight_variance_share=0.4),
                            cutoff_ms=T0, horizon=HNEXT)
        ev = se.evaluate_structure(legs, s, fee_fn=FEE, calendar=C)
        gi = ev['path_model']['gap_tick_index']
        self.assertEqual(len(gi), 1)
        self.assertEqual(ms.ms_to_ist(ev['path_model']['tick_ms'][gi[0]]).strftime('%H:%M'), '09:15')

    def test_ratio_floor_removed_and_target_must_still_be_reachable(self):
        s = se.stats([float(x) for x in range(-40, 60)], sessions=['d%d' % (i % 6) for i in range(100)])
        base = {'stats': s, 'planned_target_rupees': 30.0, 'planned_stop_rupees': -15.0, 'realized_stop_rupees': -15.0,
                'exit_counts': {'EXIT_STOP': 1, 'EXIT_TARGET': 3, 'EXIT_DEADLINE': 0}}
        kw = dict(crosses_close=False, worst=-100.0, afford=10.0, budgets=SYNTHETIC_BUDGETS, open_worst_case_rupees=0.0,
                  model_id=se.M2_MODEL_ID)
        self.assertNotIn('REWARD_TO_RISK_BELOW_1_2', sel.gate(s, base, **kw)[1])
        gapped = dict(base, realized_stop_rupees=-16.0)                          # planned 1:2 holds, executed does not
        self.assertNotIn('REWARD_TO_RISK_BELOW_1_2', sel.gate(s, gapped, **kw)[1])
        never = dict(base, exit_counts={'EXIT_STOP': 1, 'EXIT_TARGET': 0, 'EXIT_DEADLINE': 3})
        self.assertIn('TARGET_UNREACHED_IN_FORECAST', sel.gate(s, never, **kw)[1])

    def test_realized_stop_never_better_than_planned_and_selection_reports_policy(self):
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': sset()}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        ch = r['chosen']
        self.assertLessEqual(ch['realized_stop_rupees'], ch['planned_stop_rupees'])
        self.assertGreaterEqual(ch['planned_target_rupees'], 2 * abs(ch['realized_stop_rupees']))
        self.assertEqual(sum(ch['exit_counts'].values()), 64)
        self.assertEqual(r['policy']['exit_policy'], 'PATH_DEPENDENT_TICK_RULE_STOP_FIRST_GAP_FILLS_AT_TICK')

    def test_vertical_exit_fee_bound_uses_leg_premiums_and_margin_declares_debit(self):
        cand = {'kind': 'BULL_CALL', 'width': 200, 'legs': []}
        ev = {'units': 30, 'legs': [{'ask': 101.0, 'bid': 100.0}, {'ask': 51.0, 'bid': 50.0}], 't1_ms': T1,
              'net_debit_points': 50.0, 'entry_fee_rupees': 40.0}
        lo, _ = sel._worst_case(cand, dict(ev), FEE)
        hi, basis = sel._worst_case(cand, dict(ev, max_exit_sell_premium_points=2500.0,
                                               max_exit_buy_premium_points=2300.0), FEE)
        self.assertLess(hi, lo)                                                   # bigger premiums -> bigger exit fee
        self.assertIn('SCENARIO_LEG_PREMIUMS', basis)
        c = {'candidate_id': 'X', 'legs': [{'side': 'SHORT'}]}
        self.assertEqual(sel._margin(c, {'X': {'required_margin_rupees': 1.0, 'as_of_ms': T0}}, T0),
                         (None, 'MARGIN_EVIDENCE_INVALID'))
        m, _ = sel._margin(c, {'X': {'required_margin_rupees': 1000.0, 'as_of_ms': T0, 'includes_debit': True}}, T0)
        self.assertEqual(sel.affordability(50.0, 30, 40.0, m), 1040.0)
        m2 = dict(m, includes_debit=False)
        self.assertEqual(sel.affordability(50.0, 30, 40.0, m2), 2540.0)


# ------------------------------------------------------------------------------------------------ B9
class B9OvernightDriftExpiryWings(unittest.TestCase):
    def test_overnight_gaps_only_between_adjacent_sessions_with_close_and_open_evidence(self):
        fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=HNEXT, calendar=C)
        self.assertIn('2026-11-27:NO_OPEN_EVIDENCE', fit['overnight_gap_rejects'])      # first poll 13:16
        self.assertIn('2026-12-02:NO_OPEN_EVIDENCE', fit['overnight_gap_rejects'])      # first poll 09:23
        self.assertEqual(fit['n_overnight_gaps'] + len(fit['overnight_gap_rejects']), len(fit['sessions_used']) - 1)
        self.assertTrue(0.0 < fit['overnight_variance_share'] < 1.0)

    def test_drift_convention_is_a_declared_forward_martingale(self):
        fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=H60, calendar=C)
        self.assertEqual(fit['drift_convention'], 'FORWARD_MARTINGALE_MEAN_EXP_R_EQ_1')
        self.assertAlmostEqual(sum(math.exp(r) for r in fit['draws']) / len(fit['draws']), 1.0, places=12)
        self.assertEqual(fit['mu'], 0.0)

    def test_dynamic_expiry_eligibility_and_omitted_wings_are_reported(self):
        e = sel.expiry_eligibility(T0, ['2026-12-04', DEC], 'next_session', C)
        self.assertEqual(e[DEC], 'OK')
        self.assertTrue(e['2026-12-04'].startswith('EXPIRY_NOT_ELIGIBLE:'))
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': sset()}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        om = {o['candidate_id']: o for o in r['omitted_structures']}
        self.assertIn('BULL_CALL_%s_64500_W300' % DEC, om)
        self.assertEqual(om['BULL_CALL_%s_64500_W300' % DEC]['missing'], ['%s_64800_CE' % DEC])
        self.assertTrue(all(o['reason'] == 'WING_STATE_MISSING' for o in om.values()))


# ------------------------------------------------------------------------------------------------ B11
class B11StrictJson(_Store):
    def test_singleton_stats_are_strict_json(self):
        s = se.stats([1.0], sessions=['a'])
        self.assertEqual((s['sd'], s['se_session']), (None, None))
        self.assertEqual(json.loads(json.dumps(s, allow_nan=False)), s)

    def test_nonfinite_values_are_refused_in_hashing_and_persistence(self):
        with self.assertRaisesRegex(fc.EvidenceError, 'NONFINITE_VALUE_IN_RECORD'):
            se.canon_hash({'x': float('nan')})
        os.makedirs(self.d, exist_ok=True)
        with self.assertRaisesRegex(dp.PlanError, 'NONFINITE_VALUE_IN_STORE'):
            dp._write(self.d, {'plans': [], 'x': float('inf')})

    def test_decision_store_and_replay_round_trip_strictly(self):
        self.admit()
        with open(os.path.join(self.d, dp.DOC)) as f:
            raw = f.read()
        bad = lambda c: (_ for _ in ()).throw(ValueError(c))
        self.assertEqual(json.loads(raw, parse_constant=bad)['plans'][0]['plan_id'], self.dec['decision_id'])
        golden = os.path.join(os.path.dirname(__file__), 'fixtures', 'bnf_cp2_expected', 'cp2_replay.json')
        with open(golden) as f:
            json.loads(f.read(), parse_constant=bad)

    def test_invalid_budget_is_an_explicit_marker_not_a_nan_token(self):
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': sset()}, fee_fn=FEE,
                       budgets=dict(SYNTHETIC_BUDGETS, max_loss_budget_rupees=float('nan')), calendar=C)
        self.assertEqual(r['action'], 'WAIT')
        self.assertTrue(r['budgets']['max_loss_budget_rupees'].startswith('INVALID:'))
        json.dumps(r['budgets'], allow_nan=False)
        dp.build_decision(r, cutoff_ms=T0, session_date='2026-12-04')               # hashes strictly


class B11CrossPlatformHash(unittest.TestCase):
    def test_last_ulp_differences_do_not_change_sealed_ids_but_real_changes_do(self):
        import math as _m
        x = 1234.5678901234567
        a = se.canon_hash({"v": [x, 0.1 + 0.2], "n": 3})
        b = se.canon_hash({"v": [_m.nextafter(x, 2e9), _m.nextafter(0.1 + 0.2, 1.0)], "n": 3})
        self.assertEqual(a, b)
        self.assertNotEqual(a, se.canon_hash({"v": [x * (1 + 1e-8), 0.3], "n": 3}))
        self.assertEqual(se.HASH_SIG_DIGITS, 10)
        with self.assertRaises(fc.EvidenceError):
            se.canon_hash({"v": float("nan")})


# ------------------------------------------------------------------------------------------------ Codex R3
class R3DelayedAdmissionUsesOnlyPostAdmissionPolicy(_Store):
    """SYNTHETIC chronology: admission may reuse the stored paths only before their first forecast/monitor tick."""

    def ticks(self):
        return self.dec['entry_provenance']['economics_basis']['path_model']['tick_ms']

    def stored(self):
        p = os.path.join(self.d, dp.DOC)
        if not os.path.exists(p):
            return []
        with open(p) as fh:
            return json.load(fh)['plans']

    def test_admission_just_before_the_first_tick_uses_every_tick_after_entry(self):
        t = self.ticks()
        self.assertEqual(t[0], T0 + se.MONITOR_CADENCE_MS)
        now = t[0] - 1
        r = self.admit(now=now, quotes=restamped(self.dec, now))
        w = r['economics']['policy_window']
        self.assertEqual((w['basis'], w['admitted_ms'], w['first_tick_ms'], w['ticks_used']),
                         (dp.POLICY_REUSE_BASIS, now, t[0], len(t)))
        self.assertGreater(w['earliest_policy_event_ms'], now)          # no target/stop before entry
        self.assertEqual(w['unconditioned_elapsed_ms'], now - T0)
        self.assertLess(w['unconditioned_fraction_of_first_interval'], 1.0)
        self.assertEqual(w['approximation_bound'], 'AT_MOST_ONE_MONITOR_INTERVAL_UNCONDITIONED')

    def test_codex_case_admission_after_the_first_tick_is_refused_and_nothing_stored(self):
        for now in (self.ticks()[0], T0 + 301000, self.ticks()[0] + 59000):    # at, just after, later in window
            with self.assertRaises(dp.PlanError) as cm:
                self.admit(now=now, quotes=restamped(self.dec, now))
            self.assertEqual(str(cm.exception), 'DECISION_PATH_ELAPSED:REREQUEST_DECISION')
        self.assertEqual(self.stored(), [])

    def test_later_ticks_and_deadline_stay_refused(self):
        for now, why in ((self.ticks()[3], 'DECISION_TOO_OLD'),
                         (self.dec['exit_contract']['deadline_ms'], 'DECISION_EXPIRED')):
            with self.assertRaises(dp.PlanError) as cm:
                self.admit(now=now, quotes=restamped(self.dec, now))
            self.assertEqual(str(cm.exception), why)
        saved = dp.ADMIT_MAX_DECISION_AGE_S
        try:                                         # even if the freshness window were longer, an elapsed tick refuses
            dp.ADMIT_MAX_DECISION_AGE_S = 10 ** 6
            with self.assertRaises(dp.PlanError) as cm:
                self.admit(now=self.ticks()[3], quotes=restamped(self.dec, self.ticks()[3]))
            self.assertEqual(str(cm.exception), 'DECISION_PATH_ELAPSED:REREQUEST_DECISION')
        finally:
            dp.ADMIT_MAX_DECISION_AGE_S = saved

    def test_price_change_before_first_tick_rebases_paths_but_events_stay_after_entry(self):
        now = self.ticks()[0] - 1000
        base = self.admit(now=now, quotes=restamped(self.dec, now))
        self.tearDown(); self.setUp()
        fav = restamped(self.dec, now, lambda q: with_book(q, bid=q['bid'] - 20.0, ask=q['ask'] - 20.0))
        r = self.admit(now=now, quotes=fav)
        self.assertGreater(r['economics']['planned_target_rupees'], base['economics']['planned_target_rupees'])
        self.assertGreater(r['economics']['policy_window']['earliest_policy_event_ms'], now)

    def test_tampered_tick_times_are_refused(self):
        bad = json.loads(json.dumps(self.dec))
        bad['entry_provenance']['economics_basis']['path_model']['tick_ms'] = []
        with self.assertRaises(dp.PlanError):
            dp._policy_ticks(bad)


# ------------------------------------------------------------------------------------------------ Codex R2
class R2M1ProxyUncertaintyIsNotACalibratedBound(unittest.TestCase):
    """SYNTHETIC draws: identical draws under the M1 label must not pass the LCB gate; M2 is unaffected."""

    def m1_set(self):
        art = synthetic_artifact(se, BULL)
        body = {k: v for k, v in art.items() if k != 'artifact_id'}
        body.update(model_id=se.M1_MODEL_ID, expiry=None, expiry_scope=se.M1_EXPIRY_SCOPE, uncertainty_basis='M1_PROXY_POOLED_STANDARDIZED_RETURNS_SESSION_LABELLED')
        return se.scenario_set(se._seal(body), cutoff_ms=T0, horizon=H60)

    def run_sel(self, ss):
        return sel.select(grid_states(), {DEC: 64500}, {'60m': ss}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)

    def test_m1_gate_returns_explicit_unavailable_calibrated_uncertainty(self):
        r = self.run_sel(self.m1_set())
        self.assertEqual(r['action'], 'WAIT')
        evaluated = [c for c in r['candidates'] if c.get('stats')]
        self.assertTrue(evaluated)
        for c in evaluated:
            self.assertIn('UNCERTAINTY_UNAVAILABLE:' + se.M1_UNCERTAINTY_STATUS, c['refusals'])
            self.assertIsNone(c['lcb_rupees'])
            self.assertIsNone(c['score'])
            self.assertEqual(c['uncertainty_calibration']['basis'], 'M1_PROXY_DISPERSION_ONLY_NOT_A_CONFIDENCE_BOUND')
            self.assertEqual(c['stats']['n'], 64)                      # research forecast still reported
        self.assertNotIn('LCB_NOT_POSITIVE', r['binding_refusal_counts'])

    def test_same_draws_as_m2_still_use_the_session_mean_bound(self):
        r = self.run_sel(sset())
        self.assertEqual(r['action'], 'ENTER')
        self.assertEqual(r['chosen']['uncertainty_calibration']['status'], 'OK')
        self.assertIsNotNone(r['chosen']['lcb_rupees'])

    def test_registry_is_explicit(self):
        self.assertEqual(se.uncertainty_calibration(se.M1_MODEL_ID)['status'], se.M1_UNCERTAINTY_STATUS)
        self.assertEqual(se.uncertainty_calibration('X')['status'], 'UNAVAILABLE_UNKNOWN_MODEL')


# ------------------------------------------------------------------------------------------------ Codex R1
def codex_pairs(extra_copies=0, strike=True):
    """SYNTHETIC: Codex's R1 case. Five sessions x eight 60-minute same-expiry pairs; session returns -0.02..0.02,
    IV change 0. extra_copies adds that many other-contract copies of the final session's eight observations."""
    out, h = [], {'name': '60m', 'kind': 'SAME_DAY', 'duration_ms': 3600000}
    days = ('2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26')
    for si, d in enumerate(days):
        base = ms.ist_to_ms(datetime.fromisoformat(d + 'T10:00:00+05:30'))
        keys = ['NSE_FO|SYN'] + (['NSE_FO|COPY%02d' % c for c in range(extra_copies)] if si == 4 else [])
        for kk in keys:
            for j in range(8):
                p = {'instrument_key': kk, 'expiry': DEC, 'session_date': d, 't1_session_date': d, 'horizon': dict(h),
                     't0_ms': base + j * 300000, 't1_ms': base + j * 300000 + 3600000, 'r': (si - 2) * 0.01,
                     'div': 0.0, 'f0': 64000.0, 'label': 'SYNTHETIC'}
                if strike:
                    p['strike'] = 63800.0 + 100.0 * j
                out.append(p)
    return out


def fit(pairs):
    return se.fit_m2(pairs, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC, calendar=C)


class R1M2EqualSessionWeightsAndSurfaceSupport(unittest.TestCase):
    def test_codex_density_case_contract_copies_do_not_change_the_forecast(self):
        a, b = fit(codex_pairs()), fit(codex_pairs(extra_copies=16))
        self.assertEqual((a['status'], b['status']), ('OK', 'OK'))
        self.assertEqual(a['draws'], b['draws'])                          # density-invariant
        self.assertEqual(a['draw_sessions'], b['draw_sessions'])
        counts = {d: b['draw_sessions'].count(d) for d in sorted(set(b['draw_sessions']))}
        self.assertEqual(list(counts.values()), [13] * 5)                # before: 3, 3, 3, 3, 52
        self.assertEqual(math.fsum(r for r, _ in b['draws']) / len(b['draws']), 0.0)   # before: 0.0153125
        self.assertEqual((b['session_weighting'], b['draws_per_session']), (se.M2_SESSION_WEIGHTING, 13))

    def test_equal_weights_reach_every_gate_through_the_shared_scenarios(self):
        ss = se.scenario_set(fit(codex_pairs(extra_copies=16)), cutoff_ms=T0, horizon=H60)
        labels = [x['session'] for x in ss['scenarios']]
        self.assertEqual(len(set(labels.count(d) for d in set(labels))), 1)
        st = se.stats([x['r'] for x in ss['scenarios']], sessions=labels)
        self.assertEqual(st['n_sessions'], 5)
        self.assertAlmostEqual(st['mean'], st['session_mean'], places=15)    # pooled == session-equal

    def test_same_expiry_prior_session_evidence_is_an_unsupported_dte_bucket(self):
        art = fit(codex_pairs())
        self.assertEqual(art['surface_support']['dte_days'], [33, 39])
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': se.scenario_set(art, cutoff_ms=T0, horizon=H60)},
                       fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        self.assertEqual(r['action'], 'WAIT')
        refs = {x for c in r['candidates'] for x in c['refusals']}
        self.assertIn('NOT_EVALUABLE:M2_SURFACE_UNSUPPORTED_BUCKET:DTE_25_OUTSIDE_33_39', refs)

    def test_incompatible_moneyness_and_missing_metadata_refuse(self):
        leg = [{'state': state(64500, 'CE', cutoff=T0), 'side': 'LONG'}]
        narrow = {'status': 'OBSERVED_RANGE', 'log_moneyness': [0.2, 0.3], 'dte_days': [0, 99]}
        self.assertEqual(se.surface_refusal(narrow, leg, DEC, '2026-12-04'),
                         'M2_SURFACE_UNSUPPORTED_BUCKET:MONEYNESS_64500.0_OUTSIDE_RANGE'
                         if isinstance(leg[0]['state']['identity']['strike'], float)
                         else 'M2_SURFACE_UNSUPPORTED_BUCKET:MONEYNESS_64500_OUTSIDE_RANGE')
        wide = dict(narrow, log_moneyness=[-0.1, 0.1])
        self.assertIsNone(se.surface_refusal(wide, leg, DEC, '2026-12-04'))
        bare = fit(codex_pairs(strike=False))
        self.assertEqual(bare['surface_support'], {'status': 'SURFACE_METADATA_MISSING'})
        self.assertEqual(se.surface_refusal(bare['surface_support'], leg, DEC, '2026-12-04'),
                         'M2_SURFACE_UNSUPPORTED_BUCKET:SURFACE_METADATA_MISSING')
        self.assertEqual(se.surface_refusal(None, leg, DEC, '2026-12-04'),
                         'M2_SURFACE_UNSUPPORTED_BUCKET:SURFACE_SUPPORT_MISSING')


# ------------------------------------------------------------------------------------------------ Forecast completion A
def xpairs(days=('2026-10-29', '2026-10-30', '2026-11-02', '2026-11-03', '2026-11-04'), expiry='2026-11-25',
           copies=0, **over):
    """SYNTHETIC exact-contract pairs of an EARLIER monthly expiry (Nov) whose DTE range brackets today's Dec DTE."""
    out, h = [], {'name': '60m', 'kind': 'SAME_DAY', 'duration_ms': 3600000}
    for si, d in enumerate(days):
        base = ms.ist_to_ms(datetime.fromisoformat(d + 'T10:00:00+05:30'))
        for c in range(1 + (copies if si == len(days) - 1 else 0)):
            for j in range(8):
                f0 = 60000.0
                r = ((j - 4) + 0.37 * si) * 0.0009
                k = 58500.0 + 375.0 * j
                p = {'instrument_key': 'NSE_FO|X%d_%d' % (j, c), 'expiry': expiry, 'option_type': 'CE' if j % 2 else 'PE',
                     'strike': k, 'f0': f0, 'f1': f0 * math.exp(r), 'r': r, 'iv0': 0.15, 'iv1': 0.15 - 0.6 * r,
                     'div': (0.15 - 0.6 * r) - 0.15, 'iv_unit': se.IV_UNIT, 'session_date': d,
                     't1_session_date': d, 'horizon': dict(h), 't0_ms': base + j * 300000,
                     't1_ms': base + j * 300000 + 3600000, 'label_available_ms': base + j * 300000 + 3601000,
                     'expiry_regime': 'MONTHLY', 'label': 'SYNTHETIC'}
                p.update(over)
                out.append(p)
    return out


def xfit(pairs, **kw):
    return se.fit_m2_cross_expiry(pairs, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC,
                                  expiry_regime=kw.pop('regime', 'MONTHLY'), calendar=C, **kw)


class A_M2CrossExpiry(unittest.TestCase):
    def test_comparable_earlier_expiry_supports_todays_dte_and_candidates_evaluate(self):
        art = xfit(xpairs())
        self.assertEqual((art['status'], art['model_id'], art['evidence_expiries']), ('OK', se.M2X_MODEL_ID, ['2026-11-25']))
        self.assertEqual(art['surface_support']['dte_days'], [21, 27])          # brackets today's 25
        ss = se.scenario_set(art, cutoff_ms=T0, horizon=H60)
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': ss}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        refs = {x for c in r['candidates'] for x in c['refusals']}
        self.assertFalse([x for x in refs if 'SURFACE' in x])
        self.assertTrue([c for c in r['candidates'] if c.get('stats')])
        self.assertEqual(len(art['draw_identity']), len(art['draws']))

    def test_incompatible_surface_is_refused_not_widened(self):
        art = xfit(xpairs(days=('2026-10-20', '2026-10-21', '2026-10-22', '2026-10-23', '2026-10-26')))   # DTE 30-36
        ss = se.scenario_set(art, cutoff_ms=T0, horizon=H60)
        r = sel.select(grid_states(), {DEC: 64500}, {'60m': ss}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        self.assertEqual(r['action'], 'WAIT')
        self.assertIn('NOT_EVALUABLE:M2_SURFACE_UNSUPPORTED_BUCKET:DTE_25_OUTSIDE_EVERY_EXPIRY_RANGE',
                      {x for c in r['candidates'] for x in c['refusals']})

    def test_future_labels_and_same_day_entries_are_excluded(self):
        base = xpairs()
        late = [dict(q, instrument_key=q['instrument_key'] + '_DEC') for q in xpairs(days=('2026-12-04',), expiry=DEC)]                                 # entry today, label not matured
        self.assertEqual(xfit(base)['draws'], xfit(base + late)['draws'])
        self.assertEqual(xfit(base + late)['n_pairs'], len(base))

    def test_contract_density_does_not_change_draws(self):
        a, b = xfit(xpairs()), xfit(xpairs(copies=16))
        self.assertEqual((a['draws'], a['draw_sessions']), (b['draws'], b['draw_sessions']))
        self.assertEqual(len(set(b['draw_sessions'].count(d) for d in set(b['draw_sessions']))), 1)

    def test_identity_horizon_and_regime_consistency(self):
        for over, why in (({'option_type': None}, 'M2X_PAIR_IDENTITY_MISSING'),
                          ({'f1': 99999.0}, 'M2X_PAIR_FORWARD_INCONSISTENT'),
                          ({'expiry_regime': 'WEEKLY'}, 'M2X_EXPIRY_REGIME_MIXED'),
                          ({'expiry': '2026-10-28'}, 'M2X_PAIR_AFTER_EXPIRY'),
                          ({'horizon': {'name': '30m', 'kind': 'SAME_DAY', 'duration_ms': 1800000}},
                           'M2_PAIR_HORIZON_MISMATCH')):
            with self.assertRaises(fc.EvidenceError) as cm:
                xfit(xpairs(**over))
            self.assertEqual(str(cm.exception), why)
        with self.assertRaises(fc.EvidenceError):
            xfit(xpairs(), regime=None)
        thin = xfit(xpairs(days=('2026-10-29', '2026-10-30')))
        self.assertEqual(thin['status'], 'INSUFFICIENT_SUPPORT')


# ------------------------------------------------------------------------------------------------ Forecast completion B
class B_SessionBlockBootstrap(_Store):
    def paths(self, bad_session_value):
        tp, ss = {}, []
        for i in range(60):
            d = 'd%d' % (i % 6)
            v = bad_session_value if d == 'd0' else 100.0 + i
            tp['S%03d' % i] = [v, v]
            ss.append(d)
        return tp, ss

    def test_one_session_is_explicitly_unavailable(self):
        b = sel.policy_bootstrap({'S0': [1.0], 'S1': [2.0]}, ['d1', 'd1'], 'x')
        self.assertEqual((b['status'], b['lcb_rupees']), ('UNAVAILABLE_FEWER_THAN_2_SESSIONS', None))
        self.assertEqual(sel.bootstrap_refusal(b), 'BOOTSTRAP_UNAVAILABLE_FEWER_THAN_2_SESSIONS')

    def test_deterministic_and_whole_sessions_move_together(self):
        tp, ss = self.paths(-2000.0)
        a, b = sel.policy_bootstrap(tp, ss, 'seed'), sel.policy_bootstrap(tp, ss, 'seed')
        self.assertEqual(a, b)
        self.assertEqual((a['method'], a['replicates'], a['n_sessions']), (sel.BOOTSTRAP_METHOD, 200, 6))
        self.assertEqual(sel.bootstrap_refusal(a), 'BOOTSTRAP_LCB_NOT_POSITIVE')   # one bad session dominates the tail
        good = sel.policy_bootstrap(*self.paths(150.0), 'seed')
        self.assertGreater(good['lcb_rupees'], 0)
        self.assertIsNone(sel.bootstrap_refusal(good))

    def test_selection_and_admission_carry_the_bootstrap_gate(self):
        ch = self.selection['chosen']
        self.assertEqual(ch['bootstrap']['status'], 'OK')
        self.assertGreater(ch['bootstrap']['lcb_rupees'], 0)
        r = self.admit()
        self.assertEqual(r['economics']['bootstrap']['method'], sel.BOOTSTRAP_METHOD)
        self.assertGreater(r['economics']['bootstrap']['lcb_rupees'], 0)


# ------------------------------------------------------------------------------------------------ Codex F1 / F2
class F1LabelAvailabilityAndF2IvValidation(unittest.TestCase):
    def err(self, pairs):
        with self.assertRaises(fc.EvidenceError) as cm:
            xfit(pairs)
        return str(cm.exception)

    def test_f1_codex_case_second_maturity_field_is_refused_not_ignored(self):
        self.assertEqual(self.err(xpairs(label_matured_ms=T0 + 86400000)), 'M2X_LABEL_FIELD_AMBIGUOUS')

    def test_f1_future_label_availability_excludes_the_pair(self):
        r = xfit(xpairs(label_available_ms=T0 + 86400000))
        self.assertEqual((r['status'], r['n_pairs']), ('INSUFFICIENT_SUPPORT', 0))
        ok = xfit(xpairs())
        self.assertEqual((ok['status'], ok['label_availability'], ok['iv_unit']), ('OK', 'LABEL_AVAILABLE_MS_V1', se.IV_UNIT))
        self.assertLess(ok['model_cutoff_ms'], T0)

    def test_f1_missing_invalid_and_contradictory_availability(self):
        for v, why in ((None, 'M2X_PAIR_IDENTITY_MISSING'), (True, 'M2X_LABEL_AVAILABILITY_INVALID'),
                       (float(T0 - 10 ** 9), 'M2X_LABEL_AVAILABILITY_INVALID'),
                       (ms.ist_to_ms(datetime.fromisoformat('2026-10-29T10:00:00+05:30')), 'M2X_LABEL_AVAILABILITY_BEFORE_EXIT')):
            self.assertEqual(self.err(xpairs(label_available_ms=v)), why)

    def test_f2_codex_case_div_must_match_entry_and_exit_iv(self):
        self.assertEqual(self.err(xpairs(iv0=0.20, iv1=0.20, div=0.70)), 'M2X_PAIR_DIV_INCONSISTENT')

    def test_f2_missing_boolean_nonfinite_nonpositive_iv_and_units(self):
        for over, why in (({'iv1': None}, 'M2X_PAIR_IDENTITY_MISSING'), ({'iv0': True}, 'M2X_IV_INVALID'),
                          ({'iv0': float('nan')}, 'M2X_IV_INVALID'), ({'iv1': float('inf')}, 'M2X_IV_INVALID'),
                          ({'iv0': -0.1}, 'M2X_IV_INVALID'), ({'iv0': 0.0}, 'M2X_IV_INVALID'),
                          ({'iv_unit': 'PERCENT'}, 'M2X_IV_UNIT_INVALID'), ({'iv_unit': None}, 'M2X_PAIR_IDENTITY_MISSING')):
            self.assertEqual(self.err(xpairs(**over)), why, over)

    def test_f2_contract_metadata_option_type_and_strike(self):
        for over, why in (({'option_type': 'XX'}, 'M2X_OPTION_TYPE_INVALID'), ({'strike': -1.0}, 'M2X_STRIKE_INVALID'),
                          ({'strike': True}, 'M2X_STRIKE_INVALID'), ({'expiry': '25-11-2026'}, 'M2X_CONTRACT_METADATA_INVALID')):
            self.assertEqual(self.err(xpairs(**over)), why, over)
        bad = xpairs()
        bad[1] = dict(bad[1], instrument_key=bad[0]['instrument_key'])    # same key, different strike/type
        self.assertEqual(self.err(bad), 'M2X_CONTRACT_METADATA_CONFLICT')


class RegionGapAcrossExpiries(unittest.TestCase):
    def test_pooled_expiries_do_not_create_support_inside_the_gap(self):
        far = xpairs(days=('2026-10-20', '2026-10-21', '2026-10-22'))                       # Nov expiry, DTE 34-36
        near = [dict(q, instrument_key=q['instrument_key'] + '_OCT') for q in
                xpairs(days=('2026-10-13', '2026-10-14', '2026-10-15'), expiry='2026-10-28')]   # Oct expiry, DTE 13-15
        art = xfit(far + near)
        self.assertEqual(art['status'], 'OK')
        self.assertEqual(art['surface_support']['dte_days'], [13, 36])                      # pooled range contains 25 ...
        leg = [{'state': state(64500, 'CE', cutoff=T0), 'side': 'LONG'}]
        self.assertEqual(se.surface_refusal(art['surface_support'], leg, DEC, '2026-12-04'),  # ... but no series does
                         'M2_SURFACE_UNSUPPORTED_BUCKET:DTE_25_OUTSIDE_EVERY_EXPIRY_RANGE')


if __name__ == '__main__':
    unittest.main()
