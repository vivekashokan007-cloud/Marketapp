"""Owner decision 2026-12-07: a RECOMMENDATION is not a POSITION. An unchosen ENTER writes a decision event and nothing else; it must not
become a refused plan that blocks a restored brain. An admission is the only thing that creates a position, and an admission whose upload
was interrupted or whose response was lost is recovered by idempotent retry, never by inventing or duplicating a position.
End-to-end on the real authority: unchosen recommendation -> later admission -> response lost after the server committed -> restart/restore
-> close -> exactly one evening outcome."""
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
import bnf_sync_outbox_v1 as outbox  # noqa: E402


class Server:
    """The owner's bnf_paper_events table: primary key (decision_id, kind), re-sent identical rows merge into the same row."""
    def __init__(self):
        self.rows = {}

    def upload(self, row):
        key = (row["decision_id"], row["kind"])
        old = self.rows.get(key)
        if old is not None and json.dumps(old["payload"], sort_keys=True) != json.dumps(row["payload"], sort_keys=True):
            raise AssertionError("immutable row rewritten with different content: %r" % (key,))
        self.rows[key] = row

    def read(self):
        return [dict(r) for r in self.rows.values()]


def pending_rows(root):
    return [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"], "_key": r["key"]} for r in outbox.pending(root)["rows"]]


class RecommendationVsAdmission(Base):
    def fresh_device(self):
        d = tempfile.mkdtemp(prefix="dev2_")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, plans.STATE_DIR_NAME))
        return d

    def recommend_only(self):
        s = settings(auto_admit_paper_entries=False)
        r = self.cycle(T0, s=s)
        self.assertEqual(r["card"]["admission"]["reason"], "AUTO_ADMIT_OFF_TAP_REQUIRED")
        self.assertEqual(self.overview(), [])
        return s, r

    def test_unchosen_enter_is_a_recommendation_and_does_not_block_a_restored_brain(self):
        s, r = self.recommend_only()
        kinds = sorted(x["kind"] for x in pending_rows(self.root))
        self.assertEqual(kinds, ["decision"])                                   # recommendation preserved, no admission, no plan
        dev2 = self.fresh_device()
        out = restore.apply_rows(dev2, [{k: v for k, v in x.items() if k != "_key"} for x in pending_rows(self.root)], T0 + 1)
        self.assertEqual((out["restored"], out["refused"], out["recommendations"]), ([], {}, [r["decision_id"]]))
        self.assertIsNone(restore.gate(dev2, {}))                                # NOT blocked: no position is implied
        self.assertEqual(plans.plan_overview(os.path.join(dev2, plans.STATE_DIR_NAME)), [])   # and nothing was turned into exposure

    def test_unchosen_recommendation_then_later_admission_response_lost_restart_restore_close_one_outcome(self):
        s, r = self.recommend_only()
        did = r["decision_id"]
        server = Server()
        for row in pending_rows(self.root):                                      # the decision reaches the server and is acked
            server.upload(row)
            outbox.ack(self.root, row["_key"])
        # later: the owner taps; the admission is committed locally and uploaded, but the RESPONSE is lost -> no ack
        tap = json.loads(entry.admit_request_json(self.root, json.dumps(s), json.dumps({"decision_id": did, "legs_signature": r["card"]["legs_signature"]}), T0 + 1000))
        self.assertEqual(tap["request"]["status"], "ADMITTED")
        lost = pending_rows(self.root)
        adm = [x for x in lost if x["kind"] == "admission"]
        self.assertEqual(len(adm), 1)
        server.upload(adm[0])                                                    # committed on the server ... but never acked locally
        # process death + restart: the identical row is still pending and is re-sent verbatim; the server merges it into the same row
        again = [x for x in pending_rows(self.root) if x["kind"] == "admission"]
        self.assertEqual(json.dumps(again[0]["payload"], sort_keys=True), json.dumps(adm[0]["payload"], sort_keys=True))
        server.upload(again[0])
        outbox.ack(self.root, again[0]["_key"])
        self.assertEqual(len(server.rows), 2)                                    # still exactly decision + admission: no duplicate
        # a brand-new device restores exactly one open position
        dev2 = self.fresh_device()
        out = restore.apply_rows(dev2, server.read(), T0 + 2000)
        self.assertEqual((out["restored"], out["refused"]), ([did], {}))
        self.assertEqual([p["status"] for p in plans.plan_overview(os.path.join(dev2, plans.STATE_DIR_NAME))], ["OPEN"])
        # close on the original phone, upload, and the evening review has exactly one outcome for the chosen trade
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))
        for row in pending_rows(self.root):
            server.upload(row)
            outbox.ack(self.root, row["_key"])
        rows, _ = entry.review_outcomes(self.root, "2026-12-04")
        self.assertEqual([x["status"] for x in rows], ["CLOSED"])
        dev3 = self.fresh_device()
        restore.apply_rows(dev3, server.read(), close_ms + 1)
        again_rows, _ = entry.review_outcomes(dev3, "2026-12-04")
        self.assertEqual(again_rows, rows)                                       # same single outcome after restore

    def test_interrupted_admission_upload_is_not_a_position_elsewhere_and_is_delivered_by_its_own_phone(self):
        s = settings()                                                            # auto-admit: admitted locally
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        server = Server()
        for row in pending_rows(self.root):
            if row["kind"] == "decision":                                         # only the decision got through; the admission upload was interrupted
                server.upload(row)
        dev2 = self.fresh_device()
        out = restore.apply_rows(dev2, server.read(), T0 + 1)
        self.assertEqual((out["restored"], out["refused"], out["recommendations"]), ([], {}, [did]))   # nothing provable elsewhere
        self.assertIn("admission", [x["kind"] for x in pending_rows(self.root)])                       # the owning phone still holds it durably
        self.assertEqual(self.overview()[0]["status"], "OPEN")                                         # and still manages the position

    def test_outbox_delivers_each_decision_in_lifecycle_order_even_when_enqueued_in_the_same_millisecond(self):
        self.cycle(T0, s=settings())
        kinds = [r["kind"] for r in outbox.pending(self.root)["rows"]]
        self.assertEqual(kinds, ["decision", "admission"])
        did = self.overview()[0]["plan_id"]
        self.synth(T0, T0 + 299_000)
        json.loads(entry.request_close_json(self.root, json.dumps(settings()), did, T0 + 300_000))
        self.assertEqual([r["kind"] for r in outbox.pending(self.root)["rows"]], ["decision", "admission", "close"])

    def test_lifecycle_events_without_an_admission_are_refused_and_keep_the_gate_closed(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        self.synth(T0, T0 + 299_000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 300_000))
        rows = [{k: v for k, v in x.items() if k != "_key"} for x in pending_rows(self.root) if x["kind"] != "admission"]
        dev2 = self.fresh_device()
        out = restore.apply_rows(dev2, rows, T0 + 400_000)
        self.assertEqual(out["refused"], {did: "LIFECYCLE_EVENTS_WITHOUT_ADMISSION"})
        self.assertTrue(restore.gate(dev2, {}).startswith("REMOTE_RESTORE_REFUSED"))


if __name__ == "__main__":
    unittest.main()
