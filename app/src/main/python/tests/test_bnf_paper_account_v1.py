"""Checkpoint 1 (handoff 2026-12-07): the Paper account's as_of dividing line and the capital arithmetic around it.
Settings-ownership rules live in BnfPaperSettings.kt (JVM tests) and the browser trace; this pins what capital_state does with them."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bnf_paper_entry_v1 as entry  # noqa: E402


def closed(net, at):
    return {"plan_id": "C%d" % at, "status": "CLOSED", "close": {"net_rupees": net, "closed_ms": at}}


def held(reserved, status="OPEN"):
    return {"plan_id": "H%d" % int(reserved), "status": status, "reserved_capital_rupees": reserved, "close": None}


def acct(balance=250000.0, as_of=1000):
    return {"paper_account": {"balance_rupees": balance, "as_of_ms": as_of, "source": "OWNER_CONFIGURED_PAPER_ACCOUNT"}}


class Account(unittest.TestCase):
    def test_loss_after_as_of_reduces_free_capital(self):
        c = entry.capital_state(acct(), [closed(-5000.0, 2000)], 2500)
        self.assertEqual((c["status"], c["available_rupees"], c["free_rupees"]), ("OK", 245000.0, 245000.0))

    def test_gain_after_as_of_adds(self):
        self.assertEqual(entry.capital_state(acct(), [closed(7000.0, 2000)], 2500)["available_rupees"], 257000.0)

    def test_closes_at_or_before_as_of_are_already_inside_the_balance(self):
        c = entry.capital_state(acct(as_of=2000), [closed(-5000.0, 2000), closed(-300.0, 1500)], 2500)
        self.assertEqual(c["available_rupees"], 250000.0)                  # the owner's stated total already includes them
        self.assertEqual(c["realized_since_rupees"], 0.0)

    def test_moving_as_of_forward_without_restating_the_balance_would_drop_the_loss(self):
        # this is the reproduced defect's arithmetic: the SAME balance with a LATER as_of silently forgets the booked loss,
        # which is why only an explicit reset (which restates the CURRENT total) may move it
        stale = entry.capital_state(acct(as_of=3000), [closed(-5000.0, 2000)], 3500)
        kept = entry.capital_state(acct(as_of=1000), [closed(-5000.0, 2000)], 3500)
        self.assertEqual((stale["available_rupees"], kept["available_rupees"]), (250000.0, 245000.0))

    def test_reset_to_the_current_total_then_a_later_close_is_added_once(self):
        c = entry.capital_state(acct(balance=245000.0, as_of=4000), [closed(-5000.0, 2000), closed(1200.0, 5000)], 5500)
        self.assertEqual((c["available_rupees"], c["realized_since_rupees"]), (246200.0, 1200.0))

    def test_open_reservations_are_subtracted_separately_and_never_change_the_balance(self):
        c = entry.capital_state(acct(), [closed(-5000.0, 2000), held(36040.0), held(1000.0, "EXIT_PENDING"), held(500.0, "SETTLEMENT_PENDING")], 2500)
        self.assertEqual((c["available_rupees"], c["reserved_rupees"], c["free_rupees"]), (245000.0, 37540.0, 207460.0))

    def test_missing_or_invalid_account_never_becomes_unlimited(self):
        self.assertEqual(entry.capital_state({}, [], 1)["status"], "AVAILABLE_FUNDS_UNAVAILABLE")
        self.assertEqual(entry.capital_state({"paper_account": {"balance_rupees": float("nan")}}, [], 1)["status"], "AVAILABLE_FUNDS_UNAVAILABLE")
        self.assertEqual(entry.capital_state({"paper_account": {"balance_rupees": -1.0}}, [], 1)["status"], "AVAILABLE_FUNDS_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
