"""Test helper: write the real Dec-4 raw captures in the app's on-device format (BnfRawCapture.record()).

The captures are REAL broker bytes (the redacted-subset fixture); only the on-disk wrapper is reproduced, so a
test through bnf_paper_entry_v1.poll_json exercises the same reader the phone uses."""
import gzip
import hashlib
import json
import os

import bnf_device_captures_v1 as device
import bnf_market_state_v1 as ms
from bnf_cp2_testlib import FIX


def fixture_records():
    with open(os.path.join(FIX, "captures_20261204.json")) as fh:
        return json.load(fh)


def write_device_files(files_dir, records=None, *, only=None):
    """Materialize records ({meta, body}) as bnf_raw_capture_v1/<id>.json + <id>.body.gz. `only` filters by endpoint."""
    d = os.path.join(files_dir, device.DIRECTORY)
    os.makedirs(d, exist_ok=True)
    n = 0
    for r in (records if records is not None else fixture_records()):
        m = r["meta"]
        if only is not None and m["endpoint"] not in only:
            continue
        body = json.dumps(r["body"], separators=(",", ":")).encode()
        cid = m["capture_id"]
        with open(os.path.join(d, cid + ".body.gz"), "wb") as fh:
            fh.write(gzip.compress(body))
        meta = {"schema": device.SCHEMA, "url": m["url"],
                "request_started_ms": ms.parse_db_ts_ms(m["request_started_at"]),
                "request_completed_ms": ms.parse_db_ts_ms(m["response_received_at"]),
                "http_status": 200, "body_bytes": len(body), "body_sha256": hashlib.sha256(body).hexdigest(),
                "body_file": cid + ".body.gz", "error": None}
        with open(os.path.join(d, cid + ".json"), "w") as fh:
            json.dump(meta, fh)
        n += 1
    return n


# ---------------------------------------------------------------------------------------------------------------
# SYNTHETIC later quotes. The repo holds real broker captures only for 2026-12-04 14:05 and 15:05. To exercise a
# multi-day hold, a restart and an exit we need fresh-looking V3 quotes at other instants. These are clones of REAL
# V3 capture bodies with (a) every timestamp the freshness gate reads moved to the new instant and (b) optionally all
# option prices shifted by a fixed number of points. They are labelled SYNTHETIC wherever they are used and are never
# a statement about what the market did.
import copy
from datetime import datetime as _dt


def _iso_ist(ms_):
    return ms.ms_to_ist(ms_).isoformat(timespec="milliseconds")


def shifted_quote_records(records, base_ms, new_ms, *, points=0.0, drop_keys=(), points_by_key=None, widen=0.0):
    """Clone the V3 quote captures received around `base_ms` to `new_ms`. `points` moves every option bid/ask/ltp.
    `drop_keys` removes those instrument_tokens from the clone (a leg with no fresh quote)."""
    out = []
    delta = new_ms - base_ms
    for r in records:
        m = r["meta"]
        if m["endpoint"] != "/v3/market-quote/quotes":
            continue
        began = ms.parse_db_ts_ms(m["request_started_at"])
        done = ms.parse_db_ts_ms(m["response_received_at"])
        if not (base_ms - 60_000 <= done <= base_ms + 10_000):
            continue
        c = copy.deepcopy(r)
        c["meta"]["capture_id"] = "SYNTH_%d_%s" % (new_ms, m["capture_id"])
        c["meta"]["request_started_at"] = device._db_ts(began + delta)
        c["meta"]["response_received_at"] = device._db_ts(done + delta)
        data = c["body"]["data"]
        for sym in list(data):
            row = data[sym]
            if row.get("instrument_token") in drop_keys:
                del data[sym]
                continue
            row["timestamp"] = _iso_ist(done + delta - 150)
            row["last_trade_time"] = str(done + delta - 400)
            if "OPT" in str(row.get("instrument_type", "")) or "CE" in sym or "PE" in sym:
                move = (points_by_key or {}).get(row.get("instrument_token"), points)
                for side in ("buy", "sell"):
                    for lvl in (row.get("depth") or {}).get(side, []):
                        # `widen` makes the market wide: bids fall, asks rise (a spread the ENTRY gates would refuse)
                        lvl["price"] = max(0.05, round(lvl["price"] + move + (widen if side == "sell" else -widen), 2))
                if isinstance(row.get("last_price"), (int, float)):
                    row["last_price"] = max(0.05, round(row["last_price"] + move, 2))
        out.append(c)
    return out


# ---------------------------------------------------------------------------------------------------------------------------------------------
# TEST-ONLY default: a reachable server that accepts every admission at once. Production admissions are PENDING REQUESTS that become positions only
# after the server accepts them (bnf_paper_entry_v1.apply_admission_result); tests of that behaviour set `entry.ADMISSION_SERVER = None`.
def _install_default_admission_server():
    import bnf_paper_entry_v1 as _entry
    if getattr(_entry, "ADMISSION_SERVER", None) is None and not getattr(_entry, "_ADMISSION_SERVER_TOUCHED", False):
        _entry.ADMISSION_SERVER = lambda files_dir, did, event: {"status": "ADMITTED"}
        _entry._ADMISSION_SERVER_TOUCHED = True


_install_default_admission_server()
