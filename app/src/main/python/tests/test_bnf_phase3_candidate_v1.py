"""Phase 3 gated candidate through the installed Paper cycle, with explicitly synthetic artifacts/quotes."""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_bnf_paper_cycle_v1 import (settings, artifacts, SESSION, EXPIRY, T0, T1, MON_1000, STEP, BULL,
                                     synthetic_artifact, SYNTHETIC_BUDGETS, write_device_files, fixture_records,
                                     shifted_quote_records, entry, se, plans)
import bnf_memory_candidate_v1 as memory
import bnf_original_outlook_v1 as outlook
import bnf_market_state_v1 as market
import bnf_device_captures_v1 as device
import bnf_sync_outbox_v1 as outbox

BEAR=[(-r,iv) for r,iv in BULL]
FLAT=[(0.,0.)]*64

class Candidate(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=self.tmp.name
        self.env=patch.dict(os.environ,{"BNF_ALLOW_REVIEW_CANDIDATE":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.records=fixture_records()
        write_device_files(self.root,self.records)
        self.write_arts(BULL)

    def write_arts(self,draws,session=SESSION,meta=None):
        ars=artifacts()
        if draws!=BULL:
            ars={EXPIRY:{h:synthetic_artifact(se,draws,horizon=h,
                    **({"overnight_variance_share":.6465} if h!="60m" else {}))
                    for h in ars[EXPIRY]}}
        entry.write_artifacts(self.root,session,ars,provenance="SYNTHETIC_PHASE3",meta=meta)

    def setting(self,**kwargs):
        return settings(**dict({"forecast_candidate_review":True,"forecast_candidate_version":memory.VERSION},**kwargs))

    def cycle(self,t,**kwargs):
        return json.loads(entry.cycle_json(self.root,json.dumps(self.setting(**kwargs)),t))

    def poll(self,t=T0,**kwargs):
        return entry.poll(self.root,self.setting(**kwargs),t)

    def plan(self,did):
        return plans.get_plan(entry.store_dir(self.root),did)

    def move(self,t,points=0.,**kwargs):
        write_device_files(self.root,shifted_quote_records(self.records,T0,t,points=points,**kwargs))

    def test_prefer_call_and_rollback_blocks_candidate_admission_but_keeps_manual(self):
        r=self.cycle(T0,auto_admit_paper_entries=False)
        self.assertEqual(r["card"]["structure"],"LONG_CE")
        self.assertEqual(r["card"]["forecast_candidate"]["version"],memory.VERSION)
        p=entry.poll(self.root,self.setting(),T0)
        dec=plans.verify_decision(p["decision"])
        self.assertEqual(dec["entry_provenance"]["candidate_forecast"]["status"],"FALLBACK")
        self.assertEqual(dec["entry_provenance"]["candidate_forecast"]["archive_status"],"ARCHIVE_NOT_PINNED")
        rolled=json.loads(entry.admit_request_json(self.root,json.dumps(settings(auto_admit_paper_entries=False)),
            json.dumps({"decision_id":r["decision_id"],"legs_signature":r["card"]["legs_signature"]}),T0+1000))
        self.assertNotEqual(rolled["request"]["status"],"ADMITTED")
        self.assertEqual(plans.plan_overview(entry.store_dir(self.root)),[])
        # Same installed control is the rollback destination, no candidate provenance.
        c=entry.poll(self.root,settings(),T0+1000)
        self.assertNotIn("forecast_candidate",c["card"])
        self.assertEqual(c["card"]["action"],"ENTER")

    def test_bear_and_economic_wait(self):
        self.write_arts(BEAR)
        r=self.poll()
        self.assertEqual((r["card"]["action"],r["card"]["structure"]),("ENTER","LONG_PE"))
        self.write_arts(FLAT)
        r=self.poll()
        self.assertEqual(r["card"]["action"],"WAIT")
        self.assertGreater(r["card"]["candidates_evaluated"],0)

    def test_hedge_only_when_no_eligible_long(self):
        rows=self.poll()["candidates"]
        margins={r["candidate_id"]:{"required_margin_rupees":40000.,"as_of_ms":T0,"includes_debit":False}
                 for r in rows if r["kind"] in ("BULL_CALL","BEAR_PUT","BULL_PUT","BEAR_CALL")}
        r=self.poll(budgets=dict(SYNTHETIC_BUDGETS,max_worst_case_loss_rupees=12000.,
                                settings_source="SYNTHETIC_TEST_SETTINGS"),margin_evidence=margins)
        self.assertEqual(r["card"]["action"],"ENTER")
        self.assertIn(r["card"]["structure"],("BULL_CALL","BEAR_PUT","BULL_PUT","BEAR_CALL"))
        self.assertFalse(any(x["eligible"] and x["kind"] in ("LONG_CE","LONG_PE") for x in r["candidates"]))

    def test_unknown_funds_and_future_artifact_and_missing_quote(self):
        self.assertEqual(self.poll(paper_account={})["card"]["action"],"WAIT")
        self.write_arts(BULL,meta={"installed_ms":T0+10_000})
        r=self.poll()
        self.assertEqual(r["card"]["action"],"WAIT")
        self.assertIn("ARTIFACT_NOT_YET_INSTALLED",str(r["card"]["missing_inputs"]))
        self.write_arts(BULL)
        self.assertEqual(self.poll(T0+STEP)["card"]["action"],"WAIT")

    def test_admit_hold_then_target_and_duplicate_and_original_outlook(self):
        r=self.cycle(T0)
        self.assertEqual(r["card"]["admission"]["status"],"ADMITTED")
        did=r["decision_id"]
        p=self.plan(did)
        original=plans._ec(p)["initial_outlook_ms"]
        self.assertTrue(self.cycle(T0)["replayed"])
        self.move(T0+STEP)
        a=self.cycle(T0+STEP)["actions"][0]
        self.assertEqual(a["action"],"HOLD")
        self.assertEqual(a["outlook_evidence"]["initial_outlook_ms"],original)
        self.assertEqual(a["continuation_refusal"],"NO_SUPPORTED_MATCHING_OUTLOOK")
        self.move(T0+2*STEP,points=400)
        a=self.cycle(T0+2*STEP)["actions"][0]
        self.assertEqual((a["action"],a["trigger"],a["close"]["status"]),("EXIT","EXIT_TARGET","CLOSED"))
        self.assertTrue(self.cycle(T0+2*STEP)["replayed"])
        p=self.plan(did)
        self.assertEqual(plans._ec(p)["initial_outlook_ms"],original)
        self.assertGreater(p["close"]["net_rupees"],0)
        records=device.read_records(self.root,original,quote_window_ms=original-T0+60000)["records"]
        caps=[market.normalize_capture(x["meta"],x["body"]) for x in records]
        self.assertEqual(outlook.replay(p,caps,original)["sampled_first_barrier"]["barrier"],"EXIT_TARGET")
        # Creation of hypothetical data is never a second position or booked profit.
        self.assertEqual(len([x for x in plans.plan_overview(entry.store_dir(self.root)) if x["close"]]),1)
        before=entry.capital_state(self.setting(paper_account={"balance_rupees":2_000_000.,"as_of_ms":T0-1}),
                    plans.plan_overview(entry.store_dir(self.root)),T0+2*STEP)
        self.assertGreater(before["reserved_rupees"],0)
        entry.record_close_confirmation_json(self.root,did,"CONFIRMED","SYNTHETIC_TEST_SERVER",T0+2*STEP+1)
        after=entry.capital_state(self.setting(paper_account={"balance_rupees":2_000_000.,"as_of_ms":T0-1}),
                    plans.plan_overview(entry.store_dir(self.root)),T0+2*STEP+1)
        self.assertEqual(after["reserved_rupees"],0)
        self.assertAlmostEqual(after["free_rupees"],2_000_000.+p["close"]["net_rupees"])
        rows,_=entry.review_outcomes(self.root,SESSION)
        self.assertEqual(len(rows),1)
        self.assertAlmostEqual(rows[0]["net_pnl"],p["close"]["net_rupees"])
        self.assertAlmostEqual(rows[0]["fees"],plans._ec(p)["entry_fee_rupees"]+p["close"]["exit_fee_rupees"])
        # Exercise the exact serialized event contract used by the real server readback.
        # This is a local transport round trip, not a real database test.
        queued=outbox.pending(self.root)["rows"]
        journal=[dict(decision_id=x["decision_id"],kind=x["kind"],payload=json.loads(x["body_json"]))
                 for x in queued if x["decision_id"]==did]
        with tempfile.TemporaryDirectory() as restored:
            res=entry.restore.apply_rows(restored,journal,T0+2*STEP+1)
            self.assertFalse(res["conflicts"])
            q=plans.get_plan(entry.store_dir(restored),did)
            self.assertEqual(q["decision"],p["decision"])
            self.assertEqual(q["admission"],p["admission"])
            self.assertEqual(q["close"],p["close"])
            self.assertEqual(entry.review_outcomes(restored,SESSION)[0],rows)

    def test_rollback_open_candidate_still_hard_stop(self):
        r=self.cycle(T0)
        did=r["decision_id"]
        self.move(T0+STEP,points=-100.)
        a=self.cycle(T0+STEP,forecast_candidate_version="CONTROL")["actions"][0]
        self.assertEqual(a["trigger"],"EXIT_STOP")
        self.assertEqual(a["continuation_refusal"],"CANDIDATE_ROLLED_BACK_HARD_EXITS_ACTIVE")
        self.assertEqual(self.plan(did)["status"],"CLOSED")

    def test_targeted_protection_does_not_act_as_a_new_forecast_at_original_endpoint(self):
        did=self.cycle(T0)["decision_id"]
        original=plans._ec(self.plan(did))["initial_outlook_ms"]
        before=set(os.listdir(os.path.join(self.root,device.DIRECTORY)))
        self.move(original)
        ids=[n[:-5] for n in set(os.listdir(os.path.join(self.root,device.DIRECTORY)))-before if n.endswith(".json")]
        self.write_arts(BULL,meta={"installed_ms":original+1000})
        raw=json.loads(entry.position_monitor_json(self.root,json.dumps(self.setting()),original,json.dumps(ids),"null"))
        self.assertEqual(raw["actions"][0]["action"],"HOLD")
        self.assertEqual(raw["actions"][0]["outlook_evidence"]["extension_policy"],"TARGETED_PROTECTION_ONLY")
        self.assertEqual(self.plan(did)["status"],"OPEN")
        # The five-minute full authority, unlike the fast tick, receives real continuation inputs.
        a=self.cycle(original+1)["actions"][0]
        self.assertEqual(a["trigger"],"EXIT_FORECAST_DECAY")

    def test_no_unsupported_horizon_extension_at_endpoint_and_replay(self):
        r=self.cycle(T0)
        did=r["decision_id"]
        original=plans._ec(self.plan(did))["initial_outlook_ms"]
        # Fresh exact book at original end but no artifact available for incremental extension.
        self.move(original)
        self.write_arts(BULL,meta={"installed_ms":original+1000})
        a=self.cycle(original)["actions"][0]
        self.assertEqual(a["trigger"],"EXIT_FORECAST_DECAY")
        self.assertEqual(a["outlook_evidence"]["extension_policy"],"NO_SUPPORTED_INCREMENTAL_EXTENSION")
        self.assertEqual(self.plan(did)["status"],"CLOSED")

    def test_extension_survives_restart_and_original_is_immutable(self):
        import subprocess, sys
        self.cycle(T0)
        did=plans.plan_overview(entry.store_dir(self.root))[0]["plan_id"]
        original=plans._ec(self.plan(did))["initial_outlook_ms"]
        a=self.cycle(T1)["actions"][0]
        self.assertEqual(a["outlook_evidence"]["extension_policy"],"SUPPORTED_INCREMENTAL_EXTENSION")
        active=a["outlook_evidence"]["active_outlook_ms"]
        self.assertGreater(active,original)
        self.write_arts(BULL,session="2026-12-07")
        self.move(MON_1000)
        code=("import bnf_paper_entry_v1 as e; print(e.cycle_json(%r,%r,%d))" %
              (self.root,json.dumps(self.setting()),MON_1000))
        proc=subprocess.run([sys.executable,"-c",code],capture_output=True,text=True,timeout=120)
        self.assertEqual(proc.returncode,0,proc.stderr)
        a=json.loads(proc.stdout.strip().splitlines()[-1])["actions"][0]
        self.assertEqual(a["action"],"HOLD")
        self.assertEqual(a["plan_id"],did)
        self.assertEqual(a["outlook_evidence"]["initial_outlook_ms"],original)
        self.assertEqual(a["outlook_evidence"]["active_outlook_ms"],active)
        self.assertEqual(plans._ec(self.plan(did))["initial_outlook_ms"],original)
        report=json.loads(entry.review_outcomes_json(self.root,SESSION))
        self.assertEqual(report["original_outlooks"][0]["plan_id"],did)
        self.assertEqual(report["original_outlooks"][0]["basis"],"SAMPLED_COUNTERFACTUAL_NOT_REALIZED_PNL")
        self.assertIsNone(report["rows"][0]["net_pnl"])

    def test_manual_close_is_independent_of_forecast_availability(self):
        r=self.cycle(T0)
        did=r["decision_id"]
        self.move(T0+STEP)
        self.write_arts(BULL,meta={"installed_ms":T0+STEP+1000})
        closed=json.loads(entry.request_close_json(self.root,json.dumps(self.setting()),did,T0+STEP))
        self.assertEqual(closed["request"]["status"],"CLOSED")
        self.assertEqual(self.plan(did)["close"]["trigger"],"EXIT_MANUAL")

    def test_gap_missing_leg_keeps_exit_pending_until_real_fresh_book(self):
        rows=self.poll()["candidates"]
        margins={r["candidate_id"]:{"required_margin_rupees":40000.,"as_of_ms":T0,"includes_debit":False}
                 for r in rows if r["kind"] in ("BULL_CALL","BEAR_PUT","BULL_PUT","BEAR_CALL")}
        extra=dict(budgets=dict(SYNTHETIC_BUDGETS,max_worst_case_loss_rupees=12000.,
                                 settings_source="SYNTHETIC_TEST_SETTINGS"),margin_evidence=margins)
        r=self.cycle(T0,**extra)
        p=self.plan(r["decision_id"])
        ec=plans._ec(p)
        self.assertEqual(len(ec["legs"]),2)
        key=ec["legs"][0]["instrument_key"]
        self.move(T0+STEP,drop_keys=[key])
        result=json.loads(entry.request_close_json(self.root,json.dumps(self.setting(**extra)),p["plan_id"],T0+STEP))
        self.assertNotEqual(result["request"]["status"],"CLOSED")
        self.assertIsNone(self.plan(p["plan_id"]).get("close"))
        self.move(T0+2*STEP)
        result=self.cycle(T0+2*STEP,**extra)
        self.assertEqual(self.plan(p["plan_id"])["status"],"CLOSED")
        self.assertEqual(self.plan(p["plan_id"])["close"]["trigger"],"EXIT_MANUAL")

    def test_archive_tamper_and_prior_only(self):
        r=self.records[0]
        raw=json.dumps(r["body"]).encode()
        row=dict(r["meta"],b=base64.b64encode(gzip.compress(raw)).decode(),
                 original_sha256=hashlib.sha256(raw).hexdigest())
        path=Path(self.root)/memory.FILE
        doc=dict(schema=memory.SCHEMA,model_version=memory.VERSION,session=SESSION,available_ms=T0,
                 history_start="2026-12-01",captures=[row],weights=[])
        path.write_text(json.dumps(doc))
        h=hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(memory.archive(self.root,T0,"x")[3],"ARCHIVE_UNAVAILABLE:ARCHIVE_HASH_MISMATCH")
        self.assertIn("ARCHIVE_MUST_CONTAIN_PRIOR_SESSIONS",memory.archive(self.root,T0,h)[3])
        self.assertIn("ARCHIVE_NOT_AVAILABLE_AT_CUTOFF",memory.archive(self.root,T0-1,h)[3])

    def test_process_and_request_activation_both_required(self):
        with patch.dict(os.environ,{"BNF_ALLOW_REVIEW_CANDIDATE":"0"}):
            self.assertNotIn("forecast_candidate",self.poll()["card"])
        self.assertNotIn("forecast_candidate",self.poll(forecast_candidate_review=False)["card"])

if __name__=="__main__": unittest.main()
