"""Checkpoint 2, commit C: versioned decision + exit-plan schema, durable Paper lifecycle (REPLAY fixture + SYNTHETIC)."""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import C, SYNTHETIC_BUDGETS, T0, T1, fc, grid_states, ms, spot_path, state, synthetic_artifact, REMAINING_BASIS  # noqa: E402
import bnf_action_selector_v1 as sel  # noqa: E402
import bnf_decision_plan_v1 as dp  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

DEC = '2026-12-29'
H60 = dict(fc.supported_horizons(T0, DEC, C)['60m'], name='60m')
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC skewed draws (as in commit B tests)
FEE = fees.one_side_fee


def shifted(quotes, pts):
    """SYNTHETIC: move outer quote AND broker snapshot bid/ask together by pts (stays snapshot-consistent)."""
    out = {}
    for k, q in quotes.items():
        snap = dict(q['snapshot'], bid=q['snapshot']['bid'] + pts, ask=q['snapshot']['ask'] + pts)
        out[k] = dict(q, bid=q['bid'] + pts, ask=q['ask'] + pts, snapshot=snap)
    return out


def quotes_at(decision, t):
    out = {}
    for lg in decision['exit_contract']['legs']:
        # The capture fixture ends on 4 Dec. Construct a labelled synthetic fresh
        # quote for later lifecycle tests without pretending there was a capture.
        st = state(lg['strike'], lg['option_type'], cutoff=min(t, T0), keep_snapshot=True)
        snapshot = dict(st['_snapshot'])
        if t > T0:
            snapshot.update(generation_ts=ms.ms_to_ist(t).isoformat(),
                            generation_ts_raw=ms.ms_to_ist(t).isoformat(),
                            request_start_ms=t, receipt_ms=t, latency_ms=0)
        out[lg['instrument_key']] = dict(st['quote'], snapshot=snapshot)
    return out


def synthetic_monitor(d, pid, *, now_ms, leg_quotes, fee_fn, remaining_stats=None, **kwargs):
    """Bind explicitly synthetic policy-trigger fixtures to current verified test receipts."""
    if remaining_stats and remaining_stats.get("basis") == dp.CONTINUATION_BASIS:
        plan = dp.get_plan(d,pid)
        ec = dp._ec(plan)
        fills, _ = dp._fills(ec,leg_quotes,now_ms,dp.EXIT_ORDER_SIDE)
        stats = dict(remaining_stats)
        stats.update(plan_id=pid,admission_hash=plan["admission"]["admission_hash"],
                     model_id=se.M2_MODEL_ID,as_of_ms=now_ms,
                     exit_fills_hash=se.canon_hash(fills) if fills else None,
                     scenario_set_id="synthetic-tick-"+str(now_ms),
                     horizon_end_ms=min(ec["deadline_ms"],now_ms+60000))
        stats.setdefault("artifact_id","synthetic-qualified-control")
        stats.setdefault("horizon_identity",{"name":"60m"})
        remaining_stats = stats
    return dp.monitor(d,pid,now_ms=now_ms,leg_quotes=leg_quotes,fee_fn=fee_fn,
                      remaining_stats=remaining_stats,**kwargs)


class Plan(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.states = grid_states()
        ss = se.scenario_set(synthetic_artifact(se, BULL), cutoff_ms=T0, horizon=H60)
        cls.sel_enter = sel.select(cls.states, {DEC: 64500}, {'60m': ss}, fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=H60)
        m1 = se.scenario_set(se.m1_artifact(fit, session_date='2026-12-04', horizon_name='60m', cutoff_ms=T0),
                             cutoff_ms=T0, horizon=H60)
        cls.sel_wait = sel.select(cls.states, {DEC: 64500}, {'60m': m1}, fee_fn=FEE, budgets=sel.unset_budgets(), calendar=C)

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='cp2_plan_')
        self.d = os.path.join(self.root, dp.STATE_DIR_NAME)
        self.enter = dp.build_decision(self.sel_enter, cutoff_ms=T0, session_date='2026-12-04',
                                       input_provenance={'label': 'SYNTHETIC_ARTIFACT_REPLAY_QUOTES'})

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def admit(self, dec=None, **kw):
        dec = dec or self.enter
        return dp.admit(self.d, dec, now_ms=T0 + 1000, admission_quotes=quotes_at(dec, T0), fee_fn=FEE,
                        **dict({'external_open_risk_rupees': 0.0}, **kw))   # SYNTHETIC: no legacy exposure

    # --- schema ------------------------------------------------------------------------------------------
    def test_enter_schema_separates_risk_fields_and_sets_pre_expiry_deadline(self):
        e = self.enter
        self.assertEqual((e['schema'], e['action'], e['authority']), (dp.SCHEMA, 'ENTER', 'RESEARCH_ONLY'))
        dp.verify_decision(e)
        ec = e['exit_contract']
        for k in ('planned_target_rupees', 'planned_stop_rupees', 'worst_case_loss_rupees',
                  'affordability_capital_rupees', 'required_margin_rupees'):
            self.assertIn(k, ec)
        self.assertNotEqual(ec['planned_stop_rupees'], ec['worst_case_loss_rupees'])
        self.assertEqual(ec['deadline_ms'], ec['pre_expiry_deadline_ms'])
        self.assertEqual(ec['initial_outlook_ms'], T1)
        self.assertEqual(ec['planned_exit_ms'], T1)
        self.assertTrue(ec['deadline_ist'].startswith('2026-12-29T15:15'))
        self.assertTrue(ms.ms_to_ist(ec['pre_expiry_deadline_ms']).isoformat().startswith('2026-12-29T15:15'))
        p = e['entry_provenance']
        self.assertEqual(p['scenario_set_id'], self.sel_enter['chosen']['scenario_set_id'])
        self.assertTrue(all(lg['capture_id'] for lg in p['legs']))
        self.assertEqual(p['budgets']['settings_source'], 'SYNTHETIC_TEST_SETTINGS')
        self.assertEqual(e['trade_card']['decision_id'], e['decision_id'])
        self.assertEqual(e['notification']['decision_id'], e['decision_id'])
        again = dp.build_decision(self.sel_enter, cutoff_ms=T0, session_date='2026-12-04',
                                  input_provenance={'label': 'SYNTHETIC_ARTIFACT_REPLAY_QUOTES'})
        self.assertEqual(again['decision_id'], e['decision_id'])           # deterministic

    def test_wait_decision_from_replay_unset_budgets(self):
        w = dp.build_decision(self.sel_wait, cutoff_ms=T0, session_date='2026-12-04')
        self.assertEqual((w['action'], w['exit_contract']), ('WAIT', None))
        self.assertTrue(w['trade_card']['why'])
        self.assertTrue(w['notification']['body'].startswith('WAIT: '))
        with self.assertRaisesRegex(dp.PlanError, 'NOT_AN_ENTER_DECISION'):
            dp.admit(self.d, w, now_ms=T0 + 1000, admission_quotes={}, fee_fn=FEE, external_open_risk_rupees=0.0)

    # --- admission ---------------------------------------------------------------------------------------
    def test_admission_paper_only_fresh_evidence_idempotent(self):
        with self.assertRaisesRegex(dp.PlanError, 'REAL_DISABLED'):
            self.admit(real_enabled=True)
        with self.assertRaisesRegex(dp.PlanError, 'PAPER_MODE_REQUIRED'):
            self.admit(paper_mode=False)
        bad = copy.deepcopy(self.enter)
        bad['exit_contract']['planned_stop_rupees'] = -1.0
        with self.assertRaisesRegex(dp.PlanError, 'DECISION_HASH_MISMATCH'):
            self.admit(bad)
        with self.assertRaisesRegex(dp.PlanError, 'DECISION_TOO_OLD'):
            dp.admit(self.d, self.enter, now_ms=T0 + 400000, admission_quotes=quotes_at(self.enter, T0), fee_fn=FEE, external_open_risk_rupees=0.0)
        research = {k: dict(q, quote_basis='RESEARCH_LTP') for k, q in quotes_at(self.enter, T0).items()}
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_EVIDENCE_INVALID'):
            dp.admit(self.d, self.enter, now_ms=T0 + 1000, admission_quotes=research, fee_fn=FEE, external_open_risk_rupees=0.0)
        self.assertEqual(self.admit()['status'], 'ADMITTED')
        self.assertEqual(self.admit()['status'], 'ALREADY_ADMITTED')
        self.assertEqual(dp.recover(self.d, now_ms=T0 + 2000)['n_plans'], 1)
        self.assertAlmostEqual(dp.open_worst_case_rupees(self.d), -self.enter['exit_contract']['worst_case_loss_rupees'])

    def test_store_dir_and_isolation_from_manual_paper(self):
        with self.assertRaisesRegex(dp.PlanError, 'STATE_DIR_INVALID'):
            dp.admit(os.path.join(self.root, 'single_leg_v1'), self.enter, now_ms=T0, admission_quotes={}, fee_fn=FEE, external_open_risk_rupees=0.0)
        self.admit()
        self.assertEqual(sorted(os.listdir(self.root)), [dp.STATE_DIR_NAME])
        with open(dp.__file__) as f:
            src = f.read()
        for forbidden in ('import single_leg_store_v1', 'from single_leg_store_v1', 'position_state_contract',
                          'real_enabled=True'):
            self.assertNotIn(forbidden, src)                                # no write path into manual Paper / Real

    # --- lifecycle ---------------------------------------------------------------------------------------
    def test_callable_path_enter_hold_deadline_exit_close_once(self):
        """forecast -> candidate economics -> ENTER -> Paper admit -> HOLD -> EXIT_DEADLINE -> close (once)."""
        self.assertEqual(self.sel_enter['action'], 'ENTER')
        pid = self.admit()['plan_id']
        hold = dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=quotes_at(self.enter, T0), fee_fn=FEE,
                          remaining_stats={'basis': REMAINING_BASIS, 'mean': 100.0, 'p10_var10': -50.0})
        self.assertEqual(hold['action'], 'HOLD')
        outlook = self.enter['exit_contract']['initial_outlook_ms']
        self.assertEqual(dp.monitor(self.d, pid, now_ms=outlook, leg_quotes=quotes_at(self.enter, outlook), fee_fn=FEE)['action'], 'HOLD')
        T1 = self.enter['exit_contract']['deadline_ms']
        ex = dp.monitor(self.d, pid, now_ms=T1, leg_quotes=quotes_at(self.enter, T1), fee_fn=FEE)
        self.assertEqual((ex['action'], ex['trigger']), ('EXIT', 'EXIT_DEADLINE'))
        c1 = dp.close(self.d, pid, close_id='c1', now_ms=T1, leg_quotes=quotes_at(self.enter, T1), fee_fn=FEE,
                      trigger='EXIT_DEADLINE')
        self.assertEqual(c1['status'], 'CLOSED')
        self.assertAlmostEqual(c1['close']['net_rupees'], ex['close_now']['net_rupees'])
        c2 = dp.close(self.d, pid, close_id='c2', now_ms=T1 + 5000, leg_quotes=quotes_at(self.enter, T1), fee_fn=FEE,
                      trigger='EXIT_DEADLINE')
        self.assertEqual((c2['status'], c2['close']), ('ALREADY_CLOSED', c1['close']))
        self.assertEqual(dp.monitor(self.d, pid, now_ms=T1 + 6000, leg_quotes={}, fee_fn=FEE)['action'], 'CLOSED')
        self.assertEqual(dp.recover(self.d, now_ms=T1 + 7000)['open'], [])

    def test_session_evidence_links_observed_quotes_fill_and_refusal_to_decisions(self):
        import session_evidence_v1 as evidence
        import bnf_admit_request_v1 as requests

        session = ms.ms_to_ist(T0).date().isoformat()
        pid = self.admit()['plan_id']
        now = T0 + 60000
        observed = dp.monitor(self.d, pid, now_ms=now, leg_quotes=quotes_at(self.enter, now), fee_fn=FEE)
        self.assertEqual(observed['action'], 'HOLD')
        closed = dp.close(self.d, pid, close_id='close-evidence', now_ms=now + 2000,
                          leg_quotes=quotes_at(self.enter, now), fee_fn=FEE, trigger='EXIT_MANUAL')
        with open(os.path.join(self.root, requests.LEDGER_FILE), 'w') as f:
            json.dump({'requests': {'r': {'decision_id': pid, 'history': [
                {'ms': now, 'status': 'REFUSED', 'reason': 'ADMISSION_ECONOMICS_REFUSED'},
                {'ms': now + 86400000, 'status': 'REFUSED', 'reason': 'NEXT_SESSION'},
            ]}}}, f)
        lifecycle = evidence._bnf_lifecycle_part(self.root, session)
        self.assertEqual(lifecycle['plan_store'], 'PRESENT')
        self.assertEqual([r['status'] for r in lifecycle['admission_attempts']], ['REFUSED'])
        exported, = lifecycle['plans']
        monitoring, = [u for u in exported['updates'] if u['kind'] == 'MONITOR']
        self.assertEqual(exported['decision_id'], pid)
        self.assertEqual(monitoring['close_observation'], observed['close_now'])
        self.assertTrue(all(f['capture_id'] for f in monitoring['close_observation']['exit_fills'].values()))
        self.assertEqual(exported['close']['net_rupees'], closed['close']['net_rupees'])
        other = evidence._bnf_lifecycle_part(self.root, '2026-12-08')
        self.assertEqual(other['plans'], [])

    def test_missing_or_stale_quotes_give_exit_pending_then_single_close(self):
        pid = self.admit()['plan_id']
        T1 = self.enter['exit_contract']['deadline_ms']
        stale = quotes_at(self.enter, T0)
        r = dp.monitor(self.d, pid, now_ms=T1, leg_quotes=stale, fee_fn=FEE)
        self.assertEqual((r['action'], r['trigger'], r['plan_status']), ('EXIT_PENDING', 'EXIT_DEADLINE', 'EXIT_PENDING'))
        self.assertIn('SNAPSHOT_STALE', r['reason'])
        self.assertEqual(dp.monitor(self.d, pid, now_ms=T1 + 1, leg_quotes={}, fee_fn=FEE)['action'], 'EXIT_PENDING')
        self.assertEqual(dp.close(self.d, pid, close_id='x', now_ms=T1 + 2, leg_quotes={}, fee_fn=FEE,
                                  trigger='EXIT_DEADLINE')['status'], 'EXIT_PENDING')
        done = dp.close(self.d, pid, close_id='y', now_ms=T1 + 3, leg_quotes=quotes_at(self.enter, T1), fee_fn=FEE,
                        trigger='EXIT_DEADLINE')
        self.assertEqual(done['status'], 'CLOSED')
        self.assertEqual(dp.close(self.d, pid, close_id='y', now_ms=T1 + 4, leg_quotes=quotes_at(self.enter, T1),
                                  fee_fn=FEE, trigger='EXIT_DEADLINE')['status'], 'ALREADY_CLOSED')

    def test_forecast_decay_target_and_stop_triggers(self):
        # Gemini B5: the first trigger is now a durable exit intent, so each trigger is exercised on a fresh plan.
        q = quotes_at(self.enter, T0)
        cases = [({}, shifted(q, 400.0), 'EXIT_TARGET'), ({}, shifted(q, -100.0), 'EXIT_STOP')]
        for kw, lq, want in cases:
            shutil.rmtree(self.d, ignore_errors=True)
            pid = self.admit()['plan_id']
            r = dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=lq, fee_fn=FEE, **kw)
            self.assertEqual((r['trigger'], r['plan_status']), (want, 'EXIT_PENDING'))

    def test_continuation_rebases_to_actual_entry_and_close_now(self):
        pid = self.admit()['plan_id']
        now = T0 + 60000
        states = {}
        current = quotes_at(self.enter, now)
        for leg in self.enter['exit_contract']['legs']:
            st = state(leg['strike'], leg['option_type'], cutoff=T0, keep_snapshot=True)
            st['cutoff_ms'] = now
            st['quote'] = current[leg['instrument_key']]
            st['_snapshot'] = current[leg['instrument_key']]['snapshot']
            states[leg['instrument_key']] = st
        with open(os.path.join(self.d, dp.DOC)) as f:
            ec = json.load(f)['plans'][0]['admission']['exit_contract']
        fills, why = dp._fills(ec, current, now, dp.EXIT_ORDER_SIDE)
        self.assertIsNone(why)
        close_now = dp._close_now(ec, fills, now, FEE)['net_rupees']
        fake_legs = [dict(instrument_key=leg['instrument_key'], entry_px=leg['entry_px'] + 5.0)
                     for leg in ec['legs']]
        evaluated = {'t1_ms': now + 60000, 'legs': fake_legs, 'entry_fee_rupees': 12.0,
                     'tick_pnl_by_sid': {'a': [100.0], 'b': [200.0]},
                     'scenario_sessions': ['2026-11-30', '2026-12-01'], 'scenario_set_id': 'synthetic'}
        with patch.object(dp.se, 'evaluate_structure', return_value=evaluated):
            result = dp.continuation_forecast(self.d, pid, now_ms=now, states_by_key=states,
                                              scenario_set={}, fee_fn=FEE)
        adjustment = 5.0 * ec['units'] * sum(1 if leg['side'] == 'LONG' else -1 for leg in ec['legs'])
        expected = 150.0 + adjustment + 12.0 - ec['entry_fee_rupees'] - close_now
        self.assertAlmostEqual(result['mean'], expected)
        self.assertEqual(result['basis'], dp.CONTINUATION_BASIS)
        states[next(iter(states))]['cutoff_ms'] = now - 1
        with self.assertRaisesRegex(dp.PlanError, 'CONTINUATION_STATE_MISSING_OR_STALE'):
            dp.continuation_forecast(self.d, pid, now_ms=now, states_by_key=states, scenario_set={}, fee_fn=FEE)

    def test_continuation_prices_real_scenarios_for_admitted_position(self):
        pid = self.admit()['plan_id']
        now = T0 + 2000
        states = {}
        for leg in self.enter['exit_contract']['legs']:
            st = state(leg['strike'], leg['option_type'], cutoff=T0, keep_snapshot=True)
            st['cutoff_ms'] = now
            states[leg['instrument_key']] = st
        horizon = dict(fc.supported_horizons(now, DEC, C)['60m'], name='60m')
        artifact = synthetic_artifact(se, BULL, cutoff=now)
        scenarios = se.scenario_set(artifact, cutoff_ms=now, horizon=horizon, calendar=C)
        result = dp.continuation_forecast(self.d, pid, now_ms=now, states_by_key=states,
                                          scenario_set=scenarios, fee_fn=FEE, calendar=C)
        self.assertEqual(result['scenario_set_id'], scenarios['scenario_set_id'])
        self.assertEqual(result['session_statistics']['n'], 64)
        self.assertEqual(result['basis'], dp.CONTINUATION_BASIS)
        request = json.dumps({'plan_id': pid, 'states_by_key': states, 'scenario_set': scenarios})
        monitored = json.loads(dp.monitor_json(self.d, request, now))
        self.assertIn(monitored['action'], ('HOLD', 'EXIT'))
        self.assertEqual(monitored['continuation']['scenario_set_id'], scenarios['scenario_set_id'])
        self.assertIsNone(monitored['continuation_refusal'])

    def test_monitor_rejects_changed_forecast_quote_and_keeps_stop_checks(self):
        pid = self.admit()['plan_id']
        now = T0 + 60000
        q = quotes_at(self.enter, now)
        stats = {'basis': dp.CONTINUATION_BASIS, 'mean': -10000.0, 'p10_var10': -12000.0,
                 'as_of_ms': now - 1, 'exit_fills_hash': 'old'}
        result = dp.monitor(self.d, pid, now_ms=now, leg_quotes=q, fee_fn=FEE, remaining_stats=stats)
        self.assertEqual((result['action'], result['reason']), ('HOLD', 'CONTINUATION_SNAPSHOT_CHANGED'))
        result = dp.monitor(self.d, pid, now_ms=now + 300000,
                            leg_quotes=shifted(quotes_at(self.enter, now + 300000), -100.0),
                            fee_fn=FEE, remaining_stats=stats)
        self.assertEqual(result['trigger'], 'EXIT_STOP')

    def test_forecast_refusal_does_not_prevent_target_exit(self):
        pid = self.admit()['plan_id']
        now = T0 + 60000
        states = {}
        for leg in self.enter['exit_contract']['legs']:
            st = state(leg['strike'], leg['option_type'], cutoff=T0, keep_snapshot=True)
            q = shifted(quotes_at(self.enter, now), 400.0)[leg['instrument_key']]
            st['cutoff_ms'], st['quote'], st['_snapshot'] = now, q, q['snapshot']
            states[leg['instrument_key']] = st
        with patch.object(dp.se, 'evaluate_structure', side_effect=fc.EvidenceError('NO_FORECAST')):
            result = dp.forecast_and_monitor(self.d, pid, now_ms=now, states_by_key=states,
                                             scenario_set={}, fee_fn=FEE)
        self.assertEqual(result['trigger'], 'EXIT_TARGET')
        self.assertEqual(result['continuation_refusal'], 'NO_FORECAST')

    def test_json_quote_targets_and_restart_recovery(self):
        self.assertEqual(json.loads(dp.quote_targets_json(self.d))['plans'], [])
        pid = self.admit()['plan_id']
        target = json.loads(dp.quote_targets_json(self.d))['plans'][0]
        self.assertEqual(target['plan_id'], pid)
        self.assertEqual(target['status'], 'OPEN')
        self.assertEqual(target['instrument_keys'], [leg['instrument_key'] for leg in self.enter['exit_contract']['legs']])
        deadline = self.enter['exit_contract']['deadline_ms']
        recovered = json.loads(dp.recover_json(self.d, deadline))
        self.assertEqual(recovered['exit_intents'][pid], 'EXIT_DEADLINE')
        self.assertEqual(json.loads(dp.quote_targets_json(self.d))['plans'][0]['status'], 'EXIT_PENDING')

    def test_monitor_captures_builds_states_for_the_admitted_contract(self):
        pid = self.admit()['plan_id']
        now = T0 + 2000
        fixture = os.path.join(os.path.dirname(__file__), 'fixtures', 'bnf_forecast_step1',
                               'captures_20261204.json')
        with open(fixture) as f:
            captures = json.load(f)
        horizon = dict(fc.supported_horizons(now, DEC, C)['60m'], name='60m')
        scenarios = se.scenario_set(synthetic_artifact(se, BULL, cutoff=now), cutoff_ms=now,
                                    horizon=horizon, calendar=C)
        request = json.dumps({'plan_id': pid, 'captures': captures, 'rate': 0.0,
                              'rate_provenance': 'SYNTHETIC_TEST', 'scenario_set': scenarios})
        result = json.loads(dp.monitor_captures_json(self.d, request, now))
        self.assertEqual(result['state_refusals'], {})
        self.assertEqual(result['continuation']['scenario_set_id'], scenarios['scenario_set_id'])
        self.assertIn(result['action'], ('HOLD', 'EXIT'))
        with self.assertRaisesRegex(dp.PlanError, 'MONITOR_CAPTURES_INVALID'):
            dp.monitor_captures_json(self.d, json.dumps({'plan_id': pid, 'captures': [{}]}), now)

    def test_capture_monitor_keeps_exit_quote_when_rate_missing(self):
        pid = self.admit()['plan_id']
        now = T0 + 2000
        fixture = os.path.join(os.path.dirname(__file__), 'fixtures', 'bnf_forecast_step1',
                               'captures_20261204.json')
        with open(fixture) as f:
            captures = json.load(f)
        request = json.dumps({'plan_id': pid, 'captures': captures})
        result = json.loads(dp.monitor_captures_json(self.d, request, now))
        self.assertIsNotNone(result['close_now'])
        self.assertTrue(result['state_refusals'])
        self.assertIsNotNone(result['continuation_refusal'])

    def test_monitor_json_handles_missing_forecast_and_malformed_request(self):
        pid = self.admit()['plan_id']
        now = T0 + 60000
        states = {}
        for leg in self.enter['exit_contract']['legs']:
            st = state(leg['strike'], leg['option_type'], cutoff=T0, keep_snapshot=True)
            q = shifted(quotes_at(self.enter, now), 400.0)[leg['instrument_key']]
            st['cutoff_ms'], st['quote'], st['_snapshot'] = now, q, q['snapshot']
            states[leg['instrument_key']] = st
        request = json.dumps({'plan_id': pid, 'states_by_key': states})
        result = json.loads(dp.monitor_json(self.d, request, now))
        self.assertEqual(result['trigger'], 'EXIT_TARGET')
        self.assertEqual(result['continuation_refusal'], 'CONTINUATION_SCENARIO_SET_MISSING')
        with self.assertRaisesRegex(dp.PlanError, 'MONITOR_REQUEST_INVALID'):
            dp.monitor_json(self.d, '{', now)

    def test_continuation_requires_two_fresh_ticks_and_survives_restart(self):
        pid = self.admit()['plan_id']
        stats = {'basis': dp.CONTINUATION_BASIS, 'mean': -10000.0, 'p10_var10': -12000.0}
        t = T0 + 300000
        first = synthetic_monitor(self.d, pid, now_ms=t, leg_quotes=quotes_at(self.enter, t), fee_fn=FEE,
                           remaining_stats=stats)
        self.assertEqual(first['action'], 'HOLD')
        self.assertEqual(dp.recover(self.d, now_ms=t + 1)['open'], [(pid, 'OPEN')])
        second = synthetic_monitor(self.d, pid, now_ms=t + 300000, leg_quotes=quotes_at(self.enter, t + 300000),
                            fee_fn=FEE, remaining_stats=stats)
        self.assertEqual((second['action'], second['trigger']), ('EXIT', 'EXIT_THESIS_INVALIDATED'))
        self.assertEqual(dp.recover(self.d, now_ms=t + 300001)['open'], [(pid, 'EXIT_PENDING')])

    def test_continuation_noise_and_missing_quote_reset_confirmation(self):
        pid = self.admit()['plan_id']
        adverse = {'basis': dp.CONTINUATION_BASIS, 'mean': -10000.0, 'p10_var10': -12000.0}
        quiet = {'basis': dp.CONTINUATION_BASIS, 'mean': -0.01, 'p10_var10': -10.0}
        t = T0 + 300000
        for offset, quotes, stats in [
                (0, quotes_at(self.enter, t), adverse),
                (300000, {}, adverse),
                (600000, quotes_at(self.enter, t + 600000), adverse),
                (900000, quotes_at(self.enter, t + 900000), quiet),
                (1200000, quotes_at(self.enter, t + 1200000), adverse)]:
            result = synthetic_monitor(self.d, pid, now_ms=t + offset, leg_quotes=quotes, fee_fn=FEE,
                                remaining_stats=stats)
            self.assertEqual(result['action'], 'HOLD')
        result = synthetic_monitor(self.d, pid, now_ms=t + 1500000,
                            leg_quotes=quotes_at(self.enter, t + 1500000), fee_fn=FEE,
                            remaining_stats=adverse)
        self.assertEqual(result['trigger'], 'EXIT_THESIS_INVALIDATED')

    def test_old_forecast_basis_does_not_exit_new_plan(self):
        pid = self.admit()['plan_id']
        stats = {'basis': REMAINING_BASIS, 'mean': -1.0, 'p10_var10': -1e9}
        result = dp.monitor(self.d, pid, now_ms=T0 + 60000, leg_quotes=quotes_at(self.enter, T0 + 60000),
                            fee_fn=FEE, remaining_stats=stats)
        self.assertEqual(result['action'], 'HOLD')

    def test_append_only_forecast_updates_and_tamper_detection(self):
        pid = self.admit()['plan_id']
        u1 = dp.append_forecast_update(self.d, pid, now_ms=T0 + 300000, model_version='M1', remaining_stats={'basis': REMAINING_BASIS, 'mean': 1.0, 'p10_var10': -1.0})
        u2 = dp.append_forecast_update(self.d, pid, now_ms=T0 + 600000, model_version='M1', remaining_stats={'basis': REMAINING_BASIS, 'mean': 2.0, 'p10_var10': -1.0})
        self.assertEqual((u1['entry_decision_id'], u2['prev_hash']), (pid, u1['hash']))
        path = os.path.join(self.d, dp.DOC)
        with open(path) as f:
            doc = json.load(f)
        self.assertEqual(doc['plans'][0]['decision'], self.enter)          # entry forecast immutable
        doc['plans'][0]['updates'][1]['remaining_stats']['mean'] = 99.0
        with open(path, 'w') as f:
            f.write(json.dumps(doc))
        with self.assertRaisesRegex(dp.PlanError, 'UPDATE_CHAIN_BROKEN:1'):
            dp.recover(self.d, now_ms=T0 + 700000)

    def test_restart_recovery_overdue_and_corrupt_store(self):
        pid = self.admit()['plan_id']
        r = dp.recover(self.d, now_ms=T0 + 120000)
        self.assertEqual(r['open'], [(pid, 'OPEN')])
        T1 = self.enter['exit_contract']['deadline_ms']
        r = dp.recover(self.d, now_ms=T1 + 60000)                          # app restarted after the deadline
        self.assertEqual(r['open'], [(pid, 'EXIT_PENDING')])
        self.assertEqual(dp.recover(self.d, now_ms=T1 + 61000)['open'], [(pid, 'EXIT_PENDING')])
        with open(os.path.join(self.d, dp.DOC), 'w') as f:
            f.write('{not json')
        with self.assertRaisesRegex(dp.PlanError, 'STORE_CORRUPT'):
            dp.recover(self.d, now_ms=T1)
        with self.assertRaisesRegex(dp.PlanError, 'STORE_CORRUPT'):
            self.admit()


if __name__ == '__main__':
    unittest.main()
