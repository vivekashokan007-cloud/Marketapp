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
import math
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
        report[name]["pair_stats"] = pair_stats(cond)
        report[name]["entry_time_coverage"] = pair_time_coverage(cond)
        if multi:
            report[name]["dependence"] = dependence_report(cond, horizon_sessions=fc.session_horizon_count(name))
        if art.get("status") == "OK":
            assert art["model_cutoff_ms"] < cutoff
            se.validate_artifact(art, cutoff_ms=cutoff, horizon_name=name)
            arts[name] = art
    return arts, report


OVERNIGHT_PROVENANCE_VERSION = "overnight_measurement_provenance_v1"


def overnight_measurement_digest(raw_bytes):
    return hashlib.sha256(raw_bytes).hexdigest()


def _iso_utc_ms(text):
    d = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("naive timestamp")
    return int(d.timestamp() * 1000)


def verify_overnight_provenance(measurement, provenance, *, raw_bytes, session, as_of_ms):
    """Fail-closed as-of check for the overnight measurement used by a production decision at `as_of_ms` for target `session`.

    What it can prove (and what it cannot):
      * the sidecar describes THIS file (sha256 of its exact bytes);
      * every measured pair ended on a session strictly before the target session (data_cutoff recomputed from the pairs, never trusted);
      * the estimate is not used before `available_from_ms`, the commit time of the measurement in the repository -- an UPPER BOUND on when
        the estimate existed (the compute time itself was never recorded, and nothing here invents one). A replay of any decision made before
        it is refused: the parameter did not provably exist then;
      * it does NOT prove the measurement's raw inputs were each available at their own time: the pairs use the device poll clock
        (DEVICE_POLL_CLOCK_RESEARCH_PROXY), not an exchange timestamp."""
    if not isinstance(provenance, dict) or provenance.get("version") != OVERNIGHT_PROVENANCE_VERSION:
        raise ValueError("OVERNIGHT_PROVENANCE_MISSING")
    if provenance.get("measurement_sha256") != overnight_measurement_digest(raw_bytes):
        raise ValueError("OVERNIGHT_PROVENANCE_DIGEST_MISMATCH")
    pairs = measurement.get("pairs")
    try:
        cutoff = max(date.fromisoformat(pair["d_next"]) for pair in pairs).isoformat()
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("OVERNIGHT_MEASUREMENT_DATES_INVALID") from exc
    if provenance.get("data_cutoff_session") != cutoff:
        raise ValueError("OVERNIGHT_PROVENANCE_CUTOFF_MISMATCH")
    avail = provenance.get("available_from_ms")
    if not isinstance(avail, int) or isinstance(avail, bool) or avail <= 0:
        raise ValueError("OVERNIGHT_PROVENANCE_AVAILABILITY_MISSING")
    if as_of_ms is None or as_of_ms < avail:
        raise ValueError("OVERNIGHT_PARAMETER_NOT_YET_AVAILABLE")
    if cutoff >= session:
        raise ValueError("OVERNIGHT_MEASUREMENT_NOT_CAUSAL")
    return {"version": OVERNIGHT_PROVENANCE_VERSION, "measurement_sha256": provenance["measurement_sha256"], "data_cutoff_session": cutoff,
            "available_from_ms": avail, "available_from_basis": provenance.get("available_from_basis"),
            "clock_basis": measurement.get("clock_basis"), "measurement_status": measurement.get("status"),
            "measurement_version": measurement.get("version"), "session_pairs": len(pairs)}


def daily_share_from_overnight_measurement(measurement, *, session, provenance=None, raw_bytes=None, as_of_ms=None):
    """Convert measured gap-equivalent trading seconds to a full-session variance share, after the as-of provenance check.
    `equivalent_extra_trading_seconds_r` is gap variance / variance per trading second; r (0.646...) is a fraction of the ~74.7-minute next-session
    LEG, not of a full day, and is never used as one. Returns (daily_share, provenance_summary)."""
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
    summary = verify_overnight_provenance(measurement, provenance, raw_bytes=raw_bytes if raw_bytes is not None else b"",
                                          session=session, as_of_ms=as_of_ms)
    full_session_seconds = se.FULL_DAY_MINUTES * 60.0
    return seconds / (seconds + full_session_seconds), summary


def overnight_input(path, *, session, as_of_ms, provenance_path=None):
    """Read the measurement file and its sidecar and return (daily_share, provenance_summary), failing closed on any gap."""
    with open(path, "rb") as fh:
        raw = fh.read()
    measurement = json.loads(raw.decode("utf-8"))
    ppath = provenance_path or (path[:-5] + ".provenance.json" if path.endswith(".json") else path + ".provenance.json")
    try:
        with open(ppath, encoding="utf-8") as fh:
            provenance = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("OVERNIGHT_PROVENANCE_MISSING") from exc
    return daily_share_from_overnight_measurement(measurement, session=session, provenance=provenance, raw_bytes=raw, as_of_ms=as_of_ms)


def _session_index(day, cache={}):
    """Trading-session ordinal of an ISO date from the dated calendar (a session = 1; weekends/holidays are not counted)."""
    base = cache.setdefault("base", date(2026, 1, 1))
    if "ix" not in cache:
        ix, d, n = {}, base, 0
        while d <= date(2026, 12, 31):
            try:
                if C.is_session(d):
                    n += 1
                    ix[d.isoformat()] = n
            except cal.CalendarUnavailable:
                pass
            d = date.fromordinal(d.toordinal() + 1)
        cache["ix"] = ix
    return cache["ix"].get(day)


def pair_stats(pairs):
    """Descriptive moments of the fitted pairs (before/after comparisons of an evidence change). Not a quality score."""
    rs = [p["r"] for p in pairs]
    ds = [p["div"] for p in pairs]
    n = len(rs)
    if n < 2:
        return {"n": n}
    def mv(x):
        m = sum(x) / len(x)
        return m, math.sqrt(sum((v - m) ** 2 for v in x) / (len(x) - 1))
    mr, sr = mv(rs); md, sd = mv(ds)
    return {"n": n, "r_mean": round(mr, 6), "r_sd": round(sr, 6), "div_mean": round(md, 6), "div_sd": round(sd, 6)}


def pair_time_coverage(pairs):
    """Report entry-clock support for a horizon without treating overlapping legs as independent sessions."""
    windows = (("opening", 9 * 60 + 15, 9 * 60 + 45),
               ("mid_session", 9 * 60 + 45, 14 * 60 + 45),
               ("late_cash", 14 * 60 + 45, 15 * 60 + 30),
               ("after_cash", 15 * 60 + 30, 15 * 60 + 45))
    result = {}
    for name, start, end in windows:
        matched = [p for p in pairs if start <= (ms.ms_to_ist(p["t0_ms"]).hour * 60 + ms.ms_to_ist(p["t0_ms"]).minute) < end]
        result[name] = {"pairs": len(matched), "entry_sessions": len({p["session_date"] for p in matched}),
                        "contracts": len({p["instrument_key"] for p in matched}),
                        "expiry_cycles": len({p["expiry"] for p in matched})}
    return result


def dependence_report(pairs, *, horizon_sessions):
    """Dependence-aware evidence size for a multi-session horizon (descriptive; it does not change the sealed artifact).

    Entry sessions d and d+1 of an h-session horizon share h-1 sessions of the same underlying move, so session means of consecutive entries are
    positively dependent and `n_independent_sessions` (distinct entry sessions) overstates the information. Two numbers:
      * non_overlapping_windows: greedy count of entry sessions whose holding windows [i, i+h] do not overlap (a hard, assumption-free lower view);
      * n_eff_hac: n / inflation^2 where inflation^2 is the Newey-West (Bartlett, L = h-1, measured in TRADING-SESSION lags, so data gaps are not
        treated as adjacent) variance of the equal-weight session-mean series over its naive variance, clamped to [1, h]. A point estimate
        from the same short sample, shown with its own caveat; withheld (None) when n < 2h because the bandwidth then exceeds what the sample can
        support. No qualification threshold is attached to either number."""
    by = {}
    for p in pairs:
        by.setdefault(p["session_date"], []).append(p["r"])
    ser = {}
    for d, rs in by.items():
        i = _session_index(d)
        if i is not None:
            ser[i] = sum(rs) / len(rs)
    n = len(ser)
    h = max(1, int(horizon_sessions))
    rep = {"n_entry_sessions": n, "horizon_sessions": h, "method": "NEWEY_WEST_BARTLETT_TRADING_SESSION_LAGS_CLAMPED_1_TO_H"}
    if n < 3:
        rep.update(non_overlapping_windows=n, n_eff_hac=None, se_inflation=None, reason="TOO_FEW_SESSIONS")
        return rep
    last, nov = None, 0
    for i in sorted(ser):
        if last is None or i >= last + h:
            nov += 1
            last = i
    if n < 2 * h:
        # The HAC bandwidth (h-1 lags) is not small relative to the sample: the estimate is meaningless (production 8 Dec 2026: sessions_12 with 5 entry
        # sessions returned an "n_eff" of 5.0 while only ONE non-overlapping window exists). Report the assumption-free window count only.
        rep.update(non_overlapping_windows=nov, n_eff_hac=None, se_inflation=None, reason="HAC_BANDWIDTH_TOO_LARGE_FOR_SAMPLE (needs n >= 2h)")
        return rep
    mu = sum(ser.values()) / n
    dev = {i: v - mu for i, v in ser.items()}
    g0 = sum(v * v for v in dev.values()) / n
    var = g0
    for k in range(1, h):
        prs = [(dev[i], dev[i + k]) for i in dev if (i + k) in dev]
        if not prs:
            continue
        gk = sum(a * b for a, b in prs) / n                  # divide by n (not len(prs)): the standard HAC estimator with missing lags
        var += 2.0 * (1.0 - k / h) * gk
    infl2 = 1.0 if g0 <= 0 else min(float(h), max(1.0, var / g0))
    rep.update(non_overlapping_windows=nov, n_eff_hac=round(n / infl2, 2), se_inflation=round(math.sqrt(infl2), 3),
               naive_se_over_sqrt_n=round(math.sqrt(g0 / n), 6) if g0 > 0 else 0.0)
    return rep


def produce(obs, *, session, expiries, daily_overnight_share, dte_half=5, k=fc.M1_K, now_ms=None, overnight_provenance=None):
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
            "overnight": dict({"daily_share": daily_overnight_share, "boundary_ratio": ratio,
                               "accounting": "PER_HORIZON_FROM_BOUNDARIES_AND_TRADING_MINUTES"},
                              **({"provenance": overnight_provenance} if overnight_provenance else {})),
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
    share, prov = overnight_input(a.overnight_json, session=a.session, as_of_ms=a.produced_ms)
    out = produce(obs, session=a.session, expiries=a.expiry, daily_overnight_share=share, dte_half=a.dte_half, k=a.k,
                  now_ms=a.produced_ms, overnight_provenance=prov)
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
