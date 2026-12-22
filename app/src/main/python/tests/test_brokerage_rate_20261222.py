"""Brokerage is 30 per order from 2026-12-30 and stays 20 before it, so stored records still reproduce."""
import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import brain  # noqa: E402
import ev_v12_fees as fees  # noqa: E402

KOTLIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "java", "com", "marketradar", "app",
                      "TeacherTruthConfig.kt")


class Brokerage(unittest.TestCase):
    def test_dated_cutover(self):
        self.assertEqual(fees.rates_for("2026-12-29")["brokerage_per_order"], 20.0)
        for day in ("2026-12-30", "2027-01-25", "2027-02-23"):
            self.assertEqual(fees.rates_for(day)["brokerage_per_order"], 30.0)

    def test_round_trip_costs_more_by_brokerage_plus_gst_only(self):
        for orders in (1, 2, 4):
            old = fees.one_side_fee(600.0, 0.0, orders, 30, "2026-12-29")
            new = fees.one_side_fee(600.0, 0.0, orders, 30, "2026-12-30")
            self.assertAlmostEqual(new - old, 10.0 * orders * 1.18, places=9)

    def test_matches_what_the_broker_reported(self):
        # Charges API, 2026-12-22: brokerage 30, transaction 6.13, GST 6.5, STT 25.88 for selling 30 units at 575.
        r = fees.rates_for("2026-12-30")
        self.assertAlmostEqual(fees.one_side_fee(575.0, 0.0, 1, 30, "2026-12-30"), 30 + 6.13 + 6.5 + 25.88 + 0.02, delta=0.05)
        self.assertEqual(r["brokerage_per_order"], 30.0)

    def test_teacher_config_and_android_copy_agree(self):
        cfg = brain._teacher_default_config()
        self.assertEqual((cfg["brokerage_per_order"], cfg["brokerage_per_order_from_2026_12_30"]), (20.0, 30.0))
        for day, want in ((datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc), 20.0),
                          (datetime(2026, 12, 30, 3, 45, tzinfo=timezone.utc), 30.0)):
            self.assertEqual(brain._teacher_option_charge_rates(day, cfg)["brokerage_per_order"], want)
        with open(KOTLIN, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("BROKERAGE_PER_ORDER = 20.0", text)
        self.assertIn("BROKERAGE_PER_ORDER_FROM_2026_12_30 = 30.0", text)


if __name__ == "__main__":
    unittest.main()
