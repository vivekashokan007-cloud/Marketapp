"""PR #51 corrections (Codex via Vivek, 15:41 IST 5 Dec 2026): direct regressions for the three review cases.
C1 invalid budget / open-risk / margin values; C2 actual Paper fills at admission; C3 horizon + expiry binding."""
import copy
import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import (C, SYNTHETIC_BUDGETS, T0, T1, fc, grid_states, ms, state, synthetic_artifact,  # noqa: E402
                             synthetic_m2_pairs)
import bnf_action_selector_v1 as sel  # noqa: E402
import bnf_decision_plan_v1 as dp  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

DEC = '2026-12-29'
FEE = fees.one_side_fee
HZ = fc.supported_horizons(T0, DEC, C)
H60 = dict(HZ['60m'], name='60m')
HNEXT = dict(HZ['next_session'], name='next_session')
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC (same draws as the commit B/C tests)


def bull_sset():
    return se.scenario_set(synthetic_artifact(se, BULL), cutoff_ms=T0, horizon=H60)


def shifted(quotes, pts, snapshot=True):
    out = {}
    for k, q in quotes.items():
        snap = dict(q['snapshot'], bid=q['snapshot']['bid'] + pts, ask=q['snapshot']['ask'] + pts) if snapshot \
            else q['snapshot']
        out[k] = dict(q, bid=q['bid'] + pts, ask=q['ask'] + pts, snapshot=snap)
    return out


def quotes_at(decision, t):
    out = {}
    for lg in decision['exit_contract']['legs']:
        st = state(lg['strike'], lg['option_type'], cutoff=t, keep_snapshot=True)
        out[lg['instrument_key']] = dict(st['quote'], snapshot=st['_snapshot'])
    return out


# ------------------------------------------------------------------------------------------------ C1
class C1InvalidSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.states, cls.ss = grid_states(), bull_sset()

    def run_sel(self, budgets, **kw):
        return sel.select(self.states, {DEC: 64500}, {'60m': self.ss}, fee_fn=FEE, budgets=budgets, calendar=C, **kw)

    def test_codex_case_all_four_budgets_nan_is_wait_with_explicit_codes(self):
        self.assertEqual(self.run_sel(SYNTHETIC_BUDGETS)['action'], 'ENTER')            # control
        out = self.run_sel(dict(SYNTHETIC_BUDGETS, **{k: float('nan') for k in sel.BUDGET_KEYS}))
        self.assertEqual((out['action'], out['n_eligible']), ('WAIT', 0))
        for k in sel.BUDGET_KEYS:
            self.assertEqual(out['binding_refusal_counts']['BUDGET_INVALID:' + k], out['n_candidates'])

    def test_each_invalid_budget_value_refuses_and_unset_stays_explicit(self):
        for bad in (float('nan'), float('inf'), -float('inf'), 0, 0.0, -1.0, True, False, '20000', [1]):
            for k in sel.BUDGET_KEYS:
                out = self.run_sel(dict(SYNTHETIC_BUDGETS, **{k: bad}))
                self.assertEqual(out['action'], 'WAIT', (k, bad))
                self.assertEqual(out['binding_refusal_counts'].get('BUDGET_INVALID:' + k), out['n_candidates'], (k, bad))
        out = self.run_sel(dict(SYNTHETIC_BUDGETS, max_loss_budget_rupees=None))
        self.assertIn('LOSS_BUDGET_UNSET:max_loss_budget_rupees', out['binding_refusal_counts'])
        self.assertNotIn('BUDGET_INVALID:max_loss_budget_rupees', out['binding_refusal_counts'])
        self.assertEqual(sel.validate_budgets('x'), ({}, ['BUDGETS_NOT_A_MAPPING']))
        self.assertEqual(self.run_sel(None)['binding_refusal_counts']['BUDGETS_NOT_A_MAPPING'], 30)

    def test_open_risk_must_be_finite_nonnegative_number(self):
        for bad in (float('nan'), float('inf'), -1.0, True, '0', None):
            out = self.run_sel(SYNTHETIC_BUDGETS, open_worst_case_rupees=bad)
            self.assertEqual(out['action'], 'WAIT', bad)
            self.assertEqual(out['binding_refusal_counts']['OPEN_RISK_INVALID'], out['n_candidates'], bad)
        self.assertEqual(self.run_sel(SYNTHETIC_BUDGETS, open_worst_case_rupees=0)['action'], 'ENTER')

    def test_margin_evidence_must_be_finite_nonnegative_and_integer_time(self):
        cands = sel.candidate_structures(self.states, {DEC: 64500})
        shorts = [c['candidate_id'] for c in cands if any(l['side'] == 'SHORT' for l in c['legs'])]
        for req, asof in ((float('nan'), T0 - 1000), (float('inf'), T0 - 1000), (-5.0, T0 - 1000), (True, T0 - 1000),
                          ('90000', T0 - 1000), (90000.0, True), (90000.0, float(T0 - 1000))):
            ev = {c: {'required_margin_rupees': req, 'as_of_ms': asof, 'includes_debit': False} for c in shorts}
            out = self.run_sel(SYNTHETIC_BUDGETS, margin_evidence=ev)
            rows = {r['candidate_id']: r for r in out['candidates']}
            for c in shorts:
                self.assertIn('MARGIN_EVIDENCE_INVALID', rows[c]['refusals'], (req, asof))
                self.assertIsNone(rows[c]['required_margin_rupees'])
        ok = {c: {'required_margin_rupees': 0.0, 'as_of_ms': T0 - 1000, 'includes_debit': False} for c in shorts}
        rows = {r['candidate_id']: r for r in self.run_sel(SYNTHETIC_BUDGETS, margin_evidence=ok)['candidates']}
        self.assertTrue(all('MARGIN_EVIDENCE_INVALID' not in rows[c]['refusals'] for c in shorts))


# ------------------------------------------------------------------------------------------------ C2
class C2ActualAdmissionFills(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Gemini B8 changed the ranking (path-dependent economics); the Codex case is kept on its exact contract by
        # selecting from the 64600 CE state alone (still ENTER under the new gates).
        g = grid_states()
        selection = sel.select({(DEC, 64600.0, 'CE'): g[(DEC, 64600.0, 'CE')]}, {DEC: 64500}, {'60m': bull_sset()},
                               fee_fn=FEE, budgets=SYNTHETIC_BUDGETS, calendar=C)
        cls.dec = dp.build_decision(selection, cutoff_ms=T0, session_date='2026-12-04')

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='cp2_corr_')
        self.d = os.path.join(self.root, dp.STATE_DIR_NAME)
        self.q0 = quotes_at(self.dec, T0)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def admit(self, quotes):
        return dp.admit(self.d, self.dec, now_ms=T0 + 1000, admission_quotes=quotes, fee_fn=FEE,
                        external_open_risk_rupees=0.0)   # SYNTHETIC: no legacy exposure

    def test_adverse_fill_with_negative_edge_is_refused_and_nothing_stored(self):
        lg = self.dec['exit_contract']['legs'][0]
        self.assertEqual((lg['strike'], lg['option_type'], lg['entry_px']), (64600.0, 'CE', 1044.85))
        q = shifted(self.q0, 500.0)
        self.assertEqual(q[lg['instrument_key']]['snapshot']['ask'], 1544.85)
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_ECONOMICS_REFUSED:.*LCB_NOT_POSITIVE'):
            self.admit(q)
        self.assertEqual(dp.recover(self.d, now_ms=T0 + 2000), {'open': [], 'n_plans': 0, 'exit_intents': {}})

    def test_outer_quote_change_without_snapshot_is_refused(self):
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_EVIDENCE_INVALID:.*QUOTE_SNAPSHOT_MISMATCH'):
            self.admit(shifted(self.q0, -20.0, snapshot=False))

    def test_favorable_fill_is_recorded_and_economics_recomputed_from_original_forecast(self):
        key = self.dec['exit_contract']['legs'][0]['instrument_key']
        r = self.admit(shifted(self.q0, -20.0))
        self.assertEqual(r['status'], 'ADMITTED')
        f = r['fills'][0]
        self.assertEqual((f['fill_px'], f['decision_entry_px'], f['order_side']), (1024.85, 1044.85, 'BUY'))
        eco, ec0 = r['economics'], self.dec['exit_contract']
        fee_actual = FEE(0.0, 1024.85, 1, 30, '2026-12-04')
        self.assertAlmostEqual(eco['entry_fee_rupees'], fee_actual)
        shift = 30 * 20.0 + ec0['entry_fee_rupees'] - fee_actual
        self.assertAlmostEqual(eco['planned_target_rupees'], ec0['planned_target_rupees'] + shift, places=6)
        self.assertAlmostEqual(eco['planned_stop_rupees'], ec0['planned_stop_rupees'] + shift, places=6)
        exit_fee = FEE(0.05, 0.0, 1, 30, '2026-12-04')
        self.assertGreater(exit_fee, 0)
        self.assertAlmostEqual(eco['worst_case_loss_rupees'], -(30 * 1024.85 + fee_actual + exit_fee), places=6)
        self.assertAlmostEqual(eco['affordability_capital_rupees'], 30 * 1024.85 + fee_actual, places=6)
        with open(os.path.join(self.d, dp.DOC)) as fh:
            plan = json.load(fh)['plans'][0]
        self.assertEqual(plan['decision'], self.dec)                                  # forecast provenance intact
        self.assertEqual(plan['decision']['exit_contract']['legs'][0]['entry_px'], 1044.85)
        adm = plan['admission']
        self.assertEqual((adm['entry_decision_id'], adm['entry_decision_hash']),
                         (self.dec['decision_id'], self.dec['decision_hash']))
        self.assertEqual(adm['exit_contract']['legs'][0]['entry_px'], 1024.85)
        self.assertEqual(adm['exit_contract']['basis'], 'ACTUAL_PAPER_FILLS')
        q1 = quotes_at(self.dec, T1)
        c = dp.close(self.d, self.dec['decision_id'], close_id='c', now_ms=T1, leg_quotes=q1, fee_fn=FEE,
                     trigger='EXIT_DEADLINE')
        bid1 = q1[key]['bid']
        self.assertAlmostEqual(c['close']['net_rupees'],
                               30 * (bid1 - 1024.85) - fee_actual - FEE(bid1, 0.0, 1, 30, '2026-12-04'), places=6)

    def test_small_adverse_fill_passes_with_recomputed_lower_target(self):
        r = self.admit(shifted(self.q0, 5.0))
        self.assertEqual(r['fills'][0]['fill_px'], 1049.85)
        self.assertLess(r['economics']['planned_target_rupees'], self.dec['exit_contract']['planned_target_rupees'])
        self.assertGreaterEqual(r['economics']['reward_to_risk'], 2.0)

    def test_duplicate_admission_keeps_first_fill_even_with_new_quotes(self):
        r1 = self.admit(shifted(self.q0, -20.0))
        r2 = self.admit(shifted(self.q0, -40.0))
        self.assertEqual((r2['status'], r2['admission_id']), ('ALREADY_ADMITTED', r1['admission_id']))
        with open(os.path.join(self.d, dp.DOC)) as fh:
            doc = json.load(fh)
        self.assertEqual(len(doc['plans']), 1)
        self.assertEqual(doc['plans'][0]['admission']['fills'][0]['fill_px'], 1024.85)

    def test_admission_record_tamper_detected(self):
        self.admit(self.q0)
        path = os.path.join(self.d, dp.DOC)
        with open(path) as fh:
            doc = json.load(fh)
        doc['plans'][0]['admission']['exit_contract']['legs'][0]['entry_px'] = 1.0
        with open(path, 'w') as fh:
            fh.write(json.dumps(doc))
        with self.assertRaisesRegex(dp.PlanError, 'ADMISSION_HASH_MISMATCH'):
            dp.recover(self.d, now_ms=T0 + 5000)

    def test_side_specific_fill_and_quantity(self):
        q = next(iter(self.q0.values()))
        buy, _ = ms.admission_fill(q, T0 + 1000, 30, 'BUY')
        sell, _ = ms.admission_fill(q, T0 + 1000, 30, 'SELL')
        self.assertEqual((buy['fill_px'], sell['fill_px']), (q['ask'], q['bid']))
        thin = dict(q, snapshot=dict(q['snapshot'], bid_qty=0.0))
        self.assertEqual(ms.admission_fill(thin, T0 + 1000, 30, 'SELL'), (None, 'QUANTITY_SHORTFALL'))
        self.assertIsNotNone(ms.admission_fill(thin, T0 + 1000, 30, 'BUY')[0])
        self.assertEqual(ms.admission_fill(q, T0 + 1000, 30, 'BUY', instrument_key='NSE_FO|OTHER'),
                         (None, 'QUOTE_INSTRUMENT_MISMATCH'))


# ------------------------------------------------------------------------------------------------ C3
def overnight_obs(days, per_session=8, expiry=DEC):
    """SYNTHETIC same-contract observations: entry 14:05 IST on day D and 09:45 IST on the next session."""
    obs = []
    for si, d in enumerate(days):
        nd = C.next_session(datetime.fromisoformat(d).date()).isoformat()
        for j in range(per_session):
            k = 'NSE_FO|SYN%d' % j
            r = ((j - per_session / 2) + 0.37 * si) * 0.0015
            t0 = ms.ist_to_ms(datetime.fromisoformat(d + 'T14:05:00+05:30'))
            t1 = ms.ist_to_ms(datetime.fromisoformat(nd + 'T09:45:00+05:30'))
            obs.append({'instrument_key': k, 'expiry': expiry, 'session_date': d, 't_ms': t0, 'forward': 64000.0,
                        'iv': 0.15 + 0.001 * j})
            obs.append({'instrument_key': k, 'expiry': expiry, 'session_date': nd, 't_ms': t1,
                        'forward': 64000.0 * math.exp(r), 'iv': 0.15 + 0.001 * j - 0.5 * r})
    return obs


class C3HorizonExpiryBinding(unittest.TestCase):
    def test_codex_case_60m_pairs_refused_for_120m(self):
        with self.assertRaisesRegex(fc.EvidenceError, 'M2_PAIR_HORIZON_MISMATCH'):
            se.fit_m2(synthetic_m2_pairs(horizon_ms=3600000), cutoff_ms=T0, session_date='2026-12-04',
                      horizon_name='120m', expiry=DEC)
        a = se.fit_m2(synthetic_m2_pairs(horizon_ms=7200000), cutoff_ms=T0, session_date='2026-12-04',
                      horizon_name='120m', expiry=DEC)
        self.assertEqual((a['status'], a['horizon_identity']['duration_ms'], a['expiry']), ('OK', 7200000, DEC))

    def test_pair_unbound_duration_and_expiry_mismatch_refused(self):
        pairs = synthetic_m2_pairs()
        cases = (([{k: v for k, v in pairs[0].items() if k != 'horizon'}], 'M2_PAIR_HORIZON_UNBOUND'),
                 ([dict(pairs[0], t1_ms=pairs[0]['t0_ms'] + 7200000)], 'M2_PAIR_DURATION_MISMATCH'),
                 ([dict(pairs[0], t1_session_date='2026-12-04')], 'M2_PAIR_DURATION_MISMATCH'),
                 ([dict(pairs[0], expiry='2027-01-27')], 'M2_PAIR_EXPIRY_MISMATCH'),
                 ([dict(pairs[0], horizon=dict(pairs[0]['horizon'], duration_ms=7200000))], 'M2_PAIR_HORIZON_MISMATCH'))
        for extra, code in cases:
            with self.assertRaisesRegex(fc.EvidenceError, code):
                se.fit_m2(pairs + extra, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC)

    def test_observation_expiry_identity_required_and_consistent(self):
        o = {'instrument_key': 'A', 'expiry': DEC, 'session_date': 'd1', 't_ms': 0, 'forward': 100.0, 'iv': 0.2}
        with self.assertRaisesRegex(fc.EvidenceError, 'M2_OBS_EXPIRY_IDENTITY_MISSING'):
            se.m2_pairs_from_observations([dict(o, expiry=None)], horizon_name='60m')
        with self.assertRaisesRegex(fc.EvidenceError, 'M2_OBS_EXPIRY_IDENTITY_CONFLICT'):
            se.m2_pairs_from_observations([o, dict(o, t_ms=3600000, expiry='2027-01-27')], horizon_name='60m')
        p = se.m2_pairs_from_observations([o, dict(o, t_ms=3600000, forward=101.0)], horizon_name='60m')
        self.assertEqual((len(p), p[0]['expiry'], p[0]['horizon']), (1, DEC, se.horizon_identity('60m')))

    def test_artifact_identity_tamper_and_scenario_horizon_mismatch(self):
        a = synthetic_artifact(se, BULL)
        t = copy.deepcopy(a); t['horizon_identity']['duration_ms'] = 7200000
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_HASH_MISMATCH'):
            se.validate_artifact(t, cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_HORIZON_IDENTITY_INVALID'):
            se.validate_artifact(se._seal({k: v for k, v in t.items() if k != 'artifact_id'}), cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_EXPIRY_IDENTITY_INVALID'):
            se.validate_artifact(synthetic_artifact(se, BULL, expiry=None), cutoff_ms=T0)
        with self.assertRaisesRegex(fc.EvidenceError, 'ARTIFACT_HORIZON_MISMATCH'):
            se.scenario_set(a, cutoff_ms=T0, horizon=HNEXT)
        fake = dict(H60, t1_ms=H60['t1_ms'] + 3600000, trading_minutes=120.0)     # 60m label, 120m duration
        with self.assertRaisesRegex(fc.EvidenceError, 'SCENARIO_HORIZON_MISMATCH'):
            se.scenario_set(a, cutoff_ms=T0, horizon=fake)

    def test_scenario_set_tamper_expiry_and_cutoff_bound_in_evaluator(self):
        legs = [{'state': state(64600.0, 'CE'), 'side': 'LONG'}]
        ss = bull_sset()
        se.evaluate_structure(legs, ss, fee_fn=FEE, calendar=C)
        t = copy.deepcopy(ss); t['scenarios'][0]['r'] += 0.01
        t2 = copy.deepcopy(ss); t2['horizon']['t1_ms'] += 3600000
        for bad in (t, t2):
            with self.assertRaisesRegex(fc.EvidenceError, 'SCENARIO_SET_HASH_MISMATCH'):
                se.evaluate_structure(legs, bad, fee_fn=FEE, calendar=C)
        other = se.scenario_set(synthetic_artifact(se, BULL, expiry='2027-01-27'), cutoff_ms=T0, horizon=H60)
        with self.assertRaisesRegex(fc.EvidenceError, 'SCENARIO_EXPIRY_MISMATCH'):
            se.evaluate_structure(legs, other, fee_fn=FEE, calendar=C)
        early = se.scenario_set(synthetic_artifact(se, BULL, cutoff=T0 - 60000), cutoff_ms=T0 - 60000,
                                horizon=dict(fc.supported_horizons(T0 - 60000, DEC, C)['60m'], name='60m'))
        with self.assertRaisesRegex(fc.EvidenceError, 'SCENARIO_CUTOFF_MISMATCH'):
            se.evaluate_structure(legs, early, fee_fn=FEE, calendar=C)

    def test_overnight_evidence_requirements_and_joint_scenarios(self):
        days = ['2026-11-25', '2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02']
        pairs = se.m2_pairs_from_observations(overnight_obs(days), horizon_name='next_session', calendar=C)
        self.assertTrue(pairs and all(p['horizon']['kind'] == 'NEXT_SESSION' and p['t1_session_date'] > p['session_date']
                                      for p in pairs))
        with self.assertRaisesRegex(fc.EvidenceError, 'M2_PAIR_HORIZON_MISMATCH'):
            se.fit_m2(pairs, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC)
        with self.assertRaisesRegex(fc.EvidenceError, 'M2_PAIR_HORIZON_MISMATCH'):
            se.fit_m2(synthetic_m2_pairs(), cutoff_ms=T0, session_date='2026-12-04', horizon_name='next_session',
                      expiry=DEC, calendar=C)
        few = se.fit_m2([p for p in pairs if p['session_date'] in days[:2]], cutoff_ms=T0, session_date='2026-12-04',
                        horizon_name='next_session', expiry=DEC, calendar=C)
        self.assertEqual(few['status'], 'INSUFFICIENT_SUPPORT')
        self.assertTrue(any(r.startswith('M2_SESSIONS_BELOW_MIN') for r in few['reasons']))
        a = se.fit_m2(pairs, cutoff_ms=T0, session_date='2026-12-04', horizon_name='next_session', expiry=DEC,
                      calendar=C)
        self.assertEqual((a['status'], a['horizon_identity']['kind'], a['n_independent_sessions']),
                         ('OK', 'NEXT_SESSION', len(days)))
        src = {(p['r'], p['div']) for p in pairs}
        self.assertTrue(all(tuple(d) in src for d in a['draws']))                   # joint (r, dIV) kept
        ss = se.scenario_set(a, cutoff_ms=T0, horizon=HNEXT)
        self.assertTrue(ss['crosses_close'])
        with self.assertRaisesRegex(fc.EvidenceError, 'SCENARIO_HORIZON_MISMATCH'):
            se.scenario_set(a, cutoff_ms=T0, horizon=dict(HNEXT, t1_ms=HNEXT['t1_ms'] + 600000))


if __name__ == '__main__':
    unittest.main()
