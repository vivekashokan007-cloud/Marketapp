"""Coherent synthetic receipt pipeline at the actual three late slots.
Prices are invented only for deterministic engineering tests; not skill/fills."""
import copy,json,math,tempfile,unittest
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch
import bnf_market_state_v1 as market
import bnf_origin_smile_review_v2 as smile
import bnf_late_session_forecast_v1 as late
import bnf_late_slot_review_v1 as review
import bnf_paper_entry_v1 as entry
import bnf_device_captures_v1 as device
import bnf_paper_restore_v1 as restore
import cloud_archive_v1 as archive
from test_bnf_origin_smile_review_v2 import synthetic, T0, EXP,RATE,F
from test_bnf_paper_entry_v1 import good_settings
from bnf_device_fixture import write_device_files
import ev_v12_calendar as cal
import bnf_premium_forecaster_v1 as premium

def ts(day,minute,sec=31):
    return market.ist_to_ms(cal.ist_dt(day,minute//60,minute%60,sec))

def fixture(root,now,*,spot=True,mutate=None):
    c=synthetic()
    day=market.ms_to_ist(now).date().isoformat()
    c[0]["body"]["day"]=day
    expiry=EXP
    shift=now-T0-4000
    for i,r in enumerate(c):
        r["request_started_ms"]+=shift
        r["receipt_ms"]+=shift
        r["body"]["status"]="success"
        for q in r["body"].get("data",{}).values() if isinstance(r["body"].get("data"),dict) else []:
            q["timestamp"]=market.ms_to_ist(now-4100).isoformat()
    # Synchronized synthetic prices at the real date, not copied IVs or
    # claimed historical premium marks. Use actual BBO conversion.
    tau=market.tau_years(now,expiry)
    df=math.exp(-RATE*(market.expiry_close(expiry)-market.ms_to_ist(now)).total_seconds()/(365*86400))
    for row in c[1]["body"]["data"]:
        q=c[2]["body"]["data"][row["instrument_key"]]
        mid=premium.black76(F,row["strike_price"],tau,.18,row["instrument_type"],df)
        q["depth"]["buy"][0]["price"]=mid-.05;q["depth"]["sell"][0]["price"]=mid+.05
    if spot: c[3]["body"]["data"][market.INDEX_KEY]={"instrument_token":market.INDEX_KEY,"last_price":64500}
    base=[r for r in c]
    a=market.exec_quote(c,"NSE_FO|9000",now,max_rel_spread=.01)
    plan=smile.plan_same_batch(market.option_master(c,now),market.futures_master_rows(c,now),
                    c[3]["receipt_ms"],{EXP:dict(a,expiry=EXP)})[EXP]
    batch=dict(capture_id="late",endpoint="/v3/market-quote/quotes",request_started_ms=now-3000,receipt_ms=now-1500,
        body={"status":"success","data":copy.deepcopy(c[2]["body"]["data"])})
    batch["body"]["data"]["NSE_FO|9000"]=copy.deepcopy(c[3]["body"]["data"]["NSE_FO|9000"])
    for q in batch["body"]["data"].values():q["timestamp"]=market.ms_to_ist(now-1600).isoformat()
    batch["url"]="https://api.upstox.com/v3/market-quote/quotes?"+urlencode({"instrument_key":",".join(plan["instrument_keys"])})
    if mutate: mutate(batch,c)
    base.append(batch)
    records=[]
    for r in base:
        records.append(dict(meta=dict(capture_id=r["capture_id"],url=r.get("url","marketradar://capture/instrument-master" if r["endpoint"]=="/instrument-master" else "https://api.upstox.com"+r["endpoint"]),
            request_started_at=device._db_ts(r["request_started_ms"]),response_received_at=device._db_ts(r["receipt_ms"])),body=r["body"]))
    write_device_files(root,records)
    receipt=json.dumps(dict(status="READY" if spot else "SPOT_QUOTE_UNAVAILABLE",
        started_ms=c[1]["request_started_ms"],ids=["listing","options","context"],late_batch_ids={EXP:"late"},late_reference_id="master"))
    return receipt

class LateSlot(unittest.TestCase):
    def check(self,minute,*,spot=True,mutate=None):
        now=ts("2026-12-18",minute)
        with tempfile.TemporaryDirectory() as root, patch.object(archive,"_root",root):
            restore.apply_rows(root,[],1)
            receipt=fixture(root,now,spot=spot,mutate=mutate)
            cfg=good_settings(rate=RATE,rate_known_ms=now-60_000,rate_provenance="SYNTHETIC_DATED",auto_admit_paper_entries=False)
            cap=entry._decision_captures(device.read_records(root,now),receipt,now)
            self.assertNotIn("late",{r["meta"]["capture_id"] for r in cap["records"]})
            with patch("time.time_ns",return_value=now*1_000_000):
                out=json.loads(entry.cycle_live_json(root,json.dumps(cfg),now,receipt,now-31000,now+269000))
            retained=json.loads((Path(root)/"bnf_poll_evidence_v1"/"2026-12-18.json").read_bytes())["records"][0]
            self.assertEqual(out["forecast_evidence"]["projected"],0)
            ev=out["forecast_evidence"]["late_research"]
            self.assertEqual(ev,review.summary(retained["counts"]["late_session_research"]))
            self.assertEqual(out["card"]["action"],"WAIT")
            return ev,retained["counts"]["late_session_research"]
    def test_three_real_late_windows(self):
        for minute in [930,935,940]:
            with self.subTest(minute=minute):
                ev,r=self.check(minute)
                self.assertEqual(ev["status"],"BASELINE_GENERATED",r)
                self.assertGreater(ev["projected"],0)
                self.assertEqual(ev["fit_status"],"UNQUALIFIED")
                self.assertEqual(ev["authority"],"RESEARCH_ONLY_NOT_ADMISSION")
                self.assertTrue(all(v["target_ms"]>r["completed_ms"] for v in r["expiries"][EXP]["targets"].values() if v["rows"]))
                self.assertEqual("remaining_session" in ev["by_expiry_horizon"][EXP],minute<940)
    def test_missing_cash_spot_not_required_for_research(self):
        ev,r=self.check(935,spot=False)
        self.assertEqual(ev["status"],"BASELINE_GENERATED",r)
    def test_wrong_plan_and_skew_refuse(self):
        for mutation in (lambda b,c:b.update(url="https://api.upstox.com/v3/market-quote/quotes?instrument_key=NSE_FO%7C9000"),
                         lambda b,c:b["body"]["data"]["NSE_FO|9000"].update(timestamp=market.ms_to_ist(b["receipt_ms"]-7000).isoformat())):
            ev,r=self.check(930,mutate=mutation)
            self.assertEqual(ev["projected"],0,r)
    def test_closing_observation_and_no_invented_2027(self):
        self.assertIsNone(review.evaluate(None,{},ts("2026-12-18",945)))
        self.assertIsNone(review.evaluate(None,{},ts("2026-12-18",925)))
        self.assertEqual(review.summary(review.evaluate(None,{},ts("2027-01-04",930)))["projected"],0)
    def test_passed_target_never_counted(self):
        ev,r=self.check(930)
        till=max(v["target_ms"] for v in r["expiries"][EXP]["targets"].values())
        self.assertEqual(review.summary(review.finalize(r,till))["projected"],0)
