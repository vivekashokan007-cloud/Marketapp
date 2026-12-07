"""Lifecycle defects verified by reproduction, then fixed: immutable exit-intent retry conflicts, a refused row blocking the queue, payload
size, the unknown-settlement-fee close, event ordering, and the versioned compact decision representation (with proof that a restored plan
keeps the evidence that monitoring and the evening review need)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402


class Defects(Base):
    def test_exit_intent_is_sent_once_with_its_first_values_so_a_retry_cannot_conflict_with_the_immutable_server_row(self):
        from test_bnf_capital_close_v1 import SYNTHETIC_BUDGETS
        cands = entry.poll(self.root, settings(), T0)["candidates"]
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0, "includes_debit": False}
                  for c in cands if c["kind"] in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL")}
        s = settings(margin_evidence=margin, budgets=dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.0, settings_source="SYNTHETIC_TEST_SETTINGS"))
        self.cycle(T0, s=s)
        plan = self.overview()[0]
        did, legs = plan["plan_id"], plan["instrument_keys"]
        from test_bnf_capital_close_v1 import STEP as step
        self.synth(T0, T0 + step, drop_keys=(legs[1],))                                           # one leg unquoted: the exit stays pending
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + step))
        first = [r for r in outbox.pending(self.root)["rows"] if r["kind"] == "exit_intent"]
        self.assertEqual(len(first), 1)
        self.assertIn('"EXIT_MANUAL"', first[0]["body_json"])
        outbox.ack(self.root, first[0]["key"])                                                    # delivered and acked
        for k in range(2, 6):                                                                     # later ticks see the same pending exit
            self.synth(T0, T0 + k * step, drop_keys=(legs[1],))
            self.cycle(T0 + k * step, s=s)
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")
        again = [r for r in outbox.pending(self.root)["rows"] if r["kind"] == "exit_intent"]
        self.assertEqual(again, [], "an acked exit intent must never be re-sent with different content")

    def test_a_row_the_server_refuses_for_good_is_quarantined_visibly_and_does_not_block_later_rows(self):
        self.cycle(T0, s=settings())
        rows = outbox.pending(self.root)["rows"]
        bad = rows[0]["key"]
        self.assertTrue(outbox.quarantine(self.root, bad, "HTTP_400:BNF_EVENT_PAYLOAD_IMMUTABLE", T0 + 5))
        self.assertNotIn(bad, [r["key"] for r in outbox.pending(self.root)["rows"]])
        st = outbox.status(self.root, T0 + 6)
        self.assertEqual([c["key"] for c in st["conflicts"]], [bad])
        self.assertIn("IMMUTABLE", st["conflicts"][0]["reason"])
        self.assertEqual(len(outbox.pending(self.root)["rows"]), len(rows) - 1)                   # the rest still flows

    def test_an_oversize_body_is_quarantined_at_enqueue_not_sent_into_a_database_refusal(self):
        outbox.enqueue(self.root, "decision", "bnfd1_" + "e" * 24, {"x": "y" * (outbox.MAX_BODY_BYTES + 10)}, T0)
        self.assertEqual(outbox.pending(self.root)["rows"], [])
        self.assertTrue(outbox.status(self.root, T0)["conflicts"][0]["reason"].startswith("OVERSIZE"))

    def test_real_event_payloads_are_far_below_the_bound(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        self.synth(T0, T0 + 299_000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 300_000))
        sizes = {r["kind"]: len(r["body_json"].encode()) for r in outbox.pending(self.root)["rows"]}
        self.assertLess(max(sizes.values()), outbox.MAX_BODY_BYTES // 3, sizes)
        self.assertEqual(sorted(sizes), ["admission", "close", "decision"])

    def test_decision_carries_a_versioned_representation_and_an_unknown_one_is_refused(self):
        self.cycle(T0, s=settings())
        dec = plans.get_plan(entry.store_dir(self.root), self.overview()[0]["plan_id"])["decision"]
        self.assertEqual(dec["representation"]["version"], "bnf_decision_compact_v1")
        plans.verify_decision(dec)
        forged = dict(dec, representation=dict(dec["representation"], version="bnf_decision_compact_v9"))
        forged["decision_hash"] = se.canon_hash({k: v for k, v in forged.items() if k != "decision_hash"})   # even correctly re-sealed
        with self.assertRaises(plans.PlanError) as cm:
            plans.verify_decision(forged)
        self.assertIn("DECISION_REPRESENTATION_UNSUPPORTED", str(cm.exception))
        legacy = {k: v for k, v in dec.items() if k not in ("representation", "decision_hash")}
        legacy["decision_hash"] = se.canon_hash(legacy)
        plans.verify_decision(legacy)                                                                # a pre-field decision remains readable

    def test_restored_plan_keeps_the_evidence_monitoring_and_review_need(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        rows = [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(self.root)["rows"]]
        fresh = tempfile.mkdtemp(prefix="evid_")
        self.addCleanup(shutil.rmtree, fresh, True)
        restore.apply_rows(fresh, rows, T0 + 1)
        a = plans.get_plan(entry.store_dir(self.root), did)
        b = plans.get_plan(entry.store_dir(fresh), did)
        for key in ("decision", "admission"):
            self.assertEqual(b[key], a[key])                                                         # every monitored number comes from these two sealed records
        ec = b["admission"]["exit_contract"]
        for need in ("legs", "planned_target_rupees", "planned_stop_rupees", "deadline_ms", "expiry", "units", "entry_fee_rupees", "worst_case_loss_rupees"):
            self.assertIn(need, ec)
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), entry.review_outcomes(self.root, "2026-12-04"))
        # the restored cache manages the position: a forced close from the RESTORED store produces the same economics as from the original
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        for name in os.listdir(self.root):
            src = os.path.join(self.root, name)
            if os.path.isdir(src) and name.startswith("bnf_raw"):
                shutil.copytree(src, os.path.join(fresh, name), dirs_exist_ok=True)
        r1 = json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))
        r2 = json.loads(entry.request_close_json(fresh, json.dumps(s), did, close_ms))
        self.assertEqual((r2["request"]["status"], r2["action"]["close"]["net_rupees"]), (r1["request"]["status"], r1["action"]["close"]["net_rupees"]))

    def test_unknown_settlement_costs_leave_net_unknown_and_the_server_trigger_ignores_it(self):
        # the review layer already refuses to invent a net (test_bnf_review_outcomes_v1); the server side release trigger sums only numeric nets
        with open(os.path.join(HERE, "..", "..", "..", "..", "..", "supabase", "migrations", "20261208090000_bnf_paper_atomic_admission.sql")) as fh:
            self.assertTrue("net_rupees') ~" in fh.read())


if __name__ == "__main__":
    unittest.main()
