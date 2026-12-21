"""Checkpoint 2, commit B: unified action selector (CE / PE / fully hedged verticals vs WAIT)."""
import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import C, SYNTHETIC_BUDGETS, T0, fc, grid_states, spot_path, state, synthetic_artifact  # noqa: E402
import bnf_action_selector_v1 as sel  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

DEC = '2026-12-29'
H60 = dict(fc.supported_horizons(T0, DEC, C)['60m'], name='60m')
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC skewed up-move scenarios (64 draws)


def sset(art, h=H60):
    return se.scenario_set(art, cutoff_ms=T0, horizon=h)


def m1_sset():
    fit = fc.fit_m1(spot_path(), cutoff_ms=T0, session_date='2026-12-04', horizon=H60)
    return sset(se.m1_artifact(fit, session_date='2026-12-04', horizon_name='60m', cutoff_ms=T0))


def margin_for(cands, required=90000.0, as_of=T0 - 1000):
    return {c['candidate_id']: {'required_margin_rupees': required, 'as_of_ms': as_of, 'includes_debit': False, 'source': 'SYNTHETIC'}
            for c in cands if any(l['side'] == 'SHORT' for l in c['legs'])}


class Selector(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.states = grid_states()
        cls.k0 = {DEC: 64500}

    def run_sel(self, ss, budgets=SYNTHETIC_BUDGETS, margin=None, **kw):
        return sel.select(self.states, self.k0, {'60m': ss}, fee_fn=fees.one_side_fee, budgets=budgets,
                          margin_evidence=margin, calendar=C, **kw)

    def test_replay_m1_with_actual_unset_budgets_is_wait_with_explicit_codes(self):
        out = self.run_sel(m1_sset(), budgets=sel.unset_budgets())
        self.assertEqual((out['action'], out['chosen'], out['n_eligible']), ('WAIT', None, 0))
        b = out['binding_refusal_counts']
        for k in sel.BUDGET_KEYS:
            self.assertEqual(b['LOSS_BUDGET_UNSET:' + k], out['n_candidates'])
        self.assertIn('MARGIN_EVIDENCE_MISSING', b)
        self.assertEqual(out['budgets']['settings_source'], 'UNSET')

    def test_grid_has_ce_pe_and_hedged_verticals_on_one_scenario_set(self):
        ss = m1_sset()
        out = self.run_sel(ss)
        kinds = {r['kind'] for r in out['candidates']}
        self.assertTrue({'LONG_CE', 'LONG_PE', 'BULL_CALL', 'BEAR_PUT', 'BULL_PUT', 'BEAR_CALL'} <= kinds)
        self.assertEqual({r['scenario_set_id'] for r in out['candidates']}, {ss['scenario_set_id']})
        self.assertEqual(len([r for r in out['candidates'] if r['kind'].startswith('LONG_')]), 10)
        self.assertTrue(all(r['candidate_id'].endswith(('W200', 'W300')) for r in out['candidates']
                            if not r['kind'].startswith('LONG_')))           # W500 legs not in the 5-strike grid

    def test_synthetic_supported_edge_enters_best_score_and_respects_1_2(self):
        cands = sel.candidate_structures(self.states, self.k0)
        out = self.run_sel(sset(synthetic_artifact(se, BULL)), margin=margin_for(cands))
        self.assertEqual(out['action'], 'ENTER')
        ch = out['chosen']
        self.assertTrue(ch['eligible'])
        self.assertGreaterEqual(ch['planned_target_rupees'], 2 * abs(ch['planned_stop_rupees']))
        self.assertGreater(ch['lcb_rupees'], 0)
        best = max((r for r in out['candidates'] if r['eligible']), key=lambda r: r['score'])
        self.assertEqual(ch['candidate_id'], best['candidate_id'])
        # affordability (capital needed, positive), planned stop (forecast q10) and worst-case loss (structural bound)
        # are three separate fields with different bases
        self.assertGreater(ch['affordability_capital_rupees'], 0)
        self.assertLess(ch['worst_case_loss_rupees'], ch['planned_stop_rupees'])
        self.assertEqual(ch['worst_case_basis'], 'LONG_PREMIUM_PLUS_ENTRY_AND_EXIT_FEES')
        spread = next(r for r in out['candidates'] if r['kind'] == 'BULL_PUT' and r.get('stats'))
        self.assertGreater(spread['affordability_capital_rupees'], -spread['worst_case_loss_rupees'] * 0 + spread['required_margin_rupees'] - 1)
        self.assertEqual(spread['worst_case_basis'], 'VERTICAL_WIDTH_BOUND_INCL_HAIRCUT_EXIT_FEE_ON_MAX(WIDTH,SCENARIO_LEG_PREMIUMS)')

    def test_no_blanket_10pct_or_25000_cap(self):
        src = inspect.getsource(sel).replace('no blanket\n10% / Rs 25,000', '')
        self.assertNotIn('25000', src); self.assertNotIn('25_000', src)
        cands = sel.candidate_structures(self.states, self.k0)
        out = self.run_sel(sset(synthetic_artifact(se, BULL)), margin=margin_for(cands))
        big = [r for r in out['candidates'] if r['eligible'] and r['affordability_capital_rupees'] > 25000]
        self.assertTrue(big)                                    # only explicit budgets bind

    def test_missing_or_stale_margin_makes_short_leg_structures_ineligible(self):
        cands = sel.candidate_structures(self.states, self.k0)
        for margin, code in ((None, 'MARGIN_EVIDENCE_MISSING'),
                             (margin_for(cands, as_of=T0 - 3600000), 'MARGIN_EVIDENCE_STALE_OR_NONCAUSAL'),
                             (margin_for(cands, as_of=T0 + 1), 'MARGIN_EVIDENCE_STALE_OR_NONCAUSAL')):
            out = self.run_sel(sset(synthetic_artifact(se, BULL)), margin=margin)
            spreads = [r for r in out['candidates'] if not r['kind'].startswith('LONG_')]
            self.assertTrue(spreads and all(code in r['refusals'] and not r['eligible'] for r in spreads))

    def test_missing_fill_evidence_makes_structure_ineligible(self):
        states = dict(self.states)
        states[(DEC, 64500.0, 'CE')] = state(64500.0, 'CE', use_research_quote=True, keep_snapshot=True)
        out = sel.select(states, self.k0, {'60m': sset(synthetic_artifact(se, BULL))}, fee_fn=fees.one_side_fee,
                         budgets=SYNTHETIC_BUDGETS, calendar=C)
        r = next(r for r in out['candidates'] if r['candidate_id'] == 'LONG_CE_2026-12-29_64500')
        self.assertFalse(r['eligible'])
        self.assertTrue(any(x.startswith('FILL_EVIDENCE_MISSING') and 'RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE' in x
                            for x in r['refusals']))
        nosnap = dict(self.states); nosnap[(DEC, 64500.0, 'CE')] = state(64500.0, 'CE')   # no snapshot kept
        out = sel.select(nosnap, self.k0, {'60m': sset(synthetic_artifact(se, BULL))}, fee_fn=fees.one_side_fee,
                         budgets=SYNTHETIC_BUDGETS, calendar=C)
        r = next(r for r in out['candidates'] if r['candidate_id'] == 'LONG_CE_2026-12-29_64500')
        self.assertTrue(any(x.startswith('FILL_EVIDENCE_MISSING') for x in r['refusals']))

    def test_unsupported_target_stop_and_budget_breaches_refuse(self):
        out = self.run_sel(sset(synthetic_artifact(se, BULL, sessions=3)))
        self.assertTrue(all('TARGET_STOP_UNSUPPORTED' in r['refusals'] for r in out['candidates'] if 'stats' in r))
        tight = dict(SYNTHETIC_BUDGETS, max_loss_budget_rupees=100.0)
        out = self.run_sel(sset(synthetic_artifact(se, BULL)), budgets=tight)
        r = next(r for r in out['candidates'] if r['candidate_id'] == 'LONG_CE_2026-12-29_64500')
        self.assertIn('VAR10_BREACHES_MAX_LOSS_BUDGET', r['refusals'])
        out = self.run_sel(sset(synthetic_artifact(se, BULL)), open_worst_case_rupees=119000.0)
        r = next(r for r in out['candidates'] if r['candidate_id'] == 'LONG_CE_2026-12-29_64500')
        self.assertIn('PORTFOLIO_LOSS_BUDGET_BREACH', r['refusals'])

    def test_refused_horizon_has_no_candidates(self):
        out = sel.select(self.states, self.k0, {'120m': {'status': 'REFUSED', 'reason': 'HORIZON_AFTER_CLOSE_GUARD'}},
                         fee_fn=fees.one_side_fee, budgets=SYNTHETIC_BUDGETS, calendar=C)
        self.assertEqual((out['action'], out['n_candidates']), ('WAIT', 0))
        self.assertEqual(out['horizon_refusals'], {'120m': 'HORIZON_AFTER_CLOSE_GUARD'})


if __name__ == '__main__':
    unittest.main()
