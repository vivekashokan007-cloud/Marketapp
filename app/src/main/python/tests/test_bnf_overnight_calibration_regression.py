import json
import os
import sys
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
sys.path.insert(0, os.path.join(REPO, "app", "src", "main", "python"))

import bnf_artifact_producer as producer
import bnf_artifact_job as job
import bnf_scenario_engine_v1 as scenario


class OvernightCalibration(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(REPO, "research", "bnf_legacy_panel_20261205", "out_v2", "overnight_f1.json")
        with open(self.path, "rb") as source:
            self.raw = source.read()
        self.measurement = json.loads(self.raw.decode("utf-8"))
        with open(self.path[:-5] + ".provenance.json", encoding="utf-8") as source:
            self.prov = json.load(source)
        self.asof = self.prov["available_from_ms"] + 3 * 86400_000      # a production run a few days after the commit

    def conv(self, session="2026-12-09", **kw):
        args = dict(session=session, provenance=self.prov, raw_bytes=self.raw, as_of_ms=self.asof)
        args.update(kw)
        return producer.daily_share_from_overnight_measurement(self.measurement, **args)

    def test_measured_short_leg_is_converted_to_full_day_basis(self):
        share, _ = self.conv()
        ratio = scenario.boundary_ratio_from_daily_share(share)
        minutes = self.measurement["next_session_leg"]["mean_trading_seconds"] / 60
        self.assertAlmostEqual(ratio, 8196.104917711955 / 22500, places=12)
        self.assertAlmostEqual(
            scenario.overnight_share_for_horizon(ratio, 1, minutes),
            self.measurement["overnight_variance_share"]["r"],
            places=12,
        )

    def test_measurement_requires_pre_session_dates(self):
        last_day = max(row["d_next"] for row in self.measurement["pairs"])
        with self.assertRaisesRegex(ValueError, "NOT_CAUSAL"):
            self.conv(session=last_day)
        with self.assertRaisesRegex(ValueError, "DATES_MISSING"):
            producer.daily_share_from_overnight_measurement(
                {"overnight_variance_share": {"equivalent_extra_trading_seconds_r": 3}},
                session="2026-12-09", provenance=self.prov, raw_bytes=self.raw, as_of_ms=self.asof,
            )

    def test_partial_installer_rejection_is_not_complete(self):
        class Rest:
            def get(self, path):
                return [{"value": {}}]

        with patch.object(job.entry, "install_artifact_bundle_json",
                          return_value=json.dumps({"installed": ["x"], "rejected": {"y": "invalid"}})):
            self.assertFalse(job.already_published(Rest(), "2026-12-09", 1))

    # ---- as-of provenance (Claude, 8 Dec 2026): fail closed where provenance cannot be established -------------------------------------
    def test_provenance_binds_the_file_its_cutoff_and_its_availability(self):
        share, summary = self.conv()
        self.assertEqual(summary["data_cutoff_session"], "2026-08-07")
        self.assertEqual(summary["available_from_ms"], self.prov["available_from_ms"])
        self.assertEqual(summary["clock_basis"], "DEVICE_POLL_CLOCK_RESEARCH_PROXY")
        self.assertEqual(summary["measurement_status"], "ESTIMATED")

    def test_missing_wrong_or_tampered_provenance_is_refused(self):
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PROVENANCE_MISSING"):
            self.conv(provenance=None)
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PROVENANCE_DIGEST_MISMATCH"):
            self.conv(raw_bytes=self.raw + b" ")
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PROVENANCE_CUTOFF_MISMATCH"):
            self.conv(provenance=dict(self.prov, data_cutoff_session="2026-07-01"))
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PROVENANCE_AVAILABILITY_MISSING"):
            self.conv(provenance=dict(self.prov, available_from_ms=None))

    def test_a_replay_before_the_estimate_provably_existed_is_refused(self):
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PARAMETER_NOT_YET_AVAILABLE"):
            self.conv(as_of_ms=self.prov["available_from_ms"] - 1)
        with self.assertRaisesRegex(ValueError, "OVERNIGHT_PARAMETER_NOT_YET_AVAILABLE"):
            self.conv(as_of_ms=None)
        self.conv(as_of_ms=self.prov["available_from_ms"])               # the commit instant itself is allowed

    def test_overnight_input_reads_the_sidecar_and_fails_closed_without_it(self):
        share, summary = producer.overnight_input(self.path, session="2026-12-09", as_of_ms=self.asof)
        self.assertAlmostEqual(share, 0.2670079783634933, places=12)
        import shutil, tempfile
        with tempfile.TemporaryDirectory() as d:
            lone = os.path.join(d, "overnight_f1.json")
            shutil.copy(self.path, lone)
            with self.assertRaisesRegex(ValueError, "OVERNIGHT_PROVENANCE_MISSING"):
                producer.overnight_input(lone, session="2026-12-09", as_of_ms=self.asof)

    def test_the_shipped_sidecar_matches_the_shipped_measurement(self):
        self.assertEqual(self.prov["measurement_sha256"], producer.overnight_measurement_digest(self.raw))
        self.assertIn("UPPER BOUND", self.prov["available_from_basis"])

    def test_the_bundle_records_the_provenance_beside_the_ratio(self):
        share, summary = self.conv()
        b = producer.produce([], session="2026-12-09", expiries=[], daily_overnight_share=share, now_ms=self.asof, overnight_provenance=summary)
        self.assertEqual(b["overnight"]["provenance"]["measurement_sha256"], self.prov["measurement_sha256"])
        self.assertAlmostEqual(b["overnight"]["boundary_ratio"], 8196.104917711955 / 22500, places=12)


class Dependence(unittest.TestCase):
    """dependence_report: overlap-aware evidence size for multi-session horizons."""

    def pairs(self, days, f):
        return [{"session_date": d, "r": f(i)} for i, d in enumerate(days)]

    DAYS = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04", "2026-06-05", "2026-06-08", "2026-06-09", "2026-06-10", "2026-06-11",
            "2026-06-12", "2026-06-15", "2026-06-16", "2026-06-17", "2026-06-18", "2026-06-19", "2026-06-22", "2026-06-23", "2026-06-24"]

    def test_independent_sessions_keep_their_count_and_overlap_shrinks_it(self):
        import random
        rng = random.Random(3)
        iid = self.pairs(self.DAYS, lambda i: rng.gauss(0, 1))
        rep = producer.dependence_report(iid, horizon_sessions=1)
        self.assertEqual(rep["n_entry_sessions"], 18); self.assertEqual(rep["non_overlapping_windows"], 18)
        self.assertAlmostEqual(rep["n_eff_hac"], 18.0)
        # a 5-session horizon built from overlapping windows of the same daily shocks (moving-sum construction)
        shocks = [rng.gauss(0, 1) for _ in range(len(self.DAYS) + 5)]
        ov = self.pairs(self.DAYS, lambda i: sum(shocks[i:i + 5]))
        rep5 = producer.dependence_report(ov, horizon_sessions=5)
        self.assertEqual(rep5["non_overlapping_windows"], 4)           # ceil(18/5)
        self.assertLess(rep5["n_eff_hac"], 18.0)
        self.assertGreater(rep5["se_inflation"], 1.2)
        self.assertLessEqual(rep5["se_inflation"], 5 ** 0.5 + 1e-9)    # clamped to sqrt(h)

    def test_data_gaps_are_measured_in_trading_sessions_not_array_positions(self):
        # two clusters far apart: lag-1 pairs exist only inside a cluster
        days = ["2026-06-01", "2026-06-02", "2026-06-03", "2026-11-30", "2026-12-01", "2026-12-02"]
        rep = producer.dependence_report(self.pairs(days, lambda i: float(i % 2)), horizon_sessions=3)
        self.assertEqual(rep["n_entry_sessions"], 6)
        self.assertEqual(rep["non_overlapping_windows"], 2)

    def test_hac_is_withheld_when_the_bandwidth_exceeds_what_the_sample_supports(self):
        rep = producer.dependence_report(self.pairs(self.DAYS[:5], lambda i: float(i)), horizon_sessions=12)
        self.assertIsNone(rep["n_eff_hac"]); self.assertEqual(rep["non_overlapping_windows"], 1)
        self.assertIn("HAC_BANDWIDTH_TOO_LARGE", rep["reason"])

    def test_too_few_sessions_say_so(self):
        rep = producer.dependence_report(self.pairs(self.DAYS[:2], lambda i: 0.1), horizon_sessions=4)
        self.assertEqual(rep["reason"], "TOO_FEW_SESSIONS"); self.assertIsNone(rep["n_eff_hac"])


if __name__ == "__main__":
    unittest.main()
