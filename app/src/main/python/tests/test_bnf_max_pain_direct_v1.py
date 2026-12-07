"""Upstox max pain is used DIRECTLY and only when it matches the underlying, the contract's expiry and the observation time (owner 2026-12-07).
It carries zero decision weight; it is recorded with provenance, or refused with a precise reason -- never recomputed, never substituted."""
import os
import sys
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import bnf_market_state_v1 as ms  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402

# the real 2026-12-07 Upstox body shape for NSE_INDEX|Nifty Bank, expiry 2027-09-28, bucket_interval 60
BODY = {"status": "success", "data": {"instrument_key": "NSE_INDEX|Nifty Bank", "expiry_date": "28-09-2027", "max_pain": 57000.0,
        "spot_closing_price": 64265.6, "insights": [{"max_pain": 57000.0, "spot_price": 64174.65, "time": "09:15"},
        {"max_pain": 57500.0, "spot_price": 63860.55, "time": "10:15"}, {"max_pain": 58000.0, "spot_price": 63973.7, "time": "11:15"},
        {"max_pain": 58500.0, "spot_price": 63821.1, "time": "12:15"}, {"max_pain": 59000.0, "spot_price": 63887.4, "time": "13:15"},
        {"max_pain": 59500.0, "spot_price": 63913.4, "time": "14:15"}, {"max_pain": 60000.0, "spot_price": 64091.4, "time": "15:15"}]}}


def t(h, m, s=0):
    return ms.ist_to_ms(datetime(2026, 12, 7, h, m, s, tzinfo=IST))


def cap(body, receipt, cid="c1"):
    return {"capture_id": cid, "endpoint": "/v2/market/max-pain", "request_started_ms": receipt - 100, "receipt_ms": receipt, "sha256": "x", "url": None,
            "contract_expiry": None, "body": body}


class MaxPain(unittest.TestCase):
    def test_matched_value_is_the_latest_bucket_at_or_before_the_cutoff_and_carries_provenance(self):
        r = ms.max_pain_direct([cap(BODY, t(14, 30))], "2027-09-28", t(14, 45))
        self.assertEqual((r["status"], r["value"], r["bucket_ist"][11:16]), ("MATCHED", 59500.0, "14:15"))      # 15:15 is after the cutoff: not used
        self.assertFalse(r["recomputed_from_chain"])
        self.assertEqual((r["source"], r["underlying"]), ("UPSTOX_V2_MARKET_MAX_PAIN_DIRECT", "NSE_INDEX|Nifty Bank"))

    def test_a_response_received_after_the_cutoff_is_not_causal(self):
        late = ms.max_pain_direct([cap(BODY, t(15, 20))], "2027-09-28", t(14, 45))                              # received AFTER the cutoff
        self.assertEqual((late["status"], late["reason"]), ("UNAVAILABLE", "MAX_PAIN_NOT_CAPTURED"))
        # a response received after a bucket's time but whose cutoff precedes that bucket does not leak the later bucket
        r = ms.max_pain_direct([cap(BODY, t(15, 20))], "2027-09-28", t(15, 20))
        self.assertEqual(r["value"], 60000.0)

    def test_wrong_expiry_or_underlying_is_refused_never_substituted(self):
        self.assertEqual(ms.max_pain_direct([cap(BODY, t(14, 0))], "2026-12-29", t(14, 45))["reason"], "MAX_PAIN_UNDERLYING_OR_EXPIRY_MISMATCH")
        other = {"status": "success", "data": dict(BODY["data"], instrument_key="NSE_INDEX|Nifty 50")}
        self.assertEqual(ms.max_pain_direct([cap(other, t(14, 0))], "2027-09-28", t(14, 45))["reason"], "MAX_PAIN_UNDERLYING_OR_EXPIRY_MISMATCH")

    def test_no_capture_and_a_stale_bucket_have_their_own_reasons(self):
        self.assertEqual(ms.max_pain_direct([], "2027-09-28", t(14, 45))["reason"], "MAX_PAIN_NOT_CAPTURED")
        early = dict(BODY, data=dict(BODY["data"], insights=BODY["data"]["insights"][:2]))
        r = ms.max_pain_direct([cap(early, t(14, 0))], "2027-09-28", t(14, 45))
        self.assertEqual(r["reason"], "MAX_PAIN_BUCKET_NOT_CURRENT")

    def test_optional_context_records_it_at_zero_weight(self):
        d = {"max_pain": ms.max_pain_direct([cap(BODY, t(14, 30))], "2027-09-28", t(14, 45))}
        oc = ms.optional_context(details=d)
        self.assertEqual((oc["weights"]["max_pain"], oc["status"]["max_pain"]), (0.0, "MATCHED_ZERO_WEIGHT"))
        self.assertEqual(ms.optional_context()["status"]["max_pain"], "MISSING_ZERO_WEIGHT")


if __name__ == "__main__":
    unittest.main()
