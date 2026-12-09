import unittest
import itertools
import math
from cycle_bootstrap_research import cycle_bootstrap


class CycleBootstrapTests(unittest.TestCase):
    def test_exact_multiset_weights_and_determinism(self):
        paths = {'a': [0, 1], 'b': [0, 3], 'c': [0, -1], 'd': [0, 2]}
        sessions = ['2026-01-01', '2026-01-02', '2026-02-01', '2026-02-02']
        cycles = ['A', 'A', 'B', 'B']
        out = cycle_bootstrap(paths, sessions, cycles)
        self.assertEqual(out['status'], 'OK_RESEARCH_ONLY')
        self.assertEqual(out['weighted_replicates'], 4)
        self.assertEqual(out, cycle_bootstrap(paths, sessions, cycles, seed=14))

    def test_exact_two_cycle_result_matches_ordered_resamples(self):
        # Four ordered cycle samples AA, AB, BA and BB, with session payoff 1 and 3.
        # The policy exits immediately, so the fifth percentile is the AA mean.
        out = cycle_bootstrap({'a': [1.0], 'b': [3.0]}, ['day_a', 'day_b'], ['A', 'B'])
        self.assertEqual(out['weighted_replicates'], 4)
        self.assertEqual(out['lcb_rupees'], 1.0)

    def test_three_cycle_exact_quantile_matches_all_ordered_draws(self):
        # One-tick paths always exit at their sole observed payoff.
        vals = [1.0, 4.0, -5.0]
        paths = {str(i): [value] for i, value in enumerate(vals)}
        expected = sorted(sum(x) / 3 for x in itertools.product(vals, repeat=3))
        out = cycle_bootstrap(paths, ['d0', 'd1', 'd2'], ['A', 'B', 'C'])
        self.assertEqual(out['weighted_replicates'], 27)
        self.assertAlmostEqual(out['lcb_rupees'], expected[math.ceil(.05 * 27) - 1])

    def test_monte_carlo_seed_reproducibility(self):
        paths = {str(i): [float(i)] for i in range(7)}
        days = ['day' + str(i) for i in range(7)]
        cycles = ['cycle' + str(i) for i in range(7)]
        a = cycle_bootstrap(paths, days, cycles, replicates=30, seed=5)
        self.assertEqual(a['method'], 'MONTE_CARLO_CYCLE_BOOTSTRAP')
        self.assertEqual(a, cycle_bootstrap(paths, days, cycles, replicates=30, seed=5))
        self.assertEqual(a['weighted_replicates'], 30)

    def test_refuses_ambiguous_and_incomplete_identity(self):
        with self.assertRaisesRegex(ValueError, 'MIXED_CYCLES_PER_SESSION'):
            cycle_bootstrap({'a': [1], 'b': [2]}, ['day', 'day'], ['A', 'B'])
        with self.assertRaisesRegex(ValueError, 'SOURCE_IDENTITY_COUNT_MISMATCH'):
            cycle_bootstrap({'a': [1]}, [], [])
        self.assertEqual(cycle_bootstrap({'a': [1]}, ['day'], ['A'])['status'], 'UNAVAILABLE_FEWER_THAN_TWO_CYCLES')


if __name__ == '__main__':
    unittest.main()
