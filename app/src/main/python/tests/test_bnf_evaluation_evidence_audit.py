import copy
import json
from pathlib import Path
import sys
import unittest
from test_bnf_raw_training_panel_v1 import row, body, decoded, OWNER, OTHER
sys.path.insert(0,str(Path(__file__).resolve().parents[5]/"tools"))
import bnf_evaluation_evidence_audit as audit
import evaluation_run_ledger as ledger
import ev_v12_calendar as cal
DAY="2026-12-18"
CUTOFF="2026-12-21T12:00:00Z"

def fixture(i=1, prev=None, state="pending", observed="16:00:00"):
    run=ledger.new_run(session_date=DAY)
    run["evidence_owner_id"]=OWNER
    run["stages"]["input_coverage"]["state"]=state
    ledger.refresh_completion_flags(run)
    text=json.dumps(run,separators=(",",":"))
    h,m,s=map(int,observed.split(":"))
    ms=int(cal.ist_dt(cal._d(DAY),h,m).timestamp()*1000)+s*1000
    doc=dict(schema=audit.SCHEMA,event="evaluation_run_checkpoint",owner_id=OWNER,session_date=DAY,
             run_id=run["run_id"],observed_ms=ms,run_text=text,
             run_sha256=audit.digest(text),previous_run_sha256=prev,manifest_text=ledger._stable_json(run["input_manifest"]))
    r=row(i,day=DAY,start=observed,receive=observed,seen="16:01:00")
    return body(dict(r,source="market_radar",endpoint=audit.ENDPOINT,first_seen_authority="SERVER_CLOCK_V1"),doc)

class EvaluationEvidence(unittest.TestCase):
    def check(self,*rows, cutoff=CUTOFF):
        return audit.audit(rows,owner=OWNER,cutoff=cutoff,expected_sessions=[DAY])
    def test_chain_and_explicit_unverified_outcomes(self):
        a=fixture(); b=fixture(2,decoded(a)["run_sha256"],"verified","16:00:01")
        result=self.check(b,a)
        self.assertEqual(result["expected_sessions"][DAY],"RECEIPTS_VERIFIED_OUTCOMES_UNVERIFIED")
        r=next(iter(result["runs"][DAY].values()))
        self.assertEqual(r["checkpoints"],2)
        self.assertFalse(r["outcome_rows_verified"])
        self.assertFalse(r["model_training_verified"])
    def test_missing_and_fork(self):
        a=fixture(); d=decoded(a)["run_sha256"]
        b=fixture(2,d,"verified","16:00:01")
        c=fixture(3,d,"failed","16:00:02")
        self.assertEqual(self.check()["expected_sessions"][DAY],"CHECKPOINT_MISSING")
        for rows in [(b,), (a,b,c)]:
            self.assertEqual(self.check(*rows)["expected_sessions"][DAY],"CHECKPOINT_LINEAGE_UNRESOLVED")
    def test_exact_replay_and_conflict(self):
        a=fixture(); b=body(fixture(2),decoded(a))
        self.assertEqual(next(iter(self.check(a,b)["runs"][DAY].values()))["checkpoints"],1)
        d=decoded(b); d["previous_run_sha256"]="1"*64
        self.assertIn("CHECKPOINT_CONFLICT",self.check(a,body(b,d))["rejected"])
    def test_clock_and_owner(self):
        a=fixture()
        for r, reason in [(dict(a,first_seen_authority=None),"SERVER_CLOCK_UNVERIFIED"),
                          (dict(a,original_sha256="0"*64),"HASH_MISMATCH")]:
            self.assertIn(reason,self.check(r)["rejected"])
        with self.assertRaises(audit.raw.Refused):
            self.check(dict(a,owner_id=OTHER))
        self.assertIn("NOT_KNOWN_AT_CUTOFF", self.check(a,cutoff="2026-12-18T10:29:00Z")["rejected"])
    def test_false_completion_and_wrong_body_owner(self):
        a=fixture(); d=decoded(a); run=json.loads(d["run_text"])
        run["labels_saved"]=True; d["run_text"]=json.dumps(run); d["run_sha256"]=audit.digest(d["run_text"])
        self.assertIn("RUN_COMPLETION_FLAG_MISMATCH",self.check(body(a,d))["rejected"])
        d=decoded(a);d["manifest_text"]='{"unexpected":1}'
        self.assertIn("INPUT_MANIFEST_HASH",self.check(body(a,d))["rejected"])
        d=decoded(a);d["owner_id"]=OTHER
        self.assertIn("CHECKPOINT_IDENTITY",self.check(body(a,d))["rejected"])
