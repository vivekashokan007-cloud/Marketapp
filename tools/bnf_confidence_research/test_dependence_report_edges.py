"""Regression checks for calendar-index window counts in the PR56 diagnostic report."""
import importlib.util
import os
from pathlib import Path
import unittest

root = Path(os.environ.get('BNF_REPO_ROOT', Path(__file__).resolve().parents[2]))
producer_path = Path(os.environ.get('BNF_PRODUCER_PATH', root / 'tools/bnf_artifact_producer.py'))
spec = importlib.util.spec_from_file_location('research_producer_test', producer_path)
producer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(producer)


class DependenceReportEdges(unittest.TestCase):
    def report(self, days, horizon):
        pairs = [{'session_date': day, 'r': .01} for day in days]
        return producer.dependence_report(pairs, horizon_sessions=horizon)

    def test_two_overlapping_windows_are_counted_once(self):
        result = self.report(['2026-12-01', '2026-12-02'], 10)
        self.assertEqual(result['non_overlapping_windows'], 1)
        self.assertEqual(result['reason'], 'TOO_FEW_SESSIONS')
        self.assertIsNone(result['n_eff_hac'])

    def test_two_sufficiently_spaced_windows_are_counted_twice(self):
        self.assertEqual(self.report(['2026-12-01', '2026-12-04'], 2)['non_overlapping_windows'], 2)

    def test_zero_and_one_session(self):
        self.assertEqual(self.report([], 10)['non_overlapping_windows'], 0)
        self.assertEqual(self.report(['2026-12-01'], 10)['non_overlapping_windows'], 1)


if __name__ == '__main__':
    unittest.main()
