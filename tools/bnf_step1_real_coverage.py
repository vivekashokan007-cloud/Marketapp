#!/usr/bin/env python3
"""Real-data coverage for forecast step 1 over a directory of verified raw captures (raw/<capture_id>.json +
MANIFEST.jsonl, decoded from mr_market_source_captures.original_body and sha256-verified).

Usage: python3 tools/bnf_step1_real_coverage.py <raw_dir> <out_json>
Reports: multi-expiry identity, per-cycle K0-grid state status + reason codes, futures BBO vs same-strike parity
forward, V2 chain IV (percent) vs solved Black-76 IV (decimal). Coverage only; no performance claim."""
import json, os, sys
from collections import Counter
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))
import bnf_market_state_v1 as ms          # noqa: E402
import bnf_premium_forecaster_v1 as fc    # noqa: E402

RAW, OUT = sys.argv[1:3]
caps = []
for line in open(os.path.join(RAW, "MANIFEST.jsonl")):
    m = json.loads(line)
    caps.append(ms.normalize_capture(m, json.load(open(os.path.join(RAW, m["capture_id"] + ".json")))))
cycles = sorted({max(c["receipt_ms"] for c in caps if c["endpoint"] == "/v3/market-quote/quotes"
                     and abs(c["receipt_ms"] - x["receipt_ms"]) < 60000) for x in caps if x["endpoint"] == "/v3/market-quote/quotes"})
out = {"raw_captures": len(caps), "endpoints": dict(Counter(c["endpoint"] for c in caps)), "cycles": []}
last_master = None
for cyc in cycles:
    cutoff = cyc + 1000
    try:
        master = ms.option_master(caps, cutoff)
    except ms.StateRefused as e:
        out["cycles"].append({"cutoff_ist": ms.ms_to_ist(cutoff).isoformat(), "status": str(e)}); continue
    last_master = master
    sp = ms.spot(caps, cutoff)["spot"]
    dec = sorted({v["strike"] for v in master.values() if v["expiry"] == "2026-12-29"})
    k0 = min(dec, key=lambda k: abs(k - sp))
    grid = [(s, cp) for s in (k0 - 200, k0 - 100, k0, k0 + 100, k0 + 200) for cp in ("CE", "PE")]
    rec = {"cutoff_ist": ms.ms_to_ist(cutoff).isoformat(), "spot": sp, "k0_by_spot": k0, "contracts": len(grid),
           "status": Counter(), "reasons": Counter(), "forward_sources": Counter(), "futures_minus_parity": [],
           "iv_solved_minus_v2_points": []}
    for s, cp in grid:
        key = next(k for k, v in master.items() if (v["expiry"], v["strike"], v["option_type"]) == ("2026-12-29", s, cp))
        st = ms.build_state(caps, instrument_key=key, cutoff_ms=cutoff, rate=0.0, rate_provenance="SYNTHETIC_ZERO_RATE")
        rec["status"][st["status"]] += 1
        for r in st["reasons"]:
            rec["reasons"][r.split("|")[0]] += 1
        if st["status"] != "OK":
            continue
        f = st["forward"]
        rec["forward_sources"][f["forward_source"]] += 1
        if "parity_crosscheck" in f:
            rec["futures_minus_parity"].append(round(f["parity_crosscheck"]["futures_minus_parity_points"], 3))
        iv = fc.solve_iv(st["quote"]["mid"], f["forward"], s, st["tau_entry_years"], cp, st["discount"]["df"])
        try:
            rq = ms.research_quote(caps, key, cutoff)
            if rq["v2_iv_percent"]:
                rec["iv_solved_minus_v2_points"].append(round(100 * iv - rq["v2_iv_percent"], 3))
        except ms.StateRefused:
            pass
    for k in ("status", "reasons", "forward_sources"):
        rec[k] = dict(rec[k])
    out["cycles"].append(rec)
out["multi_expiry_identity"] = ms.verify_multi_expiry_identity(last_master, caps) if last_master else None
out["futures_master_rows"] = [{k: r.get(k) for k in ("instrument_key", "trading_symbol", "expiry", "lot_size", "tick_size")}
                              for r in ms.futures_master_rows(caps, max(c["receipt_ms"] for c in caps))]
json.dump(out, open(OUT, "w"), indent=1, sort_keys=True)
print(json.dumps({k: out[k] for k in ("raw_captures", "endpoints")}, sort_keys=True))
for c in out["cycles"]: print(json.dumps(c, sort_keys=True))
print(json.dumps({k: v for k, v in out["multi_expiry_identity"].items() if k != "mismatches"}, sort_keys=True))
