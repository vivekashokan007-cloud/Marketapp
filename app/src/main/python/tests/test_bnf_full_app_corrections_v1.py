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
            self.assertEqual(result["refused"],{"test":"REMOTE_EVENT_MALFORMED"})
            self.assertEqual(result["recommendations"],[])
            self.assertTrue(restore.status(root,T0)["gating"])
            self.assertIsNotNone(restore.gate(root,{}))

    def test_repeat_conflict_is_durable(self):
        with TemporaryDirectory() as root:
            rows=[{"decision_id":"test","kind":"decision","payload":{"x":i}} for i in (1,2)]
            result=json.loads(restore.apply_pages_json(root,json.dumps([json.dumps(rows)]),T0))
            self.assertEqual(result["refused"],{"test":"REMOTE_EVENT_REPEAT_DIFFERS"})
            self.assertTrue(restore.status(root,T0)["gating"])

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
