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
import random

import ev_v12_fees as fees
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
# Gemini B8: the path policy is evaluated at the monitor's evaluation cadence. 5 min = the existing brain poll cadence
# (bnf_premium_forecaster_v1.M1_MAX_STEP_MIN "consecutive polls only (5-min cadence)"); not a new tuning constant.
MONITOR_CADENCE_MS = 300000
FULL_DAY_MINUTES = 375.0       # NSE continuous session 09:15-15:30
PATH_MODEL = "BROWNIAN_BRIDGE_TO_PAIRED_TERMINAL_DRAW_SEEDED_v1"
# Gemini B7: one-sided 95% Student-t critical values t(0.95, df), df = 1..30 (standard published table). Declared
# small-sample method for the session-mean LCB; df > 30 uses the df = 30 value (conservative vs 1.645).
T95_ONE_SIDED = (6.314, 2.920, 2.353, 2.132, 2.015, 1.943, 1.895, 1.860, 1.833, 1.812, 1.796, 1.782, 1.771, 1.761,
                 1.753, 1.746, 1.740, 1.734, 1.729, 1.725, 1.721, 1.717, 1.714, 1.711, 1.708, 1.706, 1.703, 1.701,
                 1.699, 1.697)
UNCERTAINTY_METHOD = "SESSION_MEANS_SD_OVER_SQRT_S_STUDENT_T_ONE_SIDED_95"
M2X_MODEL_ID = "M2X_CROSS_EXPIRY_SAME_CONTRACT_PAIRS_v1"
M2X_NORMALISATION = "M2X_NORM_v1"
SUPPORTED_MODELS = (M1_MODEL_ID, M2_MODEL_ID, M2X_MODEL_ID)
# Codex R2: only M2's session-mean SE comes from observed per-session paired outcomes. M1's draws are pooled,
# re-scaled standardized residuals with source-session labels; their dispersion is a model proxy and does not account
# for fitted-variance uncertainty, so M1 has NO calibrated uncertainty for the admission/LCB gate until a session/block
# resampling or chronological out-of-sample estimate of the whole M1 fitting/pricing policy exists.
CALIBRATED_UNCERTAINTY_BASIS = {M2_MODEL_ID: "M2_OBSERVED_SESSION_PAIRED_OUTCOMES_SESSION_MEANS",
                               M2X_MODEL_ID: "M2_OBSERVED_SESSION_PAIRED_OUTCOMES_SESSION_MEANS"}
M1_UNCERTAINTY_STATUS = "UNAVAILABLE_UNCALIBRATED_M1_PROXY"


def uncertainty_calibration(model_id):
    if model_id in CALIBRATED_UNCERTAINTY_BASIS:
        return {"status": "OK", "basis": CALIBRATED_UNCERTAINTY_BASIS[model_id]}
    if model_id == M1_MODEL_ID:
        return {"status": M1_UNCERTAINTY_STATUS, "basis": "M1_PROXY_DISPERSION_ONLY_NOT_A_CONFIDENCE_BOUND"}
    return {"status": "UNAVAILABLE_UNKNOWN_MODEL", "basis": None}
M1_EXPIRY_SCOPE = "ANY_EXPIRY_IV_UNCHANGED"     # M1 draws carry no IV change, so they bind to no contract expiry


def horizon_identity(name):
    """Canonical horizon identity bound through pairs, artifact, scenario set and evaluator (L127-L128).
    SAME_DAY: fixed tradable duration inside one session. NEXT_SESSION: entry session -> next session 09:45 IST."""
    if isinstance(name, str) and name.endswith("m") and name[:-1].isdigit() and name in ("60m", "120m"):
        return {"name": name, "kind": "SAME_DAY", "duration_ms": int(name[:-1]) * 60000}
    # Settlement-window horizon: from now to the end of an expiring contract's 15:00-15:30 settlement window. Same engine, same
    # SAME_DAY duration binding; the role records why it exists. No production artifact carries one yet (see ARTIFACT contract).
    if isinstance(name, str) and name.startswith("settlement_") and name.endswith("m") and name[11:-1].isdigit() \
            and str(int(name[11:-1])) == name[11:-1] and 1 <= int(name[11:-1]) <= 30:
        return {"name": name, "kind": "SAME_DAY", "duration_ms": int(name[11:-1]) * 60000, "role": "SETTLEMENT_WINDOW"}
    if isinstance(name, str) and name.startswith("sessions_"):
        return {"name": name, "kind": "MULTI_SESSION", "session_count": fc.session_horizon_count(name),
                "exit_ist": "ENTRY_CLOCK"}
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


def horizon_exit_ms(t0_ms, ident, calendar):
    if ident["kind"] == "MULTI_SESSION":
        target = fc.session_exit_ms(t0_ms, ident["session_count"], _calendar(calendar))
        return target, fc._ist(target).date().isoformat()
    return _next_session_exit_ms(fc._ist(t0_ms).date().isoformat(), calendar)


def strict_dumps(obj):
    """Gemini B11: strict JSON (no NaN / Infinity). A nonfinite value is a typed refusal, never a serialized token."""
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
    except ValueError:
        raise fc.EvidenceError("NONFINITE_VALUE_IN_RECORD")


# Sealed-id precision. Content hashes cover floats quantized to HASH_SIG_DIGITS significant digits (Python's
# correctly rounded formatting), so last-ulp libm differences across platforms (exp/log in M1, log/cos in the
# seeded bridge) cannot change an id. Stored records keep full precision; every verify recomputes with the same rule.
HASH_SIG_DIGITS = 10


def quantize_for_hash(x):
    if isinstance(x, float):
        return float(format(x, ".%dg" % HASH_SIG_DIGITS)) if math.isfinite(x) else x
    if isinstance(x, dict):
        return {k: quantize_for_hash(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [quantize_for_hash(v) for v in x]
    return x


def canon_hash(obj):
    return hashlib.sha256(strict_dumps(quantize_for_hash(obj)).encode()).hexdigest()


# ---- seal contract v2 (transport-stable). JSON has ONE number type; Android's org.json and PostgREST/jsonb legitimately
# rewrite 64500.0 as 64500. v1 seals ("64500.0" != "64500") therefore break on a lossless-looking round trip. v2 hashes the
# SEMANTIC number: floats are quantized as in v1, then a float with an exact integer value is hashed as that integer.
# Booleans stay booleans, integers (e.g. epoch-ms) stay exact and are never routed through float, floats at or above
# 2**53 are left as floats, and a non-finite value is refused. v1 artifacts stay verifiable under v1 (they carry no
# seal_version); only artifacts sealed with seal_version == 2 use this rule.
SEAL_VERSION_LEGACY, SEAL_VERSION_V2 = 1, 2
_EXACT_INT_LIMIT = float(2 ** 53)


def normalize_v2(x):
    if isinstance(x, bool) or x is None or isinstance(x, (str, int)):
        return x
    if isinstance(x, float):
        if not math.isfinite(x):
            raise fc.EvidenceError("NONFINITE_VALUE_IN_RECORD")
        q = float(format(x, ".%dg" % HASH_SIG_DIGITS))
        return int(q) if q.is_integer() and abs(q) < _EXACT_INT_LIMIT else q
    if isinstance(x, dict):
        return {k: normalize_v2(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [normalize_v2(v) for v in x]
    return x


def canon_hash_v2(obj):
    return hashlib.sha256(strict_dumps(normalize_v2(obj)).encode()).hexdigest()


def artifact_seal(art):
    """The seal an artifact SHOULD carry, by its own declared seal_version (absent == legacy v1)."""
    v = art.get("seal_version", SEAL_VERSION_LEGACY)
    body = {k: val for k, val in art.items() if k != "artifact_id"}
    if v == SEAL_VERSION_LEGACY:
        return canon_hash(body)
    if v == SEAL_VERSION_V2:
        return canon_hash_v2(body)
    raise fc.EvidenceError("ARTIFACT_SEAL_VERSION_UNSUPPORTED")


def _int_ms(x):
    return isinstance(x, int) and not isinstance(x, bool)


def t95_one_sided(df):
    if not isinstance(df, int) or df < 1:
        return None
    return T95_ONE_SIDED[min(df, len(T95_ONE_SIDED)) - 1]


def _seal(art, version=SEAL_VERSION_LEGACY):
    body = {k: v for k, v in art.items() if k != "artifact_id"}
    if version == SEAL_VERSION_V2:
        body["seal_version"] = SEAL_VERSION_V2
        return dict(body, artifact_id=canon_hash_v2(body))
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
                  "drift_convention": fit["drift_convention"], "overnight_variance_share": fit["overnight_variance_share"],
                  "uncertainty_basis": "M1_PROXY_POOLED_STANDARDIZED_RETURNS_SESSION_LABELLED",
                  "draws": [[float(r), 0.0] for r in fit["draws"]], "draw_sessions": list(fit["draw_sessions"])})


def insufficient(model_id, *, session_date, horizon_name, cutoff_ms, reasons, expiry=None, seal_version=SEAL_VERSION_LEGACY, **counts):
    return _seal({"schema": ARTIFACT_SCHEMA, "model_id": model_id, "status": "INSUFFICIENT_SUPPORT",
                  "session_date": session_date, "horizon": horizon_name,
                  "horizon_identity": horizon_identity(horizon_name), "expiry": expiry, "cutoff_ms": cutoff_ms,
                  "reasons": list(reasons), "draws": [], **counts}, seal_version)


def validate_artifact(art, *, cutoff_ms, horizon_name=None):
    """Refuse tampered, unknown, non-causal, unsupported or horizon-mismatched artifacts (EvidenceError)."""
    if not isinstance(art, dict) or art.get("schema") != ARTIFACT_SCHEMA:
        raise fc.EvidenceError("ARTIFACT_SCHEMA_INVALID")
    if art.get("artifact_id") != artifact_seal(art):
        raise fc.EvidenceError("ARTIFACT_HASH_MISMATCH")
    if art.get("model_id") not in SUPPORTED_MODELS:
        raise fc.EvidenceError("ARTIFACT_MODEL_UNKNOWN")
    if art.get("status") != "OK":
        raise fc.EvidenceError("MODEL_SUPPORT_INSUFFICIENT:" + ",".join(map(str, art.get("reasons") or ["UNKNOWN"])))
    # Gemini B6: typed refusal for absent / non-integer / boolean timestamps (was a raw TypeError).
    if not _int_ms(cutoff_ms) or not _int_ms(art.get("cutoff_ms")) or not _int_ms(art.get("model_cutoff_ms")):
        raise fc.EvidenceError("ARTIFACT_TIMESTAMP_INVALID")
    if not art["model_cutoff_ms"] < cutoff_ms or art["cutoff_ms"] > cutoff_ms:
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
    if not isinstance(d, list) or not d or not all(
            isinstance(x, list) and len(x) == 2 and all(fc.is_finite_number(v) for v in x) for x in d):
        raise fc.EvidenceError("ARTIFACT_DRAWS_INVALID")
    # Gemini B6/B7: every draw keeps the identity of the prior session it came from (causal: before session_date).
    ds = art.get("draw_sessions")
    if not isinstance(ds, list) or len(ds) != len(d) or not all(isinstance(x, str) and x for x in ds):
        raise fc.EvidenceError("ARTIFACT_SESSION_IDENTITY_MISSING")
    if not isinstance(art.get("session_date"), str) or any(x >= art["session_date"] for x in ds):
        raise fc.EvidenceError("ARTIFACT_SESSION_IDENTITY_NONCAUSAL")
    if art.get("n_independent_sessions") != len(set(ds)):
        raise fc.EvidenceError("ARTIFACT_SESSION_COUNT_MISMATCH")
    if art["horizon_identity"]["kind"] in ("NEXT_SESSION", "MULTI_SESSION") and art.get("overnight_variance_share") is not None and not (
            fc.is_finite_number(art["overnight_variance_share"]) and 0.0 <= art["overnight_variance_share"] <= 1.0):
        raise fc.EvidenceError("ARTIFACT_OVERNIGHT_SHARE_INVALID")
    ratio = art.get("overnight_boundary_ratio")
    if ratio is not None and not (fc.is_finite_number(ratio) and ratio >= 0.0):
        raise fc.EvidenceError("ARTIFACT_OVERNIGHT_RATIO_INVALID")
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
        if "known_at_ms" in o and (not _int_ms(o["known_at_ms"]) or o["known_at_ms"] < o["t_ms"]):
            raise fc.EvidenceError("M2_OBS_KNOWN_AT_INVALID")
        by.setdefault((o["instrument_key"], o["session_date"]), []).append(o)
    pairs = []
    for (key, day), rows in sorted(by.items()):
        rows.sort(key=lambda o: o["t_ms"])
        if ident["kind"] == "SAME_DAY":
            later, target = rows, lambda a: a["t_ms"] + ident["duration_ms"]
        else:
            # Multi-session exits preserve each observation's entry clock.
            t1_target, nd = horizon_exit_ms(rows[0]["t_ms"], ident, calendar)
            later = sorted(by.get((key, nd), []), key=lambda o: o["t_ms"])
            target = lambda a: horizon_exit_ms(a["t_ms"], ident, calendar)[0]
        for a in rows:
            cand = [b for b in later if abs(b["t_ms"] - target(a)) <= tolerance_ms]
            if cand:
                b = min(cand, key=lambda b: (abs(b["t_ms"] - target(a)), b["t_ms"]))
                pairs.append({"instrument_key": key, "expiry": expiry_of[key], "session_date": day,
                              "t1_session_date": b["session_date"], "horizon": dict(ident),
                              "t0_ms": a["t_ms"], "t1_ms": b["t_ms"],
                              "r": math.log(b["forward"] / a["forward"]), "div": b["iv"] - a["iv"],
                              "strike": a.get("strike"), "f0": a["forward"], "f1": b["forward"],
                              "option_type": a.get("option_type"), "expiry_regime": a.get("expiry_regime"),
                              "iv0": a["iv"], "iv1": b["iv"], "iv_unit": a.get("iv_unit"),
                              "label_available_ms": max(a.get("known_at_ms", a["t_ms"]),
                                                        b.get("known_at_ms", b["t_ms"]))})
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
        t1_target, nd = horizon_exit_ms(p["t0_ms"], ident, calendar)
        if p.get("t1_session_date") != nd or abs(p["t1_ms"] - t1_target) > tolerance_ms:
            raise fc.EvidenceError("M2_PAIR_DURATION_MISMATCH")


M2_SESSION_WEIGHTING = "EQUAL_PER_SESSION_EQUAL_PER_ENTRY_TIME_SLOT_WITHIN_SESSION"


def _equal_session_picks(use, sessions, k):
    """Codex R1: every independent session gets the same number of draws, m = ceil(k / S), so all downstream
    quantiles, VaR, thresholds and the path policy weight sessions equally. Inside a session each entry-time slot has
    equal weight, split equally across the contracts observed in it, and the m draws are the weighted mid-quantiles
    (i + 0.5) / m. Adding contracts or quotes that repeat a session's observations cannot change the draws."""
    m = -(-k // len(sessions))
    picks = []
    for d in sessions:
        rows = [p for p in use if p["session_date"] == d]
        slots = {}
        for p in rows:
            slots.setdefault(p["t0_ms"], []).append(p)
        w = {id(p): 1.0 / (len(slots) * len(v)) for v in slots.values() for p in v}
        srt = sorted(rows, key=lambda p: (p["r"], p["div"], p["t0_ms"], p["instrument_key"]))
        cum, acc = [], 0.0
        for p in srt:
            acc += w[id(p)]
            cum.append(acc)
        for i in range(m):
            u = (i + 0.5) / m * acc
            picks.append(srt[next((j for j, c in enumerate(cum) if c >= u), len(srt) - 1)])
    return picks


def _surface_support(use, expiry):
    """Observed log-moneyness ln(K/F0) and calendar DTE range of the pairs actually used (data-derived, no bucket
    constant). Missing strike / forward metadata -> SURFACE_METADATA_MISSING (every M2 candidate then refuses)."""
    from datetime import date
    lm, dte = [], []
    for p in use:
        k_, f0 = p.get("strike"), p.get("f0")
        if not (fc.is_finite_number(k_) and fc.is_finite_number(f0) and k_ > 0 and f0 > 0):
            return {"status": "SURFACE_METADATA_MISSING"}
        lm.append(math.log(k_ / f0))
        dte.append((date.fromisoformat(expiry) - date.fromisoformat(p["session_date"])).days)
    return {"status": "OBSERVED_RANGE", "log_moneyness": [min(lm), max(lm)], "dte_days": [min(dte), max(dte)]}


def surface_refusal(support, legs, expiry, session_date):
    """Codex R1: an M2 leg outside the observed moneyness/DTE range is an explicit unsupported bucket."""
    from datetime import date
    if not isinstance(support, dict) or support.get("status") != "OBSERVED_RANGE":
        return "M2_SURFACE_UNSUPPORTED_BUCKET:" + str((support or {}).get("status", "SURFACE_SUPPORT_MISSING"))
    dte = (date.fromisoformat(expiry) - date.fromisoformat(session_date)).days
    if "by_expiry" in support:
        hit = [v for v in support["by_expiry"].values() if v["dte_days"][0] <= dte <= v["dte_days"][1]]
        if not hit:
            return "M2_SURFACE_UNSUPPORTED_BUCKET:DTE_%d_OUTSIDE_EVERY_EXPIRY_RANGE" % dte
        for lg in legs:
            x = math.log(lg["state"]["identity"]["strike"] / lg["state"]["forward"]["forward"])
            if not any(v["log_moneyness"][0] <= x <= v["log_moneyness"][1] for v in hit):
                return "M2_SURFACE_UNSUPPORTED_BUCKET:MONEYNESS_%s_OUTSIDE_RANGE" % lg["state"]["identity"]["strike"]
        return None
    lo, hi = support["dte_days"]
    if not lo <= dte <= hi:
        return "M2_SURFACE_UNSUPPORTED_BUCKET:DTE_%d_OUTSIDE_%d_%d" % (dte, lo, hi)
    lo, hi = support["log_moneyness"]
    for lg in legs:
        x = math.log(lg["state"]["identity"]["strike"] / lg["state"]["forward"]["forward"])
        if not lo <= x <= hi:
            return "M2_SURFACE_UNSUPPORTED_BUCKET:MONEYNESS_%s_OUTSIDE_RANGE" % lg["state"]["identity"]["strike"]
    return None


def fit_m2(pairs, *, cutoff_ms, session_date, horizon_name, expiry, k=fc.M1_K, min_pairs=M2_MIN_PAIRS,
           min_sessions=M2_MIN_SESSIONS, tolerance_ms=M2_PAIR_TOLERANCE_MS, calendar=None):
    """Paired empirical draws preserving the spot-IV dependence, from PRIOR sessions whose label matured before
    the cutoff. Every pair must carry the requested horizon identity, a matching duration (same-day) or a true
    next-session 09:45 exit (overnight), and the requested contract expiry; any mismatch is refused (EvidenceError),
    never silently reused for another horizon. Returns an OK artifact or an explicit INSUFFICIENT_SUPPORT artifact.
    For next_session, sessions are counted by entry session, so >= min_sessions independent overnight gaps."""
    ident = horizon_identity(horizon_name)
    if not _int_ms(cutoff_ms):
        raise fc.EvidenceError("ARTIFACT_TIMESTAMP_INVALID")
    for p in pairs:
        if not isinstance(p, dict) or not _int_ms(p.get("t0_ms")) or not _int_ms(p.get("t1_ms")) \
                or not fc.is_finite_number(p.get("r")) or not fc.is_finite_number(p.get("div")):
            raise fc.EvidenceError("M2_PAIR_VALUE_INVALID")         # Gemini B2: typed, finite, non-boolean
    for p in pairs:
        _check_pair(p, ident, expiry, tolerance_ms, calendar)
    use = [p for p in pairs if p["session_date"] < session_date and p["t1_ms"] < cutoff_ms]
    sessions = sorted({p["session_date"] for p in use})
    reasons = []
    if len(use) < min_pairs:
        reasons.append("M2_PAIRS_BELOW_MIN:%d<%d" % (len(use), min_pairs))
    if len(sessions) < min_sessions:
        reasons.append("M2_SESSIONS_BELOW_MIN:%d<%d" % (len(sessions), min_sessions))
    if reasons:
        return insufficient(M2_MODEL_ID, session_date=session_date, horizon_name=horizon_name, cutoff_ms=cutoff_ms,
                            reasons=reasons, expiry=expiry, n_pairs=len(use), n_independent_sessions=len(sessions))
    picks = _equal_session_picks(use, sessions, k)           # Codex R1: equal session probability, density-invariant
    draws = [[p["r"], p["div"]] for p in picks]
    draw_sessions = [p["session_date"] for p in picks]        # Gemini B6/B7: preserved source-session identity
    return _seal({"schema": ARTIFACT_SCHEMA, "model_id": M2_MODEL_ID, "status": "OK", "session_date": session_date,
                  "horizon": horizon_name, "horizon_identity": ident, "expiry": expiry, "cutoff_ms": cutoff_ms,
                  "model_cutoff_ms": max(p["t1_ms"] for p in use),
                  "evidence_time_basis": "HTTP_RECEIPT_EXACT_CONTRACT", "sessions_used": sessions,
                  "n_pairs": len(use), "n_independent_sessions": len(set(draw_sessions)),
                  "n_sessions_in_evidence": len(sessions), "drift_convention": "EMPIRICAL_PAIRS_AS_OBSERVED",
                  "overnight_variance_share": None,
                  "session_weighting": M2_SESSION_WEIGHTING, "draws_per_session": len(picks) // len(sessions),
                  "surface_support": _surface_support(use, expiry),
                  "limitations": ["IV_CHANGE_NOT_CONDITIONED_WITHIN_OBSERVED_SURFACE_RANGE",
                                  "LEGS_OUTSIDE_OBSERVED_MONEYNESS_DTE_RANGE_REFUSED", "MU_FROM_EMPIRICAL_PAIRS",
                                  "OVERNIGHT_PATH_SHARE_NOT_ESTIMATED"],
                  "draws": draws, "draw_sessions": draw_sessions})


M2X_REQUIRED = ("instrument_key", "expiry", "option_type", "strike", "f0", "f1", "iv0", "iv1", "iv_unit",
                "session_date", "t1_session_date", "t0_ms", "t1_ms", "label_available_ms", "expiry_regime")
IV_UNIT = "DECIMAL_ANNUALIZED"     # 0.15 = 15% annualised implied volatility; percent units are refused, never guessed
# Label-availability contract (Codex F1): label_available_ms is the single authoritative time at which EVERY outcome
# input of the pair (exit forward and exit IV) was available on this device. It must be an integer >= t1_ms (an outcome
# cannot be available before its own exit observation); only pairs with label_available_ms < cutoff are used. A second
# maturity field (label_matured_ms) is refused as ambiguous rather than reconciled silently.


def _m2x_validate_pair(p):
    import re
    if "label_matured_ms" in p:
        raise fc.EvidenceError("M2X_LABEL_FIELD_AMBIGUOUS")
    if any(p.get(f) is None or p.get(f) == "" for f in M2X_REQUIRED):
        raise fc.EvidenceError("M2X_PAIR_IDENTITY_MISSING")
    if not _int_ms(p["label_available_ms"]):
        raise fc.EvidenceError("M2X_LABEL_AVAILABILITY_INVALID")
    if p["label_available_ms"] < p["t1_ms"]:
        raise fc.EvidenceError("M2X_LABEL_AVAILABILITY_BEFORE_EXIT")
    if not isinstance(p["instrument_key"], str) or not isinstance(p["expiry"], str) \
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["expiry"]):
        raise fc.EvidenceError("M2X_CONTRACT_METADATA_INVALID")
    if p["option_type"] not in ("CE", "PE"):
        raise fc.EvidenceError("M2X_OPTION_TYPE_INVALID")
    if not fc.is_finite_number(p["strike"]) or p["strike"] <= 0:
        raise fc.EvidenceError("M2X_STRIKE_INVALID")
    if not (fc.is_finite_number(p["f0"]) and fc.is_finite_number(p["f1"]) and p["f0"] > 0 and p["f1"] > 0):
        raise fc.EvidenceError("M2X_PAIR_IDENTITY_MISSING")
    if p["iv_unit"] != IV_UNIT:
        raise fc.EvidenceError("M2X_IV_UNIT_INVALID")
    if not (fc.is_finite_number(p["iv0"]) and fc.is_finite_number(p["iv1"]) and p["iv0"] > 0 and p["iv1"] > 0):
        raise fc.EvidenceError("M2X_IV_INVALID")
    if abs((p["iv1"] - p["iv0"]) - p["div"]) > 1e-12:
        raise fc.EvidenceError("M2X_PAIR_DIV_INCONSISTENT")        # dIV must be the contract's own IV change


M2X_EVIDENCE_TIME_BASIS_DEFAULT = "HTTP_RECEIPT_EXACT_CONTRACT"


def fit_m2_cross_expiry(pairs, *, cutoff_ms, session_date, horizon_name, expiry, expiry_regime, k=fc.M1_K,
                        min_pairs=M2_MIN_PAIRS, min_sessions=M2_MIN_SESSIONS, tolerance_ms=M2_PAIR_TOLERANCE_MS,
                        calendar=None, evidence_time_basis=M2X_EVIDENCE_TIME_BASIS_DEFAULT,
                        overnight_variance_share=None, overnight_boundary_ratio=None, fit_context=None,
                        seal_version=SEAL_VERSION_LEGACY):
    """M2X_NORM_v1 (Forecast completion A). Every pair is ONE exact contract's entry->exit outcome (same instrument,
    same expiry, horizon-bound, label matured before the cutoff). Pairs from different historical expiries are pooled
    only as separate outcomes, never joined. Normalisation: r = ln(F1/F0) of that contract's own forward (an
    expiry-specific forward of the same underlying, so expiry-invariant to first order); dIV = absolute IV change
    of that contract, NOT rescaled across DTE/moneyness (no fitted surface law yet). Surface differences are therefore
    handled by SUPPORT, not by transformation: the artifact records the observed (calendar DTE, ln K/F0) range of the
    pooled pairs; a candidate leg outside it is refused (M2_SURFACE_UNSUPPORTED_BUCKET). Expiry regimes are not mixed:
    every pair must carry expiry_regime equal to the target's (e.g. MONTHLY), else refused. Equal session weights
    (_equal_session_picks) apply exactly as for M2.

    evidence_time_basis is DECLARED BY THE CALLER because the pooled pairs' availability clock depends on which
    producer supplied them. The raw-capture route keeps the default HTTP_RECEIPT_EXACT_CONTRACT. The legacy
    stored-snapshot route (bnf_legacy_evidence_v1) has no HTTP receipt, no broker timestamp and no exchange quote
    time at all, so it must declare DEVICE_POLL_CLOCK_RESEARCH_PROXY; stamping the default on it would relabel a
    weaker clock as a stronger one, which is exactly the clock-separation discipline the rest of this module keeps.
    It is a provenance field (no gate reads it), but it is part of the sealed body, so a different basis correctly
    yields a different artifact_id."""
    ident = horizon_identity(horizon_name)
    if not _int_ms(cutoff_ms):
        raise fc.EvidenceError("ARTIFACT_TIMESTAMP_INVALID")
    if not isinstance(evidence_time_basis, str) or not evidence_time_basis:
        raise fc.EvidenceError("M2X_EVIDENCE_TIME_BASIS_UNSET")
    if not isinstance(expiry_regime, str) or not expiry_regime:
        raise fc.EvidenceError("M2X_EXPIRY_REGIME_UNSET")
    for p in pairs:
        if not isinstance(p, dict) or not _int_ms(p.get("t0_ms")) or not _int_ms(p.get("t1_ms")) \
                or not fc.is_finite_number(p.get("r")) or not fc.is_finite_number(p.get("div")):
            raise fc.EvidenceError("M2_PAIR_VALUE_INVALID")
        _m2x_validate_pair(p)
        if abs(math.log(p["f1"] / p["f0"]) - p["r"]) > 1e-12:
            raise fc.EvidenceError("M2X_PAIR_FORWARD_INCONSISTENT")      # r must be this contract's own forward return
        if p["expiry_regime"] != expiry_regime:
            raise fc.EvidenceError("M2X_EXPIRY_REGIME_MIXED")
        if p["t1_session_date"] > p["expiry"]:
            raise fc.EvidenceError("M2X_PAIR_AFTER_EXPIRY")
        _check_pair(p, ident, p["expiry"], tolerance_ms, calendar)       # horizon identity / duration per contract
    meta = {}
    for p in pairs:                                                        # one identity per exact contract
        if meta.setdefault(p["instrument_key"], (p["expiry"], p["option_type"], p["strike"])) != \
                (p["expiry"], p["option_type"], p["strike"]):
            raise fc.EvidenceError("M2X_CONTRACT_METADATA_CONFLICT")
    use = [p for p in pairs if p["session_date"] < session_date and p["label_available_ms"] < cutoff_ms]   # F1
    sessions = sorted({p["session_date"] for p in use})
    reasons = []
    if len(use) < min_pairs:
        reasons.append("M2_PAIRS_BELOW_MIN:%d<%d" % (len(use), min_pairs))
    if len(sessions) < min_sessions:
        reasons.append("M2_SESSIONS_BELOW_MIN:%d<%d" % (len(sessions), min_sessions))
    if reasons:
        return insufficient(M2X_MODEL_ID, session_date=session_date, horizon_name=horizon_name, cutoff_ms=cutoff_ms,
                            reasons=reasons, expiry=expiry, n_pairs=len(use), n_independent_sessions=len(sessions),
                            seal_version=seal_version)
    picks = _equal_session_picks(use, sessions, k)
    sup = _surface_support_x(use)
    extra = {}
    if overnight_boundary_ratio is not None:
        extra["overnight_boundary_ratio"] = overnight_boundary_ratio
    if fit_context is not None:
        extra["fit_context"] = fit_context            # target DTE, DTE window, producer and time: the reuse policy reads it
    return _seal({**extra, "schema": ARTIFACT_SCHEMA, "model_id": M2X_MODEL_ID, "status": "OK", "session_date": session_date,
                  "horizon": horizon_name, "horizon_identity": ident, "expiry": expiry, "expiry_regime": expiry_regime,
                  "normalisation": M2X_NORMALISATION, "cutoff_ms": cutoff_ms,
                  "model_cutoff_ms": max(p["label_available_ms"] for p in use),
                  "evidence_time_basis": evidence_time_basis, "label_availability": "LABEL_AVAILABLE_MS_V1",
                  "iv_unit": IV_UNIT, "sessions_used": sessions, "evidence_expiries": sorted({p["expiry"] for p in use}),
                  "n_pairs": len(use), "n_contracts": len({p["instrument_key"] for p in use}),
                  "n_independent_sessions": len(sessions), "n_sessions_in_evidence": len(sessions),
                  "session_weighting": M2_SESSION_WEIGHTING, "draws_per_session": len(picks) // len(sessions),
                  "surface_support": sup, "drift_convention": "EMPIRICAL_PAIRS_AS_OBSERVED",
                  "overnight_variance_share": overnight_variance_share,
                  "limitations": ["IV_CHANGE_NOT_RESCALED_ACROSS_DTE_OR_MONEYNESS",
                                  "LEGS_OUTSIDE_OBSERVED_MONEYNESS_DTE_RANGE_REFUSED", "MU_FROM_EMPIRICAL_PAIRS"]
                                 + ([] if overnight_variance_share is not None
                                    else ["OVERNIGHT_PATH_SHARE_NOT_ESTIMATED"]),
                  "draws": [[p["r"], p["div"]] for p in picks], "draw_sessions": [p["session_date"] for p in picks],
                  "draw_identity": [{f: p[f] for f in ("instrument_key", "expiry", "option_type", "strike", "t0_ms",
                                                       "t1_ms", "t1_session_date")} for p in picks]}, seal_version)


def _surface_support_x(use):
    from datetime import date
    lm = [math.log(p["strike"] / p["f0"]) for p in use]
    dte = [(date.fromisoformat(p["expiry"]) - date.fromisoformat(p["session_date"])).days for p in use]
    by = {}
    for p, x, d in zip(use, lm, dte):
        e = by.setdefault(p["expiry"], {"dte": [], "lm": []})
        e["dte"].append(d)
        e["lm"].append(x)
    # Support is per evidence expiry (one contract series' own contiguous DTE span): pooling expiries never creates
    # support inside the gap between two series (e.g. Dec DTE 26-32 and Jan DTE 53-59 do not support DTE 52).
    return {"status": "OBSERVED_RANGE", "log_moneyness": [min(lm), max(lm)], "dte_days": [min(dte), max(dte)],
            "basis": "PER_EXPIRY_SAME_CONTRACT_PAIRS",
            "by_expiry": {k: {"dte_days": [min(v["dte"]), max(v["dte"])],
                              "log_moneyness": [min(v["lm"]), max(v["lm"])]} for k, v in sorted(by.items())}}


# ------------------------------------------------------------------------------------------------ scenarios
def scenario_set(art, *, cutoff_ms, horizon, calendar=None):
    """Shared scenario identities for one validated artifact and one supported horizon. The horizon identity and
    duration, the artifact's expiry binding, the cutoff and the draws are all sealed into scenario_set_id.

    `calendar` must be the SAME calendar the pairs were built with. It used to be hardcoded to the default here
    while m2_pairs_from_observations threaded the caller's, so a run that pinned a calendar validated its
    next-session exit against a different one; the mismatch could refuse a valid horizon or admit a wrong one."""
    validate_artifact(art, cutoff_ms=cutoff_ms, horizon_name=horizon.get("name", art.get("horizon")))
    if horizon.get("status") != "OK":
        raise fc.EvidenceError("HORIZON_NOT_EVALUABLE:" + str(horizon.get("reason") or "UNKNOWN"))
    ident = art["horizon_identity"]
    if ident["kind"] == "SAME_DAY":
        if horizon.get("crosses_close") or horizon["t1_ms"] - cutoff_ms != ident["duration_ms"] \
                or abs(float(horizon.get("trading_minutes", -1)) * 60000 - ident["duration_ms"]) > 1:
            raise fc.EvidenceError("SCENARIO_HORIZON_MISMATCH")
    else:
        t1_target, _ = horizon_exit_ms(cutoff_ms, ident, calendar)
        if not horizon.get("crosses_close") or horizon["t1_ms"] != t1_target:
            raise fc.EvidenceError("SCENARIO_HORIZON_MISMATCH")
    scen = [{"sid": "S%03d" % i, "r": r, "div": dv, "session": art["draw_sessions"][i]}
            for i, (r, dv) in enumerate(art["draws"])]
    body = {"artifact_id": art["artifact_id"], "model_id": art["model_id"], "horizon_identity": ident,
            "expiry": art["expiry"], "cutoff_ms": cutoff_ms, "t1_ms": horizon["t1_ms"], "horizon": horizon,
            "n_independent_sessions": len({x["session"] for x in scen}),
            "overnight_variance_share": art.get("overnight_variance_share"),
            "surface_support": art.get("surface_support"),
            "uncertainty_basis": art.get("uncertainty_basis", "SESSION_LABELLED_DRAWS"),
            "crosses_close": bool(horizon.get("crosses_close")), "scenarios": scen}
    if art.get("overnight_boundary_ratio") is not None:      # added only when declared: legacy ids are unchanged
        body["overnight_boundary_ratio"] = art["overnight_boundary_ratio"]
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


def stats(values, *, n_sessions=None, sessions=None):
    """Distribution summary. Gemini B7: uncertainty is the SE of the mean of per-session means, sd(session means) /
    sqrt(S) over S preserved source-session identities, with a one-sided 95% Student-t critical value at df = S - 1
    (UNCERTAINTY_METHOD). Gemini B11: values must be finite; with fewer than 2 values (or 2 sessions) sd / se are
    None with an explicit uncertainty_status, never Infinity. n_sessions is kept for callers that only report."""
    if not isinstance(values, list) or not values or not all(fc.is_finite_number(x) for x in values):
        raise fc.EvidenceError("STATS_VALUES_INVALID")
    v = sorted(values)
    n = len(v)
    q = lambda p: v[min(n - 1, max(0, math.ceil(p * n) - 1))]
    mean = math.fsum(v) / n
    sd = math.sqrt(math.fsum((x - mean) ** 2 for x in v) / (n - 1)) if n > 1 else None
    out = {"n": n, "mean": mean, "sd": sd, "median": (v[(n - 1) // 2] + v[n // 2]) / 2,
           "p10_var10": q(0.10), "p25": q(0.25), "p75": q(0.75), "p90": q(0.90),
           "prob_positive": sum(1 for x in v if x > 0) / n, "min": v[0], "max": v[-1],
           "uncertainty_method": UNCERTAINTY_METHOD, "session_mean": None, "se_session": None, "t_crit": None,
           "n_sessions": None, "uncertainty_status": "SESSION_IDENTITY_MISSING"}
    if sessions is not None:
        if not isinstance(sessions, list) or len(sessions) != n or not all(isinstance(x, str) and x for x in sessions):
            raise fc.EvidenceError("STATS_SESSION_IDENTITY_INVALID")
        by = {}
        for x, lab in zip(values, sessions):
            by.setdefault(lab, []).append(x)
        means = [math.fsum(xs) / len(xs) for _, xs in sorted(by.items())]
        S = len(means)
        out["n_sessions"] = S
        out["session_mean"] = math.fsum(means) / S
        if S < 2:
            out["uncertainty_status"] = "UNAVAILABLE_FEWER_THAN_2_SESSIONS"
        else:
            msd = math.sqrt(math.fsum((m - out["session_mean"]) ** 2 for m in means) / (S - 1))
            out.update(se_session=msd / math.sqrt(S), t_crit=t95_one_sided(S - 1), uncertainty_status="OK")
    return out


def _tick_times(t0_ms, t1_ms, ident, calendar):
    """Monitor evaluation times (t0, t1]: every MONITOR_CADENCE_MS inside sessions, the session close, the next open
    (overnight gap) and t1. Each tick carries its share of trading time (variance-time) and a gap flag."""
    from datetime import datetime
    ticks = []
    if ident["kind"] == "SAME_DAY":
        t = t0_ms
        while t + MONITOR_CADENCE_MS < t1_ms:
            t += MONITOR_CADENCE_MS
            ticks.append((t, False))
        ticks.append((t1_ms, False))
        return ticks
    # Walk every intervening session, retaining each overnight gap as a fillable tick.
    day = fc._ist(t0_ms).date()
    final_day = fc._ist(t1_ms).date()
    t = t0_ms
    while day <= final_day:
        close = ms.ist_to_ms(datetime(day.year, day.month, day.day, 15, 30, tzinfo=ms.IST))
        end = min(close, t1_ms)
        while t + MONITOR_CADENCE_MS < end:
            t += MONITOR_CADENCE_MS
            ticks.append((t, False))
        if not ticks or ticks[-1][0] != end:
            ticks.append((end, False))
        if day == final_day:
            break
        day = _calendar(calendar).next_session(day)
        t = ms.ist_to_ms(datetime(day.year, day.month, day.day, 9, 15, tzinfo=ms.IST))
        ticks.append((t, True))
    return ticks


def _variance_weights(t0_ms, ticks, ident, overnight_share, boundary_ratio=None):
    """Variance-time share of each tick interval.
    SAME_DAY: proportional to elapsed minutes.
    Multi-session, LEGACY artifacts: the artifact's single declared `overnight_variance_share` is the TOTAL overnight
      allocation of that horizon (split over its gaps); correct only for the horizon it was estimated for.
    Multi-session, artifacts with `overnight_boundary_ratio` r = Var(one overnight gap) / Var(one full trading day's
      intraday): every gap carries r * FULL_DAY_MINUTES minute-equivalents and every intraday interval its elapsed
      minutes, normalised. The overnight share of ANY horizon then follows from its actual number of session
      boundaries and trading minutes (n*r*375 / (n*r*375 + minutes)); it is not borrowed from another horizon."""
    prev, mins = t0_ms, []
    for t, gap in ticks:
        mins.append(0.0 if gap else (t - prev) / 60000.0)
        prev = t
    tot = math.fsum(mins)
    if ident["kind"] == "SAME_DAY":
        return [m / tot for m in mins]
    gaps = sum(1 for _, gap in ticks if gap)
    if boundary_ratio is not None:
        if not fc.is_finite_number(boundary_ratio) or boundary_ratio < 0 or not gaps:
            raise fc.EvidenceError("PATH_OVERNIGHT_SHARE_INVALID")
        gap_eq = boundary_ratio * FULL_DAY_MINUTES
        total = tot + gaps * gap_eq
        return [gap_eq / total if gap else m / total for m, (_, gap) in zip(mins, ticks)]
    if overnight_share is None:
        raise fc.EvidenceError("PATH_OVERNIGHT_SHARE_UNDECLARED")
    if not fc.is_finite_number(overnight_share) or not 0 <= overnight_share <= 1 or not gaps:
        raise fc.EvidenceError("PATH_OVERNIGHT_SHARE_INVALID")
    # The fitted share is the total overnight variance allocation for this horizon.
    return [overnight_share / gaps if gap else (1.0 - overnight_share) * m / tot
            for m, (_, gap) in zip(mins, ticks)]


def overnight_share_for_horizon(boundary_ratio, n_boundaries, intraday_minutes):
    """Overnight share of a horizon's variance from its OWN boundary count and trading minutes (see _variance_weights)."""
    gap = n_boundaries * boundary_ratio * FULL_DAY_MINUTES
    return gap / (gap + intraday_minutes)


def boundary_ratio_from_daily_share(daily_share):
    """r = s / (1 - s) for s = overnight share of ONE full close-to-close day (the F1 measurement)."""
    if not fc.is_finite_number(daily_share) or not 0 <= daily_share < 1:
        raise fc.EvidenceError("OVERNIGHT_DAILY_SHARE_INVALID")
    return daily_share / (1.0 - daily_share)


def scenario_paths(sset, ticks, weights):
    """Gemini B8: deterministic seeded Brownian bridge per shared scenario, pinned to the paired terminal draw (r, dIV).
    Log-forward increments have the scenario set's terminal dispersion spread over variance-time; dIV moves linearly
    in variance-time. Seed = sha256(scenario_set_id, sid), so every competing action sees the SAME paths."""
    rs = [x["r"] for x in sset["scenarios"]]
    mu = math.fsum(rs) / len(rs)
    sig = math.sqrt(math.fsum((x - mu) ** 2 for x in rs) / (len(rs) - 1)) if len(rs) > 1 else 0.0
    out = {}
    for s in sset["scenarios"]:
        rng = random.Random(int(hashlib.sha256((sset.get("path_seed_id", sset["scenario_set_id"]) + s["sid"]).encode()).hexdigest()[:16], 16))
        cum, path = 0.0, []
        for w in weights:
            cum += rng.gauss(0.0, 1.0) * sig * math.sqrt(w)
            path.append(cum)
        w_tot, end = 0.0, path[-1]
        pts = []
        for w, x in zip(weights, path):
            w_tot += w
            frac = min(1.0, w_tot)
            pts.append((x - frac * end + frac * s["r"], frac * s["div"]))
        pts[-1] = (s["r"], s["div"])                               # exact terminal pairing
        out[s["sid"]] = pts
    return out


def policy_outcomes(tick_pnl, target, stop):
    """The monitor's discrete rule (bnf_decision_plan_v1.monitor): at each tick, net <= stop -> EXIT_STOP first, else
    net >= a positive target -> EXIT_TARGET; otherwise exit at the deadline tick (EXIT_DEADLINE). A gap through the stop fills at
    the gapped tick value (worse than the stop), never at the stop. Ambiguity (both touched within one interval) is
    resolved stop-first, which is also the monitor's evaluation order."""
    out = {}
    for sid, path in tick_pnl.items():
        res = None
        for i, v in enumerate(path):
            if v <= stop:
                res = (v, "EXIT_STOP", i)
                break
            # An unsupported nonpositive profit target is not a target hit.
            # The selector independently refuses this plan; preserve stop/deadline
            # diagnostics without manufacturing an immediate successful exit.
            if target > 0 and v >= target:
                res = (v, "EXIT_TARGET", i)
                break
        out[sid] = res or (path[-1], "EXIT_DEADLINE", len(path) - 1)
    return out


# --------------------------------------------------------------------------- poll-scoped pricing cache (exactness first)
# One poll evaluates hundreds of structures that SHARE legs, scenario paths and tick grids. Everything below is cached
# only for the lifetime of a `pricing_cache()` context and only under keys that contain every input of the cached value
# (scenario-set id, calendar identity, instrument, forward, entry IV, strike, type, rate, expiry, tick grid). Results are
# bit-identical to the uncached computation (asserted by test). Outside a context nothing is cached.
import bnf_budget as _budget
import bnf_pricing_kernel as _kernel

_SCALAR_GRID_PRICE = fc.black76_prevalidated
_CANONICAL_FEE = fees.one_side_fee
_CANONICAL_PREPARE = fees.prepare_one_side_fee

import threading as _threading
from contextlib import contextmanager as _contextmanager

_LOCAL = _threading.local()


@_contextmanager
def pricing_cache():
    prev = getattr(_LOCAL, "cache", None)
    _LOCAL.cache = {"ticks": {}, "paths": {}, "tau": {}, "grid": {}, "dfs": {}, "exit_rows": {},
                    "packed_paths": {}, "packed_rates": {},
                    "stats": {"grid_hits": 0, "grid_miss": 0, "paths_hits": 0, "paths_miss": 0}}
    try:
        yield _LOCAL.cache
    finally:
        _LOCAL.cache = prev


def _cache():
    return getattr(_LOCAL, "cache", None)


def _memo(bucket, key, build):
    c = _cache()
    if c is None:
        return build()
    d = c[bucket]
    if key in d:
        if bucket in ("grid", "paths"):
            c["stats"][bucket + "_hits"] += 1
        return d[key]
    v = build()
    d[key] = v
    if bucket in ("grid", "paths"):
        c["stats"][bucket + "_miss"] += 1
    return v


def _exit_rows(grid, is_long, haircut, entry):
    """Executable exits and P&L contributions for a leg shared by several verticals."""
    result = {}
    for sid, row in grid.items():
        _budget.check("exit_rows")
        if is_long:
            marks = [model - haircut for model in row]
            prices = [0.0 if mark < 0.0 else mark for mark in marks]
            cash = [px - entry for px in prices]
        else:
            prices = [model + haircut for model in row]
            cash = [entry - px for px in prices]
        result[sid] = (prices, cash)
    return result


def evaluate_structure(legs, sset, *, fee_fn, calendar=None, haircut_multiplier=1.0):
    """legs: [{"state": build_state output, "side": "LONG"|"SHORT"}] (1 or 2 legs, same expiry, same lot).
    Returns per-scenario executable net rupees keyed by the SHARED scenario ids, plus entry economics."""
    if not 1 <= len(legs) <= 2:
        raise fc.EvidenceError("STRUCTURE_LEG_COUNT_UNSUPPORTED")
    if sset.get("format") == "bnf_joint_path_v1":
        from bnf_joint_path_v1 import evaluate_structure as joint_evaluate
        try:
            return joint_evaluate(legs, sset, fee_fn, haircut_multiplier)
        except (ValueError, TypeError, KeyError) as error:
            raise fc.EvidenceError("JOINT_FORECAST_REFUSED: " + str(error)) from error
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
    if sset["model_id"] in (M2_MODEL_ID, M2X_MODEL_ID):
        why = surface_refusal(sset.get("surface_support"), legs, expiry, fc._ist(t0_ms).date().isoformat())
        if why:
            raise fc.EvidenceError(why)
    t1_ms = h["t1_ms"]
    ident = sset["horizon_identity"]
    cal_id = id(_calendar(calendar))
    tkey = (t0_ms, t1_ms, ident["name"], expiry, cal_id, sset.get("overnight_variance_share"),
            sset.get("overnight_boundary_ratio"))

    cache = _cache()
    if cache is not None and cache.get("active_set") != sset["scenario_set_id"]:
        # The selector completes each scenario set in turn. Release its large arrays before pricing the next.
        for bucket in ("grid", "paths", "exit_rows", "packed_paths", "packed_rates"):
            cache[bucket].clear()
        cache["active_set"] = sset["scenario_set_id"]

    def build_ticks():
        tk = _tick_times(t0_ms, t1_ms, ident, calendar)
        wt = _variance_weights(t0_ms, tk, ident, sset.get("overnight_variance_share"), sset.get("overnight_boundary_ratio"))
        meta = [(t, gap, ms.tau_years(t, expiry, calendar), fc._ist(t).date().isoformat()) for t, gap in tk]
        return tk, wt, meta
    ticks, weights, tick_meta = _memo("ticks", tkey, build_ticks)
    d0 = fc._ist(t0_ms).date().isoformat()
    priced = []
    for lg in legs:
        st, q, lid = lg["state"], lg["state"]["quote"], lg["state"]["identity"]
        f0, df0 = st["forward"]["forward"], st["discount"]["df"]
        rate = st["discount"]["rate"]
        dfs = _memo("dfs", (rate, expiry, tkey), lambda: [
            math.exp(-rate * (ms.expiry_close(expiry) - fc._ist(t)).total_seconds() / 86400.0 / 365.0)
            for t, _ in ticks])
        iv0 = fc.solve_iv(q["mid"], f0, lid["strike"], st["tau_entry_years"], lid["option_type"], df0)
        priced.append({"leg": lg, "f0": f0, "dfs": dfs, "iv0": iv0, "k": lid["strike"], "cp": lid["option_type"],
                       "entry_px": q["ask"] if lg["side"] == "LONG" else q["bid"],
                       "haircut": haircut_multiplier * (q["ask"] - q["bid"]) / 2.0,
                       "rate": rate, "key": st["instrument_key"]})
    buy0 = math.fsum(p["entry_px"] for p in priced if p["leg"]["side"] == "LONG")
    sell0 = math.fsum(p["entry_px"] for p in priced if p["leg"]["side"] == "SHORT")
    entry_fee = fee_fn(sell0, buy0, len(legs), units, d0)
    net_debit_pts = buy0 - sell0                       # >0 debit, <0 credit
    paths = _memo("paths", (sset["scenario_set_id"], tkey), lambda: scenario_paths(sset, ticks, weights))

    native = (_kernel.STATUS == "READY" and cache is not None
              and fc.black76_prevalidated is _SCALAR_GRID_PRICE
              and fee_fn is _CANONICAL_FEE and getattr(fee_fn, "prepare", None) is _CANONICAL_PREPARE)
    progress = _budget.poll_progress()
    native_counts = progress.get("native_pricing") if progress else None

    def model_grid(p):
        """Model premium per scenario and tick for ONE leg (the part shared by every structure containing it)."""
        fc.validate_black76_grid(p["k"], [m[2] for m in tick_meta], p["dfs"], p["cp"])
        grid, floored = {}, 0
        if native:
            taus = _kernel.doubles(m[2] for m in tick_meta)
            discounts = _kernel.doubles(p["dfs"])
        for s in sset["scenarios"]:
            _budget.check("model_grid")
            sid = s["sid"]
            if native:
                packed_path = _memo("packed_paths", (sset["scenario_set_id"], tkey, sid),
                                    lambda: _kernel.pack_path(paths[sid]))
                batch = _kernel.grid(packed_path, taus, discounts, p["f0"], p["k"], p["iv0"],
                                     IV_FLOOR, p["cp"] == "CE")
                if batch is not None:
                    grid[sid], floors = batch
                    floored += floors
                    if native_counts is not None:
                        native_counts["grid_rows"] += 1
                    continue
            row = []
            for j, (t, gap, tau, dt) in enumerate(tick_meta):
                r_t, div_t = paths[s["sid"]][j]
                sig = p["iv0"] + div_t
                if sig < IV_FLOOR:
                    sig, floored = IV_FLOOR, floored + 1
                row.append(fc.black76_prevalidated(p["f0"] * math.exp(r_t), p["k"], tau, sig, p["cp"], p["dfs"][j]))
            grid[sid] = _kernel.doubles(row) if native else row
        return grid, floored
    vertical = len(priced) == 2 and legs[0]["side"] != legs[1]["side"] and cache is not None and not native
    for p in priced:
        grid_key = (sset["scenario_set_id"], tkey, p["key"], p["f0"], p["iv0"], p["k"], p["cp"], p["rate"], native)
        p["grid"], p["floored"] = _memo("grid", grid_key, lambda p=p: model_grid(p))
        if vertical:
            is_long = p["leg"]["side"] == "LONG"
            row_key = (grid_key, is_long, p["haircut"], p["entry_px"])
            p["exit_rows"] = _memo("exit_rows", row_key, lambda: _exit_rows(
                p["grid"], is_long, p["haircut"], p["entry_px"]))
    iv_floored = sum(p["floored"] for p in priced)
    pnl, tick_pnl, max_sell, max_buy = {}, {}, 0.0, 0.0
    exit_prices = [[] for _ in priced]
    n_ticks = len(tick_meta)
    n_legs = len(legs)
    packed_rates = (_memo("packed_rates", (tkey, n_legs), lambda: _kernel.pack_rates(tick_meta, n_legs))
                    if native else None)
    prep = getattr(fee_fn, "prepare", None)
    if prep is not None:                      # same arithmetic, hoisted constants (see ev_v12_fees.prepare_one_side_fee)
        by_date = {}
        for _, _, _, dt in tick_meta:
            if dt not in by_date:
                if fee_fn is fees.one_side_fee and prep is fees.prepare_one_side_fee:
                    by_date[dt] = fees._prepare_fee(n_legs, units, dt, engine_floats=True)
                else:
                    by_date[dt] = prep(n_legs, units, dt)
        fee_at = [by_date[m[3]] for m in tick_meta]
    else:
        fee_at = [(lambda sell, buy, dt=m[3]: fee_fn(sell, buy, n_legs, units, dt)) for m in tick_meta]
    leg_info = [(p["grid"], p["leg"]["side"] == "LONG", p["haircut"], p["entry_px"]) for p in priced]
    isfinite = math.isfinite
    for s in sset["scenarios"]:
        _budget.check("evaluate_structure")
        sid = s["sid"]
        rows = [(g[sid], is_long, hc, e0) for g, is_long, hc, e0 in leg_info]
        batch = _kernel.net(rows, units, entry_fee, packed_rates) if native else None
        if batch is not None:
            vals, row_max_sell, row_max_buy = batch
            max_sell = max(max_sell, row_max_sell)
            max_buy = max(max_buy, row_max_buy)
            if native_counts is not None:
                native_counts["economics_rows"] += 1
        elif vertical:
            (px0, cash0), (px1, cash1) = (p["exit_rows"][sid] for p in priced)
            sells, buys = (px0, px1) if rows[0][1] else (px1, px0)
            max_sell = max(max_sell, max(sells))
            max_buy = max(max_buy, max(buys))
            vals = [units * ((0.0 + c0) + c1) - entry_fee
                    - (fee(0.0 + sell, 0.0 + buy) if sell + buy > 0.0 else 0.0)
                    for c0, c1, sell, buy, fee in zip(cash0, cash1, sells, buys, fee_at)]
        else:
            vals = []
            for j in range(n_ticks):
                sell1 = buy1 = cash = 0.0
                for row, is_long, hc, e0 in rows:
                    model = row[j]
                    if is_long:
                        px = model - hc
                        if px < 0.0:
                            px = 0.0
                        sell1 += px; cash += px - e0
                    else:
                        px = model + hc
                        buy1 += px; cash += e0 - px
                if sell1 > max_sell:
                    max_sell = sell1
                if buy1 > max_buy:
                    max_buy = buy1
                exit_fee = fee_at[j](sell1, buy1) if (sell1 + buy1) > 0 else 0.0
                vals.append(units * cash - entry_fee - exit_fee)
        for leg_index, (row, is_long, hc, e0) in enumerate(rows):
            m = row[n_ticks - 1]
            exit_prices[leg_index].append(max(0.0, m - hc) if is_long else m + hc)
        if batch is None and not all(map(isfinite, vals)):
            raise fc.EvidenceError("SCENARIO_PNL_NONFINITE")
        tick_pnl[sid] = vals
        pnl[sid] = vals[-1]
    sessions = [s["session"] for s in sset["scenarios"]]
    return {"version": VERSION, "scenario_set_id": sset["scenario_set_id"], "model_id": sset["model_id"],
            "artifact_id": sset["artifact_id"], "units": units, "expiry": expiry, "t0_ms": t0_ms, "t1_ms": t1_ms,
            "legs": [{"instrument_key": p["leg"]["state"]["instrument_key"], "side": p["leg"]["side"],
                      "strike": p["k"], "option_type": p["cp"], "entry_px": p["entry_px"], "iv0": p["iv0"],
                      "bid": p["leg"]["state"]["quote"]["bid"], "ask": p["leg"]["state"]["quote"]["ask"],
                      "quote_basis": p["leg"]["state"]["quote"]["quote_basis"],
                      "capture_id": p["leg"]["state"]["quote"]["capture_id"]} for p in priced],
            "forecast_exit_legs": [
                {"instrument_key": p["leg"]["state"]["instrument_key"], "side": p["leg"]["side"],
                 "entry_price_points": p["entry_px"],
                 "forecast_exit_mean_points": math.fsum(prices) / len(prices),
                 "forecast_exit_p10_points": sorted(prices)[round((len(prices) - 1) * .1)],
                 "forecast_exit_p50_points": sorted(prices)[round((len(prices) - 1) * .5)],
                 "forecast_exit_p90_points": sorted(prices)[round((len(prices) - 1) * .9)]}
                for p, prices in zip(priced, exit_prices)],
            "net_debit_points": net_debit_pts, "entry_fee_rupees": entry_fee, "iv_floor_hits": iv_floored,
            "path_model": {"model": PATH_MODEL, "cadence_ms": MONITOR_CADENCE_MS, "n_ticks": len(ticks),
                           "tick_ms": [t for t, _ in ticks], "gap_tick_index": [i for i, (_, g) in enumerate(ticks) if g],
                           "overnight_variance_share": sset.get("overnight_variance_share"),
                           **({"overnight_boundary_ratio": sset["overnight_boundary_ratio"]}
                              if sset.get("overnight_boundary_ratio") is not None else {})},
            "max_exit_sell_premium_points": max_sell, "max_exit_buy_premium_points": max_buy,
            "scenario_sessions": sessions, "pnl_by_sid": pnl, "tick_pnl_by_sid": tick_pnl,
            "stats": stats(list(pnl.values()), sessions=sessions)}
