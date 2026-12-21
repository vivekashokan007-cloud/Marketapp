#!/usr/bin/env python3
"""Build the step-1 fixture from verified raw captures (box-side provenance tool).

Usage: python3 tools/build_bnf_step1_fixture.py <raw_dir_with_MANIFEST.jsonl> <spot_path.json> <cp1_snapshots.json> <out_dir>
Each raw body was decoded from mr_market_source_captures.original_body and verified against original_sha256.
The fixture keeps the exact original row objects for the selected instruments only (REDACTED_SUBSET), and records
both the full-body sha256 and the subset sha256. Nothing is synthesized except the file marked SYNTHETIC."""
import hashlib, json, os, sys
from datetime import datetime, timezone

RAW, SPOT, SNAPS, OUT = sys.argv[1:5]
DEC, JAN = "2026-12-29", "2027-01-25"
DEC_STRIKES = [64100.0, 64300.0, 64400.0, 64500.0, 64600.0, 64700.0]
EXTRA = {(DEC, 54800.0, "CE"), (DEC, 54800.0, "PE"), (JAN, 64500.0, "CE"), (JAN, 64500.0, "PE")}
CONTEXT = {"NSE_INDEX|Nifty Bank", "NSE_INDEX|India VIX", "NSE_FO|58872", "NSE_FO|54746", "NSE_FO|67070"}
CYCLES = (("2026-12-04 08:34:50", "2026-12-04 08:35:40"), ("2026-12-04 09:34:50", "2026-12-04 09:35:40"))

def canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":")).encode()

man = [json.loads(l) for l in open(os.path.join(RAW, "MANIFEST.jsonl"))]
def in_cycle(m):
    t = m["response_received_at"][:19]
    return any(a <= t <= b for a, b in CYCLES)
man = [m for m in man if in_cycle(m) or m["endpoint"] == "/instrument-master"]
master = next(json.load(open(os.path.join(RAW, m["capture_id"] + ".json"))) for m in man
              if m["endpoint"] == "/v2/option/contract")
want = set()
for r in master["data"]:
    k = (r["expiry"], float(r["strike_price"]), r["instrument_type"])
    if (r["expiry"] == DEC and k[1] in DEC_STRIKES) or k in EXTRA:
        want.add(r["instrument_key"])
caps = []
for m in sorted(man, key=lambda m: (m["response_received_at"], m["capture_id"])):
    body = json.load(open(os.path.join(RAW, m["capture_id"] + ".json")))
    ep = m["endpoint"]
    if ep == "/v3/market-quote/quotes":
        data = {s: r for s, r in body["data"].items() if r.get("instrument_token") in want | CONTEXT}
        if not data:
            continue
        sub = {"status": body["status"], "data": data}
    elif ep == "/v2/option/chain":
        sub = {"status": body["status"], "data": [r for r in body["data"] if
               (r.get("call_options") or {}).get("instrument_key") in want or (r.get("put_options") or {}).get("instrument_key") in want]}
    elif ep == "/v2/option/contract":
        sub = {"status": body["status"], "data": [r for r in body["data"] if r["instrument_key"] in want]}
    elif ep == "/instrument-master":
        sub = {k: body[k] for k in ("day", "receipt_ms", "source_url", "master_decoded_sha256")}
        sub["futures"] = [r for r in body["futures"] if r.get("underlying_symbol") == "BANKNIFTY"]
    elif ep.startswith("/v2/market/timings/"):
        sub = body
    else:
        continue
    meta = {k: m.get(k) for k in ("capture_id", "endpoint", "request_started_at", "response_received_at",
                                  "contract_expiry", "original_sha256", "original_bytes", "url")}
    meta.update(fixture_kind="REDACTED_SUBSET_OF_VERIFIED_RAW", subset_sha256=hashlib.sha256(canon(sub)).hexdigest())
    caps.append({"meta": meta, "body": sub})
os.makedirs(OUT, exist_ok=True)
json.dump(caps, open(os.path.join(OUT, "captures_20261204.json"), "w"), sort_keys=True, indent=0)
spot = [{"session_date": r["session_date"], "poll_ts": r["poll_ts"], "spot": float(r["bnf_spot"])}
        for r in json.load(open(SPOT)) if r.get("bnf_spot")]
json.dump(spot, open(os.path.join(OUT, "spot_path_20261105_20261204.json"), "w"), sort_keys=True, separators=(",", ":"))
snap = next(s for s in json.load(open(SNAPS)) if s["id"] == 9780)
ia = json.loads(snap["ia_primary"]) if isinstance(snap["ia_primary"], str) else snap["ia_primary"]
vb = json.loads(snap["v_by_index"]) if isinstance(snap["v_by_index"], str) else snap["v_by_index"]
json.dump({"id": snap["id"], "poll_ts": snap["poll_ts"], "top_level_action": snap["action"],
           "snapshot_index_authority_primary": {"authority_status": ia.get("authority_status"),
                                                "by_index": {"BNF": ia["by_index"]["BNF"]}},
           "verdict_by_index": {"BNF": vb["BNF"]},
           "source": "ml_brain_snapshots id 9780 via CP1 pinned export (SELECT)"},
          open(os.path.join(OUT, "b554_snapshot_9780.json"), "w"), sort_keys=True, indent=1)
print(len(caps), "captures;", len(want), "option contracts;", len(spot), "spot rows")
