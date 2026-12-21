"""Audit CP3-C: the Trade card shows the MANAGED policy value next to the managed bound, labels terminal values as held-to-horizon,
shows capital/margin, exact legs, a readable thesis, and close cashflow labels verified against leg sides (positive magnitudes)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings  # noqa: E402

UNITS = 30


def leg(side, entry_px):
    return {"side": side, "entry_px": entry_px}


def px(rupees, dpoints):
    return {"net_exit_premium_points": dpoints + rupees / UNITS, "basis": "GROSS_OF_EXIT_FEE_DISPLAY_ONLY_BINDING_CHECK_IS_RUPEES"}


class CloseCashflow(unittest.TestCase):
    def test_credit_spread_close_is_a_buyback_debit_with_a_positive_magnitude(self):
        legs = [leg("SHORT", 200.0), leg("LONG", 120.0)]                # bull put credit spread: collected 80 points
        dpoints = -80.0
        stop = entry.close_cashflow(px(-2400.0, dpoints), legs, dpoints)  # stop: lose 80 pts -> pay 160 pts to close
        target = entry.close_cashflow(px(1200.0, dpoints), legs, dpoints)  # target: keep 40 pts -> pay 40 pts to close
        self.assertEqual((stop["direction"], stop["magnitude_points"]), ("DEBIT", 160.0))
        self.assertEqual((target["direction"], target["magnitude_points"]), ("DEBIT", 40.0))
        self.assertIn("PAYING (buying back) 160.00", stop["text"])
        self.assertTrue(stop["verified"] and target["verified"])

    def test_debit_spread_and_long_option_close_receive_a_credit(self):
        legs = [leg("LONG", 300.0), leg("SHORT", 150.0)]                # bull call debit spread, paid 150 points
        dpoints = 150.0
        stop = entry.close_cashflow(px(-1500.0, dpoints), legs, dpoints)  # 100 points back
        self.assertEqual((stop["direction"], stop["magnitude_points"]), ("CREDIT", 100.0))
        self.assertIn("RECEIVE 100.00", stop["text"])

    def test_a_label_is_refused_when_the_entry_cashflow_does_not_match_the_legs(self):
        legs = [leg("SHORT", 200.0), leg("LONG", 120.0)]
        wrong = entry.close_cashflow(px(-2400.0, 80.0), legs, 80.0)      # a debit recorded for what is really a credit structure
        self.assertFalse(wrong["verified"])
        self.assertEqual(wrong["text"], "UNVERIFIED_SIGN_CONVENTION")
        self.assertIsNone(entry.close_cashflow(None, legs, -80.0))


class ThesisText(unittest.TestCase):
    def test_signed_forecast_is_independent_of_leg_direction(self):
        contract = {"initial_outlook_ms": T0, "deadline_ist": "2026-12-29T15:15:00+05:30"}
        for move, text in ((-1.246, "fall about 1.2 points"), (5.0, "rise about 5.0 points"),
                           (0, "remain unchanged"), (None, "forward move is unavailable"),
                           (float("nan"), "forward move is unavailable")):
            with self.subTest(move=move):
                contract["thesis"] = {"direction_sign": 1, "expected_forward_move_pts": move}
                self.assertIn(text, entry.thesis_text(contract, {"horizon": "120m"}))


class EnterCard(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cp3c_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        self.card = json.loads(entry.cycle_json(self.root, json.dumps(settings(auto_admit_paper_entries=False)), T0))["card"]

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_managed_value_sits_with_its_own_bound_and_terminal_values_are_labelled(self):
        p = self.card["projection"]
        m, h = p["managed_policy"], p["held_to_horizon"]
        self.assertEqual(m["basis"], "MANAGED_STOP_TARGET_POLICY_NET_RUPEES_AFTER_COSTS")
        self.assertEqual(h["basis"], "IF_HELD_TO_HORIZON_NO_STOP_NO_TARGET_NET_RUPEES_AFTER_COSTS")
        self.assertLess(m["lcb_rupees"], m["mean_rupees"])                  # a bound sits below the mean it bounds
        self.assertGreater(m["lcb_rupees"], 0)                              # the admission policy: strictly positive after-cost LCB
        self.assertNotEqual(m["mean_rupees"], h["mean"])                    # the two are different quantities and are never mixed
        self.assertNotIn("net_rupees_after_costs", p)
        self.assertEqual(sum(m["exit_counts"].values()), 64)

    def test_exact_legs_capital_margin_stop_target_and_a_readable_thesis(self):
        c = self.card
        # The frozen incumbent chose 64300 CE in this fixture; the owner-approved
        # structural-risk policy selects 64500 CE from the identical eligible rows.
        # Keep the exact executable price assertion, not merely the side.
        self.assertEqual(c["legs"], ["LONG 2026-12-29 64500 CE @ 1096.40"])
        self.assertEqual(c["recommendation_policy"]["authority"], "BNF_EXPERIMENTAL_PAPER_LONG_FIRST_V2")
        d = c["legs_detail"][0]
        self.assertEqual((d["exit_action"], d["exit_basis"]), ("SELL_TO_CLOSE", "TERMINAL_VALUE_IF_HELD_TO_HORIZON_NOT_AN_EXIT_TARGET"))
        self.assertEqual(c["margin"]["capital_rupees"], c["capital_rupees"])
        self.assertEqual(c["margin"]["required_margin_rupees"], 0.0)       # long option: premium is the capital, no SPAN margin
        self.assertLess(c["margin"]["worst_case_loss_rupees"], 0)
        p = c["projection"]
        self.assertEqual(p["stop_close"]["direction"], "CREDIT")           # a long option closes for a credit
        self.assertGreater(p["stop_close"]["magnitude_points"], 0)
        self.assertTrue(p["stop_close"]["verified"] and p["target_close"]["verified"])
        self.assertGreater(p["target_close"]["magnitude_points"], p["stop_close"]["magnitude_points"])
        self.assertIn("expected to rise", c["thesis_text"])
        self.assertIn("confirmed thesis failure", c["thesis_text"])
        self.assertIn("past that outlook", c["thesis_text"])


if __name__ == "__main__":
    unittest.main()
