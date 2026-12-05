#!/usr/bin/env python3
"""Step-1 replay: fixture -> bnf_market_state_v1 (adapter) -> bnf_premium_forecaster_v1 (M0a/M0b/M1) -> rupee P&L.

Usage: python3 tools/bnf_premium_replay.py <fixture_dir> <out_dir>
Deterministic; RESEARCH_ONLY (no recommendation/admission/order authority). Blueprint W3 (L174)."""
import csv, hashlib, json, os, sys
from collections import Counter
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))
import bnf_market_state_v1 as ms          # noqa: E402
import bnf_premium_forecaster_v1 as fc    # noqa: E402
import ev_v12_calendar as cal             # noqa: E402
import ev_v12_fees as fees                # noqa: E402

FIX, OUT = sys.argv[1:3]
RATE, RATE_PROV = 0.0, "SYNTHETIC_ZERO_RATE (no dated risk-free source pinned; DF=1)"
EXIT_WINDOW_MS = 150000    # REPLAY realization: exact-contract V3 snapshot with feed time within +/-150 s of t1
IST = ms.IST


def r6(x):
    if isinstance(x, float):
        return round(x, 6)
    if isinstance(x, dict):
        return {k: r6(v) for k, v in x.items()}
    if isinstance(x, list):
        return [r6(v) for v in x]
    return x


def t(day, hh, mm, ss=0, us=0):
    return ms.ist_to_ms(datetime(2026, 12, int(day[-2:]), hh, mm, ss, us, tzinfo=IST))


raw = json.load(open(os.path.join(FIX, "captures_20261204.json")))
caps = [ms.normalize_capture(c["meta"], c["body"]) for c in raw]
spot_path = [{"session_date": r["session_date"], "slot_ms": ms.parse_db_ts_ms(r["poll_ts"]), "spot": r["spot"]}
             for r in json.load(open(os.path.join(FIX, "spot_path_20261105_20261204.json")))]
snap = json.load(open(os.path.join(FIX, "b554_snapshot_9780.json")))
C = cal.DEFAULT_CALENDAR

b554 = ms.b554_bnf_decision(snap)
an = datetime.fromisoformat(b554["analysis_ts"])
T_B554 = ms.ist_to_ms(an)
T0 = t("2026-12-04", 14, 5, 31)
master = ms.option_master(caps, T0)
KEY = {(m["expiry"], m["strike"], m["option_type"]): k for k, m in master.items()}
DEC, JAN = "2026-12-29", "2027-01-25"
GRID = [(DEC, s, cp) for s in (64300.0, 64400.0, 64500.0, 64600.0, 64700.0) for cp in ("CE", "PE")]

CASES = [
    ("C1_VALID_DEC_GRID", "REPLAY", T0, GRID, {}),
    ("C2_REFUSED_AT_B554_ANALYSIS_TS", "REPLAY", T_B554, [(DEC, 64500.0, "CE")], {}),
    ("C3_REFUSED_STALE_QUOTE", "REPLAY", t("2026-12-04", 14, 7, 31), [(DEC, 64500.0, "CE")], {}),
    ("C4_REFUSED_2027_EXPIRY", "REPLAY", T0, [(JAN, 64500.0, "CE")], {}),
    ("C5_REFUSED_WIDE_SPREAD", "REPLAY", T0, [(DEC, 54800.0, "CE")], {}),
    ("C6_RESEARCH_QUOTE_V2_CHAIN", "REPLAY", T0, [(DEC, 64500.0, "CE")], {"use_research_quote": True}),
    ("C7_PARITY_FALLBACK_FUTURES_MASTER_WITHHELD", "REPLAY", T0, [(DEC, 64500.0, "CE")], {"use_futures_master": False}),
]
HORIZONS = ("60m", "120m", "next_session")


def realized(key, t1_ms, entry):
    """REPLAY outcome at the planned exit from the exact contract's later broker snapshot (bid side)."""
    rows, _later = ms._v3_rows(caps, key, t1_ms + EXIT_WINDOW_MS)
    if not rows:
        return {"status": "UNKNOWN", "reason": "NO_EXACT_CONTRACT_EXIT_QUOTE"}
    try:   # freshness judged at the exit snapshot's own receipt (b554 paper_broker_snapshot_v1 rules)
        q = ms.exec_quote(caps, key, rows[0][0]["receipt_ms"], max_rel_spread=1.0)
    except ms.StateRefused as e:
        return {"status": "UNKNOWN", "reason": "EXIT_QUOTE_INVALID:" + str(e)}
    if abs(q["times"]["feed_server_ts_ms"] - t1_ms) > EXIT_WINDOW_MS:
        return {"status": "UNKNOWN", "reason": "NO_EXACT_CONTRACT_EXIT_QUOTE_IN_WINDOW"}
    d1 = ms.ms_to_ist(t1_ms).date().isoformat()
    xf = fees.one_side_fee(q["bid"], 0.0, 1, entry["units"], d1)
    return {"status": "OBSERVED_REPLAY", "exit_bid": q["bid"], "exit_ask": q["ask"], "exit_fee_rupees": xf,
            "net_rupees": entry["units"] * (q["bid"] - entry["entry_ask"]) - entry["entry_fee_rupees"] - xf,
            "exit_capture_id": q["capture_id"], "exit_feed_server_ts_ms": q["times"]["feed_server_ts_ms"],
            "exit_http_receipt_ms": q["times"]["http_receipt_ms"], "label": "REPLAY"}


states, rows, refusals = [], [], Counter()
for case_id, label, cutoff, contracts, kw in CASES:
    day = ms.ms_to_ist(cutoff).date().isoformat()
    for spec in contracts:
        key = KEY[spec]
        st = ms.build_state(caps, instrument_key=key, cutoff_ms=cutoff, rate=RATE, rate_provenance=RATE_PROV, calendar=C, **kw)
        snapshot = st.pop("_snapshot", None)
        rec = {"case_id": case_id, "label": label, "contract": "%s %d %s" % (spec[0], spec[1], spec[2]), **st}
        if st["status"] in ("OK", "RESEARCH_ONLY"):
            q = dict(st["quote"], snapshot=snapshot)
            rec["admission_at_cutoff"] = ms.admission_evidence(q, cutoff, st["lot"]["lot_size"])
            rec["admission_at_cutoff_plus_120s"] = ms.admission_evidence(q, cutoff + 120000, st["lot"]["lot_size"])
        else:
            for r in st["reasons"]:
                refusals[r.split("|")[0]] += 1
        states.append(rec)
        if st["status"] not in ("OK", "RESEARCH_ONLY"):
            rows.append({"case_id": case_id, "label": label, "contract": rec["contract"], "instrument_key": key,
                         "horizon": "ALL", "status": "REFUSED", "reason": ";".join(st["reasons"])})
            continue
        hz = fc.supported_horizons(cutoff, st["identity"]["expiry"], C, HORIZONS)
        for h in HORIZONS:
            base = {"case_id": case_id, "label": label if st["status"] == "OK" else "RESEARCH_QUOTE_NOT_EXECUTION",
                    "contract": rec["contract"], "instrument_key": key, "horizon": h}
            if hz[h]["status"] != "OK":
                refusals[hz[h]["reason"]] += 1
                rows.append(dict(base, status="REFUSED", reason=hz[h]["reason"]))
                continue
            try:
                m1 = fc.fit_m1(spot_path, cutoff_ms=cutoff, session_date=day, horizon=hz[h])
            except fc.EvidenceError as e:
                m1 = None
                refusals["M1:" + str(e)] += 1
            try:
                ev = fc.evaluate_arms(st, hz[h], fee_fn=fees.one_side_fee, m1=m1, calendar=C)
            except (fc.EvidenceError, ms.StateRefused, fees.FeeUnavailable) as e:
                refusals[str(e)] += 1
                rows.append(dict(base, status="REFUSED", reason=str(e)))
                continue
            real = realized(key, hz[h]["t1_ms"], ev) if st["status"] == "OK" else {"status": "NOT_SCORED_RESEARCH_QUOTE"}
            rows.append(dict(base, status="OK", reason="", t1_ist=hz[h]["t1_ist"], units=ev["units"],
                             entry_ask=ev["entry_ask"], entry_bid=ev["entry_bid"], entry_fee=ev["entry_fee_rupees"],
                             forward=ev["forward"], forward_source=ev["forward_source"], iv=ev["solved_iv_decimal"],
                             haircut_pts=ev["exit_haircut_points"], worst_case_loss=ev["planned_worst_case_loss_rupees"],
                             m0a_net=ev["m0a"]["net_rupees"], m0b_exit_bid=ev["m0b"]["exit_bid"], m0b_net=ev["m0b"]["net_rupees"],
                             m1_mean=(ev.get("m1") or {}).get("mean"), m1_median=(ev.get("m1") or {}).get("median"),
                             m1_var10=(ev.get("m1") or {}).get("p10_var10"), m1_p_pos=(ev.get("m1") or {}).get("prob_positive"),
                             m1_sessions=",".join(m1["sessions_used"]) if m1 else "", m1_rv_per_min=m1["rv_per_minute"] if m1 else None,
                             realized_status=real["status"], realized_exit_bid=real.get("exit_bid"),
                             realized_net=real.get("net_rupees"), realized_reason=real.get("reason", "")))

os.makedirs(OUT, exist_ok=True)
rows = [r6(r) for r in rows]
cols = ["case_id", "label", "contract", "instrument_key", "horizon", "status", "reason", "t1_ist", "units", "entry_ask",
        "entry_bid", "entry_fee", "forward", "forward_source", "iv", "haircut_pts", "worst_case_loss", "m0a_net",
        "m0b_exit_bid", "m0b_net", "m1_mean", "m1_median", "m1_var10", "m1_p_pos", "m1_sessions", "m1_rv_per_min",
        "realized_status", "realized_exit_bid", "realized_net", "realized_reason"]
with open(os.path.join(OUT, "step1_forecasts.csv"), "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore"); w.writeheader(); w.writerows(rows)
with open(os.path.join(OUT, "step1_forecasts.jsonl"), "w") as f:
    for r in rows: f.write(json.dumps(r, sort_keys=True) + "\n")
with open(os.path.join(OUT, "step1_states.jsonl"), "w") as f:
    for s in states: f.write(json.dumps(r6(s), sort_keys=True, default=str) + "\n")
ident = ms.verify_multi_expiry_identity(master, caps)
inputs = {n: hashlib.sha256(open(os.path.join(FIX, n), "rb").read()).hexdigest() for n in sorted(os.listdir(FIX))}
ok_rows = [r for r in rows if r["status"] == "OK" and r["label"] == "REPLAY"]
score = {"version": fc.STEP1_VERSION, "authority": "RESEARCH_ONLY", "input_sha256": inputs,
         "b554_decision_from_by_index_BNF": b554, "multi_expiry_identity": ident,
         "session_timing_nfo": ms.session_timing(caps, "2026-12-04", T0),
         "counts": {"states": len(states), "states_ok": sum(s["status"] == "OK" for s in states),
                    "states_research_only": sum(s["status"] == "RESEARCH_ONLY" for s in states),
                    "states_refused": sum(s["status"] == "REFUSED" for s in states),
                    "forecast_rows_ok_replay": len(ok_rows),
                    "realized_observed": sum(r["realized_status"] == "OBSERVED_REPLAY" for r in ok_rows)},
         "refusal_reason_counts": dict(sorted(refusals.items())),
         "claim": "NONE: one session, one decision time; development smoke output only (blueprint L158-L162)"}
json.dump(r6(score), open(os.path.join(OUT, "step1_scorecard.json"), "w"), sort_keys=True, indent=1)
print(json.dumps(score["counts"], sort_keys=True)); print(json.dumps(score["refusal_reason_counts"], sort_keys=True))
