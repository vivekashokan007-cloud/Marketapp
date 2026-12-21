"""Expiry settlement stays fail-closed until the charges and source are verified (2026-12-06).

Mechanism A (market exit) needs no settlement verification and runs through the ordinary
deadline/close path. Mechanism B (hold through official cash settlement) must be unavailable
until the ITM-exercise STT, the Upstox NRML exercise/assignment brokerage and RMS rules, and
the official NSE 15:00-15:30 VWAP settlement source are all verified and a reviewed rate entry
is loaded. These tests lock that gate shut."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ev_v12_fees as fees  # noqa: E402


class SettlementGate(unittest.TestCase):
    def test_mechanism_b_is_unavailable(self):
        self.assertFalse(fees.settlement_available())
        self.assertEqual(fees.SETTLEMENT_STATUS, "UNVERIFIED_MECHANISM_B_UNAVAILABLE")
        self.assertIn("official_final_settlement_value_source", fees.SETTLEMENT_UNVERIFIED_ITEMS)

    def test_settlement_fee_refuses_every_leg_status(self):
        for status in ("EXERCISED_ITM", "ASSIGNED_ITM", "EXPIRED_OTM"):
            with self.assertRaises(fees.FeeUnavailable):
                fees.settlement_fee(600.0, 30, "2026-12-29", per_leg_status=status)

    def test_one_registry_feeds_both_modules(self):
        import bnf_expiry_v1 as expiry
        self.assertEqual(fees.SETTLEMENT_UNVERIFIED_ITEMS, tuple(expiry.PRODUCTION_RULES.unverified()))
        self.assertEqual(fees.settlement_available(), expiry.PRODUCTION_RULES.hold_available())
        self.assertIs(expiry.RULES, __import__("bnf_settlement_rules_v1").RULES)

    def test_market_exit_fee_path_still_works(self):
        # Mechanism A prices exits with the ordinary dated one_side_fee; it is unaffected by the gate.
        fee = fees.one_side_fee(300.0, 0.0, 1, 30, "2026-12-29")
        self.assertGreater(fee, 0.0)


if __name__ == "__main__":
    unittest.main()
