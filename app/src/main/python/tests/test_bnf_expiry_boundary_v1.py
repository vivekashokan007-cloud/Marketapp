"""Handoff 2026-12-07 (expiry boundary): an option cannot be FILLED at or after its contract's cessation, whoever asks.

The reviewer's reproduction: a BNF position expiring 2026-12-29 with a (synthetic) fresh quote stamped 15:29:59 IST; request_close_json
at 15:30:01 marked it CLOSED because the manual-close path reached plans.close without the expiry check _manage_plan applies first.
The check now lives at the final execution point (plans._fills / plans.close / plans.monitor), so a manual close, an automatic exit, a
retry and the settlement race all see the same rule. Real Dec-4 captures; the quote clock, forecast and limits are SYNTHETIC."""
import json
import os
import sys
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, OFF, STEP, T0, settings, SYNTHETIC_BUDGETS  # noqa: E402
import bnf_close_request_v1 as close_req  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402


def at(h, m, s=0, day=(2026, 12, 29), micro=0):
    return ms.ist_to_ms(datetime(*day, h, m, s, micro, tzinfo=IST))


class Window(unittest.TestCase):
    """The single definition of 'this contract is trading'."""

    def test_expiring_contract_ceases_at_1530_exactly(self):
        for (h, m, s), want in (((15, 29, 59), None), ((15, 30, 0), "CONTRACT_CEASED_TRADING"), ((15, 30, 1), "CONTRACT_CEASED_TRADING"),
                                ((15, 44, 0), "CONTRACT_CEASED_TRADING")):
            self.assertEqual(ms.execution_window_refusal("2026-12-29", at(h, m, s)), want, (h, m, s))

    def test_later_expiry_on_the_same_day_trades_to_1545_from_7_dec(self):
        for (h, m, s), want in (((15, 30, 1), None), ((15, 39, 0), None), ((15, 44, 59), None), ((15, 45, 0), "SESSION_CLOSED")):
            self.assertEqual(ms.execution_window_refusal("2026-12-31", at(h, m, s)), want, (h, m, s))

    def test_historical_rule_before_7_dec_is_1540(self):
        d = (2026, 12, 4)
        self.assertIsNone(ms.execution_window_refusal("2026-12-29", at(15, 39, 59, day=d)))
        self.assertEqual(ms.execution_window_refusal("2026-12-29", at(15, 40, 0, day=d)), "SESSION_CLOSED")

    def test_contract_expiring_that_day_on_a_pre_change_date_ran_to_1540(self):
        # R1 (3 Aug - 4 Dec 2026): the expiring contract ALSO traded to 15:40 (Upstox notice of 3 Dec 2026 "Now till 3:40 PM"); 15:30 only from 7 Dec
        self.assertIsNone(ms.execution_window_refusal("2026-12-04", at(15, 30, 0, day=(2026, 12, 4))))
        self.assertEqual(ms.execution_window_refusal("2026-12-04", at(15, 40, 0, day=(2026, 12, 4))), "CONTRACT_CEASED_TRADING")
        # R0 (to 31 Jul): 15:30 for every index derivative
        self.assertEqual(ms.execution_window_refusal("2026-08-26", at(15, 30, 0, day=(2026, 7, 30))), "SESSION_CLOSED")

    def test_after_expiry_date_before_open_weekend_and_uncovered_year_are_refused(self):
        self.assertEqual(ms.execution_window_refusal("2026-12-29", at(10, 0, 0, day=(2026, 12, 30))), "CONTRACT_EXPIRED")
        self.assertEqual(ms.execution_window_refusal("2026-12-29", at(9, 14, 59)), "BEFORE_SESSION_OPEN")
        self.assertEqual(ms.execution_window_refusal("2026-12-31", at(11, 0, 0, day=(2026, 12, 26))), "NOT_A_TRADING_SESSION")   # Saturday
        self.assertTrue(ms.execution_window_refusal("2027-01-28", at(11, 0, 0, day=(2027, 1, 27))).startswith("CALENDAR_UNAVAILABLE"))


class Boundary(Base):
    def open_single(self):
        s = settings()                                                         # auto-admit on: the position opens at T0
        r = self.cycle(T0, s=s)
        plan = self.overview()[0]
        self.assertEqual(plan["plan_id"], r["decision_id"])
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), plan["plan_id"])["admission"]["exit_contract"]["expiry"], "2026-12-29")
        return s, plan["plan_id"]

    def request(self, s, did, now):
        return json.loads(entry.request_close_json(self.root, json.dumps(s), did, now))

    def plan(self, did):
        return plans.get_plan(entry.store_dir(self.root), did)

    def close_rows(self, did):
        return [x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + did)

    # ---- the reviewer's case, then the boundary sweep ------------------------------------------------------------------------
    def test_fresh_quote_stamped_before_cessation_cannot_close_the_expiring_position_after_it(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 29, 59))                                       # quote generated 15:29:59 (age < 90 s at 15:30:01)
        res = self.request(s, did, at(15, 30, 1))
        self.assertEqual(res["action"]["action"], "SETTLEMENT_PENDING")
        self.assertEqual(res["request"]["status"], "REJECTED_NOT_CLOSABLE")
        p = self.plan(did)
        self.assertEqual(p["status"], "SETTLEMENT_PENDING")
        self.assertIsNone(p.get("close"))                                       # no fill, no P&L invented
        self.assertEqual(self.close_rows(did), 0)
        self.assertEqual(p["settlement"]["mode"], "EXPIRED_WITHOUT_EXIT")

    def test_1529_59_still_closes_at_market(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 29, 58))
        res = self.request(s, did, at(15, 29, 59))
        self.assertEqual(res["request"]["status"], "CLOSED")
        self.assertEqual(self.plan(did)["status"], "CLOSED")
        self.assertEqual(self.close_rows(did), 1)

    def test_1530_00_is_already_ceased(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 29, 59))
        res = self.request(s, did, at(15, 30, 0))
        self.assertEqual(res["action"]["action"], "SETTLEMENT_PENDING")
        self.assertEqual(self.plan(did)["status"], "SETTLEMENT_PENDING")

    def test_stale_quote_before_cessation_stays_pending_then_settlement_wins_the_retry(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 20, 0))                                        # 9 min old at 15:29:00 -> stale, not executable
        res = self.request(s, did, at(15, 29, 0))
        self.assertEqual(res["request"]["status"], "CONSUMED")
        self.assertEqual(self.plan(did)["status"], "EXIT_PENDING")
        self.assertIsNone(self.plan(did).get("close"))
        r2 = self.cycle(at(15, 30, 1), s=s)                                  # the retry (poll) after cessation
        self.assertEqual(self.plan(did)["status"], "SETTLEMENT_PENDING")
        self.assertIsNone(self.plan(did).get("close"))
        self.assertEqual(close_req.get(self.root, did)["status"], "REJECTED_NOT_CLOSABLE")
        self.assertEqual(self.close_rows(did), 0)

    def test_replay_restart_and_late_polls_never_close_a_settlement_pending_position(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 29, 59))
        self.request(s, did, at(15, 30, 1))
        for k in range(3):                                                    # duplicate callbacks + later polls + a 'restart'
            again = self.request(s, did, at(15, 30, 2 + k))
            self.assertTrue(again["request"]["replayed"])
        self.synth(T0, at(15, 31, 0))
        self.cycle(at(15, 31, 5), s=s)
        self.assertEqual(plans.recover(entry.store_dir(self.root), now_ms=at(15, 32, 0))["open"], [])
        p = self.plan(did)
        self.assertEqual((p["status"], p.get("close")), ("SETTLEMENT_PENDING", None))
        self.assertEqual(self.close_rows(did), 0)
        # direct callers of the final execution point
        direct = plans.close(entry.store_dir(self.root), did, close_id="x", now_ms=at(15, 33, 0), leg_quotes={}, fee_fn=lambda *a: 0.0, trigger="EXIT_MANUAL")
        self.assertEqual(direct["status"], "SETTLEMENT_PENDING")
        mon = plans.monitor(entry.store_dir(self.root), did, now_ms=at(15, 33, 1), leg_quotes={}, fee_fn=lambda *a: 0.0)
        self.assertEqual(mon["action"], "SETTLEMENT_PENDING")

    def test_direct_plan_close_and_monitor_at_cessation_without_the_entry_wrapper(self):
        s, did = self.open_single()
        self.synth(T0, at(15, 29, 59))
        from bnf_device_fixture import device  # noqa: F401  (records are read by the wrapper; here quotes are passed straight in)
        res = plans.close(entry.store_dir(self.root), did, close_id="auto_" + did, now_ms=at(15, 30, 0), leg_quotes={}, fee_fn=lambda *a: 0.0,
                          trigger="EXIT_DEADLINE")
        self.assertEqual(res, {"status": "SETTLEMENT_PENDING", "reason": "CONTRACT_CEASED_TRADING"})
        self.assertEqual(self.plan(did)["status"], "SETTLEMENT_PENDING")

    def test_entry_fills_are_refused_at_and_after_cessation_by_the_same_rule(self):
        s, did = self.open_single()
        ec = self.plan(did)["admission"]["exit_contract"]
        for t in (at(15, 30, 0), at(15, 30, 1)):
            fills, why = plans._fills(ec, {}, t, plans.ENTRY_ORDER_SIDE)
            self.assertEqual((fills, why), (None, "CONTRACT_CEASED_TRADING"))

    def test_later_expiry_same_day_is_still_fillable_after_1530(self):
        s, did = self.open_single()
        ec = dict(self.plan(did)["admission"]["exit_contract"], expiry="2026-12-31")
        self.assertIsNone(ms.execution_window_refusal(ec["expiry"], at(15, 30, 1)))
        # the window passes; the (absent) quotes are then the only reason left, never the cessation rule
        self.assertEqual(plans._fills(ec, {}, at(15, 30, 1), plans.EXIT_ORDER_SIDE)[1].split(":")[-1], "QUOTE_MISSING")
        self.assertEqual(plans._fills(ec, {}, at(15, 45, 0), plans.EXIT_ORDER_SIDE), (None, "SESSION_CLOSED"))


class HedgedBoundary(Base):
    def open_hedged(self):
        cands = entry.poll(self.root, settings(), T0)["candidates"]
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0, "includes_debit": False}
                  for c in cands if c["kind"] in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL")}
        s = settings(margin_evidence=margin, budgets=dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.0,
                                                          settings_source="SYNTHETIC_TEST_SETTINGS"))
        self.cycle(T0, s=s)
        plan = self.overview()[0]
        self.assertEqual(len(plan["instrument_keys"]), 2, plan["structure"])
        return s, plan["plan_id"]

    def test_two_leg_position_is_not_closed_one_leg_or_both_after_cessation(self):
        s, did = self.open_hedged()
        reserved = entry.capital_state(s, self.overview(), T0)["reserved_rupees"]
        self.synth(T0, at(15, 29, 59))
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, at(15, 30, 1)))
        self.assertEqual(res["action"]["action"], "SETTLEMENT_PENDING")
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["status"], p.get("close")), ("SETTLEMENT_PENDING", None))
        # still counted as exposure until the official settlement books it
        self.assertEqual(entry.capital_state(s, self.overview(), at(15, 31, 0))["reserved_rupees"], reserved)

    def test_two_leg_position_closes_both_legs_just_before_cessation(self):
        s, did = self.open_hedged()
        self.synth(T0, at(15, 29, 57))
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, at(15, 29, 58)))
        self.assertEqual(res["request"]["status"], "CLOSED")
        self.assertEqual(len(plans.get_plan(entry.store_dir(self.root), did)["close"]["exit_prices"]), 2)


if __name__ == "__main__":
    unittest.main()
