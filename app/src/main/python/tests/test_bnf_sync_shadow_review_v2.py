import base64, copy, gzip, hashlib, json, tempfile, unittest
from pathlib import Path
from urllib.parse import urlencode
import bnf_device_captures_v1 as device
import bnf_sync_shadow_review_v2 as sync
import bnf_candidate_audit_v2 as audit
import bnf_owner_scope_v1 as scope
import bnf_market_state_v1 as market
from test_bnf_origin_smile_review_v2 import synthetic, T0, EXP, RATE
import bnf_device_fixture as fixture

OWNER="12345678-1111-2222-3333-123456789abc"

class ConnectedShadow(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=self.tmp.name
        scope.bind(self.root,OWNER,T0-1000)
        self.c=synthetic()
        self.c[0]["body"]["day"]=market.ms_to_ist(T0).date().isoformat()
        self.c[3]["body"]["data"][market.INDEX_KEY]={"instrument_token":market.INDEX_KEY,"last_price":64500}
        records=[]
        for c in self.c:
            ep=c["endpoint"]
            url=("marketradar://capture/instrument-master" if ep=="/instrument-master" else "https://api.upstox.com"+ep)
            records.append({"meta":{"capture_id":c["capture_id"],"endpoint":ep,"url":url,
                        "request_started_at":device._db_ts(c["request_started_ms"]),"response_received_at":device._db_ts(c["receipt_ms"])},
                        "body":dict(c["body"],status="success")})
        fixture.write_device_files(self.root,records)
        self.receipt=json.dumps({"status":"READY","ids":["listing","options","context"],"started_ms":T0-1000})
        self.p=sync.prepare(self.root,self.receipt,T0,OWNER,"master")
        self.assertEqual(self.p["status"],"READY")
        self.assertEqual(self.p["plans"][EXP]["status"],"REQUEST_PLAN_ONLY")
        batch=copy.deepcopy(self.c[2]["body"]); batch["status"]="success"
        batch["data"].update({k:v for k,v in self.c[3]["body"]["data"].items() if k!=market.INDEX_KEY})
        for q in batch["data"].values(): q["timestamp"]=market.ms_to_ist(T0+900).isoformat()
        self.batch=batch
        self.settings={"rate":RATE,"rate_provenance":"SYNTHETIC_TEST_RATE","rate_known_ms":T0-1}
    def envelope(self,batch=None):
        raw=json.dumps(self.batch if batch is None else batch).encode()
        return {"status":"HTTP_RESPONSE","capture_id":"test-sync","url":"https://api.upstox.com/v3/market-quote/quotes?"+
            urlencode({"instrument_key":",".join(self.p["plans"][EXP]["instrument_keys"])}),
            "request_started_ms":T0+100,"receipt_ms":T0+1000,"http_status":200,"body_bytes":len(raw),
            "sha256":hashlib.sha256(raw).hexdigest(),"body_b64":base64.b64encode(raw).decode()}
    def observe(self,env=None,settings=None,clock=T0+1200,prepared=None):
        result=sync.observe(self.root,prepared or self.p,EXP,env or self.envelope(),
                            self.settings if settings is None else settings,OWNER,clock=lambda:clock)
        self.assertEqual(result["status"],"LOCAL_REVIEW_ONLY_NOT_CLOUD_ACKNOWLEDGED")
        p=next(Path(self.root,audit.DIR).glob("*_"+result["sha256"]+".json.gz"))
        self.assertEqual(result["seal_filename"],p.name)
        return json.loads(gzip.decompress(p.read_bytes()))
    def test_exact_reference_pointer_does_not_scan_session_archive(self):
        from unittest.mock import patch
        import builtins
        root=Path(self.root,device.DIRECTORY)
        for i in range(2000):
            (root/('zz-newer%05d.json' % i)).write_text('{}')
            (root/('!older%05d.json' % i)).write_text('{}')
        real_open=builtins.open
        opened=[]
        def counted(*args,**kwargs):
            opened.append(str(args[0]))
            return real_open(*args,**kwargs)
        with patch('builtins.open',side_effect=counted):
            actual=sync.prepare(self.root,self.receipt,T0,OWNER,"master")
        self.assertEqual(actual,self.p)
        metadata=[Path(path).name for path in opened if Path(path).parent==root and path.endswith('.json')]
        self.assertEqual(sorted(metadata),['context.json','listing.json','master.json','options.json'])

    def test_missing_reference_id_refuses_without_fallback(self):
        for ref,reason in [("", "REFERENCE_CAPTURE_ID_UNAVAILABLE"),
                           ("missing", "REFERENCE_CAPTURE_UNVERIFIED"),
                           ("context", "REFERENCE_CAPTURE_ID_UNAVAILABLE")]:
            planned=sync.prepare(self.root,self.receipt,T0,OWNER,ref)
            self.assertEqual(planned["status"],reason)
            self.assertEqual(planned["plans"],{})

    def test_bad_or_future_reference_metadata_refuses_without_fallback(self):
        path=Path(self.root,device.DIRECTORY,'master.json')
        original=json.loads(path.read_text())
        for patch in [{"body_sha256":"0"*64},{"request_completed_ms":T0+1}]:
            path.write_text(json.dumps(dict(original,**patch)))
            planned=sync.prepare(self.root,self.receipt,T0,OWNER,"master")
            self.assertEqual(planned["status"],"REFERENCE_CAPTURE_UNVERIFIED")
            self.assertEqual(planned["plans"],{})

    def test_end_to_end_from_disk_receipt_to_sealed_forecast_and_raw_evidence(self):
        doc=self.observe()
        self.assertEqual(doc["owner_id"],OWNER)
        self.assertEqual(doc["surface"]["expiries"][EXP]["n_supported"],31)
        f=doc["forecast"]
        self.assertEqual(f["status"],"RESEARCH_ONLY")
        self.assertEqual(f["target_ms"],T0+1000+30*60*1000)
        self.assertEqual(f["model"],"UNCHANGED_FORWARD_FROZEN_IV_BASELINE")
        self.assertEqual(f["challenger_status"],"NO_APPROVED_CAUSAL_FITTED_MODEL")
        self.assertEqual(len(f["repricing"]["scenarios"][0]["ce"]),31)
        self.assertEqual(doc["metrics"]["requested_pairs"],31)
        self.assertEqual(doc["metrics"]["supported_pairs"],31)
        self.assertEqual(doc["metrics"]["max_feed_clock_skew_ms"],0)
        self.assertEqual(doc["metrics"]["request_elapsed_ms"],900)
        self.assertEqual(hashlib.sha256(base64.b64decode(doc["capture"]["body_b64"])).hexdigest(),doc["capture"]["sha256"])
        # Supplemental data cannot become a production quote, cache, or decision.
        self.assertFalse(Path(self.root,device.DIRECTORY,"test-sync.json").exists())
        self.assertEqual(len(device.read_records(self.root,T0+1200)["records"]),4)

    def test_actual_measured_positive_clock_skew_replayed_in_synthetic_full_pipeline(self):
        # Same signed native/broker timing as the verified 12:15 capture.
        # Prices and contracts are synthetic: no private broker payload in tests.
        ref=copy.deepcopy(self.c[3])
        ref["request_started_ms"]=T0-99
        ref["receipt_ms"]=T0-8
        ref["body"]["data"]["NSE_FO|9000"]["timestamp"]=market.ms_to_ist(T0+76).isoformat()
        fixture.write_device_files(self.root,[{
            "meta":{"capture_id":"context","endpoint":ref["endpoint"],
                    "url":"https://api.upstox.com"+ref["endpoint"],
                    "request_started_at":device._db_ts(ref["request_started_ms"]),
                    "response_received_at":device._db_ts(ref["receipt_ms"])},
            "body":dict(ref["body"],status="success")}])
        self.p=sync.prepare(self.root,self.receipt,T0,OWNER,"master")
        plan=self.p["plans"][EXP]
        self.assertEqual(plan["status"],"REQUEST_PLAN_ONLY")
        self.assertEqual(plan["anchor_feed_minus_receipt_ms"],84)
        self.assertEqual(plan["anchor_times"]["feed_server_ts_ms"],T0+76)
        for q in self.batch["data"].values():
            q["timestamp"]=market.ms_to_ist(T0+1084).isoformat()
        d=self.observe()
        e=d["surface"]["expiries"][EXP]
        self.assertEqual(d["surface"]["clock_policy"],"RECEIPT_CAUSAL_BROKER_GENERATION_BOUNDED_V1")
        self.assertEqual(e["n_supported"],31)
        self.assertEqual(d["forecast"]["status"],"RESEARCH_ONLY")
        self.assertEqual(d["metrics"]["max_feed_minus_receipt_ms"],84)
        self.assertEqual(d["metrics"]["min_feed_minus_receipt_ms"],84)
        self.assertEqual(d["metrics"]["max_feed_clock_skew_ms"],0)

    def test_excessive_broker_clock_lead_cannot_issue_forecast(self):
        for q in self.batch["data"].values():
            q["timestamp"]=market.ms_to_ist(T0+6001).isoformat()
        d=self.observe()
        self.assertEqual(d["forecast"]["status"],"SURFACE_REFUSED")
        self.assertEqual(d["surface"]["expiries"][EXP]["status"],"SNAPSHOT_TIME_ORDER_INVALID")

    def test_native_permit_preempts_prepare_before_disk_reads(self):
        from unittest.mock import patch
        class Revoked:
            def shouldContinue(self): return False
        with patch.object(device,"read_records",side_effect=AssertionError("must not read")):
            result=json.loads(sync.prepare_json(self.root,self.receipt,T0,OWNER,"master",Revoked()))
        self.assertEqual(result["status"],"SHADOW_PREEMPTED")
        self.assertEqual(result["plans"],{})

    def test_revocation_mid_surface_does_not_write_a_partial_forecast(self):
        class Preemptible:
            def __init__(self): self.count=0
            def shouldContinue(self):
                self.count+=1
                return self.count<20
        result=json.loads(sync.observe_json(self.root,json.dumps(self.p),EXP,json.dumps(self.envelope()),
                          json.dumps(self.settings),OWNER,Preemptible()))
        # Use replay clock for the direct path to exercise the same checkpoint
        # independently of the test host's wall clock.
        count=[0]
        def checkpoint(stage):
            if stage=="surface_strike":
                count[0]+=1
                if count[0]==3: raise sync.ShadowWorkStopped("SHADOW_PREEMPTED:"+stage)
        with self.assertRaises(sync.ShadowWorkStopped):
            sync.observe(self.root,self.p,EXP,self.envelope(),self.settings,OWNER,
                         clock=lambda:T0+1200,check=checkpoint)
        self.assertEqual(count[0],3)
        self.assertEqual(result["status"],"SHADOW_PREEMPTED")
        self.assertFalse(list(Path(self.root,audit.DIR).glob("*.json.gz")))

    def test_shadow_yields_to_existing_audit_writer(self):
        import fcntl
        directory=Path(self.root,audit.DIR);directory.mkdir()
        with (directory/".lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            result=sync.observe(self.root,self.p,EXP,self.envelope(),self.settings,OWNER,clock=lambda:T0+1200)
        self.assertEqual(result["status"],"AUDIT_BUSY")
        self.assertFalse(list(directory.glob("*.json.gz")))

    def test_revocation_before_audit_commit_leaves_no_partial_record(self):
        def checkpoint(stage):
            if stage=="audit_commit": raise sync.ShadowWorkStopped("SHADOW_PREEMPTED:"+stage)
        with self.assertRaises(sync.ShadowWorkStopped):
            sync.observe(self.root,self.p,EXP,self.envelope(),self.settings,OWNER,
                         clock=lambda:T0+1200,check=checkpoint)
        self.assertFalse(list(Path(self.root,audit.DIR).glob("*.json.gz")))
        self.assertFalse(list(Path(self.root,audit.DIR).glob("*.tmp")))
    def test_queue_reserves_capacity_for_incumbent_audit(self):
        directory=Path(self.root,audit.DIR); directory.mkdir()
        p=directory/"reserved.json.gz"
        with p.open("wb") as fp: fp.truncate(sync.SHADOW_TOTAL_CAP)
        planned=sync.prepare(self.root,self.receipt,T0,OWNER,"master")
        self.assertEqual(planned["status"],"SHADOW_CAPACITY_RESERVED_FOR_PAPER_AUDIT")
        self.assertEqual(planned["plans"],{})
        self.assertTrue(p.exists())
    def test_throttled_capture_is_archived_without_model(self):
        env={"status":"BROKER_HTTP_ERROR","http_status":429,
             "request_started_ms":T0+100,"receipt_ms":T0+1000}
        d=self.observe(env)
        self.assertEqual(d["surface"]["status"],"BROKER_HTTP_ERROR")
        self.assertEqual(d["forecast"]["status"],"NOT_ISSUED")
        self.assertEqual(d["metrics"]["http_status"],429)
    def test_corrupt_raw_refused(self):
        env=self.envelope(); env["sha256"]="0"*64
        self.assertEqual(self.observe(env)["surface"]["reason"],"BATCH_HASH_OR_SIZE_MISMATCH")
    def test_changed_origin_reference_refused(self):
        d=Path(self.root,device.DIRECTORY,"context.json")
        m=json.loads(d.read_text());m["body_sha256"]="0"*64;d.write_text(json.dumps(m))
        self.assertEqual(self.observe()["surface"]["reason"],"ORIGIN_REFERENCE_HASH_MISMATCH")
    def test_no_rate_timestamp_refuses_and_retains_capture(self):
        d=self.observe(settings={"rate":RATE,"rate_provenance":"test","updated_ms":T0-1})
        self.assertEqual(d["surface"]["status"],"DATED_RATE_UNAVAILABLE")
        self.assertEqual(d["forecast"]["status"],"NOT_ISSUED")
    def test_late_issuance_is_not_forecast(self):
        d=self.observe(clock=T0+31*60*1000)
        self.assertEqual(d["forecast"]["status"],"FORECAST_CLOCK_INVALID")
    def test_wrong_owner_refuses(self):
        with self.assertRaises(ValueError):
            sync.observe(self.root,self.p,EXP,self.envelope(),self.settings,"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",clock=lambda:T0+1200)
        self.assertFalse(Path(self.root,audit.DIR).exists())
    def test_ambiguous_missing_quotes_no_gap_fill(self):
        b=copy.deepcopy(self.batch); del b["data"]["NSE_FO|1030"]
        d=self.observe(self.envelope(b))
        self.assertEqual(d["surface"]["expiries"][EXP]["n_supported"],30)
        self.assertEqual(d["forecast"]["status"],"SURFACE_REFUSED")
    def test_plan_age_invalid(self):
        env=self.envelope();env["receipt_ms"]=T0+31_000
        d=self.observe(env,clock=T0+31_100)
        self.assertEqual(d["surface"]["reason"],"BATCH_CLOCK_INVALID")
    def test_real_fixture_existing_clock_skew_not_repaired(self):
        # Existing actual redacted fixture has separate futures and option batches.
        other=tempfile.TemporaryDirectory();self.addCleanup(other.cleanup)
        fixture.write_device_files(other.name)
        scope.bind(other.name,OWNER,T0-1000)
        # Missing receipt must not fetch a previous batch or invent READY.
        p=sync.prepare(other.name,json.dumps({"status":"CAPTURE_FAILED","ids":[]}),T0,OWNER,"")
        self.assertEqual(p["status"],"CAPTURE_FAILED")
        self.assertEqual(p["plans"],{})

class RepricingParity(unittest.TestCase):
    def test_phone_standard_library_matches_independent_interpolation_and_parity(self):
        from math import exp, log, sqrt, isclose
        from statistics import NormalDist
        import bnf_forward_research_v2 as research

        strikes=[float(k) for k in range(63000,66001,100)]
        # Smooth origin curve; mild slope keeps vertical and convexity conditions feasible.
        iv=[.18+(.000001*(k-64500)) for k in strikes]
        draws=[{"return":.002,"iv_log_change":.01,"weight":.5},
               {"return":-.002,"iv_log_change":-.01,"weight":.5}]
        f0=64500.; tau=.04; df=.998
        targets=strikes[3:-3]
        result=research.reprice_joint(f0,strikes,iv,tau_trading=tau,discount=df,draws=draws,forecast_strikes=targets)
        self.assertEqual(result["status"],"RESEARCH_ONLY")
        self.assertEqual(result["requested_strikes"],targets)
        self.assertEqual(result["unsupported_strikes"],[])
        self.assertEqual(len(result["scenarios"]),len(draws))
        cdf=NormalDist().cdf
        for draw,scenario in zip(draws,result["scenarios"]):
            f=f0*exp(draw["return"])
            self.assertEqual(scenario["strikes"],targets)
            self.assertEqual(len(scenario["ce"]),len(targets))
            self.assertEqual(len(scenario["pe"]),len(targets))
            self.assertEqual(scenario["weight"],draw["weight"])
            self.assertTrue(isclose(scenario["forward"],f,rel_tol=1e-12))
            for k,actual_ce,actual_pe in zip(targets,scenario["ce"],scenario["pe"]):
                with self.subTest(draw=draw["return"],strike=k):
                    # Independent linear search in the origin strike grid. Convert the
                    # shifted target to the equal-log-moneyness origin strike.
                    equivalent=k*f0/f
                    idx=next(i for i in range(len(strikes)-1)
                             if strikes[i]<=equivalent<=strikes[i+1])
                    lo,hi=strikes[idx:idx+2]
                    fraction=log(equivalent/lo)/log(hi/lo)
                    vol=((1-fraction)*iv[idx]+fraction*iv[idx+1])*exp(draw["iv_log_change"])
                    sigma=vol*sqrt(tau)
                    d1=log(f/k)/sigma+sigma/2
                    d2=d1-sigma
                    # Independent Black-76 expectations, including direct put pricing.
                    expected_ce=df*(f*cdf(d1)-k*cdf(d2))
                    expected_pe=df*(k*cdf(-d2)-f*cdf(-d1))
                    self.assertTrue(isclose(actual_ce,expected_ce,rel_tol=1e-11,abs_tol=1e-8))
                    self.assertTrue(isclose(actual_pe,expected_pe,rel_tol=1e-11,abs_tol=1e-8))
                    self.assertTrue(isclose(actual_ce-actual_pe,df*(f-k),rel_tol=1e-11,abs_tol=1e-8))


class ShadowMaturityTest(unittest.TestCase):
    def test_mature_exact_pairs_and_missing_never_becomes_zero(self):
        import bnf_shadow_labels_v1 as labels
        from copy import deepcopy
        # Use the existing end-to-end native-receipt fixture to generate a real origin seal.
        source = ConnectedShadow("test_end_to_end_from_disk_receipt_to_sealed_forecast_and_raw_evidence")
        source.setUp()
        try:
            source.observe()
            path = next(Path(source.root, audit.DIR).glob("*.json.gz"))
            origin = labels.read_seal(path, OWNER)
            target_ms = origin["forecast"]["target_ms"]
            target = deepcopy(origin)
            target["seal_sha256"] = "a"*64
            target["capture"]["request_started_ms"] = target_ms-100
            target["capture"]["receipt_ms"] = target_ms+100
            target["surface"]["cutoff_ms"] = target_ms+100
            target["issued_ms"] = target_ms+200
            target["cutoff_ms"] = target["issued_ms"]
            self.assertEqual(labels.mature(origin,[target],asof_ms=target_ms)["status"],"TARGET_WINDOW_NOT_MATURED")
            result = labels.mature(origin,[target],asof_ms=target_ms+60_000)
            self.assertGreater(result["matched_pairs"],0)
            self.assertEqual(result["matched_pairs"],result["expected_pairs"])
            missing = labels.mature(origin,[],asof_ms=target_ms+60_000)
            self.assertEqual(missing["matched_pairs"],0)
            self.assertTrue(all(x["status"]=="TARGET_SEAL_MISSING" and "target_books" not in x for x in missing["labels"]))
            changed = deepcopy(target)
            for row in changed["surface"]["expiries"][EXP]["rows"]:
                if row["keys"].get("CE"):
                    row["keys"]["CE"]=["wrong-exact-contract"]
            mismatch = labels.mature(origin,[changed],asof_ms=target_ms+60_000)
            self.assertEqual(mismatch["matched_pairs"],0)
            with self.assertRaisesRegex(ValueError,"OWNER_OR_IDENTITY"):
                labels.read_seal(path,"11111111-1111-4111-8111-111111111111")
        finally:
            source.doCleanups()
