"""The server (shared across devices) has the last word on an admission. The phone classifies its answer: confirmed, retry (ordering), or a
terminal rejection/conflict that is recorded on the plan visibly, frees reserved capital, stops monitoring, and never reaches an evening outcome."""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402


class ServerAdmission(Base):
    server_admits = False                      # the entry is a REQUEST until a verdict arrives; these tests ARE the verdict flow
    def admitted(self):
        self.cycle(T0, s=settings())
        return self.overview()[0]["plan_id"]

    def test_confirmed_is_recorded_and_idempotent(self):
        did = self.admitted()
        r = entry.apply_admission_result(self.root, did, {"status": "ADMITTED"}, T0 + 10)
        self.assertEqual((r["action"], r["state"]), ("ACK", "CONFIRMED"))
        again = entry.apply_admission_result(self.root, did, {"status": "ALREADY_ADMITTED"}, T0 + 20)
        self.assertEqual((again["action"], again["status"]), ("ACK", "UNCHANGED"))
        self.assertEqual(self.overview()[0]["status"], "OPEN")
        self.assertEqual(self.overview()[0]["server_admission"]["state"], "CONFIRMED")

    def test_ordering_and_missing_account_are_retried_not_dropped(self):
        did = self.admitted()
        for reason in ("DECISION_EVENT_NOT_UPLOADED", "PAPER_ACCOUNT_NOT_SET"):
            r = entry.apply_admission_result(self.root, did, {"status": "REJECTED", "reason": reason}, T0 + 10)
            self.assertEqual((r["action"], r["reason"]), ("RETRY", reason))
        self.assertEqual(entry.apply_admission_result(self.root, did, None, T0 + 10)["action"], "RETRY")      # an unusable answer is never a verdict
        self.assertEqual(self.overview()[0]["status"], plans.ADMISSION_PENDING)
        self.assertIsNone(self.overview()[0]["server_admission"])

    def test_insufficient_shared_capital_voids_the_open_position_visibly_and_frees_its_reservation(self):
        did = self.admitted()
        held = self.overview()[0]["reserved_capital_rupees"]
        self.assertGreater(held, 0)
        r = entry.apply_admission_result(self.root, did, {"status": "REJECTED", "reason": "INSUFFICIENT_AVAILABLE_CAPITAL", "need_rupees": 1.0,
                                                          "available_rupees": 0.5, "reserved_rupees": 0.0}, T0 + 10)
        self.assertEqual((r["action"], r["plan_status"]), ("ACK", plans.ADMISSION_REJECTED))
        o = self.overview()[0]
        self.assertEqual((o["status"], o["reserved_capital_rupees"], o["server_admission"]["reason"]), (plans.ADMISSION_REJECTED, 0.0, "INSUFFICIENT_AVAILABLE_CAPITAL"))
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])                                # never an evening outcome
        # a void position is not monitored: a later cycle does not touch it and does not re-admit the same decision as a new exposure
        self.synth(T0, T0 + 60_000)
        self.cycle(T0 + 60_000, s=settings())
        self.assertEqual([p["status"] for p in self.overview() if p["plan_id"] == did], [plans.ADMISSION_REJECTED])

    def test_a_late_conflict_never_rewrites_a_confirmed_and_closed_position(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        entry.apply_admission_result(self.root, did, {"status": "ADMITTED"}, T0 + 100)              # server accepted: now a real position
        self.synth(T0, T0 + 299_000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 300_000))
        self.confirm_closes()
        before = entry.review_outcomes(self.root, "2026-12-04")[0]
        r = entry.apply_admission_result(self.root, did, {"status": "CONFLICT", "reason": "DECISION_ALREADY_ADMITTED_BY_ANOTHER_OPERATION", "operation_id": "bnfa1_other"}, T0 + 400_000)
        self.assertEqual((r["action"], r["status"]), ("ACK", "UNCHANGED"))                           # a confirmed admission is never un-confirmed
        self.assertEqual((self.overview()[0]["status"], self.overview()[0]["server_conflict"]), ("CLOSED", None))
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], before)

    def test_json_entry_point_used_by_the_app_round_trips_and_never_raises_on_an_unknown_plan(self):
        did = self.admitted()
        r = json.loads(entry.apply_admission_result_json(self.root, did, json.dumps({"status": "ADMITTED"}), T0 + 10))
        self.assertEqual((r["action"], r["state"]), ("ACK", "CONFIRMED"))
        self.assertEqual(json.loads(entry.apply_admission_result_json(self.root, did, "null", T0 + 11))["action"], "RETRY")
        other = json.loads(entry.apply_admission_result_json(self.root, "bnfd1_" + "f" * 24, json.dumps({"status": "ADMITTED"}), T0 + 12))
        self.assertEqual(other["action"], "RETRY")
        self.assertTrue(other["reason"].startswith("PLAN_UNAVAILABLE"))

    def test_a_confirmed_admission_is_never_unconfirmed(self):
        did = self.admitted()
        entry.apply_admission_result(self.root, did, {"status": "ADMITTED"}, T0 + 10)
        r = entry.apply_admission_result(self.root, did, {"status": "REJECTED", "reason": "INSUFFICIENT_AVAILABLE_CAPITAL"}, T0 + 20)
        self.assertEqual(r["status"], "UNCHANGED")
        self.assertEqual(self.overview()[0]["status"], "OPEN")


if __name__ == "__main__":
    unittest.main()
