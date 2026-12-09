"""Research integration: actual fixture pricing and policy, never a forecast validation."""
import json
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(os.environ.get('BNF_REPO_ROOT', Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(ROOT / 'app/src/main/python/tests'))

import bnf_scenario_engine_v1 as engine
import bnf_action_selector_v1 as selector
import ev_v12_fees as fees
from bnf_cp2_testlib import T0, C, fc, grid_states
from scenario_identity_join import join_source_identities
from cycle_bootstrap_research import cycle_bootstrap


class PricedCycleIntegration(unittest.TestCase):
    def test_priced_paths_join_and_bootstrap(self):
        fixture = ROOT / 'app/src/main/python/tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json'
        artifact = json.loads(fixture.read_text())['artifacts']['2026-12-29']['60m']
        horizon = dict(fc.projection_horizons(T0, '2026-12-29', C)['60m'], name='60m')
        scenarios = engine.scenario_set(artifact, cutoff_ms=T0, horizon=horizon, calendar=C)
        identities = join_source_identities(artifact, scenarios, T0)
        candidate = next(c for c in selector.candidate_structures(grid_states(), {'2026-12-29': 64500}) if c['kind'] == 'LONG_CE')
        evaluation = engine.evaluate_structure(candidate['legs'], scenarios, fee_fn=fees.one_side_fee, calendar=C)
        paths = evaluation['tick_pnl_by_sid']
        sessions = evaluation['scenario_sessions']
        cycles = [identities[sid]['source_expiry'] for sid in paths]
        result = cycle_bootstrap(paths, sessions, cycles)
        self.assertEqual(len(paths), 80)
        self.assertEqual(len(set(sessions)), 20)
        self.assertEqual(result['n_cycles'], 3)
        self.assertEqual(result['weighted_replicates'], 27)
        self.assertEqual(result['status'], 'OK_RESEARCH_ONLY')
        self.assertAlmostEqual(result['lcb_rupees'], -418.38580261724394, places=6)


if __name__ == '__main__':
    unittest.main()
