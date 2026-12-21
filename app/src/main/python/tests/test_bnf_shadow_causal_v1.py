"""Synthetic engineering fixtures only; not a historical strategy evaluation."""
import copy
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import bnf_shadow_causal_v1 as causal
import bnf_shadow_labels_v1 as labels
import bnf_candidate_audit_v2 as audit
import test_bnf_sync_shadow_review_v2 as fixture
from test_bnf_sync_shadow_review_v2 import OWNER, EXP


class CausalSealsTest(unittest.TestCase):
    def setUp(self):
        self.fixture=fixture.ConnectedShadow("test_end_to_end_from_disk_receipt_to_sealed_forecast_and_raw_evidence")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.observe()
        self.path=next(Path(self.fixture.root,audit.DIR).glob("*.json.gz"))
        self.origin=labels.read_seal(self.path,OWNER)
        self.t=self.origin["forecast"]["target_ms"]
        self.target=copy.deepcopy(self.origin)
        self.target.update(seal_sha256="a"*64,issued_ms=self.t+200,cutoff_ms=self.t+200)
        self.target["capture"].update(request_started_ms=self.t-100,receipt_ms=self.t+100)
        self.target["surface"]["cutoff_ms"]=self.t+100
        self.mature=labels.mature(self.origin,[self.target],asof_ms=self.t+60000)

    def test_exact_labels_and_unsupported_denominator(self):
        self.assertEqual(self.mature["expected_pairs"],31)
        self.assertEqual(self.mature["matched_pairs"],31)
        self.assertEqual(self.mature["label_known_ms"],self.t+60000)
        origin=copy.deepcopy(self.origin)
        scenario=origin["forecast"]["repricing"]["scenarios"][0]
        for k in ("strikes","ce","pe"):
            scenario[k].pop()
        result=labels.mature(origin,[self.target],asof_ms=self.t+60000)
        self.assertEqual(result["expected_pairs"],31)
        self.assertEqual(result["matched_pairs"],30)
        self.assertEqual(result["labels"][-1]["status"],"ORIGIN_FORECAST_UNAVAILABLE")
        scenario["strikes"][0]=scenario["strikes"][1]
        self.assertEqual(labels.mature(origin,[self.target],asof_ms=self.t+60000)["status"],
                         "ORIGIN_FORECAST_INVALID")

    def test_target_ambiguity_and_future_issuance_refused(self):
        dupe=copy.deepcopy(self.target)
        rows=dupe["surface"]["expiries"][EXP]["rows"]
        rows[0]=copy.deepcopy(rows[1])
        self.assertEqual(labels.mature(self.origin,[dupe],asof_ms=self.t+60000)["matched_pairs"],0)
        late=copy.deepcopy(self.target)
        late.update(issued_ms=self.t+61000,cutoff_ms=self.t+61000)
        self.assertEqual(labels.mature(self.origin,[late],asof_ms=self.t+60000)["matched_pairs"],0)
        self.assertEqual(labels.mature(self.origin,[late,self.target],asof_ms=self.t+62000)["target_sha256"],
                         self.target["seal_sha256"])

    def test_raw_payload_hash_rechecked_even_if_outer_seal_valid(self):
        d=copy.deepcopy(self.origin)
        d["capture"]["sha256"]="0"*64
        d.pop("seal_sha256")
        packed=gzip.compress(json.dumps(d).encode())
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp,f'{d["issued_ms"]}_{hashlib.sha256(packed).hexdigest()}.json.gz')
            p.write_bytes(packed)
            with self.assertRaisesRegex(ValueError,"SEAL_CAPTURE_HASH"):
                labels.read_seal(p,OWNER)

    def rows(self,n):
        observation=causal.training_observation(self.origin,self.target,self.mature)
        self.assertIsNotNone(observation)
        out=[]
        for i in range(1,n+1):
            r=copy.deepcopy(observation)
            shift=i*86400000
            r["origin_ms"]-=shift
            r["known_ms"]-=shift
            r.update(day=causal._day(r["origin_ms"]),origin_sha256=f"{i:064x}",
                     target_sha256=f"{i+100:064x}",standardized_return=(i%3-1)*0.0001,
                     iv_log_change=(i%3-1)*0.001)
            out.append(r)
        return out

    def test_minimum_independent_dates_and_future_rows(self):
        rows=self.rows(14)
        same_day=dict(rows[0],origin_sha256="b"*64)
        future=dict(rows[0],known_ms=self.origin["issued_ms"],origin_sha256="c"*64)
        wrong_expiry=dict(rows[0],expiry="2027-01-26",origin_sha256="d"*64)
        model=causal.model_for(self.origin,rows+[same_day,future,wrong_expiry])
        self.assertEqual(model["status"],"INSUFFICIENT_PRIOR_DATES")
        self.assertEqual(model["training_dates"],14)
        self.assertEqual(model["training_rows"],15)
        # Future label on a previously missing date cannot make the gate pass.
        r=self.rows(15)[-1]
        self.assertEqual(causal.model_for(self.origin,rows+[dict(r,known_ms=self.origin["issued_ms"]+1)])["training_dates"],14)
        self.assertEqual(causal.project(self.origin,model)["scenarios"],[])

    def test_joint_date_weighting_repricing_and_paired_scoring(self):
        rows=self.rows(15)
        extra=dict(rows[0],origin_sha256="b"*64)
        m=causal.model_for(self.origin,rows+[extra])
        self.assertEqual(m["status"],"FIT_RESEARCH_ONLY")
        self.assertEqual(m["training_dates"],15)
        self.assertEqual(m["training_rows"],16)
        self.assertAlmostEqual(sum(x["weight"] for x in m["draws"]),1)
        self.assertEqual(m,causal.model_for(self.origin,list(reversed(rows+[extra]))))
        # Duplicate origin cannot count twice; conflicting row fails closed.
        self.assertEqual(m,causal.model_for(self.origin,rows+[extra,extra]))
        self.assertEqual(causal.model_for(self.origin,rows+[dict(rows[0],iv_log_change=.5)])["status"],
                         "TRAINING_IDENTITY_CONFLICT")
        p=causal.project(self.origin,m)
        self.assertEqual(p["status"],"RESEARCH_ONLY")
        result=causal.score(self.mature,p)
        self.assertEqual(result["expected_pairs"],31)
        self.assertGreater(result["common_scored"],0)
        self.assertLessEqual(result["common_scored"],31)
        for row in result["rows"]:
            if row["status"]=="PAIRED_SCORED":
                for side in row["sides"].values():
                    self.assertLessEqual(side["lo"],side["median"])
                    self.assertLessEqual(side["median"],side["hi"])
                    self.assertGreaterEqual(side["challenger_winkler"],0)
        wrong=copy.deepcopy(self.origin); wrong["seal_sha256"]="f"*64
        self.assertEqual(causal.project(wrong,m)["status"],"ORIGIN_FORECAST_INVALID")
