import math
import unittest

from innov_v1 import innovation


class InnovationTest(unittest.TestCase):
    def test_shared_identities_survive_adding_or_removing_an_observation(self):
        a = ("2026-12-29", "NSE_FO|1", 10, 20)
        b = ("2026-12-29", "NSE_FO|2", 10, 20)
        full = {(k, r): innovation("60m", k, r, 0, 0) for k in (a, b) for r in (0, 1)}
        reduced = {(a, r): innovation("60m", a, r, 0, 0) for r in (0, 1)}
        self.assertEqual(reduced, {k: full[k] for k in reduced})
        self.assertNotEqual(full[a, 0], full[a, 1])
        self.assertTrue(all(math.isfinite(x) for x in full.values()))

    def test_rejects_ambiguous_or_invalid_identity(self):
        for key, rank in [(('x', 'y', 2, 1), 0), (('x', '', 1, 2), 0), (('x', 'y', 1, 2), -1)]:
            with self.assertRaises(ValueError):
                innovation("60m", key, rank, 0, 0)


if __name__ == "__main__":
    unittest.main()
