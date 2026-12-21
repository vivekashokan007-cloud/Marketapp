"""ES10 prototype (tools/es10_proposal.py): arithmetic, continuity at the boundary, session count, and that the app does NOT import it."""
import glob
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import es10_proposal as E  # noqa: E402


class ES10(unittest.TestCase):
    def test_exact_tail_mean_and_signed_loss(self):
        v = [-100.0, -50.0] + [10.0] * 18                                   # n=20, q=10% -> worst 2 scenarios exactly
        r = E.es_tail(v)
        self.assertAlmostEqual(r["es"], -75.0)
        self.assertEqual(r["var"], -50.0)                                    # the app's quantile convention (ceil(q*n)-th)
        self.assertEqual(r["n"], 20)

    def test_fractional_boundary_is_continuous(self):
        v = [-100.0, -40.0, -20.0] + [5.0] * 17                              # n=20: k=2 -> no fraction
        self.assertAlmostEqual(E.es_tail(v)["es"], -70.0)
        v21 = v + [5.0]                                                      # n=21: k=2.1 -> two full + 0.1 of the third (-20)
        self.assertAlmostEqual(E.es_tail(v21)["es"], (-100.0 - 40.0 + 0.1 * -20.0) / 2.1)
        # one scenario crossing the line changes ES by a small, bounded amount (no step)
        a = E.es_tail([-100.0, -40.0, -20.0] + [5.0] * 17)["es"]
        b = E.es_tail([-100.0, -40.0, -20.0] + [5.0] * 18)["es"]
        self.assertLess(abs(a - b), 15.0)

    def test_tail_session_count_exposes_a_single_episode_tail(self):
        v = [-100.0, -90.0, -80.0] + [10.0] * 27                            # n=30, k=3
        one = E.es_tail(v, sessions=["d1", "d1", "d1"] + ["d%d" % i for i in range(2, 29)])
        many = E.es_tail(v, sessions=["d1", "d2", "d3"] + ["d%d" % i for i in range(4, 31)])
        self.assertEqual((one["tail_sessions"], many["tail_sessions"]), (1, 3))

    def test_invalid_input_is_refused(self):
        for bad in ([], [float("nan")], [True], "x"):
            with self.assertRaises(ValueError):
                E.es_tail(bad)
        with self.assertRaises(ValueError):
            E.es_tail([1.0], q=0.0)

    def test_display_only_nothing_in_the_app_imports_it(self):
        py = os.path.join(ROOT, "app", "src", "main", "python")
        for f in glob.glob(os.path.join(py, "*.py")):
            self.assertNotIn("es10_proposal", open(f).read(), f)


if __name__ == "__main__":
    unittest.main()
