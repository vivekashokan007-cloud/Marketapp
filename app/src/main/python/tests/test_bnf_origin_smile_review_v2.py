import copy
import json
import math
import unittest
from importlib.util import find_spec
from tempfile import TemporaryDirectory
import bnf_origin_smile_review_v2 as smile
import bnf_market_state_v1 as market
import bnf_premium_forecaster_v1 as premium
from bnf_cp2_testlib import T0
import bnf_device_fixture as fixture

EXP="2026-12-29"
F=64500.
RATE=.06

def synthetic():
    # Coherent synthetic 31-strike market; neither a market outcome nor fill.
    tau=market.tau_years(T0,EXP)
    df=math.exp(-RATE*(market.expiry_close(EXP)-market.ms_to_ist(T0)).total_seconds()/(365*86400))
    def quote(key,mid,half=.05):
        return {"instrument_token":key,"timestamp":market.ms_to_ist(T0-100).isoformat(),
                "depth":{"buy":[{"price":mid-half,"quantity":300}],"sell":[{"price":mid+half,"quantity":300}]}}
    master=[]; data={}
    for i,k in enumerate(range(63000,66001,100)):
        for t,cp in enumerate(("CE","PE")):
            key=f"NSE_FO|{1000+2*i+t}"
            master.append(dict(instrument_key=key,expiry=EXP,underlying_key=market.INDEX_KEY,segment="NSE_FO",
                               instrument_type=cp,strike_price=k,lot_size=30,tick_size=5))
            data[key]=quote(key,premium.black76(F,k,tau,.18,cp,df))
    fut="NSE_FO|9000"
    def cap(cid,ep,body):
        return dict(capture_id=cid,endpoint=ep,body=body,request_started_ms=T0-500,receipt_ms=T0-50)
    return [cap("master","/instrument-master",{"futures":[{"instrument_key":fut,"expiry":EXP,"instrument_type":"FUT","underlying_symbol":"BANKNIFTY"}]}),
            cap("listing","/v2/option/contract",{"data":master}),
            cap("options","/v3/market-quote/quotes",{"data":data}),
            cap("context","/v3/market-quote/quotes",{"data":{fut:quote(fut,F)}})]

def build(c):
    return smile.build(c,T0,rate=RATE,rate_provenance="SYNTHETIC_TEST_RATE",rate_known_ms=T0-1,
                       receipt_ids=["listing","options","context"])

class Surface(unittest.TestCase):
    def test_all_31_pairs_recovered_without_target(self):
        result=build(synthetic())["expiries"][EXP]
        self.assertEqual(result["status"],"RESEARCH_ONLY")
        self.assertEqual(result["n_supported"],31)
        self.assertEqual(len(result["contiguous_segments"]),1)
        self.assertTrue(all(abs(r["iv"]-.18)<1e-8 for r in result["rows"]))
        self.assertTrue(all(r["iv_low"]<=r["iv"]<=r["iv_high"] for r in result["rows"]))

    def test_missing_atm_pair_preserves_coverage_and_no_gap_fill(self):
        captures=synthetic(); del captures[2]["body"]["data"]["NSE_FO|1030"]
        out=build(captures)["expiries"][EXP]
        self.assertEqual(out["n_supported"],30)
        self.assertEqual(len(out["origin_selected_strikes"]),31)
        self.assertEqual(out["status"],"NO_ATM_CONTIGUOUS_SUPPORT")
        self.assertEqual(len(out["contiguous_segments"]),2)

    def test_nonreceipt_quotes_even_if_fresh_do_not_replace(self):
        captures=synthetic(); original=copy.deepcopy(captures[2]); original["capture_id"]="not-sealed"
        del captures[2]["body"]["data"]["NSE_FO|1030"]
        self.assertEqual(build(captures),build(captures+[original]))

    def test_pair_conflict_is_refused(self):
        captures=synthetic()
        q=captures[2]["body"]["data"]["NSE_FO|1030"]
        for side in ("buy","sell"): q["depth"][side][0]["price"]+=10
        out=build(captures)["expiries"][EXP]
        self.assertEqual(out["refusals"]["PAIR_IV_BANDS_DISJOINT"],1)

    def test_exact_planner_63_unique_keys_from_origin(self):
        c=synthetic()
        master=market.option_master(c,T0)
        anchors={EXP:{**build(c)["expiries"][EXP]["forward"]}}
        plans=smile.plan_same_batch(master,market.futures_master_rows(c,T0),T0,anchors)
        self.assertEqual(plans[EXP]["status"],"REQUEST_PLAN_ONLY")
        self.assertEqual(len(set(plans[EXP]["instrument_keys"])),63)
        self.assertEqual(plans[EXP]["instrument_keys"][0],"NSE_FO|9000")
        self.assertEqual(len(plans[EXP]["selected_strikes"]),31)

    def test_anchor_clock_failures_are_distinguished_without_relaxing_guard(self):
        for feed,receipt,reason in [
            (T0-100,T0+1,'ANCHOR_RECEIPT_AFTER_CUTOFF'),
            (T0+1,T0,'ANCHOR_FEED_AFTER_CUTOFF'),
            (T0-1,T0-2,'ANCHOR_FEED_AFTER_RECEIPT'),
            (T0-90001,T0-1,'ANCHOR_FEED_TOO_OLD'),
        ]:
            q={'times':{'feed_server_ts_ms':feed,'http_receipt_ms':receipt}}
            self.assertEqual(smile._anchor_clock_refusal(q,T0),reason)
            self.assertFalse(smile._fresh(q,feed,T0))
        q={'times':{'feed_server_ts_ms':T0-90000,'http_receipt_ms':T0}}
        self.assertIsNone(smile._anchor_clock_refusal(q,T0))
        self.assertTrue(smile._fresh(q,T0-90000,T0))

    def test_sync_clock_bounds_distinguish_native_receipt_and_broker_clock(self):
        # Exact *relative* timing of the verified Dec 18 12:15 response:
        # +91 ms receipt, +175 ms generation, +99 ms decision cutoff.
        def check(began,received,feed,cutoff):
            q={"times":{"http_request_started_ms":T0+began,
                        "http_receipt_ms":T0+received,"feed_server_ts_ms":T0+feed}}
            return smile._sync_clock_refusal(q,T0+cutoff)
        self.assertIsNone(check(0,91,175,99))
        self.assertIsNone(check(0,91,5091,99))
        self.assertEqual(check(0,91,5092,99),"SYNC_BROKER_GENERATION_OUTSIDE_REQUEST_SKEW")
        self.assertEqual(check(0,91,-5001,99),"SYNC_BROKER_GENERATION_OUTSIDE_REQUEST_SKEW")
        self.assertEqual(check(0,100,175,99),"SYNC_NATIVE_RECEIPT_NOT_CAUSAL")
        self.assertEqual(check(92,91,175,99),"SYNC_NATIVE_RECEIPT_NOT_CAUSAL")
        self.assertEqual(check(0,10001,10001,10001),"SYNC_REQUEST_LATENCY_EXCEEDED")
        self.assertEqual(check(0,91,175,90100),"SYNC_SNAPSHOT_STALE")

    def test_real_fixture_reports_batch_skew_and_january_calendar(self):
        c=[market.normalize_capture(r["meta"],r["body"]) for r in fixture.fixture_records()]
        ids=[x["capture_id"] for x in c if x["endpoint"] in ("/v2/option/contract","/v3/market-quote/quotes") and x["receipt_ms"]<=T0]
        out=smile.build(c,T0,rate=RATE,rate_provenance="SYNTHETIC_RATE_TEST_ONLY",rate_known_ms=T0-1,receipt_ids=ids)
        self.assertEqual(out["expiries"][EXP]["refusals"]["PAIR_OR_FORWARD_CLOCK_SKEW"],7)
        self.assertIn("CALENDAR_YEAR_NOT_COVERED",out["expiries"]["2027-01-25"]["status"])
        with TemporaryDirectory() as tmp:
            fixture.write_device_files(tmp)
            # A non-READY receipt cannot be replaced with arbitrary disk files.
            self.assertEqual(smile.build_from_device(tmp,json.dumps({"status":"CAPTURE_FAILED"}),T0,
                rate=RATE,rate_provenance="test",rate_known_ms=T0-1)["status"],"CAPTURE_FAILED")

    @unittest.skipUnless(find_spec("numpy") is not None,"offline NumPy only")
    def test_wide_origin_smile_can_price_fixed_narrower_grid_and_expose_wings(self):
        origin=build(synthetic())["expiries"][EXP]
        out=smile.reprice_origin_surface(origin,[63000.,64000.,64400.,64500.,64600.,65000.,66000.],
            tau_trading=.05,discount=.998,draws=[{"return":.005,"iv_log_change":0.,"weight":.5},
                                               {"return":-.005,"iv_log_change":0.,"weight":.5}])
        self.assertEqual(out["status"],"RESEARCH_ONLY")
        self.assertEqual(out["unsupported_strikes"],[63000.,66000.])
        self.assertEqual(len(out["scenarios"][0]["strikes"]),5)

if __name__=="__main__": unittest.main()

class SameBatch(unittest.TestCase):
    def test_frozen_plan_and_separate_batch_must_match(self):
        from urllib.parse import urlencode
        c=synthetic()
        before=T0
        plan=smile.plan_same_batch(market.option_master(c,before),market.futures_master_rows(c,before),before,
                                    {EXP:build(c)["expiries"][EXP]["forward"]})[EXP]
        now=before+1000
        batch=copy.deepcopy(c[2])
        batch.update(capture_id="sealed_same_batch",request_started_ms=before+100,receipt_ms=now-10,
                     url="https://api.upstox.com/v3/market-quote/quotes?"+urlencode({"instrument_key":",".join(plan["instrument_keys"])}))
        batch["body"]["status"]="success"
        batch["body"]["data"].update(copy.deepcopy(c[3]["body"]["data"]))
        for row in batch["body"]["data"].values():
            row["timestamp"]=market.ms_to_ist(now-30).isoformat()
        kwargs=dict(listing_id="listing",plan=plan,batch_id=batch["capture_id"],
                    rate=RATE,rate_provenance="SYNTHETIC_TEST_RATE",rate_known_ms=before-1)
        out=smile.consume_same_batch(c+[batch],now,**kwargs)
        self.assertEqual(out["expiries"][EXP]["n_supported"],31)
        self.assertEqual(out["expiries"][EXP]["request_plan_origin_ms"],before)
        poisoned=dict(plan,selected_strikes=plan["selected_strikes"][1:])
        self.assertEqual(smile.consume_same_batch(c+[batch],now,**dict(kwargs,plan=poisoned))["status"],"ORIGIN_PLAN_MISMATCH")
        bad=copy.deepcopy(batch); bad["url"]=bad["url"].replace("9000","1234")
        self.assertEqual(smile.consume_same_batch(c+[bad],now,**kwargs)["status"],"REQUEST_KEYS_MISMATCH")
        missing=copy.deepcopy(batch); del missing["body"]["data"]["NSE_FO|1030"]
        x=smile.consume_same_batch(c+[missing],now,**kwargs)["expiries"][EXP]
        self.assertEqual(x["n_supported"],30)
        self.assertEqual(x["origin_selected_strikes"],plan["selected_strikes"])
