"""bnf_scenario_engine_v1 — Checkpoint 2 shared scenario engine (RESEARCH_ONLY; no admission/order authority).

* M1 model/artifact interface (blueprint L124): wraps bnf_premium_forecaster_v1.fit_m1 output into a versioned,
  content-hashed artifact that keeps its stated limitations (fixed HAR-lite weights, zero drift, 5-min poll spot)
  until the fitted HAR-RV replacement exists (blueprint L93, L107).
* M2 (blueprint L120, L125): paired causal draws (R_h, dIV_c) built ONLY from prior-session pairs whose label
  maturity precedes the cutoff (blueprint L155). Too few pairs/sessions -> an explicit INSUFFICIENT_SUPPORT stamp,
  never a fabricated distribution.
* One scenario set per (model artifact, horizon): scenario identities S000..S(k-1) are shared by every competing
  action and by both legs of a structure (blueprint L133 "exact same scenario draws").
* evaluate_structure(): executable rupee P&L per scenario for 1..2 legs: long legs enter at ask / exit at modelled
  bid, short legs enter at bid / buy back at modelled ask, exit haircut = multiplier x observed half-spread,
  dated one-side fees per side with one order per leg (ev_v12_fees.one_side_fee).
"""
from __future__ import annotations

import hashlib
import json
import math

import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc

VERSION = "bnf_scenario_engine_v1"
ARTIFACT_SCHEMA = "mr.bnf_model_artifact.v1"
M1_MODEL_ID = "M1_HAR_LITE_FIXED_WEIGHTS_ZERO_DRIFT_v1"
M1_LIMITATIONS = ("HAR_WEIGHTS_FIXED_NOT_FITTED", "MU_ZERO_NO_CAUSAL_DRIFT_MODEL",
                  "SPOT_FROM_5MIN_POLL_SLOTS_NOT_1MIN_CANDLES", "IV_UNCHANGED")
M1_REPLACEMENT = "OPEN: fitted HAR-RV on >=60-90 sessions of 1-min BNF candles (blueprint L93, L107, L120, L124)"
M2_MODEL_ID = "M2_EMPIRICAL_PAIRED_FORWARD_RETURN_SAME_CONTRACT_IV_CHANGE_v1"
M2_MIN_PAIRS = 40
M2_MIN_SESSIONS = 5
M2_PAIR_TOLERANCE_MS = 150000
IV_FLOOR = 0.01
SUPPORTED_MODELS = (M1_MODEL_ID, M2_MODEL_ID)
M1_EXPIRY_SCOPE = "ANY_EXPIRY_IV_UNCHANGED"     # M1 draws carry no IV change, so they bind to no contract expiry


def horizon_identity(name):
    """Canonical horizon identity bound through pairs, artifact, scenario set and evaluator (L127-L128).
    SAME_DAY: fixed tradable duration inside one session. NEXT_SESSION: entry session -> next session 09:45 IST."""
    if isinstance(name, str) and name.endswith("m") and name[:-1].isdigit() and name in ("60m", "120m"):
        return {"name": name, "kind": "SAME_DAY", "duration_ms": int(name[:-1]) * 60000}
    if name == "next_session":
        return {"name": name, "kind": "NEXT_SESSION", "exit_ist": "%02d:%02d" % fc.NEXT_SESSION_EXIT}
    raise fc.EvidenceError("UNSUPPORTED_HORIZON")


def _calendar(calendar):
    if calendar is not None:
        return calendar
    import ev_v12_calendar as cal
    return cal.DEFAULT_CALENDAR


def _next_session_exit_ms(session_date, calendar):
    from datetime import datetime
    nd = _calendar(calendar).next_session(datetime.fromisoformat(session_date).date())
    return ms.ist_to_ms(datetime(nd.year, nd.month, nd.day, fc.NEXT_SESSION_EXIT[0], fc.NEXT_SESSION_EXIT[1],
                                 tzinfo=ms.IST)), nd.isoformat()


def canon_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _seal(art):
    body = {k: v for k, v in art.items() if k != "artifact_id"}
    return dict(body, artifact_id=canon_hash(body))


# ------------------------------------------------------------------------------------------------ M1 artifact
def m1_artifact(fit, *, session_date, horizon_name, cutoff_ms):
    """Versioned M1 artifact from fit_m1() output. draws are forward log-returns; IV change is 0 by definition."""
    if fit["model_cutoff_ms"] >= cutoff_ms:
        raise fc.EvidenceError("NONCAUSAL_MODEL_CUTOFF")
    return _seal({"schema": ARTIFACT_SCHEMA, "model_id": M1_MODEL_ID, "status": "OK", "session_date": session_date,
                  "horizon": horizon_name, "horizon_identity": horizon_identity(horizon_name), "expiry": None,
                  "expiry_scope": M1_EXPIRY_SCOPE, "cutoff_ms": cutoff_ms, "model_cutoff_ms": fit["model_cutoff_ms"],
                  "evidence_time_basis": fit["evidence_time_basis"], "sessions_used": list(fit["sessions_used"]),
                  "n_independent_sessions": len(fit["sessions_used"]), "limitations": list(M1_LIMITATIONS),
                  "fitted_replacement": M1_REPLACEMENT, "mu": fit["mu"], "rv_per_minute": fit["rv_per_minute"],
                  "har_lite_weights": fit["har_lite_weights"], "var_horizon": fit["var_horizon"],
                  "draws": [[float(r), 0.0] for r in fit["draws"]]})


def insufficient(model_id, *, session_date, horizon_name, cutoff_ms, reasons, expiry=None, **counts):
    return _seal({"schema": ARTIFACT_SCHEMA, "model_id": model_id, "status": "INSUFFICIENT_SUPPORT",
                  "session_date": session_date, "horizon": horizon_name,
                  "horizon_identity": horizon_identity(horizon_name), "expiry": expiry, "cutoff_ms": cutoff_ms,
                  "reasons": list(reasons), "draws": [], **counts})


def validate_artifact(art, *, cutoff_ms, horizon_name=None):
    """Refuse tampered, unknown, non-causal, unsupported or horizon-mismatched artifacts (EvidenceError)."""
    if not isinstance(art, dict) or art.get("schema") != ARTIFACT_SCHEMA:
        raise fc.EvidenceError("ARTIFACT_SCHEMA_INVALID")
    if art.get("artifact_id") != canon_hash({k: v for k, v in art.items() if k != "artifact_id"}):
        raise fc.EvidenceError("ARTIFACT_HASH_MISMATCH")
    if art.get("model_id") not in SUPPORTED_MODELS:
        raise fc.EvidenceError("ARTIFACT_MODEL_UNKNOWN")
    if art.get("status") != "OK":
        raise fc.EvidenceError("MODEL_SUPPORT_INSUFFICIENT:" + ",".join(art.get("reasons") or ["UNKNOWN"]))
    if not (art.get("model_cutoff_ms", cutoff_ms) < cutoff_ms) or art.get("cutoff_ms", cutoff_ms + 1) > cutoff_ms:
        raise fc.EvidenceError("NONCAUSAL_MODEL_CUTOFF")
    if horizon_name is not None and art.get("horizon") != horizon_name:
        raise fc.EvidenceError("ARTIFACT_HORIZON_MISMATCH")
    try:
        ident = horizon_identity(art.get("horizon"))
    except fc.EvidenceError:
        raise fc.EvidenceError("ARTIFACT_HORIZON_IDENTITY_INVALID")
    if art.get("horizon_identity") != ident:
        raise fc.EvidenceError("ARTIFACT_HORIZON_IDENTITY_INVALID")
    if art["model_id"] == M1_MODEL_ID:
        if art.get("expiry") is not None or art.get("expiry_scope") != M1_EXPIRY_SCOPE:
            raise fc.EvidenceError("ARTIFACT_EXPIRY_IDENTITY_INVALID")
    elif not isinstance(art.get("expiry"), str) or not art["expiry"]:
        raise fc.EvidenceError("ARTIFACT_EXPIRY_IDENTITY_INVALID")
    d = art.get("draws") or []
    if not d or not all(isinstance(x, list) and len(x) == 2 and all(math.isfinite(v) for v in x) for x in d):
        raise fc.EvidenceError("ARTIFACT_DRAWS_INVALID")
    return art


# ------------------------------------------------------------------------------------------------ M2 evidence
def m2_pairs_from_observations(obs, *, horizon_name, tolerance_ms=M2_PAIR_TOLERANCE_MS, calendar=None):
    """Same-contract pairs from exact-contract observations {instrument_key, expiry, session_date, t_ms
    (availability), forward, iv}. Each pair carries its horizon identity and contract expiry.
    SAME_DAY: t1 = t0 + duration (+/- tolerance) inside the same session. NEXT_SESSION: t0 in session D, t1 at
    09:45 IST (+/- tolerance) of the next trading session (L128 overnight evidence).
    r = ln(F1/F0) on the same contract's matching-expiry forward; div = iv1 - iv0 (decimal)."""
    ident = horizon_identity(horizon_name)
    by, expiry_of = {}, {}
    for o in obs:
        if not (o.get("forward") and o.get("iv") and o["forward"] > 0 and o["iv"] > 0):
            continue
        if not isinstance(o.get("expiry"), str) or not o["expiry"]:
            raise fc.EvidenceError("M2_OBS_EXPIRY_IDENTITY_MISSING")
        if expiry_of.setdefault(o["instrument_key"], o["expiry"]) != o["expiry"]:
            raise fc.EvidenceError("M2_OBS_EXPIRY_IDENTITY_CONFLICT")
        by.setdefault((o["instrument_key"], o["session_date"]), []).append(o)
    pairs = []
    for (key, day), rows in sorted(by.items()):
        rows.sort(key=lambda o: o["t_ms"])
        if ident["kind"] == "SAME_DAY":
            later, target = rows, lambda a: a["t_ms"] + ident["duration_ms"]
        else:
            t1_target, nd = _next_session_exit_ms(day, calendar)
            later, target = sorted(by.get((key, nd), []), key=lambda o: o["t_ms"]), (lambda a, t=t1_target: t)
        for a in rows:
            cand = [b for b in later if abs(b["t_ms"] - target(a)) <= tolerance_ms]
            if cand:
                b = min(cand, key=lambda b: (abs(b["t_ms"] - target(a)), b["t_ms"]))
                pairs.append({"instrument_key": key, "expiry": expiry_of[key], "session_date": day,
                              "t1_session_date": b["session_date"], "horizon": dict(ident),
                              "t0_ms": a["t_ms"], "t1_ms": b["t_ms"],
                              "r": math.log(b["forward"] / a["forward"]), "div": b["iv"] - a["iv"]})
    return pairs


def _check_pair(p, ident, expiry, tolerance_ms, calendar):
    if not isinstance(p.get("horizon"), dict):
        raise fc.EvidenceError("M2_PAIR_HORIZON_UNBOUND")
    if p["horizon"] != ident:
        raise fc.EvidenceError("M2_PAIR_HORIZON_MISMATCH")
    if p.get("expiry") != expiry:
        raise fc.EvidenceError("M2_PAIR_EXPIRY_MISMATCH")
    if ident["kind"] == "SAME_DAY":
        if p.get("t1_session_date", p["session_date"]) != p["session_date"] \
                or abs(p["t1_ms"] - p["t0_ms"] - ident["duration_ms"]) > tolerance_ms:
            raise fc.EvidenceError("M2_PAIR_DURATION_MISMATCH")
    else:
        t1_target, nd = _next_session_exit_ms(p["session_date"], calendar)
        if p.get("t1_session_date") != nd or abs(p["t1_ms"] - t1_target) > tolerance_ms:
            raise fc.EvidenceError("M2_PAIR_DURATION_MISMATCH")


def fit_m2(pairs, *, cutoff_ms, session_date, horizon_name, expiry, k=fc.M1_K, min_pairs=M2_MIN_PAIRS,
           min_sessions=M2_MIN_SESSIONS, tolerance_ms=M2_PAIR_TOLERANCE_MS, calendar=None):
    """Paired empirical draws preserving the spot-IV dependence, from PRIOR sessions whose label matured before
    the cutoff. Every pair must carry the requested horizon identity, a matching duration (same-day) or a true
    next-session 09:45 exit (overnight), and the requested contract expiry; any mismatch is refused (EvidenceError),
    never silently reused for another horizon. Returns an OK artifact or an explicit INSUFFICIENT_SUPPORT artifact.
    For next_session, sessions are counted by entry session, so >= min_sessions independent overnight gaps."""
    ident = horizon_identity(horizon_name)
    for p in pairs:
        _check_pair(p, ident, expiry, tolerance_ms, calendar)
    use = [p for p in pairs if p["session_date"] < session_date and p["t1_ms"] < cutoff_ms
           and math.isfinite(p["r"]) and math.isfinite(p["div"])]
    sessions = sorted({p["session_date"] for p in use})
    reasons = []
    if len(use) < min_pairs:
        reasons.append("M2_PAIRS_BELOW_MIN:%d<%d" % (len(use), min_pairs))
    if len(sessions) < min_sessions:
        reasons.append("M2_SESSIONS_BELOW_MIN:%d<%d" % (len(sessions), min_sessions))
    if reasons:
        return insufficient(M2_MODEL_ID, session_date=session_date, horizon_name=horizon_name, cutoff_ms=cutoff_ms,
                            reasons=reasons, expiry=expiry, n_pairs=len(use), n_independent_sessions=len(sessions))
    srt = sorted(use, key=lambda p: (p["r"], p["div"], p["t0_ms"], p["instrument_key"]))
    draws = [[srt[min(len(srt) - 1, int((i + 0.5) / k * len(srt)))]["r"],
              srt[min(len(srt) - 1, int((i + 0.5) / k * len(srt)))]["div"]] for i in range(k)]
    return _seal({"schema": ARTIFACT_SCHEMA, "model_id": M2_MODEL_ID, "status": "OK", "session_date": session_date,
                  "horizon": horizon_name, "horizon_identity": ident, "expiry": expiry, "cutoff_ms": cutoff_ms,
                  "model_cutoff_ms": max(p["t1_ms"] for p in use),
                  "evidence_time_basis": "HTTP_RECEIPT_EXACT_CONTRACT", "sessions_used": sessions,
                  "n_pairs": len(use), "n_independent_sessions": len(sessions),
                  "limitations": ["EMPIRICAL_PAIRS_NO_CONDITIONING", "MU_FROM_EMPIRICAL_PAIRS"], "draws": draws})


# ------------------------------------------------------------------------------------------------ scenarios
def scenario_set(art, *, cutoff_ms, horizon):
    """Shared scenario identities for one validated artifact and one supported horizon. The horizon identity and
    duration, the artifact's expiry binding, the cutoff and the draws are all sealed into scenario_set_id."""
    validate_artifact(art, cutoff_ms=cutoff_ms, horizon_name=horizon.get("name", art.get("horizon")))
    if horizon.get("status") != "OK":
        raise fc.EvidenceError("HORIZON_NOT_EVALUABLE:" + str(horizon.get("reason") or "UNKNOWN"))
    ident = art["horizon_identity"]
    if ident["kind"] == "SAME_DAY":
        if horizon.get("crosses_close") or horizon["t1_ms"] - cutoff_ms != ident["duration_ms"] \
                or abs(float(horizon.get("trading_minutes", -1)) * 60000 - ident["duration_ms"]) > 1:
            raise fc.EvidenceError("SCENARIO_HORIZON_MISMATCH")
    else:
        t1_target, _ = _next_session_exit_ms(fc._ist(cutoff_ms).date().isoformat(), None)
        if not horizon.get("crosses_close") or horizon["t1_ms"] != t1_target:
            raise fc.EvidenceError("SCENARIO_HORIZON_MISMATCH")
    scen = [{"sid": "S%03d" % i, "r": r, "div": dv} for i, (r, dv) in enumerate(art["draws"])]
    body = {"artifact_id": art["artifact_id"], "model_id": art["model_id"], "horizon_identity": ident,
            "expiry": art["expiry"], "cutoff_ms": cutoff_ms, "t1_ms": horizon["t1_ms"], "horizon": horizon,
            "n_independent_sessions": art.get("n_independent_sessions", 0),
            "crosses_close": bool(horizon.get("crosses_close")), "scenarios": scen}
    return dict(body, scenario_set_id=canon_hash(body))


def verify_scenario_set(sset):
    if not isinstance(sset, dict) or sset.get("scenario_set_id") != canon_hash(
            {k: v for k, v in sset.items() if k != "scenario_set_id"}):
        raise fc.EvidenceError("SCENARIO_SET_HASH_MISMATCH")
    if sset["t1_ms"] != sset["horizon"].get("t1_ms") or sset["horizon_identity"] != horizon_identity(
            sset["horizon_identity"].get("name")) or sset["horizon"].get("name", sset["horizon_identity"]["name"]) \
            != sset["horizon_identity"]["name"]:
        raise fc.EvidenceError("SCENARIO_HORIZON_MISMATCH")
    return sset


def stats(values, *, n_sessions):
    v = sorted(values)
    n = len(v)
    q = lambda p: v[min(n - 1, max(0, math.ceil(p * n) - 1))]
    mean = sum(v) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else float("inf")
    se = sd / math.sqrt(n_sessions) if n_sessions > 0 else float("inf")   # session-clustered proxy (L139, L159)
    return {"n": n, "mean": mean, "sd": sd, "se_session": se, "median": (v[(n - 1) // 2] + v[n // 2]) / 2,
            "p10_var10": q(0.10), "p25": q(0.25), "p75": q(0.75), "p90": q(0.90),
            "prob_positive": sum(1 for x in v if x > 0) / n, "min": v[0], "max": v[-1]}


def evaluate_structure(legs, sset, *, fee_fn, calendar=None, haircut_multiplier=1.0):
    """legs: [{"state": build_state output, "side": "LONG"|"SHORT"}] (1 or 2 legs, same expiry, same lot).
    Returns per-scenario executable net rupees keyed by the SHARED scenario ids, plus entry economics."""
    if not 1 <= len(legs) <= 2:
        raise fc.EvidenceError("STRUCTURE_LEG_COUNT_UNSUPPORTED")
    verify_scenario_set(sset)
    h = sset["horizon"]
    for lg in legs:
        fc._require_evaluable(lg["state"], h, ms)
        if lg["side"] not in ("LONG", "SHORT"):
            raise fc.EvidenceError("LEG_SIDE_INVALID")
    units = {lg["state"]["lot"]["lot_size"] for lg in legs}
    expiries = {lg["state"]["identity"]["expiry"] for lg in legs}
    cutoffs = {lg["state"]["cutoff_ms"] for lg in legs}
    if len(units) != 1 or len(expiries) != 1 or len(cutoffs) != 1:
        raise fc.EvidenceError("STRUCTURE_LEGS_INCONSISTENT")
    units, expiry, t0_ms = units.pop(), expiries.pop(), cutoffs.pop()
    if t0_ms != sset["cutoff_ms"]:
        raise fc.EvidenceError("SCENARIO_CUTOFF_MISMATCH")
    if sset["expiry"] is not None and expiry != sset["expiry"]:
        raise fc.EvidenceError("SCENARIO_EXPIRY_MISMATCH")
    t1_ms = h["t1_ms"]
    d0, d1 = fc._ist(t0_ms).date().isoformat(), fc._ist(t1_ms).date().isoformat()
    tau1 = ms.tau_years(t1_ms, expiry, calendar)
    priced = []
    for lg in legs:
        st, q, ident = lg["state"], lg["state"]["quote"], lg["state"]["identity"]
        f0, df0 = st["forward"]["forward"], st["discount"]["df"]
        df1 = math.exp(-st["discount"]["rate"] * (ms.expiry_close(expiry) - fc._ist(t1_ms)).total_seconds() / 86400.0 / 365.0)
        iv0 = fc.solve_iv(q["mid"], f0, ident["strike"], st["tau_entry_years"], ident["option_type"], df0)
        priced.append({"leg": lg, "f0": f0, "df1": df1, "iv0": iv0, "k": ident["strike"], "cp": ident["option_type"],
                       "entry_px": q["ask"] if lg["side"] == "LONG" else q["bid"],
                       "haircut": haircut_multiplier * (q["ask"] - q["bid"]) / 2.0})
    buy0 = sum(p["entry_px"] for p in priced if p["leg"]["side"] == "LONG")
    sell0 = sum(p["entry_px"] for p in priced if p["leg"]["side"] == "SHORT")
    entry_fee = fee_fn(sell0, buy0, len(legs), units, d0)
    net_debit_pts = buy0 - sell0                       # >0 debit, <0 credit
    pnl, iv_floored = {}, 0
    for s in sset["scenarios"]:
        sell1 = buy1 = cash = 0.0
        for p in priced:
            sig = p["iv0"] + s["div"]
            if sig < IV_FLOOR:
                sig, iv_floored = IV_FLOOR, iv_floored + 1
            model = fc.black76(p["f0"] * math.exp(s["r"]), p["k"], tau1, sig, p["cp"], p["df1"])
            if p["leg"]["side"] == "LONG":
                px = max(0.0, model - p["haircut"]); sell1 += px; cash += px - p["entry_px"]
            else:
                px = model + p["haircut"]; buy1 += px; cash += p["entry_px"] - px
        exit_fee = fee_fn(sell1, buy1, len(legs), units, d1) if (sell1 + buy1) > 0 else 0.0
        pnl[s["sid"]] = units * cash - entry_fee - exit_fee
    return {"version": VERSION, "scenario_set_id": sset["scenario_set_id"], "model_id": sset["model_id"],
            "artifact_id": sset["artifact_id"], "units": units, "expiry": expiry, "t0_ms": t0_ms, "t1_ms": t1_ms,
            "legs": [{"instrument_key": p["leg"]["state"]["instrument_key"], "side": p["leg"]["side"],
                      "strike": p["k"], "option_type": p["cp"], "entry_px": p["entry_px"], "iv0": p["iv0"],
                      "bid": p["leg"]["state"]["quote"]["bid"], "ask": p["leg"]["state"]["quote"]["ask"],
                      "quote_basis": p["leg"]["state"]["quote"]["quote_basis"],
                      "capture_id": p["leg"]["state"]["quote"]["capture_id"]} for p in priced],
            "net_debit_points": net_debit_pts, "entry_fee_rupees": entry_fee, "iv_floor_hits": iv_floored,
            "pnl_by_sid": pnl, "stats": stats(list(pnl.values()), n_sessions=sset["n_independent_sessions"])}
