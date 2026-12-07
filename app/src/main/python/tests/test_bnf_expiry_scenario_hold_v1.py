"""Audit CP3-A: hold-to-settlement is valued scenario-wise on the exact legs' INTRINSIC payoff at the official settlement value,
after verified costs, and compared with the executable close from the same decision time. No option mid enters.

SYNTHETIC: the plan, the executable fills and the settlement-value scenarios are labelled test inputs (production has no horizon
covering the 15:00-15:30 window and no constituent-VWAP window inputs, so it cannot build the distribution -- asserted below).
The rules registry used for the hold cases is the all-verified TEST registry; production rules are asserted to refuse."""
import math
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bnf_expiry_v1 as expiry  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402

UNITS, ENTRY_FEE, EXIT_FEE = 30, 50.0, 20.0
NOW = ms.ist_to_ms(datetime(2026, 12, 29, 15, 15, tzinfo=ms.IST))
EXPIRY = "2026-12-29"


def leg(key, strike, typ, side, entry):
    return {"instrument_key": key, "strike": strike, "option_type": typ, "side": side, "entry_px": entry}


def plan(legs, stop=-2000.0):
    return {"admission": {"exit_contract": {"legs": legs, "units": UNITS, "entry_fee_rupees": ENTRY_FEE, "expiry": EXPIRY,
                                            "planned_stop_rupees": stop, "planned_target_rupees": 3000.0}}}


def verified_rules():
    reg = {k: dict(v, status="VERIFIED", value=v.get("value") if v.get("value") is not None else "LABELLED_SYNTHETIC")
           for k, v in expiry.RULES.items()}
    return expiry.Rules(reg, label="LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY", approximate_settlement_authorized=True)


def settlement(values_by_session, exact=True):
    sc = [{"sid": "%s_%d" % (s, i), "session": s, "value": float(v)} for s, vs in values_by_session.items() for i, v in enumerate(vs)]
    return {"method": "SYNTHETIC_TEST_DISTRIBUTION", "method_exact": exact, "scenarios": sc, "as_of_ms": NOW,
            "provenance": {"label": "SYNTHETIC"}}


def decide(p, fill_px, st, rules=None, **kw):
    fills = {k: {"fill_px": v, "bid": v, "ask": v} for k, v in fill_px.items()}
    with mock.patch.object(expiry.plans, "_fills", return_value=(fills, None)):
        return expiry.decide(p, {}, NOW, fee_fn=lambda *a: EXIT_FEE, rules=rules or verified_rules(), settlement=st, **kw)


SPREAD4 = {"S1": [64590, 64600, 64610], "S2": [64595, 64605, 64615], "S3": [64585, 64600, 64620], "S4": [64590, 64602, 64612]}


class ScenarioHold(unittest.TestCase):
    def test_hold_superior_after_costs(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        d = decide(p, {"K1": 560.0}, settlement(SPREAD4))
        self.assertEqual(d["action"], "HOLD_TO_SETTLEMENT", d)
        close_net = UNITS * (560.0 - 300.0) - ENTRY_FEE - EXIT_FEE
        self.assertAlmostEqual(d["close_now_net_rupees"], close_net, places=6)
        # arithmetic of one scenario: intrinsic 600 at S=64600, STT = ceil(0.0015*600*30) = 27, no option mid anywhere
        want = UNITS * (600.0 - 300.0) - ENTRY_FEE - math.ceil(0.0015 * 600.0 * UNITS)
        row = next(r for r in d["settlement_scenarios"]["sample"] if r["settlement_value"] == 64600.0)
        self.assertAlmostEqual(row["net_rupees"], want, places=6)
        self.assertGreater(d["hold_advantage_lcb_rupees"], 0)
        self.assertEqual(d["hold_value_basis"], "SCENARIO_INTRINSIC_AT_OFFICIAL_SETTLEMENT")

    def test_closing_superior(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        d = decide(p, {"K1": 640.0}, settlement(SPREAD4))             # market already pays more than the settlement scenarios
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertIn("CLOSE_BEATS_OR_EQUALS_HOLD_NET_OF_COSTS", d["reasons"])
        self.assertLess(d["advantage_rupees"], 0)

    def test_otm_zero_intrinsic_settlement(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 40.0)])
        otm = {"S1": [63400, 63450], "S2": [63500, 63380], "S3": [63410, 63470], "S4": [63390, 63440]}
        d = decide(p, {"K1": 5.0}, settlement(otm))
        self.assertEqual(d["action"], "MARKET_EXIT")
        rows = d["settlement_scenarios"]["sample"]
        for r in rows:                                                  # zero intrinsic: lose the premium + entry fee, pay NO exercise STT
            self.assertAlmostEqual(r["net_rupees"], -UNITS * 40.0 - ENTRY_FEE, places=6)
        self.assertEqual(d["settlement_costs"]["per_scenario_mean"], 0.0)
        self.assertAlmostEqual(d["hold_net_rupees"], -UNITS * 40.0 - ENTRY_FEE, places=6)

    def test_near_strike_hedged_spread_downside_blocks_a_hold_with_positive_mean_advantage(self):
        p = plan([leg("L", 64000, "CE", "LONG", 300.0), leg("S", 64300, "CE", "SHORT", 150.0)], stop=-2000.0)
        # settlement scenarios straddle the long strike: ~15% finish below it (full debit lost), the rest earn the spread
        vals = {"S1": [63980, 64250, 64290, 64300], "S2": [64260, 64280, 64310, 64320],
                "S3": [63990, 64270, 64295, 64330], "S4": [64255, 64285, 64305, 64340]}
        d = decide(p, {"L": 200.0, "S": 100.0}, settlement(vals))         # close now = 100 points; hold mean is higher
        self.assertGreater(d["advantage_rupees"], 0, d)                   # positive mean advantage...
        self.assertLess(d["hold_p10_rupees"], -2000.0)                    # ...but the downside breaches the plan's stop
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertIn("HOLD_DOWNSIDE_EXCEEDS_STOP", d["reasons"])

    def test_spread_payoff_uses_both_legs_at_settlement(self):
        p = plan([leg("L", 64000, "CE", "LONG", 300.0), leg("S", 64300, "CE", "SHORT", 150.0)], stop=-9999.0)
        ec = p["admission"]["exit_contract"]
        rows = expiry.hold_valuation(ec, settlement({"S1": [64400.0], "S2": [63000.0]}), verified_rules())
        hi, lo = rows[0], rows[1]
        self.assertAlmostEqual(hi["net_rupees"], UNITS * ((400.0 - 300.0) + (150.0 - 100.0)) - ENTRY_FEE - math.ceil(0.0015 * 400.0 * UNITS), 6)
        self.assertAlmostEqual(lo["net_rupees"], UNITS * ((0 - 300.0) + (150.0 - 0)) - ENTRY_FEE, 6)

    def test_production_rules_refuse_even_with_a_valid_distribution(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        d = decide(p, {"K1": 560.0}, settlement(SPREAD4), rules=expiry.PRODUCTION_RULES)
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertTrue(d["reasons"][0].startswith("SETTLEMENT_HOLD_UNAVAILABLE:"))
        self.assertIsNone(d["hold_net_rupees"])

    def test_no_distribution_means_named_market_exit_never_a_midpoint_guess(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        d = decide(p, {"K1": 560.0}, None, settlement_reason="NO_FORECAST_HORIZON_COVERS_SETTLEMENT_WINDOW")
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertEqual(d["reasons"], ["SETTLEMENT_FORECAST_UNAVAILABLE:NO_FORECAST_HORIZON_COVERS_SETTLEMENT_WINDOW"])
        self.assertIsNone(d["hold_net_rupees"])
        self.assertIsNone(d["hold_gross_estimate_rupees"])
        inexact = decide(p, {"K1": 560.0}, settlement(SPREAD4, exact=False))
        self.assertEqual(inexact["action"], "MARKET_EXIT")
        self.assertIn("UNKNOWN_METHOD_GRADE", inexact["reasons"][0])

    def test_single_session_distribution_cannot_clear_the_confidence_policy(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        d = decide(p, {"K1": 560.0}, settlement({"S1": [64600, 64610, 64590]}))
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertTrue(d["reasons"][0].startswith("HOLD_ADVANTAGE_UNCERTAINTY_UNAVAILABLE"))

    def test_an_approximate_distribution_needs_authorisation_and_every_assumption_variant_must_pass(self):
        p = plan([leg("K1", 64000, "CE", "LONG", 300.0)])
        good = settlement(SPREAD4)
        good.update(method_grade="APPROX_QUANTIFIED", method_exact=False,
                    variants=[{"volume_rate_multiple": k, "scenarios": good["scenarios"]} for k in (0.5, 1.0, 2.0)])
        unauthorised = verified_rules()
        unauthorised.approximate_settlement_authorized = False
        d = decide(p, {"K1": 560.0}, good, rules=unauthorised)
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertTrue(d["reasons"][0].startswith("SETTLEMENT_APPROXIMATION_NOT_AUTHORIZED"))
        self.assertEqual(decide(p, {"K1": 560.0}, good)["action"], "HOLD_TO_SETTLEMENT")
        # one assumption variant in which holding is worse than closing blocks the hold even though the others pass
        worse = settlement({"S1": [64300, 64310, 64290], "S2": [64305, 64295, 64300], "S3": [64300, 64302, 64298], "S4": [64301, 64299, 64300]})
        mixed = dict(good, variants=[{"volume_rate_multiple": 0.5, "scenarios": good["scenarios"]},
                                     {"volume_rate_multiple": 2.0, "scenarios": worse["scenarios"]}])
        d2 = decide(p, {"K1": 560.0}, mixed)
        self.assertEqual(d2["action"], "MARKET_EXIT")
        self.assertTrue(any(r.endswith("@k=2.0") for r in d2["reasons"]), d2["reasons"])


if __name__ == "__main__":
    unittest.main()
