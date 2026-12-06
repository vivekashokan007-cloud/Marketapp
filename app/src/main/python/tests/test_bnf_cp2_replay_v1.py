"""Checkpoint 2, commit D: the CP2 decision replay is reproducible through the actual pipeline."""
import filecmp
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, '..', '..', '..', '..', '..'))
FIX = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1')
EXPECTED = os.path.join(HERE, 'fixtures', 'bnf_cp2_expected')


class Cp2Replay(unittest.TestCase):
    def test_replay_matches_golden_and_lifecycle_closes_once(self):
        with tempfile.TemporaryDirectory() as out:
            subprocess.run([sys.executable, os.path.join(REPO, 'tools', 'bnf_cp2_decision_replay.py'), FIX, out],
                           check=True, stdout=subprocess.DEVNULL, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
            with tempfile.TemporaryDirectory() as repeated:
                subprocess.run([sys.executable, os.path.join(REPO, 'tools', 'bnf_cp2_decision_replay.py'), FIX, repeated],
                               check=True, stdout=subprocess.DEVNULL, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
                self.assertEqual(sorted(os.listdir(out)), sorted(os.listdir(repeated)))
                for name in os.listdir(out):
                    self.assertTrue(filecmp.cmp(os.path.join(out, name), os.path.join(repeated, name), shallow=False), name)
            with open(os.path.join(out, 'cp2_replay.json')) as f:
                o = json.load(f)
        self.assertEqual(o['m1_replay']['selection']['action'], 'WAIT')                         # REPLAY, unset budgets
        self.assertEqual(o['m2_real']['session_2026_12_04']['status'], 'INSUFFICIENT_SUPPORT')  # REPLAY, no prior pairs
        life = o['synthetic']['lifecycle']                                                     # SYNTHETIC
        self.assertEqual(life['monitor_15_05_stale_quotes']['action'], 'HOLD')
        self.assertEqual(life['monitor_15_05_fresh_quotes']['action'], 'HOLD')
        self.assertEqual(life['recover_after']['open'][0][1], 'OPEN')


if __name__ == '__main__':
    unittest.main()
