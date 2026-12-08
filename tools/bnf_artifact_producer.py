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
FORMAT_V2 = "bnf_artifact_bundle_v2"
PRODUCER = "tools/bnf_artifact_producer.py"
SESSION_OPEN = (9, 15)


def load_obs(raw_dir, *, session):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, "batch_*.json"))):
        with open(f) as fh:
            rows += json.load(fh)
    cutoff = session_open_ms(session)
    rows = [r for r in rows if r.get("poll_ms") is not None and r["poll_ms"] < cutoff]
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


def fit_one_expiry(obs, *, session, expiry, overnight_ratio, dte_half, k, cutoff):
    anchor = cutoff + 30 * 60_000                               # 09:45: first entry slot, used only to enumerate horizons
    horizons = fc.projection_horizons(anchor, expiry, C)
    dte_ix = {(o["instrument_key"], o["t_ms"]): o["dte_days"] for o in obs}
    tgt_dte = (date.fromisoformat(expiry) - date.fromisoformat(session)).days
    arts, report = {}, {}
    context = {"target_dte": tgt_dte, "dte_half": dte_half, "target_session": session, "k_draws": k,
               "overnight_daily_share_basis": "F1_OBSERVED_CLOSE_OPEN_ESTIMATE"}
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
        # Overnight accounting is per horizon: the fit carries the PER-BOUNDARY ratio (variance of one overnight gap over
        # one full day's intraday variance) and the engine derives each horizon's overnight share from its own
        # boundaries and trading minutes at path-construction time. The scalar below is the share at THIS horizon's
        # entry-clock alignment (informational / legacy readers).
        art = se.fit_m2_cross_expiry(cond, cutoff_ms=cutoff, session_date=session, horizon_name=name, expiry=expiry,
                                     expiry_regime="MONTHLY", k=k, calendar=C, evidence_time_basis=leg.CLOCK_BASIS,
                                     overnight_variance_share=(se.overnight_share_for_horizon(
                                         overnight_ratio, fc.session_horizon_count(name) if name.startswith("sessions_") else 1,
                                         se.FULL_DAY_MINUTES * (fc.session_horizon_count(name) if name.startswith("sessions_") else 1))
                                         if multi else None),
                                     overnight_boundary_ratio=overnight_ratio if multi else None,
                                     fit_context=dict(context, horizon=name), seal_version=se.SEAL_VERSION_V2)
        report[name] = {"status": art.get("status"), "reasons": art.get("reasons"), "n_pairs_available": len(cond),
                        "n_pairs_used": art.get("n_pairs"), "n_independent_sessions": art.get("n_independent_sessions"),
                        "artifact_id": art.get("artifact_id"), "model_cutoff_ms": art.get("model_cutoff_ms")}
        if art.get("status") == "OK":
            assert art["model_cutoff_ms"] < cutoff
            se.validate_artifact(art, cutoff_ms=cutoff, horizon_name=name)
            arts[name] = art
    return arts, report


def daily_share_from_overnight_measurement(measurement, *, session):
    """Convert measured gap-equivalent trading seconds to a full-session variance share."""
    try:
        seconds = measurement["overnight_variance_share"]["equivalent_extra_trading_seconds_r"]
    except (KeyError, TypeError) as exc:
        raise ValueError("OVERNIGHT_MEASUREMENT_MISSING") from exc
    if not fc.is_finite_number(seconds) or seconds < 0:
        raise ValueError("OVERNIGHT_MEASUREMENT_INVALID")
    pairs = measurement.get("pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError("OVERNIGHT_MEASUREMENT_DATES_MISSING")
    try:
        last_session = max(date.fromisoformat(pair["d_next"]) for pair in pairs)
        target_session = date.fromisoformat(session)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("OVERNIGHT_MEASUREMENT_DATES_INVALID") from exc
    if last_session >= target_session:
        raise ValueError("OVERNIGHT_MEASUREMENT_NOT_CAUSAL")
    full_session_seconds = se.FULL_DAY_MINUTES * 60.0
    return seconds / (seconds + full_session_seconds)


def produce(obs, *, session, expiries, daily_overnight_share, dte_half=5, k=fc.M1_K, now_ms=None):
    """Bundle v2 (transport-stable): the sealed artifacts travel as ONE raw JSON string (`payload`) whose SHA-256 is
    published beside it. Intermediaries that parse the outer object (PostgREST, org.json) cannot change a byte of the
    payload; every artifact inside also carries a v2 (numeric-normalised) seal, so even a re-serialisation that rewrites
    64500.0 as 64500 still verifies. Several expiries per bundle (repeat --expiry)."""
    cutoff = session_open_ms(session)
    ratio = se.boundary_ratio_from_daily_share(daily_overnight_share)
    arts, reports = {}, {}
    for expiry in expiries:
        arts[expiry], reports[expiry] = fit_one_expiry(obs, session=session, expiry=expiry, overnight_ratio=ratio,
                                                       dte_half=dte_half, k=k, cutoff=cutoff)
    payload = canonical({"artifacts": arts})
    cutoffs = [a["model_cutoff_ms"] for hs in arts.values() for a in hs.values()]
    return {"format": FORMAT_V2, "session_date": session, "expiries": sorted(expiries), "produced_ms": now_ms,
            "producer": PRODUCER, "evidence_clock": leg.CLOCK_BASIS, "canonical": "bnf_canon_v2",
            "training_cutoff_ms": {"min": min(cutoffs) if cutoffs else None, "max": max(cutoffs) if cutoffs else None},
            "overnight": {"daily_share": daily_overnight_share, "boundary_ratio": ratio,
                          "accounting": "PER_HORIZON_FROM_BOUNDARIES_AND_TRADING_MINUTES"},
            "fit_report": reports, "payload_sha256": hashlib.sha256(payload.encode()).hexdigest(), "payload": payload}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("raw_dir")
    ap.add_argument("out_json")
    ap.add_argument("--session", required=True)
    ap.add_argument("--expiry", required=True, action="append", help="repeat for every eligible expiry")
    ap.add_argument("--overnight-json", required=True,
                    help="measured F1 overnight variance share file (tools/overnight_variance_share.py output)")
    ap.add_argument("--dte-half", type=int, default=5)
    ap.add_argument("--k", type=int, default=fc.M1_K)
    ap.add_argument("--produced-ms", type=int, required=True, help="explicit production time (no hidden clock)")
    a = ap.parse_args()
    obs, verdict, _ = load_obs(a.raw_dir, session=a.session)
    with open(a.overnight_json) as fh:
        share = daily_share_from_overnight_measurement(json.load(fh), session=a.session)
    out = produce(obs, session=a.session, expiries=a.expiry, daily_overnight_share=share, dte_half=a.dte_half, k=a.k,
                  now_ms=a.produced_ms)
    with open(a.out_json, "w") as fh:
        fh.write(canonical(out))
    pay = json.loads(out["payload"])["artifacts"]
    for e in sorted(pay):
        print("bundle %s expiry=%s horizons_ok=%d %s" % (a.session, e, len(pay[e]), sorted(pay[e])))
    print("payload_sha256=%s bytes=%d" % (out["payload_sha256"][:16], len(out["payload"])))
    for e, rep in sorted(out["fit_report"].items()):
        for name, r in sorted(rep.items()):
            if r["status"] != "OK":
                print("  %s %-12s %s %s" % (e, name, r["status"], r.get("reason") or r.get("reasons")))


if __name__ == "__main__":
    main()
