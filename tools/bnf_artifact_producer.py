#!/usr/bin/env python3
"""Off-phone PRODUCER of the dated BNF forecast artifact bundle (the file the phone installs for one session).

    python3 -I tools/bnf_artifact_producer.py RAW_DIR OUT.json --session 2026-12-04 --expiry 2026-12-29 \
        [--overnight-json research/bnf_legacy_panel_20261205/out_v2/overnight_f1.json] [--dte-half 5] [--k 64]

What it does (SELECT-only upstream; this script performs no network or database access):
  RAW_DIR batches (legacy bnfChain exports, bnf_legacy_evidence_v1 clock) -> observations -> pairs per horizon ->
  se.fit_m2_cross_expiry fitted with ONLY evidence labelled before the session's first possible poll (09:15 IST) ->
  sealed artifacts for every horizon the calendar supports -> one bundle, hashed.

Causality: model_cutoff_ms < session open for every artifact; the installer re-checks it on the phone.
Authority: the bundle is RESEARCH_CLOCK evidence (legacy poll clock). It can drive a recommendation; fills and exits
still require fresh exact-contract BROKER_SNAPSHOT_V3 quotes (enforced downstream, not here).
Publication is the owner's step: upload the bundle JSON as app_config key  bnf_artifacts_<session>  (the app pulls it).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("BNF_PY", os.path.join(HERE, "..", "app", "src", "main", "python")))

import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_calendar as cal                 # noqa: E402

C = cal.DEFAULT_CALENDAR
FORMAT = "bnf_artifact_bundle_v1"
PRODUCER = "tools/bnf_artifact_producer.py"
SESSION_OPEN = (9, 15)


def load_obs(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, "batch_*.json"))):
        with open(f) as fh:
            rows += json.load(fh)
    rows.sort(key=lambda r: (r["session_date"], r["poll_ms"]))
    snaps = [leg.normalize_snapshot({
        "snapshot_id": r["snapshot_id"], "session_date": r["session_date"], "poll_ms": r["poll_ms"],
        "saved_now_ms": r.get("saved_now_ms"), "db_arrival_ms": r.get("db_arrival_ms"),
        "expiry": r.get("expiry"), "atm": r.get("atm"), "spot": r.get("spot"), "legs": r.get("legs")}) for r in rows]
    verdict = leg.iv_unit_verdict(snaps, calendar=C)
    if verdict["status"] != "VERIFIED":
        raise SystemExit("IV unit unverified: %r" % verdict)
    obs, diag = leg.observations(snaps, iv_verdict=verdict)
    return obs, verdict, diag


def session_open_ms(session):
    y, m, d = (int(x) for x in session.split("-"))
    return ms.ist_to_ms(datetime(y, m, d, SESSION_OPEN[0], SESSION_OPEN[1], tzinfo=ms.IST))


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def produce(obs, *, session, expiry, overnight_share, dte_half=5, k=fc.M1_K, now_ms=None):
    cutoff = session_open_ms(session)
    anchor = cutoff + 30 * 60_000                               # 09:45: first entry slot, used only to enumerate horizons
    horizons = fc.projection_horizons(anchor, expiry, C)
    dte_ix = {(o["instrument_key"], o["t_ms"]): o["dte_days"] for o in obs}
    tgt_dte = (date.fromisoformat(expiry) - date.fromisoformat(session)).days
    arts, report = {}, {}
    for name, h in horizons.items():
        if h.get("status") != "OK":
            report[name] = {"status": "HORIZON_REFUSED", "reason": h.get("reason")}
            continue
        try:
            pairs = se.m2_pairs_from_observations(obs, horizon_name=name, calendar=C)
        except fc.EvidenceError as e:
            report[name] = {"status": "PAIRS_REFUSED", "reason": str(e)}
            continue
        cond = [p for p in pairs if tgt_dte - dte_half <= dte_ix.get((p["instrument_key"], p["t0_ms"]), -1) <= tgt_dte + dte_half]
        multi = name not in ("60m", "120m")
        art = se.fit_m2_cross_expiry(cond, cutoff_ms=cutoff, session_date=session, horizon_name=name, expiry=expiry,
                                     expiry_regime="MONTHLY", k=k, calendar=C, evidence_time_basis=leg.CLOCK_BASIS,
                                     overnight_variance_share=overnight_share if multi else None)
        report[name] = {"status": art.get("status"), "reasons": art.get("reasons"), "n_pairs_available": len(cond),
                        "n_pairs_used": art.get("n_pairs"), "n_independent_sessions": art.get("n_independent_sessions"),
                        "artifact_id": art.get("artifact_id")}
        if art.get("status") == "OK":
            assert art["model_cutoff_ms"] < cutoff
            se.validate_artifact(art, cutoff_ms=cutoff, horizon_name=name)
            arts[name] = art
    body = {expiry: arts}
    return {"format": FORMAT, "session_date": session, "expiry": expiry, "produced_ms": now_ms,
            "model_cutoff_ms": cutoff, "producer": PRODUCER, "evidence_clock": leg.CLOCK_BASIS,
            "overnight_variance_share": overnight_share, "fit_report": report,
            "artifacts": body, "artifacts_sha256": hashlib.sha256(canonical(body).encode()).hexdigest()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("raw_dir")
    ap.add_argument("out_json")
    ap.add_argument("--session", required=True)
    ap.add_argument("--expiry", required=True)
    ap.add_argument("--overnight-json", required=True,
                    help="measured F1 overnight variance share file (tools/overnight_variance_share.py output)")
    ap.add_argument("--dte-half", type=int, default=5)
    ap.add_argument("--k", type=int, default=fc.M1_K)
    ap.add_argument("--produced-ms", type=int, required=True, help="explicit production time (no hidden clock)")
    a = ap.parse_args()
    obs, verdict, _ = load_obs(a.raw_dir)
    with open(a.overnight_json) as fh:
        share = json.load(fh)["overnight_variance_share"]["r"]
    out = produce(obs, session=a.session, expiry=a.expiry, overnight_share=share, dte_half=a.dte_half, k=a.k,
                  now_ms=a.produced_ms)
    with open(a.out_json, "w") as fh:
        fh.write(canonical(out))
    ok = sorted(out["artifacts"][a.expiry])
    print("bundle %s expiry=%s horizons_ok=%d %s sha=%s" % (a.session, a.expiry, len(ok), ok, out["artifacts_sha256"][:16]))
    for name, r in sorted(out["fit_report"].items()):
        if r["status"] != "OK":
            print("  %-14s %s %s" % (name, r["status"], r.get("reason") or r.get("reasons")))


if __name__ == "__main__":
    main()
