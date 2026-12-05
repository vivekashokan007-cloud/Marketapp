"""Checkpoint 2, commit A: M1 artifact interface, M2 paired evidence, shared scenario evaluator."""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import C, T0, fc, ms, spot_path, state, synthetic_m2_pairs
import bnf_scenario_engine_v1 as se
import ev_v12_fees as fees


def h60():
    return dict(fc.supported_horizons(T0, '2026-12-29', C)['60m'], name='60m')


def m1_art(h=None):
    h = h or h60()
    fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=h)
    return se.m1_artifact(fit, session_date='2026-12-04', horizon_name='60m', cutoff_ms=T0)


class M1Artifact(unittest.TestCase):
    def test_artifact_is_sealed_causal_and_keeps_limitations(self):
        a = m1_art()
        self.assertEqual(se.validate_artifact(a, cutoff_ms=T0, horizon_name='60m'), a)
        self.assertEqual(a['model_id'], se.M1_MODEL_ID)
        for lim in ('HAR_WEIGHTS_FIXED_NOT_FITTED', 'MU_ZERO_NO_CAUSAL_DRIFT_MODEL'):
            self.assertIn(lim, a['limitations'])
        self.assertTrue(a['fitted_replacement'].startswith('OPEN'))
        self.assertTrue(all(dv == 0.0 for _, dv in a['draws']))
        self.assertTrue(all(d < '2026-12-04' for d in a['sessions_used']))

    def test_tampered_noncausal_or_mismatched_artifacts_refused(self):
        a = m1_art()
        t = copy.deepcopy(a); t['draws'][0][0] += 0.01
        for art, kw, code in ((t, {}, 'ARTIFACT_HASH_MISMATCH'),
                              (a, {'cutoff_ms': a['model_cutoff_ms']}, 'NONCAUSAL_MODEL_CUTOFF'),
                              (a, {'horizon_name': '120m'}, 'ARTIFACT_HORIZON_MISMATCH'),
                              ({'schema': 'x'}, {}, 'ARTIFACT_SCHEMA_INVALID')):
            with self.assertRaisesRegex(fc.EvidenceError, code):
                se.validate_artifact(art, **dict({'cutoff_ms': T0}, **kw))


class M2(unittest.TestCase):
    def test_paired_draws_preserve_pairs_and_use_prior_matured_evidence_only(self):
        pairs = synthetic_m2_pairs()
        leak = [dict(pairs[0], session_date='2026-12-04', t1_session_date='2026-12-04'),
                dict(pairs[1], t0_ms=T0 + 1 - 3600000, t1_ms=T0 + 1)]                # same-session / immature label
        a = se.fit_m2(pairs + leak, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry='2026-12-29')
        self.assertEqual(a['status'], 'OK')
        self.assertEqual(a['n_pairs'], len(pairs))
        src = {(p['r'], p['div']) for p in pairs}
        self.assertTrue(all(tuple(d) in src for d in a['draws']))          # pairs never shuffled apart
        rs = [d[0] for d in a['draws']]; ds = [d[1] for d in a['draws']]
        cov = sum((x - sum(rs) / len(rs)) * (y - sum(ds) / len(ds)) for x, y in zip(rs, ds))
        self.assertLess(cov, 0)                                             # spot-IV dependence kept
        se.validate_artifact(a, cutoff_ms=T0, horizon_name='60m')

    def test_insufficient_support_is_stamped_and_refused(self):
        a = se.fit_m2(synthetic_m2_pairs()[:10], cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry='2026-12-29')
        self.assertEqual(a['status'], 'INSUFFICIENT_SUPPORT')
        self.assertIn('M2_PAIRS_BELOW_MIN:10<40', a['reasons'])
        self.assertIn('M2_SESSIONS_BELOW_MIN:2<5', a['reasons'])
        self.assertEqual(a['draws'], [])
        with self.assertRaisesRegex(fc.EvidenceError, 'MODEL_SUPPORT_INSUFFICIENT:M2_PAIRS_BELOW_MIN'):
            se.validate_artifact(a, cutoff_ms=T0)

    def test_pairs_are_same_contract_same_session_within_tolerance(self):
        o = lambda k, d, t, f, iv: {'instrument_key': k, 'expiry': '2026-12-29', 'session_date': d, 't_ms': t,
                                     'forward': f, 'iv': iv}
        obs = [o('A', 'd1', 0, 100.0, 0.20), o('A', 'd1', 3600000 + 60000, 101.0, 0.19),
               o('B', 'd1', 3600000, 99.0, 0.30), o('A', 'd2', 3600000, 99.0, 0.30)]
        p = se.m2_pairs_from_observations(obs, horizon_name='60m')
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]['instrument_key'], 'A')
        self.assertAlmostEqual(p[0]['div'], -0.01)


class SharedScenarios(unittest.TestCase):
    def setUp(self):
        self.h = h60()
        self.sset = se.scenario_set(m1_art(self.h), cutoff_ms=T0, horizon=self.h)
        self.ce, self.ce_hi, self.pe = state(64500.0, 'CE'), state(64700.0, 'CE'), state(64500.0, 'PE')

    def test_same_scenario_ids_across_actions_and_legs(self):
        long_ce = se.evaluate_structure([{'state': self.ce, 'side': 'LONG'}], self.sset, fee_fn=fees.one_side_fee, calendar=C)
        long_pe = se.evaluate_structure([{'state': self.pe, 'side': 'LONG'}], self.sset, fee_fn=fees.one_side_fee, calendar=C)
        spread = se.evaluate_structure([{'state': self.ce, 'side': 'LONG'}, {'state': self.ce_hi, 'side': 'SHORT'}],
                                       self.sset, fee_fn=fees.one_side_fee, calendar=C)
        ids = [s['sid'] for s in self.sset['scenarios']]
        for ev in (long_ce, long_pe, spread):
            self.assertEqual(list(ev['pnl_by_sid']), ids)
            self.assertEqual(ev['scenario_set_id'], self.sset['scenario_set_id'])
        self.assertEqual([lg['side'] for lg in spread['legs']], ['LONG', 'SHORT'])
        self.assertLess(spread['stats']['sd'], long_ce['stats']['sd'])       # hedged
        up = max(ids, key=lambda i: next(s['r'] for s in self.sset['scenarios'] if s['sid'] == i))
        self.assertGreater(long_ce['pnl_by_sid'][up], long_pe['pnl_by_sid'][up])   # same state, opposite exposure

    def test_single_long_leg_matches_step1_evaluator_m1(self):
        fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=self.h)
        arms = fc.evaluate_arms(self.ce, self.h, fee_fn=fees.one_side_fee, m1=fit, calendar=C)
        ev = se.evaluate_structure([{'state': self.ce, 'side': 'LONG'}], self.sset, fee_fn=fees.one_side_fee, calendar=C)
        self.assertAlmostEqual(ev['stats']['mean'], arms['m1']['mean'], places=6)
        self.assertAlmostEqual(ev['stats']['p10_var10'], arms['m1']['p10_var10'], places=6)
        self.assertAlmostEqual(ev['entry_fee_rupees'], arms['entry_fee_rupees'], places=9)

    def test_refused_leg_or_horizon_is_not_priced(self):
        bad = dict(self.ce, status='REFUSED', reasons=['QUOTE:WIDE_SPREAD'])
        with self.assertRaisesRegex(fc.EvidenceError, 'STATE_NOT_EVALUABLE:REFUSED'):
            se.evaluate_structure([{'state': bad, 'side': 'LONG'}], self.sset, fee_fn=fees.one_side_fee, calendar=C)
        with self.assertRaisesRegex(fc.EvidenceError, 'HORIZON_NOT_EVALUABLE'):
            se.scenario_set(m1_art(self.h), cutoff_ms=T0, horizon=dict(self.h, status='REFUSED', reason='X'))


if __name__ == '__main__':
    unittest.main()
