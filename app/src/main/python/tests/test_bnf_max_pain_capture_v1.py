"""Max Pain capture reaches the lifecycle (live fix 8 Dec 2026).

The poll captures Upstox max-pain once per listed expiry, but `/v2/market/max-pain` was missing from the reader's USED_ENDPOINTS, so every capture
was ignored and the context always said MAX_PAIN_NOT_CAPTURED. The reader now keeps the newest USABLE capture PER REQUESTED EXPIRY (the newest capture
overall is usually another expiry's), validates it, bounds the window, and never lets an unusable capture consume an expiry's slot."""
import gzip
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import bnf_device_captures_v1 as device  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
from bnf_device_fixture import fixture_records, write_device_files  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402

DAY = (2026, 12, 8)


def at(h, m, s=0):
    return ms.ist_to_ms(datetime(*DAY, h, m, s, tzinfo=IST))


def body(expiry_dmy, value=64000.0):
    return {"status": "success", "data": {"instrument_key": "NSE_INDEX|Nifty Bank", "expiry_date": expiry_dmy, "max_pain": value, "insights": [
        {"max_pain": value - 500.0, "spot_price": 64500.0, "time": "09:15"}, {"max_pain": value, "spot_price": 64594.0, "time": "09:45"}]}}


def put(root, cid, expiry_iso, completed_ms, payload, status=200, request_expiry=None, tamper_hash=False, corrupt=False, date="2026-12-08"):
    d = os.path.join(root, device.DIRECTORY)
    os.makedirs(d, exist_ok=True)
    raw = json.dumps(payload, separators=(",", ":")).encode()
    with open(os.path.join(d, cid + ".body.gz"), "wb") as fh:
        fh.write(gzip.compress(b"not json" if corrupt else raw))
    url = ("https://api.upstox.com/v2/market/max-pain?instrument_key=%s&expiry=%s&date=%s&bucket_interval=60"
           % (quote("NSE_INDEX|Nifty Bank"), request_expiry or expiry_iso, date))      # the app sends date=YYYY-MM-DD (phone log 2026-12-08)
    with open(os.path.join(d, cid + ".json"), "w") as fh:
        json.dump({"schema": device.SCHEMA, "url": url, "request_started_ms": completed_ms - 120, "request_completed_ms": completed_ms,
                   "http_status": status, "body_bytes": len(raw),
                   "body_sha256": ("0" * 64) if tamper_hash else hashlib.sha256(b"not json" if corrupt else raw).hexdigest(),
                   "body_file": cid + ".body.gz", "error": None}, fh)


class MaxPainCapture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="maxpain_")
        self.addCleanup(shutil.rmtree, self.root, True)

    def read(self, now):
        r = device.read_records(self.root, now)
        return [x for x in r["records"] if x["meta"]["endpoint"] == device.MAX_PAIN_ENDPOINT], r["skipped"]

    def test_the_endpoint_is_read_at_all(self):
        self.assertIn("/v2/market/max-pain", device.USED_ENDPOINTS)
        put(self.root, "1_a", "2026-12-29", at(9, 40), body("29-12-2026"))
        kept, _ = self.read(at(9, 41))
        self.assertEqual([k["meta"]["contract_expiry"] for k in kept], ["2026-12-29"])          # read from the request's `expiry=` parameter

    def test_the_newest_usable_capture_is_kept_per_requested_expiry(self):
        # six expiries per poll, polled repeatedly: the newest captures overall belong to OTHER expiries, so one global slot would starve the rest
        expiries = ["2026-12-29", "2027-01-25", "2027-02-23"]
        n = 0
        for minute in (30, 35, 40):
            for e in expiries:
                n += 1
                dmy = "%s-%s-%s" % (e[8:], e[5:7], e[:4])
                put(self.root, "%d_%d" % (at(9, minute), n), e, at(9, minute) + n, body(dmy, 64000.0 + minute))
        kept, _ = self.read(at(9, 41))
        self.assertEqual(sorted(k["meta"]["contract_expiry"] for k in kept), expiries)          # exactly one per expiry
        for k in kept:
            self.assertEqual(k["body"]["data"]["max_pain"], 64040.0)                            # and it is each expiry's NEWEST (09:40)

    def test_an_unusable_newest_capture_does_not_consume_the_expiry_slot(self):
        put(self.root, "1_old", "2026-12-29", at(9, 30), body("29-12-2026", 64111.0))
        put(self.root, "2_new_bad", "2026-12-29", at(9, 40), {"status": "success", "data": {"insights": []}})
        put(self.root, "3_newest_http_err", "2026-12-29", at(9, 41), body("29-12-2026"), status=500)
        put(self.root, "4_newest_hash", "2026-12-29", at(9, 42), body("29-12-2026"), tamper_hash=True)
        put(self.root, "5_newest_corrupt", "2026-12-29", at(9, 43), body("29-12-2026"), corrupt=True)
        kept, skipped = self.read(at(9, 44))
        self.assertEqual([k["body"]["data"]["max_pain"] for k in kept], [64111.0])              # the older, usable one still serves the expiry
        self.assertEqual(skipped["MAX_PAIN_BODY_UNUSABLE"], 1)
        self.assertEqual(skipped["HTTP_ERROR_OR_CAPTURE_ERROR"], 1)
        self.assertEqual(skipped["BODY_HASH_MISMATCH"], 1)
        self.assertEqual(skipped["BODY_NOT_JSON"], 1)

    def test_work_is_bounded_by_a_window_and_a_malformed_expiry_is_counted_not_guessed(self):
        put(self.root, "1_stale", "2026-12-29", at(9, 0), body("29-12-2026"))
        put(self.root, "2_noexp", "not-a-date", at(11, 55), body("29-12-2026"))
        kept, skipped = self.read(at(12, 10))                                                   # 09:00 is > 3 h old
        self.assertEqual(kept, [])
        self.assertEqual(skipped.get("MAX_PAIN_EXPIRY_UNREADABLE"), 1)

    def test_a_capture_after_the_cutoff_is_never_returned(self):
        put(self.root, "1_future", "2026-12-29", at(10, 0), body("29-12-2026"))
        kept, skipped = self.read(at(9, 50))
        self.assertEqual(kept, [])
        self.assertEqual(skipped.get("CAPTURE_AFTER_CUTOFF"), 1)

    def test_the_value_flows_through_the_normal_state_path_with_provenance(self):
        recs = fixture_records()
        write_device_files(self.root, recs)
        cutoff = max(ms.parse_db_ts_ms(r["meta"]["response_received_at"]) for r in recs) + 2000
        # a max-pain capture for the fixture's expiry received a minute before the cutoff, with a bucket at/before it
        t = ms.ms_to_ist(cutoff)
        bucket = "%02d:%02d" % (t.hour, (t.minute // 15) * 15)
        payload = {"status": "success", "data": {"instrument_key": "NSE_INDEX|Nifty Bank", "expiry_date": "29-12-2026", "max_pain": 64000.0,
                                                 "insights": [{"max_pain": 64000.0, "spot_price": 64500.0, "time": bucket}]}}
        put(self.root, "9_mp", "2026-12-29", cutoff - 60_000, payload, date=ms.ms_to_ist(cutoff).date().isoformat())
        cap = device.read_records(self.root, cutoff)
        captures = [ms.normalize_capture(r["meta"], r["body"]) for r in cap["records"]]
        res = ms.max_pain_direct(captures, "2026-12-29", cutoff)
        self.assertEqual((res["status"], res["value"], res["source"]), ("MATCHED", 64000.0, "UPSTOX_V2_MARKET_MAX_PAIN_DIRECT"))
        self.assertFalse(res["recomputed_from_chain"])
        # and the contract state carries it as zero-weight optional context (never as a decision input)
        master = ms.option_master(captures, cutoff)
        key = next(k for k, v in master.items() if v["expiry"] == "2026-12-29")
        st = ms.build_state(captures, instrument_key=key, cutoff_ms=cutoff, rate=0.0, rate_provenance="TEST")
        if st["status"] == "OK":
            self.assertEqual(st["optional_context"]["status"]["max_pain"], "MATCHED_ZERO_WEIGHT")

    def test_a_capture_requested_for_another_date_is_never_the_current_observation(self):
        # the date comes from the REQUEST, not from the cutoff: a capture asked for yesterday cannot serve today even when received minutes ago
        put(self.root, "1_yday", "2026-12-29", at(9, 40), body("29-12-2026"), date="2026-12-07")
        cap = device.read_records(self.root, at(9, 41))["records"]
        self.assertEqual([c["meta"]["request_date"] for c in cap], ["2026-12-07"])
        captures = [ms.normalize_capture(r["meta"], r["body"]) for r in cap]
        res = ms.max_pain_direct(captures, "2026-12-29", at(9, 41))
        self.assertEqual((res["status"], res["reason"]), ("UNAVAILABLE", "MAX_PAIN_UNDERLYING_OR_EXPIRY_MISMATCH"))
        put(self.root, "2_today", "2026-12-29", at(9, 40, 30), body("29-12-2026", 64222.0), date="2026-12-08")
        cap2 = device.read_records(self.root, at(9, 41))["records"]
        res2 = ms.max_pain_direct([ms.normalize_capture(r["meta"], r["body"]) for r in cap2], "2026-12-29", at(9, 41))
        self.assertEqual((res2["status"], res2["value"]), ("MATCHED", 63722.0))      # latest bucket at or before 09:41 is 09:15 (= value - 500)


if __name__ == "__main__":
    unittest.main()
