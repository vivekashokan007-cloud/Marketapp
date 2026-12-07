"""Review 2026-12-07 item 4 (local half): the owner's remote events are SUFFICIENT to rebuild the Paper plans into an empty phone cache,
and the evening review of the restored cache equals the original (same close, fees, net, day count; an open multi-day plan survives).
The remote half (real PostgreSQL + PostgREST + JWT) is tools/bnf_db_suite/lifecycle_suite.py. Real Dec-4 captures, synthetic clock."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402


def at(h, m, day=(2026, 12, 7)):
    return ms.ist_to_ms(datetime(*day, h, m, 0, tzinfo=IST))


def remote_rows(root):
    """What the owner reads back from bnf_paper_events: every outbox body, as the app would have uploaded it."""
    return [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(root)["rows"]]


class Restore(Base):
    def lifecycle(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        return s, did

    def empty_cache(self):
        d = tempfile.mkdtemp(prefix="restore_")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, plans.STATE_DIR_NAME))
        return d

    def test_admission_event_carries_the_sealed_record(self):
        s, did = self.lifecycle()
        row = next(r for r in remote_rows(self.root) if r["kind"] == "admission")
        self.assertEqual(row["payload"]["admission"], plans.get_plan(entry.store_dir(self.root), did)["admission"])

    def test_closed_plan_is_restored_with_the_same_close_fees_net_and_review_row(self):
        s, did = self.lifecycle()
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))
        original = entry.review_outcomes(self.root, "2026-12-04")
        fresh = self.empty_cache()
        res = restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), remote_rows(self.root), close_ms + 1)
        self.assertEqual((res["restored"], res["refused"], res["conflicts"]), ([did], {}, []))
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), original)                # same row: id, fees, net, exit time, day
        a = plans.get_plan(entry.store_dir(self.root), did)
        b = plans.get_plan(entry.store_dir(fresh), did)
        self.assertEqual((b["close"], b["admission"], b["decision"]), (a["close"], a["admission"], a["decision"]))
        self.assertEqual(b["restored"]["monitor_ticks"], "NOT_SYNCED_NOT_RECONSTRUCTED")      # said, not hidden

    def test_open_multi_day_plan_survives_restoration_and_closes_once_later(self):
        s, did = self.lifecycle()
        fresh = self.empty_cache()
        restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), remote_rows(self.root), T0 + 1)
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), entry.review_outcomes(self.root, "2026-12-04"))
        self.assertEqual([r["status"] for r in entry.review_outcomes(fresh, "2026-12-04")[0]], ["OPEN"])
        # the restored plan is a live position: it can be closed on a later day from the restored cache
        t_close = at(10, 0)
        self.synth(T0, t_close - 1000)
        for name in os.listdir(self.root):                                                    # reuse the same device captures
            src = os.path.join(self.root, name)
            if os.path.isdir(src) and name.startswith("bnf_raw"):
                shutil.copytree(src, os.path.join(fresh, name), dirs_exist_ok=True)
        res = json.loads(entry.request_close_json(fresh, json.dumps(s), did, t_close))
        self.assertEqual(res["request"]["status"], "CLOSED")
        rows, _ = entry.review_outcomes(fresh, "2026-12-07")
        self.assertEqual([(r["status"], r["cross_day_exit"]) for r in rows], [("CLOSED", True)])

    def test_restore_is_idempotent_never_overwrites_and_refuses_what_it_cannot_prove(self):
        s, did = self.lifecycle()
        rows = remote_rows(self.root)
        fresh = self.empty_cache()
        d = os.path.join(fresh, plans.STATE_DIR_NAME)
        r1 = restore.restore(d, rows, T0 + 1)
        r2 = restore.restore(d, rows, T0 + 2)
        self.assertEqual((r1["restored"], r2["restored"], r2["already_present"]), ([did], [], [did]))
        self.assertEqual(len(plans.plan_overview(d)), 1)
        # an event written before the sealed record was synced cannot be rebuilt -> refused with a named reason, nothing invented
        old = [dict(r, payload={k: v for k, v in r["payload"].items() if k != "admission"}) if r["kind"] == "admission" else r for r in rows]
        e2 = self.empty_cache()
        r3 = restore.restore(os.path.join(e2, plans.STATE_DIR_NAME), old, T0 + 1)
        self.assertEqual((r3["restored"], r3["refused"]), ([], {did: "ADMISSION_RECORD_NOT_IN_EVENT"}))
        # a tampered admission is refused by its hash
        bad = [dict(r, payload=dict(r["payload"], admission=dict(r["payload"]["admission"], admitted_ms=r["payload"]["admission"]["admitted_ms"] + 1)))
               if r["kind"] == "admission" else r for r in rows]
        e3 = self.empty_cache()
        self.assertEqual(restore.restore(os.path.join(e3, plans.STATE_DIR_NAME), bad, T0 + 1)["refused"], {did: "ADMISSION_HASH_MISMATCH"})

    def test_local_plan_that_is_ahead_or_different_is_reported_not_overwritten(self):
        s, did = self.lifecycle()
        rows = [r for r in remote_rows(self.root) if r["kind"] in ("decision", "admission")]      # remote has only the open state
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))              # local is CLOSED
        res = restore.restore(entry.store_dir(self.root), rows, close_ms + 1)
        self.assertEqual((res["restored"], res["already_present"]), ([], [did]))
        self.assertEqual(res["conflicts"], [{"plan_id": did, "local": "CLOSED", "remote": "OPEN", "action": "NONE_REPORTED_ONLY"}])
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["status"], "CLOSED")


if __name__ == "__main__":
    unittest.main()
