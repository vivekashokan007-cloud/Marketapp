"""LABELLED SYNTHETIC constituent captures + monthly weights for the settlement-window tests. Production reads the same shapes from the
phone's own poll captures (V3 market-quote responses for the 14 index members) and the validated monthly weights file."""
import copy
from datetime import datetime, timedelta
import json
import os

import bnf_market_state_v1 as ms
import bnf_paper_entry_v1 as entry
from bnf_device_fixture import fixture_records

MEMBERS = [("HDFCBANK", 28.0), ("ICICIBANK", 24.0), ("AXISBANK", 9.0), ("SBIN", 8.5), ("KOTAKBANK", 8.0), ("FEDERALBNK", 3.5),
           ("INDUSINDBK", 3.2), ("BANKBARODA", 3.0), ("PNB", 2.8), ("IDFCFIRSTB", 2.6), ("AUBANK", 2.4), ("CANBK", 2.3),
           ("BANDHANBNK", 2.0), ("YESBANK", 0.7)]


def key_of(symbol):
    return "NSE_EQ|INE%s01" % (abs(hash(symbol)) % 10 ** 6 if False else sum(ord(c) * (i + 3) for i, c in enumerate(symbol)) % 10 ** 6)


def write_weights(files_dir, as_of="2026-11-30"):
    d = os.path.join(files_dir, "bnf_reference_v1")
    os.makedirs(d, exist_ok=True)
    doc = {"schema": "bnf_monthly_weights_v1", "status": "VALIDATED", "as_of_date": as_of, "label": "SYNTHETIC_TEST_WEIGHTS",
           "source_pdf_sha256": "a" * 64,
           "receipt_ms": ms.ist_to_ms(datetime.fromisoformat(as_of).replace(tzinfo=ms.IST) + timedelta(hours=18)),
           "members": [{"symbol": s, "isin": key_of(s).split("|")[1], "instrument_key": key_of(s), "weight_pct": w} for s, w in MEMBERS]}
    assert abs(sum(w for _, w in MEMBERS) - 100.0) < 1e-9
    with open(os.path.join(d, "weights_latest.json"), "w") as fh:
        json.dump(doc, fh)


def constituent_record(at_ms, rows, tag):
    """One V3 quotes capture carrying `rows` {symbol: (ltp, average_price, volume)} received at `at_ms`."""
    tmpl = next(r for r in fixture_records() if r["meta"]["endpoint"] == "/v3/market-quote/quotes")
    c = copy.deepcopy(tmpl)
    c["meta"]["capture_id"] = "SYNTH_CONST_%s_%d" % (tag, at_ms)
    c["meta"]["request_started_at"] = entry.device._db_ts(at_ms - 400)
    c["meta"]["response_received_at"] = entry.device._db_ts(at_ms)
    c["body"] = {"status": "success", "data": {
        "NSE_EQ:%s" % s: {"instrument_token": key_of(s), "symbol": s, "last_price": ltp, "average_price": avg, "volume": vol,
                          "timestamp": entry.market.ms_to_ist(at_ms - 150).isoformat(), "last_trade_time": str(at_ms - 400)}
        for s, (ltp, avg, vol) in rows.items()}}
    return c


def window_pair(start_ms, now_ms, vwap_over_ltp=1.0005, ltp0=1000.0, v0=1_000_000, dv=300_000):
    """Two captures bracketing the observed window part whose per-constituent VWAP is `vwap_over_ltp` x LTP (exactly, by
    construction of average_price x volume)."""
    a, b = {}, {}
    for i, (s, _w) in enumerate(MEMBERS):
        ltp = ltp0 + 17 * i
        pa = ltp * 0.999
        vwap = ltp * vwap_over_ltp
        va, vb = v0 + 1000 * i, v0 + 1000 * i + dv
        pb = (vwap * (vb - va) + pa * va) / vb
        a[s], b[s] = (ltp * 0.9995, pa, va), (ltp, pb, vb)
    return [constituent_record(start_ms + 2000, a, "A"), constituent_record(now_ms - 300, b, "B")]
