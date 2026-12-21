import math
import json
import unittest

import bnf_selector_policy_review_v1 as selector


def candidate(candidate_id, lcb, var10, worst):
    return {
        "candidate_id": candidate_id, "kind": "LONG_CE", "horizon": "60m",
        "eligible": True, "score": 1.0, "lcb_rupees": lcb,
        "var10_rupees": var10, "worst_case_loss_rupees": worst,
    }


class SelectorScoreExtremesTest(unittest.TestCase):
    def test_overflowing_ratio_is_unavailable(self):
        row = candidate("overflow", 1e308, 0.0, -1e-308)
        self.assertIsNone(selector.stable_score(row))

    def test_overflow_cannot_win_or_leak_nonfinite_score(self):
        bad = candidate("overflow", 1e308, 0.0, -1e-308)
        good = candidate("normal", 50.0, -10.0, -100.0)
        comparison = selector.compare([bad, good], good)
        self.assertEqual("normal", comparison["challenger"]["candidate_id"])
        self.assertTrue(math.isfinite(comparison["challenger"]["score"]))
        self.assertEqual(1, comparison["policy_excluded"])

    def test_near_zero_var_uses_structural_loss_continuously(self):
        scores = [selector.stable_score(candidate("x", 10.0, value, -1000.0))
                  for value in (-1e-12, 0.0, 1e-12)]
        self.assertEqual([0.01, 0.01, 0.01], scores)

    def test_only_overflowing_candidate_yields_no_challenger(self):
        row = candidate("overflow", 1e308, 0.0, -1e-308)
        result = selector.compare([row], None)
        self.assertIsNone(result["challenger"])
        self.assertEqual(1, result["policy_excluded"])
        json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
