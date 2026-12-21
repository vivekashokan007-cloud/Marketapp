"""Fault-injection regressions for whole-app review. All accounts/quotes synthetic or fixture replays."""
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import bnf_owner_scope_v1 as owner
import bnf_paper_entry_v1 as entry
import bnf_paper_restore_v1 as restore
import bnf_sync_shadow_review_v2 as shadow
import bnf_candidate_audit_v2 as audit
from bnf_cp2_testlib import T0
import test_bnf_sync_shadow_review_v2 as shadow_fixture
from test_bnf_sync_shadow_review_v2 import OWNER, EXP
import test_bnf_targeted_protection_v1 as protection_fixture
from test_bnf_owner_scope_v1 import A, B
from test_bnf_restore_v1 import Base as RestoreBase, remote_rows
from test_bnf_capital_close_v1 import settings as restore_settings
import bnf_decision_plan_v1 as plans


class CapitalAndRestore(unittest.TestCase):
    def test_confirmed_incomplete_settlement_does_not_credit_either_capital_basis(self):
        for settings in ({"paper_account":{"balance_rupees":10000, "as_of_ms":1}},
                         {"funds":{"available_rupees":10000, "as_of_ms":3}}):
            p={"status":"CLOSED", "close_confirmation":{"state":"CONFIRMED"},
               "reserved_capital_rupees":0, "close":{"mode":"OFFICIAL_SETTLEMENT",
               "costs_basis":"INCOMPLETE_UNVERIFIED:FEES", "net_rupees":900, "closed_ms":2}}
            cap=entry.capital_state(settings,[p],3)
            self.assertEqual(cap["status"],"SETTLEMENT_COSTS_UNRESOLVED")
            self.assertIsNone(cap["available_rupees"])
            self.assertIsNone(cap["free_rupees"])
            p["close"]["costs_basis"]="COMPLETE"
            cap=entry.capital_state(settings,[p],3)
            self.assertEqual(cap["status"],"OK")
            self.assertEqual(cap["available_rupees"],10900 if "paper_account" in settings else 10000)

    def test_malformed_admission_never_becomes_recommendation_only(self):
        with TemporaryDirectory() as root:
            rows=[{"decision_id":"test", "kind":"decision","payload":{}},
                  {"decision_id":"test","kind":"admission","payload":None}]
            result=json.loads(restore.apply_pages_json(root,json.dumps([json.dumps(rows)]),T0))
            self.assertEqual((result["status"], result["reason"]), ("REFUSED", "REMOTE_EVENT_MALFORMED"))
            self.assertEqual(result["refused"],{"test":"REMOTE_EVENT_MALFORMED"})
            self.assertEqual(result["recommendations"],[])
            self.assertTrue(restore.status(root,T0)["gating"])
            self.assertIsNotNone(restore.gate(root,{}))

    def test_repeat_conflict_is_durable(self):
        with TemporaryDirectory() as root:
            rows=[{"decision_id":"test","kind":"decision","payload":{"x":i}} for i in (1,2)]
            result=json.loads(restore.apply_pages_json(root,json.dumps([json.dumps(rows)]),T0))
            self.assertEqual((result["status"], result["reason"]), ("REFUSED", "EVENT_REPEAT_DIFFERS"))
            self.assertEqual(result["refused"],{"test":"REMOTE_EVENT_REPEAT_DIFFERS"})
            self.assertTrue(restore.status(root,T0)["gating"])
            self.assertEqual(restore.read_state(root)["status"],"FAILED")
            self.assertEqual(restore.read_state(root)["attempts"],1)
            self.assertIsNotNone(restore.gate(root,{"remote_restore_override":True}))

    def test_invalid_page_shapes_and_nonfinite_json_are_durably_refused(self):
        for raw in ('{}', 'null', json.dumps(['{"decision_id":"x"}']),
                    json.dumps(['[{"decision_id":"x","kind":"decision","payload":{"n":NaN}}]']),
                    json.dumps(['[{"decision_id":"x","kind":"decision","payload":{"n":1e999}}]'])):
            with TemporaryDirectory() as root:
                out=json.loads(restore.apply_pages_json(root,raw,T0))
                self.assertEqual(out["status"],"REFUSED")
                self.assertTrue(out["failure_recorded"])
                self.assertTrue(restore.status(root,T0)["gating"])
                self.assertEqual(restore.gate(root,{"remote_restore_override":True}),"REMOTE_RESTORE_INTEGRITY_UNPROVEN")

    def test_numeric_representation_of_duplicate_payload_not_silently_changed(self):
        with TemporaryDirectory() as root:
            rows=[{"decision_id":"test","kind":"decision","payload":{"x":i}} for i in (1,1.0)]
            result=json.loads(restore.apply_json(root,json.dumps(rows),T0))
            self.assertEqual((result["status"],result["reason"]),("REFUSED","EVENT_REPEAT_DIFFERS"))

    def test_exposure_conflicts_gate_and_benign_local_ahead_does_not(self):
        with TemporaryDirectory() as root:
            refs={"restored":[],"advanced":[],"already_present":[],"refused":{},"recommendations":[]}
            for action,expect in (("NONE_REPORTED_ONLY",True),("LOCAL_AHEAD_OUTBOX_DELIVERS",False)):
                result=dict(refs,conflicts=[{"action":action}])
                with patch.object(restore,"restore",return_value=result):
                    restore.apply_rows(root,[],T0)
                self.assertEqual(restore.status(root,T0)["gating"],expect)
                self.assertEqual(restore.gate(root,{}) is not None,expect)
                self.assertEqual(restore.gate(root,{"remote_restore_override":True}) is not None,expect)

    def test_corrupt_owner_binding_not_readopted(self):
        with TemporaryDirectory() as root:
            self.assertEqual(owner.bind(root,A,T0)["status"],"BOUND")
            f=Path(root,owner.BINDING)
            f.write_text("{")
            result=owner.bind(root,B,T0+1)
            self.assertEqual(result,{"status":"REFUSED","reason":"OWNER_BINDING_CORRUPT"})
            self.assertEqual(f.read_text(),"{")


class RestoreTransportIntegrity(RestoreBase):
    def test_conflicting_page_is_atomic_and_only_clean_read_recovers(self):
        self.cycle(T0,s=restore_settings())
        rows=remote_rows(self.root)
        self.assertTrue(rows)
        did=self.overview()[0]["plan_id"]
        # Corrupt a second independent identity on a subsequent page. The
        # previously valid plan must not be applied on an inconsistent read.
        bad=[{"decision_id":"bad","kind":"decision","payload":{"x":i}} for i in (1,2)]
        def apply(root, pages, at):
            return json.loads(restore.apply_pages_json(root,json.dumps([json.dumps(p) for p in pages]),at))
        with TemporaryDirectory() as fresh:
            out=apply(fresh,[rows+[bad[0]],[bad[1]]],T0+1)
            self.assertEqual(out["status"],"REFUSED")
            self.assertEqual(plans.plan_overview(entry.store_dir(fresh)),[])
            self.assertEqual(restore.read_state(fresh)["last_error"],"EVENT_REPEAT_DIFFERS")
            self.assertTrue(restore.status(fresh,T0+1)["gating"])
            self.assertIsNotNone(restore.gate(fresh,{"remote_restore_override":True}))
            due=restore.read_state(fresh)["next_attempt_ms"]
            self.assertFalse(restore.status(fresh,due-1)["needed"])
            self.assertTrue(restore.status(fresh,due)["needed"])
            good=apply(fresh,[rows,rows],due)
            self.assertEqual((good["status"],good["restored"]),("OK",[did]))
            self.assertIsNone(restore.gate(fresh,{}))
            before=plans.plan_overview(entry.store_dir(fresh))
            # Prior successful restore and populated cache cannot override
            # integrity failure, but the held position is preserved.
            out=apply(fresh,[rows,bad],due+1)
            self.assertEqual(out["status"],"REFUSED")
            self.assertEqual(plans.plan_overview(entry.store_dir(fresh)),before)
            self.assertEqual(restore.gate(fresh,{"remote_restore_override":True}),"REMOTE_RESTORE_INTEGRITY_UNPROVEN")
            restore.record_failure(fresh,"NETWORK",due+2)
            self.assertEqual(restore.gate(fresh,{}),"REMOTE_RESTORE_INTEGRITY_UNPROVEN")
            _,message=entry._restore_cause(restore.read_state(fresh))
            self.assertIn("Existing positions were preserved",message)
            self.assertNotIn("start fresh",message)
            self.assertEqual(apply(fresh,[rows],due+1000000)["status"],"OK")
            self.assertIsNone(restore.gate(fresh,{}))


class ProtectionFailures(protection_fixture.Protection):
    def test_missing_receipt_is_degraded_and_fresh_retry_recovers(self):
        self.cycle(T0)
        p=self.overview()[0]
        at=T0+75000
        ids=self.moved(at,{p["instrument_keys"][0]:600.})
        bad=self.tick(at,[])
        self.assertEqual(bad["status"],"MONITOR_FAILED_RETRY")
        self.assertEqual(self.overview()[0]["status"],"OPEN")
        good=self.tick(at+1,ids)
        self.assertEqual(good["status"],"MONITORED")
        self.assertEqual(self.overview()[0]["status"],"CLOSED")

    def test_per_plan_error_is_not_outer_success(self):
        self.cycle(T0)
        with patch.object(entry,"_manage_plan",return_value={"plan_id":self.overview()[0]["plan_id"],
                                                             "action":"MONITOR_ERROR","error":"fixture"}):
            self.assertEqual(self.tick(T0+75000,[])["status"],"MONITOR_FAILED_RETRY")


class ShadowFaults(shadow_fixture.ConnectedShadow):
    def test_clock_regression_refuses_seal(self):
        clocks=iter([T0+1100,T0+1150,T0-4000])
        doc=shadow.observe(self.root,self.p,EXP,self.envelope(),self.settings,OWNER,clock=lambda:next(clocks))
        self.assertEqual(doc["status"],"SHADOW_CLOCK_REGRESSED")
        self.assertEqual(doc["forecast_status"],"NOT_SEALED")
        self.assertFalse(list(Path(self.root,audit.DIR).glob("*.json.gz")))

    def test_fragmented_pairs_report_only_actual_repriced_grid(self):
        b=copy.deepcopy(self.batch)
        for key in ("NSE_FO|1026","NSE_FO|1034"):
            del b["data"][key]
        doc=self.observe(self.envelope(b))
        self.assertEqual(doc["metrics"]["supported_pairs"],29)
        self.assertEqual(doc["metrics"]["repriced_pairs"],3)

    def test_archive_busy_never_reports_sealed_forecast(self):
        with patch.object(audit,"record",return_value={"status":"AUDIT_BUSY","sha256":None}):
            doc=shadow.observe(self.root,self.p,EXP,self.envelope(),self.settings,OWNER,clock=lambda:T0+1200)
        self.assertEqual(doc["forecast_status"],"NOT_SEALED")
