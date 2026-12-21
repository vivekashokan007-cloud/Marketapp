import copy
from datetime import datetime, timezone
import gzip
import hashlib
import json
import unittest
from uuid import UUID

import bnf_raw_training_panel_v1 as p

OWNER = "bfe6bd64-70f5-40d0-bade-37a7cf5422f0"
OTHER = "cd0b91de-3547-4d35-83b0-8301d162e182"
CUTOFF = "2026-12-18T12:00:00Z"


def row(i, *, day="2026-12-18", expiry="2026-12-29", start="09:19:59", receive="09:20:00",
        seen="09:20:20", token=100, count=3):
    # Synthetic fixture; preserve exact bytes including gzip, bytea and independent cloud clock.
    def ts(h):
        return day + "T" + h + "+05:30"
    def leg(n):
        return {"instrument_key": f"NSE_FO|{n}", "market_data": {"bid_price": 100, "ask_price": 105},
                "option_greeks": {"iv": 18}}
    doc = {"status": "success", "data": [{"underlying_key": p.INDEX, "expiry": expiry,
           "strike_price": 60000 + 100 * k, "call_options": leg(token + 2*k),
           "put_options": leg(token + 2*k+1)} for k in range(count)]}
    out = {"owner_id": OWNER, "capture_id": f"1790000000000_{UUID(int=i)}", "source": "upstox",
           "endpoint": p.ENDPOINT, "contract_expiry": expiry, "instrument_key": p.INDEX,
           "session_date": day, "request_params": {"instrument_key": p.INDEX, "expiry_date": expiry},
           "request_started_at": ts(start), "response_received_at": ts(receive), "first_seen_at": ts(seen),
           "http_status": 200, "result": "RECEIVED"}
    return body(out, doc)


def body(r, doc, raw=None):
    raw = json.dumps(doc).encode() if raw is None else raw
    g = gzip.compress(raw, mtime=0)
    return dict(r, original_body="\\x" + g.hex(), original_bytes=len(raw), stored_bytes=len(g),
                original_sha256=hashlib.sha256(raw).hexdigest(), body_encoding="gzip")


def decoded(r):
    return json.loads(gzip.decompress(bytes.fromhex(r["original_body"][2:])))


def read(*rows, cutoff=CUTOFF, **kw):
    return p.read_panel(rows, owner=OWNER, cutoff=cutoff, **kw)


class RawPanelTest(unittest.TestCase):
    def test_same_strike_different_expiry_retained(self):
        a, b = row(1), row(2, expiry="2027-01-25", token=200)
        x, bad = read(a, b)
        self.assertEqual({}, bad)
        self.assertEqual(2, len(x))
        self.assertEqual({60000, 60100, 60200}, set(x[1]["pairs"]))
        self.assertFalse(x[1]["expiry_calendar_covered"])
        self.assertTrue(x[0]["expiry_calendar_covered"])
        self.assertIsNone(x[0]["exchange_quote_time"])
        self.assertEqual("RECEIPT_RESEARCH_V2_CHAIN", x[0]["quote_basis"])
        self.assertEqual(2, len(p.coverage(x, bad)["observed_groups_only"]))

    def test_cutoff_uses_cloud_time_including_fraction(self):
        a = row(1, seen="09:20:20.000001")
        self.assertEqual({"NOT_KNOWN_AT_CUTOFF": 1}, read(a, cutoff="2026-12-18T09:20:20+05:30")[1])
        x, bad = read(a, cutoff="2026-12-18T09:20:20.000001+05:30")
        self.assertEqual({}, bad)
        self.assertIsNone(p.surface_at(x, session=a["session_date"], expiry=a["contract_expiry"],
                                      cutoff="2026-12-18T09:20:20+05:30"))
        self.assertEqual(x[0], p.surface_at(x, session=a["session_date"], expiry=a["contract_expiry"],
                                          cutoff="2026-12-18T09:20:21+05:30"))
        self.assertIsNone(p.surface_at(x, session=a["session_date"], expiry=a["contract_expiry"],
                                      cutoff="2026-12-18T09:25:01+05:30"))

    def test_dated_close_and_first_open(self):
        late = row(1, start="15:40:00", receive="15:44:59", seen="15:45:05")
        early = row(2, start="09:15:00", receive="09:15:01", seen="09:15:10")
        exp = row(3, expiry="2026-12-18", token=200, start="15:30:00", receive="15:30:01", seen="15:30:10")
        over = row(4, start="15:45:00", receive="15:45:01", seen="15:45:20")
        x, bad = read(late, early, exp, over)
        self.assertEqual({"OUTSIDE_CONTRACT_SESSION": 2}, bad)
        self.assertEqual(["09:15", "15:40"], [s["slot"].strftime("%H:%M") for s in x])
        self.assertEqual(79, p.coverage(x, bad)["observed_groups_only"][0]["expected_slots"])
        old = row(5, day="2026-12-04", start="15:39:50", receive="15:40:00", seen="15:40:05")
        self.assertEqual(78, p.coverage(*read(old))["observed_groups_only"][0]["expected_slots"])
        own = row(6, expiry="2026-12-18", token=200, start="15:29:55", receive="15:30:00", seen="15:30:05")
        self.assertEqual(76, p.coverage(*read(own))["observed_groups_only"][0]["expected_slots"])

    def test_unknown_calendar_day_and_holidays_refused(self):
        a = row(1, day="2027-01-04", expiry="2027-01-25")
        self.assertEqual({"CALENDAR_YEAR_NOT_COVERED": 1}, read(a, cutoff="2027-01-05T00:00:00Z")[1])
        a = row(1, day="2026-12-25")
        self.assertEqual({"NON_SESSION": 1}, read(a, cutoff="2026-12-26T00:00:00Z")[1])

    def test_irreconcilable_owner_and_duplicate_refuse_whole_panel(self):
        a = row(1)
        with self.assertRaisesRegex(p.Refused, "OWNER_MISMATCH"):
            read(a, dict(row(2), owner_id=OTHER))
        with self.assertRaisesRegex(p.Refused, "CAPTURE_ID_DUPLICATE"):
            read(a, a)
        with self.assertRaisesRegex(p.Refused, "RECEIPT_LIMIT"):
            read(a, row(2), max_receipts=1)

    def test_delivery_and_metadata_integrity(self):
        a = row(1)
        cases = [
            (dict(a, original_sha256="0"*64), "HASH_MISMATCH"),
            (dict(a, original_bytes=a["original_bytes"]-1), "RAW_SIZE_MISMATCH"),
            (dict(a, stored_bytes=a["stored_bytes"]+1), "BYTEA_INVALID"),
            (dict(a, body_encoding="base64"), "ENCODING_INVALID"),
            (dict(a, first_seen_at="2026-12-18T09:19:59+05:30"), "CLOCK_ORDER"),
            (dict(a, first_seen_at="2026-12-19T00:00:00+05:30"), "LATE_CLOUD_DAY"),
            (dict(a, contract_expiry="2027-01-25"), "REQUEST_IDENTITY_MISMATCH"),
            (dict(a, http_status=500), "RECEIPT_NOT_SUCCESS"),
            (dict(a, session_date="2026-12-17"), "SESSION_CLOCK_MISMATCH"),
            (dict(a, first_seen_at="2026-12-18T09:20:20"), "CLOCK_INVALID"),
        ]
        for r, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual({reason: 1}, read(r, cutoff="2026-12-19T12:00:00Z")[1])

    def test_malformed_body_and_partial_pairs(self):
        a = row(1)
        d = decoded(a); d["data"][0]["expiry"] = "2027-01-25"
        self.assertEqual({"CHAIN_ROW_IDENTITY_MISMATCH": 1}, read(body(a,d))[1])
        d = decoded(a); d["data"][1]["strike_price"] = d["data"][0]["strike_price"]
        self.assertEqual({"STRIKE_INVALID_OR_DUPLICATE": 1}, read(body(a,d))[1])
        d = decoded(a); d["data"][1]["put_options"]["instrument_key"] = d["data"][0]["call_options"]["instrument_key"]
        self.assertEqual({"TOKEN_INVALID_OR_DUPLICATE": 1}, read(body(a,d))[1])
        d = decoded(a); d["data"][1]["put_options"] = {}
        x, bad = read(body(a,d))
        self.assertEqual(1, x[0]["excluded_pair_count"])
        self.assertEqual(2, len(x[0]["pairs"]))
        self.assertEqual({"DUPLICATE_JSON_KEY": 1}, read(body(a,None,b'{"data":[],"data":[]}'))[1])
        self.assertEqual({"NONFINITE_JSON": 1}, read(body(a,None,b'{"data":NaN}'))[1])

    def test_cross_expiry_token_conflict_never_silently_collapses(self):
        x, bad = read(row(1), row(2, expiry="2027-01-25"))
        self.assertEqual([], x)
        self.assertEqual({"CROSS_RECEIPT_TOKEN_CONFLICT":2}, bad)
        self.assertEqual(2, len(read(row(1), row(2, day="2026-12-17", expiry="2027-01-25"))[0]))

    def test_target_exact_tokens_and_missing_denominator_first_whole_surface(self):
        a = row(1)
        b = row(2, start="10:20:01", receive="10:20:02", seen="10:20:23", count=2)
        c = row(3, start="10:20:30", receive="10:20:31", seen="10:20:42")
        d = row(4, expiry="2027-01-25", token=200, start="10:20:00", receive="10:20:00", seen="10:20:10")
        x, _ = read(c,d,a,b)
        origin = next(s for s in x if s["capture_id"] == a["capture_id"])
        t = "2026-12-18T10:20:00+05:30"
        out = p.pair_target(origin, x, target=t, evaluation_cutoff="2026-12-18T10:20:20+05:30")
        self.assertEqual((3,0,3), tuple(out[k] for k in ("requested","matched","missing")))
        out = p.pair_target(origin, x, target=t, evaluation_cutoff="2026-12-18T10:21:00+05:30")
        self.assertEqual((3,2,1), tuple(out[k] for k in ("requested","matched","missing")))
        self.assertEqual(b["capture_id"], out["target_capture_id"])
        self.assertEqual("RECEIPT_RESEARCH_ONLY", out["basis"])

    def test_legacy_clock_not_mistaken_for_future_server_stamped_marker(self):
        origin = row(1)
        later = dict(row(2,start="10:20:01",receive="10:20:02",seen="10:20:23"), first_seen_authority="SERVER_CLOCK_V1")
        x,bad=read(origin,later)
        self.assertEqual(p.LEGACY_CLOCK,x[0]["known_at_authority"])
        self.assertEqual(p.SERVER_CLOCK_MARKER,x[1]["known_at_authority"])
        c=p.coverage(x,bad)["observed_groups_only"][0]
        self.assertEqual((1,1),(c["legacy_unverified_clock_receipts"],c["server_clock_marked_receipts"]))
        target=p.pair_target(x[0],x,target="2026-12-18T10:20:00+05:30",evaluation_cutoff="2026-12-18T10:21:00+05:30")
        self.assertFalse(target["origin_clock_marked"])
        self.assertTrue(target["target_clock_marked"])
        self.assertEqual("RECEIPT_RESEARCH_ONLY",target["basis"])
        self.assertIn("CLOCK_MARKER_REQUIRES_VERIFIED_DB_GUARD_AND_AUTHORIZED_EXPORT",p.coverage(x,bad)["limitations"])

    def test_multiple_same_slot_receipts_deterministic_as_of(self):
        a = row(1)
        b = row(2, start="09:21:00", receive="09:21:01", seen="09:21:30")
        x, bad = read(b,a)
        self.assertEqual(2, len(x))
        self.assertEqual(1, p.coverage(x,bad)["observed_groups_only"][0]["slot_count"])
        self.assertEqual(a["capture_id"], p.surface_at(x, session=a["session_date"], expiry=a["contract_expiry"],
                         cutoff="2026-12-18T09:21:15+05:30")["capture_id"])
        self.assertEqual(b["capture_id"], p.surface_at(x, session=a["session_date"], expiry=a["contract_expiry"],
                         cutoff="2026-12-18T09:21:30+05:30")["capture_id"])


if __name__ == "__main__":
    unittest.main()
