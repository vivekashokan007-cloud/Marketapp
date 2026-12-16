"""Source-level candidate integration: fixtures are real redacted captures with synthetic shifts."""
import json
import os
import shutil
from unittest.mock import patch
from test_bnf_capital_close_v1 import Base, T0, settings, fixture_records, shifted_quote_records, write_device_files
import bnf_paper_entry_v1 as entry
import bnf_decision_plan_v1 as plans
import bnf_sync_outbox_v1 as outbox
import bnf_device_captures_v1 as device

class Protection(Base):
    def tick(self, t, ids, owner=None, s=None):
        return json.loads(entry.position_monitor_json(self.root, json.dumps(s or settings()), t,
            json.dumps(ids), json.dumps(owner)))

    def moved(self, t, move, *, drop=()):
        before=set(os.listdir(os.path.join(self.root, device.DIRECTORY)))
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, t, points_by_key=move, drop_keys=drop))
        after=set(os.listdir(os.path.join(self.root, device.DIRECTORY)))
        return [n[:-5] for n in after-before if n.endswith(".json")]

    def test_no_position_no_requests_and_no_candidate(self):
        self.assertEqual(json.loads(entry.position_monitor_targets_json(self.root))["keys"], [])
        self.assertEqual(self.tick(T0,[])["status"],"NO_POSITION")
        self.assertEqual(outbox.pending(self.root)["rows"], [])

    def test_actual_target_fills_without_full_scan_or_artifacts(self):
        self.cycle(T0)
        p=self.overview()[0]
        t=T0+75_000
        ids=self.moved(t,{p["instrument_keys"][0]:600.})
        shutil.rmtree(os.path.join(self.root, entry.ARTIFACT_DIR))
        with patch.object(entry,"poll",side_effect=AssertionError("fast tick must not rank")):
            r=self.tick(t,ids)
        self.assertEqual(r["actions"][0]["trigger"],"EXIT_TARGET",r)
        self.assertEqual(self.overview()[0]["status"],"CLOSED")
        self.assertEqual(len([x for x in outbox.pending(self.root)["rows"] if x["kind"]=="close"]),1)
        self.assertEqual(self.tick(t+75_000,[])["status"],"NO_POSITION")

    def test_missing_receipt_does_not_use_previous_book(self):
        self.cycle(T0)
        p=self.overview()[0]
        t=T0+75_000
        ids=self.moved(t,{p["instrument_keys"][0]:600.})
        r=self.tick(t,["missing_receipt"])
        self.assertEqual(r["capture_ids"],[])
        self.assertEqual(self.overview()[0]["status"],"OPEN")
        self.assertEqual(r["actions"][0]["action"],"HOLD")
        r=self.tick(t+1,ids)
        self.assertEqual(r["actions"][0]["trigger"],"EXIT_TARGET")

    def test_execution_clock_is_not_forecast_cutoff(self):
        result=entry.cycle(self.root,settings(),T0,execution_clock=lambda:T0+300_000)
        self.assertEqual(result["card"]["action"],"ENTER")
        self.assertEqual(result["card"]["admission"]["status"],"REFUSED")
        self.assertEqual(self.overview(),[])
        self.assertTrue(result["card"]["admission"]["reason"])

    def test_manual_admission_no_receipt_is_not_a_fresh_fill(self):
        s=settings(auto_admit_paper_entries=False)
        r=self.cycle(T0,s=s); did=r["decision_id"]
        entry.admit_register_json(self.root,json.dumps({"decision_id":did,"legs_signature":r["card"]["legs_signature"]}),T0+1)
        raw=json.loads(entry.admit_process_json(self.root,json.dumps(s),did,T0+2,"[]"))
        self.assertNotEqual(raw["request"]["status"],"ADMITTED")
        self.assertEqual(self.overview(),[])

    def test_manual_close_no_receipt_is_pending(self):
        self.cycle(T0); p=self.overview()[0]
        r=json.loads(entry.request_close_json(self.root,json.dumps(settings()),p["plan_id"],T0+1,"[]"))
        self.assertEqual(self.overview()[0]["status"],"EXIT_PENDING")
        self.assertNotEqual(r["action"]["plan_status"],"CLOSED")

    def test_scope_changed_stops_tick(self):
        self.cycle(T0)
        self.assertEqual(self.tick(T0+75_000,[], owner="different")["status"],"OWNER_CHANGED")
        self.assertEqual(self.overview()[0]["status"],"OPEN")

    def test_busy_returns_visible_refusal(self):
        self.cycle(T0)
        with entry._lifecycle_cycle_lock:
            self.assertEqual(self.tick(T0+75_000,[])["status"],"AUTHORITY_BUSY_RETRY")

    def test_fast_check_is_not_forecast_decay_or_thesis_vote(self):
        self.cycle(T0)
        p=self.overview()[0]
        t=T0+75_000
        ids=self.moved(t,{})
        r=self.tick(t,ids)
        self.assertEqual(r["actions"][0]["action"],"HOLD")
        doc=plans.get_plan(entry.store_dir(self.root),p["plan_id"])
        self.assertTrue(doc["updates"][-1]["protection_only"])
        self.assertEqual(doc["updates"][-1]["continuation_refusal"],"TARGETED_PROTECTION_ONLY")

    def test_exact_capture_subset_is_hash_validated(self):
        ids=[n[:-5] for n in os.listdir(os.path.join(self.root,device.DIRECTORY)) if n.endswith(".json")]
        r=device.read_records(self.root,T0,capture_ids=ids[:1])
        self.assertLessEqual(len(r["records"]),1)
        self.assertTrue(all(x["meta"]["capture_id"] in ids[:1] for x in r["records"]))
