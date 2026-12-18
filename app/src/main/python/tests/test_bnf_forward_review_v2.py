import math
import json
import gzip
import tempfile
from pathlib import Path
from unittest import TestCase, mock, skipUnless
from importlib.util import find_spec

import bnf_scenario_engine_v1 as scenario
import bnf_forward_research_v2 as f
import bnf_candidate_audit_v2 as audit
import bnf_premium_forecaster_v1 as premium
import ev_v12_calendar as cal


class Foundation(TestCase):
    def test_unsupported_profit_target_does_not_exit_target(self):
        paths={"a":[-150.,-100.,20.],"b":[-150.,-10001.,100.]}
        self.assertEqual(scenario.policy_outcomes(paths,-500.,-10000.),
                         {"a":(20.,"EXIT_DEADLINE",2),"b":(-10001.,"EXIT_STOP",1)})
        self.assertEqual(scenario.policy_outcomes(paths,0.,-10000.)["a"],(20.,"EXIT_DEADLINE",2))
        self.assertEqual(scenario.policy_outcomes(paths,10.,-10000.)["a"],(20.,"EXIT_TARGET",2))

    def test_matching_futures_priority_and_disagreement(self):
        q={"expiry":"2026-12-29","source":"MATCHING_EXPIRY_FUTURES_BBO_MID",
           "bid":63100,"ask":63102,"feed_ms":99000,"receipt_ms":99500}
        p={"expiry":"2026-12-29","forward":62900,"receipt_ms":99500}
        args=dict(expiry="2026-12-29",cutoff_ms=100000,parity=p)
        a=f.anchor(futures=q,**args)
        self.assertEqual(a["forward"],63101)
        self.assertEqual(a["parity_status"],"FORWARD_DISAGREEMENT_UNVERIFIED")
        for bad in (dict(q,expiry="2027-01-25"),dict(q,feed_ms=100001),
                    dict(q,receipt_ms=100001),dict(q,feed_ms=9000),
                    dict(q,source="LTP")):
            self.assertEqual(f.anchor(futures=bad,**args)["status"],"MISSING_FRESH_ANCHOR")

    def test_cash_anchor_is_never_executable(self):
        now=int(f.stamp("2026-12-17T09:15:01+05:30").timestamp()*1000)
        prev=int(f.stamp("2026-12-16T15:30:00+05:30").timestamp()*1000)
        a=f.anchor(expiry="2026-12-29",cutoff_ms=now,
            cash={"spot":64000,"feed_ms":now-100,"receipt_ms":now},
            prior_close={"expiry":"2026-12-29","spot":63000,"forward":63300,"close_ms":prev,"known_ms":prev+100})
        self.assertEqual(a["status"],"DIAGNOSTIC_ONLY")
        self.assertAlmostEqual(a["forward"],63300*64000/63000)

    def test_timestamp_normalization_rejects_naive(self):
        self.assertEqual(f.stamp("2026-12-17T03:45:00+00"),f.stamp("2026-12-17T03:45:00Z"))
        self.assertEqual(f.stamp("2026-12-17T03:45:00+00"),f.stamp("2026-12-17T09:15:00+05:30"))
        with self.assertRaisesRegex(ValueError,"TIMEZONE_REQUIRED"):
            f.stamp("2026-12-17T03:45:00")

    def test_missing_capture_not_turned_into_long_gap(self):
        targets=list(f.targets("2026-12-08",930,last_observed_day="2026-12-10"))
        self.assertIn(("close_open_weekday","2026-12-09",555),targets)
        self.assertIn(("session_2","2026-12-10",930),targets)
        self.assertNotIn(("close_open_long_gap","2026-12-10",555),targets)
        self.assertIn(("close_open_long_gap","2026-12-28",555),
            list(f.targets("2026-12-24",930,last_observed_day="2026-12-28")))
        with self.assertRaisesRegex(cal.CalendarUnavailable,"CALENDAR_YEAR_NOT_COVERED"):
            list(f.targets("2026-12-31",930,last_observed_day="2027-01-04"))

    def test_clock_conversion_preserves_black76(self):
        for typ in ("CE","PE"):
            a=premium.black76(63000,63200,4/365,.2,typ,.999)
            vol=f.convert_iv(.2,4/365,2/252)
            b=premium.black76(63000,63200,2/252,vol,typ,.999)
            self.assertAlmostEqual(a,b,places=9)
        with self.assertRaises(ValueError): f.convert_iv(.2,.01,0)

    def test_rollover_preflight_never_extends_calendar(self):
        r=f.rollover_preflight()
        self.assertEqual(r["status"],"MISSING_VERIFIED_AUTHORITY")
        self.assertIn("nse_fo_holidays",r["missing"])
        self.assertEqual(r["covered_years"],[2026])
        with self.assertRaises(cal.CalendarUnavailable):
            cal.DEFAULT_CALENDAR.is_session("2027-01-04")

    def test_excess_basis_removes_pure_carry(self):
        for dt in (.01,.1,.2):
            self.assertAlmostEqual(f.excess_basis(63000*math.exp(.06*dt),63000,.06,dt),0.0)

    def test_breadth_unknown_or_future_not_imputed(self):
        members=[{"key":str(i),"weight":10.,"price":101.,"reference":100.,"feed_ms":999,"receipt_ms":1000} for i in range(10)]
        self.assertAlmostEqual(f.breadth_divergence(members,math.log(1.01),cutoff_ms=1000,weight_first_seen_ms=1),0.)
        self.assertIsNone(f.breadth_divergence(members,0,cutoff_ms=1000,weight_first_seen_ms=1001))
        members[0]["price"]=50; members[1]["feed_ms"]=1001
        self.assertIsNone(f.breadth_divergence(members,0,cutoff_ms=1000,weight_first_seen_ms=1))


def label(day,x,y,expiry="2026-12-29",regime="intraday",horizon="30m"):
    return dict(expiry=expiry,regime=regime,horizon=horizon,
        origin=f"2026-11-{day:02}T09:45:00+05:30",origin_known=f"2026-11-{day:02}T09:46:00+05:30",
        target=f"2026-11-{day:02}T10:15:00+05:30",target_known=f"2026-11-{day:02}T10:16:00+05:30",
        x=x,y=y,origin_iv=.2,variance_dt=.0001,iv_log_change=-y)


@skipUnless(find_spec("numpy") is not None, "NumPy required for isolated offline research tests")
class Model(TestCase):
    def test_zero_tilt_without_support_and_future_mutation(self):
        rows=[label(i,[float(i%3)],-.01) for i in range(1,16)]
        args=dict(cutoff="2026-11-20T09:45:00+05:30",expiry="2026-12-29",regime="intraday",horizon="30m",feature_count=1)
        self.assertEqual(f.predict(f.fit(rows[:10],**args),[2.]),0.)
        first=f.fit(rows,**args)
        self.assertEqual(first["status"],"FIT_RESEARCH_ONLY")
        self.assertLess(abs(f.predict(first,[1.])),.0001)
        mutated=rows+[label(21,[1.],100.),label(1,[1.],100.,expiry="2027-01-25")]
        self.assertEqual(first,f.fit(mutated,**args))
        self.assertEqual(f.predict(first,[None]),0.)

    def test_scale_and_paired_draws(self):
        rows=[label(i,[],(-1)**i*.002) for i in range(1,16)]
        args=dict(cutoff="2026-11-20T09:45:00+05:30",expiry="2026-12-29",regime="intraday",horizon="30m")
        self.assertEqual(f.calibrated_scale(rows[:10],**args)["k"],1.)
        self.assertAlmostEqual(f.calibrated_scale(rows,**args)["k"],1.)
        ds=f.joint_draws(rows,tilt=0.,scale=.002,**args)["draws"]
        self.assertAlmostEqual(sum(d["weight"] for d in ds),1.)
        self.assertAlmostEqual(sum(d["weight"]*d["return"] for d in ds),0.)
        self.assertLess(sum(d["weight"]*d["return"]*d["iv_log_change"] for d in ds),0.)
        self.assertEqual(f.joint_draws(rows[:10],tilt=0,scale=.002,**args)["status"],"INSUFFICIENT_PAIRED_DATES")

    def test_joint_prices_parity_and_common_grid(self):
        strikes=[float(i) for i in range(62000,64100,100)]
        out=f.reprice_joint(63000,strikes,[.2]*len(strikes),tau_trading=.04,discount=.999,
            draws=[{"return":r,"iv_log_change":v,"weight":.5} for r,v in ((.002,-.01),(-.002,.01))])
        self.assertEqual(out["status"],"RESEARCH_ONLY")
        for s in out["scenarios"]:
            for k,c,p in zip(s["strikes"],s["ce"],s["pe"]):
                self.assertAlmostEqual(c-p,.999*(s["forward"]-k),places=8)
        self.assertEqual(out["scenarios"][0]["strikes"],out["scenarios"][1]["strikes"])


class Audit(TestCase):
    def test_complete_rows_and_no_unverified_eviction(self):
        rows=[{"candidate_id":"c"+str(i),"horizon":"30m","kind":"LONG_CE","eligible":False,
            "refusals":["LCB_NOT_POSITIVE"],"lcb_rupees":-float(i),"candidate_legs":[{"instrument_key":"k","side":"LONG"}]}
            for i in range(1024)]
        doc=audit.build(decision={"decision_id":"id"},selection={"candidates":rows,"n_candidates":1024},
            states={},pre_states=[{"instrument_key":"k","status":"REFUSED","reasons":["STALE"]}],cutoff_ms=1)
        self.assertEqual(doc["retained_candidates"],1024)
        self.assertEqual(doc["rows"][0]["legs"][0]["instrument_key"],"k")
        with tempfile.TemporaryDirectory() as tmp:
            r=audit.record(tmp,doc,committed_decision_id="replacement",superseded=True)
            self.assertLess(r["bytes"],audit.MAX_COMPRESSED)
            p=next((Path(tmp)/audit.DIR).glob("*.json.gz"))
            before=p.read_bytes()
            self.assertEqual(json.loads(gzip.decompress(before))["scan_superseded"],True)
            self.assertEqual(audit.record(tmp,doc,committed_decision_id="replacement",superseded=True)["status"],"ALREADY_RECORDED")
            other=dict(doc,cutoff_ms=2)
            self.assertEqual(audit.record(tmp,other,total_cap=len(before))["status"],"CAPACITY_NO_UNVERIFIED_EVICTION")
            self.assertEqual(p.read_bytes(),before)
            with mock.patch.object(audit.os,"replace",side_effect=OSError("write failure")):
                with self.assertRaises(OSError): audit.record(tmp,other)
            self.assertEqual(p.read_bytes(),before)
            self.assertFalse(list((Path(tmp)/audit.DIR).glob("*.tmp")))
        with self.assertRaisesRegex(ValueError,"COUNT_MISMATCH"):
            audit.build(decision={},selection={"candidates":rows,"n_candidates":1025},states={},pre_states=[],cutoff_ms=1)

class AuditIntegration(TestCase):
    def test_review_gate_and_poll_failure_do_not_change_decision(self):
        import bnf_paper_entry_v1 as entry
        import bnf_device_fixture as fixture
        import bnf_paper_restore_v1 as restore
        from bnf_cp2_testlib import T0, synthetic_artifact
        from test_bnf_paper_entry_v1 import BULL, EXPIRY, SESSION, good_settings
        with tempfile.TemporaryDirectory() as root:
            fixture.write_device_files(root)
            restore.apply_rows(root, [], 1)
            entry.write_artifacts(root, SESSION, {EXPIRY: {"60m": synthetic_artifact(scenario, BULL)}},
                                  provenance="SYNTHETIC_TEST_ARTIFACT")
            with mock.patch.dict("os.environ", {"BNF_ALLOW_REVIEW_CANDIDATE": "0"}):
                original=entry.poll(root,good_settings(review_candidate_audit=True),T0)
            self.assertNotIn("_candidate_audit_review",original)
            with mock.patch.dict("os.environ", {"BNF_ALLOW_REVIEW_CANDIDATE": "1"}):
                result=entry.poll(root,good_settings(review_candidate_audit=True),T0)
                self.assertEqual(original["decision"],result["decision"])
                doc=result["_candidate_audit_review"]
                self.assertEqual(doc["retained_candidates"],result["counts"]["candidates"])
                self.assertGreater(doc["pre_state_count"],0)
                with mock.patch.object(audit,"build",side_effect=RuntimeError("synthetic failure")):
                    failed=entry.poll(root,good_settings(review_candidate_audit=True),T0)
                self.assertEqual(original["decision"],failed["decision"])
                self.assertEqual(failed["counts"]["candidate_audit_review"],"FAILED_RuntimeError")

    def test_sidecar_write_failure_does_not_prevent_admission(self):
        import bnf_paper_entry_v1 as entry
        import bnf_device_fixture as fixture
        from bnf_cp2_testlib import T0
        from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for root in (a,b):
                fixture.write_device_files(root)
                entry.write_artifacts(root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACT")
            with mock.patch.dict("os.environ", {"BNF_ALLOW_REVIEW_CANDIDATE":"0"}):
                baseline=entry.cycle(a,settings(review_candidate_audit=True),T0)
            with mock.patch.dict("os.environ", {"BNF_ALLOW_REVIEW_CANDIDATE":"1"}):
                with mock.patch.object(audit,"record",side_effect=OSError("synthetic disk failure")):
                    challenged=entry.cycle(b,settings(review_candidate_audit=True),T0)
            self.assertEqual(baseline["decision_id"],challenged["decision_id"])
            self.assertEqual(baseline["card"]["admission"]["status"],"ADMITTED")
            self.assertEqual(challenged["card"]["admission"]["status"],"ADMITTED")
            self.assertEqual(challenged["counts"]["candidate_audit_review"],"FAILED_OSError")

class OwnerAudit(TestCase):
    def test_owner_binding_is_immutable_and_wrong_owner_refused(self):
        import bnf_owner_scope_v1 as scope
        owner="11111111-2222-3333-4444-555555555555"
        other="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with tempfile.TemporaryDirectory() as root:
            scope.bind(root,owner,1)
            doc={"schema":"mr.candidate_audit.review.v2","authority":"NONE_RESEARCH_ONLY","cutoff_ms":1}
            r=audit.record(root,doc,owner_id=owner)
            p=next((Path(root)/audit.DIR).glob("*.json.gz"))
            self.assertEqual(json.loads(gzip.decompress(p.read_bytes()))["owner_id"],owner)
            self.assertEqual(r["status"],"LOCAL_REVIEW_ONLY_NOT_CLOUD_ACKNOWLEDGED")
            scope.bind(root,other,2)
            with self.assertRaisesRegex(ValueError,"AUDIT_OWNER_CHANGED"):
                audit.record(root,dict(doc,cutoff_ms=2),owner_id=owner)
            # Account A's immutable audit must be preserved, but must not
            # remain visible in account B's active cache.
            self.assertEqual(list((Path(root)/audit.DIR).glob("*.json.gz")), [])
            archived = Path(root) / scope.ARCHIVE / owner / audit.DIR / p.name
            self.assertTrue(archived.is_file())
            self.assertEqual(json.loads(gzip.decompress(archived.read_bytes()))["owner_id"], owner)
            self.assertEqual(scope.bind(root, owner, 3)["status"], "SWITCHED")
            self.assertTrue(p.is_file())
            self.assertFalse(archived.exists())
            self.assertEqual(len(list((Path(root)/audit.DIR).glob("*.json.gz"))), 1)
