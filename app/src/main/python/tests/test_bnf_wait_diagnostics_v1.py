import copy
import json
import unittest

from bnf_wait_diagnostics_v1 import summarize


class WaitDiagnosticsTest(unittest.TestCase):
    def row(self, mean, lcb, reasons=(), **kw):
        return dict(candidate_id="example", kind="LONG_CE", horizon="60m",
                    policy_session_mean_rupees=mean, lcb_rupees=lcb,
                    refusals=list(reasons), eligible=False, **kw)

    def test_all_rows_partition_and_overlapping_refusals_are_separate(self):
        rows = [self.row(-10, -30, ["LCB_NOT_POSITIVE"]),
                self.row(20, -5, ["LCB_NOT_POSITIVE", "MARGIN_EVIDENCE_MISSING"]),
                self.row(30, 5, ["TARGET_STOP_UNSUPPORTED"]),
                self.row(None, None, ["NOT_EVALUABLE:QUOTE"]), self.row(50, None)]
        original = copy.deepcopy(rows)
        result = summarize(dict(candidates=rows, n_candidates=5))
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual(sum(result["economic_partitions"].values()), 5)
        self.assertEqual(set(result["economic_partitions"].values()), {1})
        self.assertEqual(result["exclusive_refusal_counts"]["LCB_NOT_POSITIVE"], 1)
        self.assertEqual(result["refusal_counts_overlap"]["LCB_NOT_POSITIVE"], 2)
        self.assertEqual(result["partitions_with_other_refusals"]["POSITIVE_LOWER_BOUND"], 1)
        self.assertEqual(rows, original)

    def test_overnight_deduction_uses_actual_bound_and_session_support(self):
        row = self.row(100, 40, n_independent_sessions=7, crosses_close=True,
                       se_session_rupees=20, t_crit=2)
        result = summarize(dict(candidates=[row], n_candidates=1))
        example = result["closest_lower_bound_examples"]["POSITIVE_LOWER_BOUND"]
        self.assertEqual(example["uncertainty_deduction_rupees"], 60)
        self.assertEqual(result["source_session_count_histogram"], {"7": 1})

    def test_missing_rows_never_claim_complete(self):
        result = summarize(dict(candidates=[self.row(5, 2)], n_candidates=512))
        self.assertEqual(result["status"], "COUNT_MISMATCH")
        self.assertEqual(result["accounted_candidates"], 1)

    def test_nonfinite_or_boolean_values_are_not_economic_evidence(self):
        rows = [self.row(float("nan"), -1), self.row(1, float("inf")), self.row(True, 1)]
        result = summarize(dict(candidates=rows, n_candidates=3))
        self.assertEqual(result["economic_partitions"]["EXPECTED_RETURN_UNAVAILABLE"], 2)
        self.assertEqual(result["economic_partitions"]["UNCERTAINTY_BOUND_UNAVAILABLE"], 1)
        json.dumps(result, allow_nan=False)

    def test_other_horizons_and_strategies_are_counted_and_empty_is_explicit(self):
        a = self.row(10, -1, ["LCB_NOT_POSITIVE", "LCB_NOT_POSITIVE"])
        b = dict(self.row(20, 4), kind="BULL_PUT", horizon="sessions_2", eligible=True)
        result = summarize(dict(candidates=[a, b], n_candidates=2))
        self.assertEqual(result["eligible_candidates"], 1)
        self.assertEqual(len(result["by_kind_horizon"]), 2)
        self.assertEqual(result["refusal_counts_overlap"]["LCB_NOT_POSITIVE"], 1)
        self.assertEqual(summarize(dict(candidates=[], n_candidates=0))["accounted_candidates"], 0)
