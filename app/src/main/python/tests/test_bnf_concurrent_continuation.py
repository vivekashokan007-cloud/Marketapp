"""Fault-injection for held-position forecast/protection collisions."""
import json
import threading
from unittest.mock import patch
from test_bnf_targeted_protection_v1 import Protection, T0, settings
import bnf_paper_entry_v1 as entry
import bnf_decision_plan_v1 as plans
import bnf_sync_outbox_v1 as outbox

class ConcurrentContinuation(Protection):
    def race(self, move):
        self.cycle(T0)
        p=self.overview()[0]; start=T0+10_000; end=start+10_000
        started, release=threading.Event(),threading.Event()
        orig=plans.prepare_monitor_captures
        results=[]; errors=[]
        def pause(*args,**kw):
            started.set()
            if not release.wait(15):raise AssertionError("continuation timeout")
            return orig(*args,**kw)
        def scan():
            try:results.append(json.loads(entry.cycle_json(self.root,json.dumps(settings()),start)))
            except BaseException as e:errors.append(e)
        self.moved(start,{})
        with patch.object(plans,"prepare_monitor_captures",side_effect=pause):
            th=threading.Thread(target=scan);th.start()
            try:
                self.assertTrue(started.wait(10))
                ids=self.moved(end,{p["instrument_keys"][0]:move})
                outcome=self.tick(end,ids)
                self.assertEqual(outcome["status"],"MONITORED",outcome)
            finally:
                release.set();th.join(60)
        self.assertFalse(th.is_alive());self.assertFalse(errors,errors)
        self.assertEqual(results[0]["counts"]["scan_commit_refusal"],"POSITION_CHANGED_DURING_SCAN")
        self.assertEqual(results[0]["card"]["position_monitor"]["as_of_ms"],end)
        self.assertEqual(len(self.overview()),1)
        self.assertEqual(results[0]["card"]["positions"][0]["status"],self.overview()[0]["status"])
        return outcome,results[0]

    def test_target_during_held_forecast(self):
        outcome,result=self.race(600.)
        self.assertEqual(outcome["actions"][0]["trigger"],"EXIT_TARGET")
        self.assertEqual(self.overview()[0]["status"],"CLOSED")
        self.assertEqual(len([r for r in outbox.pending(self.root)["rows"] if r["kind"]=="close"]),1)

    def test_newer_hold_is_not_overwritten_by_old_forecast(self):
        outcome,result=self.race(0.)
        self.assertEqual(outcome["actions"][0]["action"],"HOLD")
        self.assertEqual(self.overview()[0]["status"],"OPEN")
        p=plans.get_plan(entry.store_dir(self.root),self.overview()[0]["plan_id"])
        self.assertEqual(p["updates"][-1]["eval_ts_ms"],T0+20_000)
        self.assertTrue(p["updates"][-1]["protection_only"])

    def test_live_scan_defers_admission_until_exact_receipt(self):
        raw=entry.cycle(self.root,settings(),T0,defer_live_admission=True)
        self.assertEqual(raw["card"]["admission"]["status"],"FRESH_QUOTE_REQUIRED")
        self.assertEqual(self.overview(),[])
        did=raw["decision_id"];sig=raw["card"]["legs_signature"]
        entry.admit_register_json(self.root,json.dumps({"decision_id":did,"legs_signature":sig}),T0+1000)
        # Fresh receipt for the original contract, no reuse of old scan book.
        ids=self.moved(T0+2000,{})
        admitted=json.loads(entry.admit_process_json(self.root,json.dumps(settings()),did,T0+2001,json.dumps(ids)))
        self.assertEqual(admitted["request"]["status"],"ADMITTED",admitted)
        self.assertEqual(len(self.overview()),1)

    def test_disabling_auto_blocks_automatic_commit_but_owner_can_take_over(self):
        raw=entry.cycle(self.root,settings(),T0,defer_live_admission=True)
        did=raw["decision_id"];sig=raw["card"]["legs_signature"]
        req=json.dumps({"decision_id":did,"legs_signature":sig})
        a=json.loads(entry.admit_register_json(self.root,req,T0+1000,source="AUTO"))
        self.assertEqual(a["request"]["source"],"AUTO")
        ids=self.moved(T0+2000,{})
        manual=settings(auto_admit_paper_entries=False)
        disabled=json.loads(entry.admit_process_json(self.root,json.dumps(manual),did,T0+2001,json.dumps(ids)))
        self.assertEqual(disabled["request"]["reason"],"AUTO_ADMIT_DISABLED")
        self.assertEqual(self.overview(),[])
        tap=json.loads(entry.admit_register_json(self.root,req,T0+2002))
        self.assertEqual(tap["request"]["source"],"MANUAL")
        admitted=json.loads(entry.admit_process_json(self.root,json.dumps(manual),did,T0+2003,json.dumps(ids)))
        self.assertEqual(admitted["request"]["status"],"ADMITTED",admitted)

    def test_expired_book_cannot_execute_late_after_held_forecast(self):
        self.cycle(T0); p=self.overview()[0]; start=T0+10000
        self.moved(start,{})
        with entry._lifecycle_cycle_lock:
            raw=entry.cycle(self.root,settings(),start,yield_scan_lock=True,
                            execution_clock=lambda:start+300_000,defer_live_admission=True)
        self.assertEqual(self.overview()[0]["status"],"OPEN")
        self.assertEqual(raw["counts"]["scan_commit_refusal"],"POSITION_CHANGED_DURING_SCAN")
        self.assertEqual(raw["counts"]["superseded_continuation"][0]["reason"],"CONTINUATION_EXPIRED_BEFORE_COMMIT")
