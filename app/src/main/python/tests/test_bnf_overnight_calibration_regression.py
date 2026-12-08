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
        path = os.path.join(REPO, "research", "bnf_legacy_panel_20261205", "out_v2", "overnight_f1.json")
        with open(path, encoding="utf-8") as source:
            self.measurement = json.load(source)

    def test_measured_short_leg_is_converted_to_full_day_basis(self):
        share = producer.daily_share_from_overnight_measurement(self.measurement, session="2026-12-09")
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
            producer.daily_share_from_overnight_measurement(self.measurement, session=last_day)
        with self.assertRaisesRegex(ValueError, "DATES_MISSING"):
            producer.daily_share_from_overnight_measurement(
                {"overnight_variance_share": {"equivalent_extra_trading_seconds_r": 3}},
                session="2026-12-09",
            )

    def test_partial_installer_rejection_is_not_complete(self):
        class Rest:
            def get(self, path):
                return [{"value": {}}]

        with patch.object(job.entry, "install_artifact_bundle_json",
                          return_value=json.dumps({"installed": ["x"], "rejected": {"y": "invalid"}})):
            self.assertFalse(job.already_published(Rest(), "2026-12-09", 1))


if __name__ == "__main__":
    unittest.main()
