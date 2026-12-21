"""bnf_legacy_evidence_v1 - legacy stored-snapshot evidence adapter (RESEARCH_ONLY; no decision authority).

Second producer of the ONE normalized evidence schema that bnf_scenario_engine_v1.m2_pairs_from_observations /
fit_m2_cross_expiry already consume. The first producer is the raw-capture route
(mr_market_source_captures -> bnf_market_state_v1 + research/bnf_forecast_evidence_20261205/tools/chain_m2x_run.py).

Source (the only one this module reads): ml_brain_snapshots.context_json.bnfChain, the pre-raw-capture nested chain
    bnfChain.expiry, bnfChain.atm, bnfChain.atmIv, bnfChain.bnf_spot,
    bnfChain.strikes["<strike>"].{CE,PE}.{bid,ask,iv,ltp,mid,oi,volume,delta,gamma,theta,vega,
                                         instrument_key,instrumentKey,symbol,trading_symbol}
Verified present 2026-05-29..2026-08-14 (3 monthly BNF expiry series: 2026-06-30, 2026-07-28, 2026-08-25).

CLOCKS (kept apart, never relabelled; the legacy row carries strictly less timing evidence than a raw capture):
  EXCHANGE_QUOTE_TIME   absent in this source           -> None + reason
  FEED_SERVER_TIME      absent in this source           -> None + reason (the nested chain has no broker timestamp)
  LAST_TRADE_TIME       absent in this source           -> None + reason
  HTTP_RECEIPT          absent in this source           -> None + reason
  DEVICE_POLL_CLOCK     ml_brain_snapshots.poll_ts, equal to context_json.now_ms (the device's own poll clock)
  DB_ARRIVAL            ml_brain_snapshots.created_at   (kept only as a lag diagnostic, never an availability time)
[CLOCK_BASIS] is therefore DEVICE_POLL_CLOCK_RESEARCH_PROXY: the best available availability evidence is "the device
held this chain at its poll time". It is NOT a broker snapshot generation time and NOT an exchange update time; a
quote repeated unchanged across polls cannot be distinguished from a fresh identical quote here. Every observation is
stamped EXECUTION_EVIDENCE = False, so Paper admission (bnf_market_state_v1.admission_evidence, which requires
QUOTE_BASIS_EXEC) still refuses it.

IV UNITS are DETERMINED, never assumed: [iv_unit_verdict] re-solves Black-76 IV from each leg's own stored mid under
the same forward/tau/discount convention and compares the stored `iv` with the solved decimal IV. The scale is
accepted only when the observed ratio clusters tightly on 100 (percent) or 1 (decimal); otherwise UNVERIFIED and the
caller gets no observations. The newer raw Upstox chain being percent is not evidence about this older producer.

FORWARD: undiscounted same-strike put-call parity F = K + C_mid - P_mid, median over the 3 strikes with the smallest
|C_mid - P_mid| (two-sided both legs). This is the same convention the raw-capture research adapter declares and
uses (research/bnf_forecast_evidence_20261205/tools/chain_m2x_run.py), so legacy and raw observations are directly
comparable. The one deliberate difference is the IV unit: that adapter may divide by 100 unconditionally because the
raw Upstox chain is verifiably percent, whereas this older producer's unit is DETERMINED below, never assumed.
The forward remains an approximation (DISCOUNT_DF = 1.0, i.e. a
zero rate), and IV is solved under the same df, so forward and IV stay internally consistent.
"""
from __future__ import annotations

import math
import statistics
from datetime import date, timedelta

import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc
import ev_v12_calendar as _cal

VERSION = "bnf_legacy_evidence_v1"
SOURCE_ID = "ML_BRAIN_SNAPSHOTS_CONTEXT_JSON_BNFCHAIN_V1"
CLOCK_BASIS = "DEVICE_POLL_CLOCK_RESEARCH_PROXY"
EXECUTION_EVIDENCE = False
IV_UNIT = "DECIMAL_ANNUALIZED"          # the schema's unit, after a VERIFIED conversion
FORWARD_SOURCE = "UNDISCOUNTED_SAME_STRIKE_PARITY_MEDIAN_OF_3_NEAREST"
DISCOUNT_DF = 1.0                        # declared zero-rate approximation, shared by forward and IV solve
PARITY_MIN_STRIKES = 3
KEY_PREFIX = "NSE_FO|"
# Absent clocks, reported once per observation set rather than silently omitted.
ABSENT_CLOCKS = {"exchange_quote_ts_ms": "EXCHANGE_QUOTE_TIME_NOT_IN_SOURCE",
                 "feed_server_ts_ms": "LEGACY_NESTED_CHAIN_HAS_NO_BROKER_TIMESTAMP",
                 "last_trade_ts_ms": "LEGACY_NESTED_CHAIN_HAS_NO_LAST_TRADE_TIME",
                 "http_receipt_ms": "LEGACY_NESTED_CHAIN_HAS_NO_HTTP_RECEIPT"}
# IV-unit decision thresholds (declared, not tuned per dataset).
IV_UNIT_CANDIDATES = (("PERCENT", 100.0, 0.01), ("DECIMAL", 1.0, 1.0))
IV_UNIT_RATIO_TOL = 0.20                 # a sample agrees when |ratio/expected - 1| <= 20%
IV_UNIT_MIN_AGREE = 0.80                 # >= 80% of samples must agree with the accepted scale
IV_UNIT_MIN_SAMPLES = 50
# NSE index-option expiry weekday (Mon=0): the calendar's own weekly rule is Tuesday-based
# (ev_v12_calendar.CALENDAR_RULE_VERSION), and the observed legacy monthlies 2026-06-30 / 07-28 / 08-25 and the
# live 2026-12-29 are all Tuesdays, so the monthly series is the last Tuesday-based expiry of its month.
_EXPIRY_WEEKDAY = 1


class LegacyEvidenceError(ValueError):
    pass


def _num(x):
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _instrument_key(key):
    """Exact-contract identity from a legacy token, or None (counted as leg_missing_key).

    F5.1: the previous expression accepted anything `int()` would swallow -- `True` became NSE_FO|1, `-42` became
    NSE_FO|-42, `12345.9` was truncated to NSE_FO|12345, and a list/dict token raised an uncaught TypeError. A
    contract token is a positive integer, so only that is accepted, and a malformed token is dropped, never coerced.
    """
    if isinstance(key, bool) or key is None:
        return None
    if isinstance(key, str):
        tok = key[len(KEY_PREFIX):] if key.startswith(KEY_PREFIX) else key
        tok = tok.strip()
        if not tok.isdigit() or int(tok) <= 0:            # isdigit() already excludes signs and decimal points
            return None
        return KEY_PREFIX + str(int(tok))
    if isinstance(key, int):
        return KEY_PREFIX + str(key) if key > 0 else None
    if isinstance(key, float):
        # A float token is only acceptable when it is exactly an integer value; 12345.9 is corrupt, not 12345.
        return KEY_PREFIX + str(int(key)) if key > 0 and float(key).is_integer() else None
    return None                                            # list / dict / anything else: dropped, never coerced


def dte_days(expiry, session_date):
    """Calendar DTE, the same basis bnf_scenario_engine_v1._surface_support_x uses for its support ranges."""
    return (date.fromisoformat(expiry) - date.fromisoformat(session_date)).days


def month_monthly_expiry(year, month, *, calendar=None):
    """The dated BNF monthly expiry of one calendar month: the LAST weekly expiry that falls inside it, taken from
    the NSE calendar (weekly rule + holiday shift to the previous session), never from day arithmetic.

    Raises CalendarUnavailable when the calendar does not cover the year, so an unverifiable expiry fails closed
    instead of being labelled from a guess.
    """
    cal = calendar if calendar is not None else _cal.DEFAULT_CALENDAR
    last = date(year, month, _monthrange_last(year, month))
    # Walk back to the last expiry weekday on or before month end, then apply the holiday shift. Every date probed
    # stays inside this month, so a December lookup never reaches into an uncovered next year (which would make the
    # live 2026-12-29 monthly unverifiable).
    d = last - timedelta(days=(last.weekday() - _EXPIRY_WEEKDAY) % 7)
    while not cal.is_session(d):
        d -= timedelta(days=1)
        if d.month != month:
            raise _cal.CalendarUnavailable("NO_SESSION_EXPIRY_IN_MONTH")
    return d


def _monthrange_last(year, month):
    nxt = date(year, month, 28) + timedelta(days=4)
    return (nxt - timedelta(days=nxt.day)).day


def expiry_regime_of(expiry, *, calendar=None):
    """BNF monthly series only. A legacy chain tracking a non-monthly expiry is refused rather than mislabelled
    MONTHLY: fit_m2_cross_expiry never mixes regimes, so a wrong label would silently pool weekly with monthly.

    F10: this was a fixed `last_day - day > 6` subtraction, which rejected a holiday-shifted monthly whenever the
    month's final expiry weekday landed on last_day - 6 and a holiday pulled it back one more session
    (2026-08-24, 2026-11-23, 2027-05-24 all read as non-monthly). The regime is now decided by comparing the
    expiry against the calendar's own dated monthly expiry for that month.
    """
    try:
        d = date.fromisoformat(expiry)
    except (TypeError, ValueError):
        return None
    try:
        return "MONTHLY" if d == month_monthly_expiry(d.year, d.month, calendar=calendar) else None
    except _cal.CalendarUnavailable:
        return None                        # year outside calendar coverage -> unverifiable, so not labelled


# ------------------------------------------------------------------------------------------------ one snapshot
def normalize_snapshot(row, *, strict=True, calendar=None):
    """One legacy snapshot row -> {"status", "legs", "diagnostics", ...}. Nothing is inferred and nothing is
    repaired: every missing / conflicting / out-of-bounds field is counted and the affected leg is dropped.

    row: {"snapshot_id", "session_date", "poll_ms", "saved_now_ms", "db_arrival_ms"(optional), "expiry", "atm",
          "spot", "legs": [[strike, ce_bid, ce_ask, ce_iv, ce_key, pe_bid, pe_ask, pe_iv, pe_key], ...]}
    where *_key is the integer token of NSE_FO|<token> (the extractor keeps the verified prefix separately).
    """
    d = {k: 0 for k in ("legs_in", "leg_missing_quote", "leg_crossed_or_locked", "leg_nonpositive_iv",
                        "leg_missing_key", "leg_key_conflict", "leg_bad_strike", "legs_out")}
    d["leg_vendor_iv_missing"] = 0
    out = {"version": VERSION, "source": SOURCE_ID, "clock_basis": CLOCK_BASIS,
           "snapshot_id": row.get("snapshot_id"), "session_date": row.get("session_date"),
           "status": "REFUSED", "reasons": [], "legs": [], "diagnostics": d, "absent_clocks": dict(ABSENT_CLOCKS)}
    poll_ms = row.get("poll_ms")
    if not isinstance(poll_ms, int) or isinstance(poll_ms, bool):
        out["reasons"].append("POLL_CLOCK_INVALID")
        return out
    out["t_ms"] = poll_ms
    saved = row.get("saved_now_ms")
    # The device's two copies of its own clock must agree; a disagreement is reported, never averaged.
    if isinstance(saved, int) and not isinstance(saved, bool):
        out["poll_vs_saved_now_ms_delta"] = poll_ms - saved
        if abs(poll_ms - saved) > 60000:
            out["reasons"].append("DEVICE_CLOCK_DISAGREEMENT:%d" % (poll_ms - saved))
    else:
        out["reasons"].append("SAVED_NOW_MS_MISSING")
    arr = row.get("db_arrival_ms")
    if isinstance(arr, int) and not isinstance(arr, bool):
        out["db_arrival_lag_ms"] = arr - poll_ms       # diagnostic only; never an availability time
    sd = row.get("session_date")
    if not isinstance(sd, str) or not sd:
        out["reasons"].append("SESSION_DATE_MISSING")
        return out
    # F5.3: the poll must fall inside an NSE trading session, not merely on the same calendar date. A 15:40 or
    # 08:55 poll previously passed as OK and its quotes would have entered the evidence as if they were live marks.
    cal = calendar if calendar is not None else _cal.DEFAULT_CALENDAR
    ist = ms.ms_to_ist(poll_ms)
    if ist.date().isoformat() != sd:
        out["reasons"].append("POLL_CLOCK_NOT_IN_SESSION_DATE")
    else:
        try:
            if not cal.is_session(ist.date()):
                out["reasons"].append("POLL_NOT_ON_TRADING_SESSION")
        except _cal.CalendarUnavailable as exc:
            out["reasons"].append("SESSION_CALENDAR_UNAVAILABLE:" + str(exc))
        secs = ist.hour * 3600 + ist.minute * 60 + ist.second
        if not _cal.SESSION_OPEN_S <= secs <= _cal.SESSION_CLOSE_S:
            out["reasons"].append("POLL_OUTSIDE_SESSION_HOURS:%02d:%02d" % (ist.hour, ist.minute))
    expiry = row.get("expiry")
    if not isinstance(expiry, str) or len(expiry) != 10:
        out["reasons"].append("CHAIN_EXPIRY_MISSING")        # observed: some polls store "" (roll/boot races)
        return out
    # F5.2: a well-formed-looking but impossible date ("2026-99-99") used to raise an uncaught ValueError here,
    # because the length check ran before any parse.
    try:
        date.fromisoformat(expiry)
    except ValueError:
        out["reasons"].append("CHAIN_EXPIRY_UNPARSEABLE:" + expiry)
        return out
    out["expiry"] = expiry
    regime = expiry_regime_of(expiry, calendar=calendar)
    if regime is None:
        out["reasons"].append("EXPIRY_NOT_MONTHLY_SERIES:" + expiry)
        return out
    out["expiry_regime"] = regime
    out["dte_days"] = dte_days(expiry, sd)
    if out["dte_days"] < 0:
        out["reasons"].append("SESSION_AFTER_EXPIRY")
        return out
    legs = row.get("legs")
    if not isinstance(legs, list) or not legs:
        out["reasons"].append("STRIKES_EMPTY")
        return out
    seen = {}
    for item in legs:
        if not isinstance(item, (list, tuple)) or len(item) != 9:
            d["leg_bad_strike"] += 1
            continue
        strike = _num(item[0])
        if strike is None or strike <= 0:
            d["leg_bad_strike"] += 1
            continue
        for ot, (b, a, iv, key) in (("CE", item[1:5]), ("PE", item[5:9])):
            d["legs_in"] += 1
            bid, ask, raw_iv = _num(b), _num(a), _num(iv)
            ikey = _instrument_key(key)
            if ikey is None:
                d["leg_missing_key"] += 1
                continue
            # One exact contract identity per (expiry, strike, type) inside one snapshot.
            prev = seen.get((strike, ot))
            if prev is not None and prev != ikey:
                d["leg_key_conflict"] += 1
                continue
            seen[(strike, ot)] = ikey
            if bid is None or ask is None or bid <= 0 or ask <= 0:
                d["leg_missing_quote"] += 1
                continue
            if ask <= bid:
                d["leg_crossed_or_locked"] += 1
                continue
            # The vendor `iv` is OPTIONAL evidence. The engine's IV is always re-solved from this leg's own executable mid (observations(),
            # IV_BASIS_RESOLVED), so an ABSENT vendor value (production ml_option_chain_snapshots carries none for 2026-08-15..2026-11-26:
            # 100% null, then 0% null from 2026-11-27) must not discard an otherwise valid two-sided quote. It is counted, the leg keeps
            # iv_raw=None, and unit verification simply has no sample from it. A vendor value that is PRESENT but non-positive is a corrupt
            # row and is still dropped.
            if raw_iv is None:
                d["leg_vendor_iv_missing"] += 1
            elif raw_iv <= 0:
                d["leg_nonpositive_iv"] += 1
                continue
            d["legs_out"] += 1
            out["legs"].append({"instrument_key": ikey, "strike": strike, "option_type": ot,
                                "bid": bid, "ask": ask, "mid": (bid + ask) / 2.0, "iv_raw": raw_iv})
    out["atm"] = _num(row.get("atm"))
    out["spot"] = _num(row.get("spot"))
    if not out["legs"]:
        out["reasons"].append("NO_USABLE_LEGS")
        return out
    fwd = parity_forward(out["legs"])
    if fwd is None:
        out["reasons"].append("NO_PARITY_FORWARD")
        return out
    out.update(forward=fwd["forward"], forward_detail=fwd)
    if strict and out["reasons"]:
        return out
    out["status"] = "OK"
    return out


def parity_forward(legs):
    """Undiscounted same-strike parity forward (FORWARD_SOURCE). None when fewer than PARITY_MIN_STRIKES strikes
    have two-sided CE and PE at the same strike."""
    by = {}
    for lg in legs:
        by.setdefault(lg["strike"], {})[lg["option_type"]] = lg
    cands = []
    for k, pair in by.items():
        if set(pair) == {"CE", "PE"}:
            cands.append((abs(pair["CE"]["mid"] - pair["PE"]["mid"]), k,
                          k + pair["CE"]["mid"] - pair["PE"]["mid"]))
    if len(cands) < PARITY_MIN_STRIKES:
        return None
    use = sorted(cands)[:PARITY_MIN_STRIKES]
    return {"forward": statistics.median(f for _, _, f in use), "forward_source": FORWARD_SOURCE,
            "discount_df": DISCOUNT_DF, "parity_strikes": sorted(k for _, k, _ in use),
            "parity_abs_cp_diff": [round(x, 4) for x, _, _ in use]}


# ------------------------------------------------------------------------------------------------ IV units
def iv_unit_verdict(snapshots, *, calendar=None, max_samples=4000):
    """DETERMINE the stored `iv` unit by independent re-solve, per the module docstring. Returns
    {"status": "VERIFIED"|"UNVERIFIED", "unit", "scale_to_decimal", ...}. UNVERIFIED yields no observations."""
    ratios, skipped = [], {"solver_refused": 0, "tau_refused": 0, "vendor_iv_absent": 0}
    for snap in snapshots:
        if snap.get("status") != "OK":
            continue
        if len(ratios) >= max_samples:
            break                     # F11.3: leave the SNAPSHOT loop too, not just the inner leg loop
        for lg in snap["legs"]:
            if len(ratios) >= max_samples:
                break
            if lg.get("iv_raw") is None:
                skipped["vendor_iv_absent"] += 1          # no vendor value, so no unit sample (never a guessed one)
                continue
            try:
                tau = ms.tau_years(snap["t_ms"], snap["expiry"], calendar)
            except ms.StateRefused:
                skipped["tau_refused"] += 1
                continue
            try:
                solved = fc.solve_iv(lg["mid"], snap["forward"], lg["strike"], tau,
                                     lg["option_type"], DISCOUNT_DF)
            except fc.EvidenceError:
                skipped["solver_refused"] += 1
                continue
            if solved > 0:
                ratios.append(lg["iv_raw"] / solved)
    out = {"version": VERSION, "status": "UNVERIFIED", "unit": None, "scale_to_decimal": None,
           "n_samples": len(ratios), "skipped": skipped, "method":
           "STORED_IV_OVER_BLACK76_IV_RESOLVED_FROM_SAME_LEG_MID_SAME_FORWARD_TAU_DF"}
    if len(ratios) < IV_UNIT_MIN_SAMPLES:
        out["reason"] = "IV_UNIT_SAMPLES_BELOW_MIN:%d<%d" % (len(ratios), IV_UNIT_MIN_SAMPLES)
        return out
    med = statistics.median(ratios)
    out["median_ratio"] = med
    out["p05_ratio"], out["p95_ratio"] = _q(ratios, 0.05), _q(ratios, 0.95)
    for name, expected, scale in IV_UNIT_CANDIDATES:
        agree = sum(1 for r in ratios if abs(r / expected - 1.0) <= IV_UNIT_RATIO_TOL) / len(ratios)
        out.setdefault("agreement", {})[name] = agree
        if agree >= IV_UNIT_MIN_AGREE:
            out.update(status="VERIFIED", unit=name, scale_to_decimal=scale, agreement_accepted=agree)
    if out["status"] != "VERIFIED":
        out["reason"] = "IV_UNIT_AMBIGUOUS_NO_SCALE_REACHED_MIN_AGREEMENT"
    return out


def _q(xs, p):
    v = sorted(xs)
    return v[min(len(v) - 1, max(0, math.ceil(p * len(v)) - 1))]


# ------------------------------------------------------------------------------------------------ observations
IV_BASIS_RESOLVED = "RESOLVED_BLACK76_TRADING_TIME_SAME_FORWARD_DF_AS_ENGINE"
IV_BASIS_VENDOR = "VENDOR_VALUE_SCALED_TO_DECIMAL"


def observations(snapshots, *, iv_verdict, repeated_mark_scan=True, calendar=None,
                 iv_basis=IV_BASIS_RESOLVED):
    """The ONE normalized evidence schema, identical to the raw-capture adapter's rows, plus explicit provenance.

    Engine-consumed keys: instrument_key, expiry, session_date, t_ms, forward, iv, strike, option_type,
    expiry_regime, iv_unit. Provenance keys (ignored by the engine, required by review): source, clock_basis,
    execution_evidence, snapshot_id, iv_raw, iv_vendor_decimal, iv_basis, bid, ask, mid, dte_days.

    F2 -- `iv` is now RE-SOLVED, not the vendor value. The vendor `iv` field demonstrably uses a different
    convention from the engine: `iv_unit_verdict` re-solves Black-76 IV from each leg's own mid under the engine's
    exact (forward, tau_trading = trading_seconds / (252 x 22500), df = 1.0) basis and finds the stored value is
    ~101.1% of it, not 100.0% (p05 97.5, p95 104.7). That residual spread is a clock/rate convention difference
    (calendar-time ACT/365 and a non-zero rate), not noise, and it is not a constant factor, so no scalar can
    remove it. Because `evaluate_structure` re-solves iv0 and reprices on trading time, feeding it a calendar-time
    dIV injects a systematic mismatch -- worst across a weekend, where calendar time advances but trading time does
    not, so a genuinely flat IV appears to jump.

    So `iv` is the re-solve on the engine's own clock, and the vendor value is retained alongside as
    `iv_raw` / `iv_vendor_decimal` for unit verification and diagnostics. Solver and tau refusals are counted and
    the affected leg is dropped, never defaulted. `iv_basis=IV_BASIS_VENDOR` restores the old behaviour for
    A/B diagnosis only.
    """
    if not isinstance(iv_verdict, dict) or iv_verdict.get("status") != "VERIFIED":
        raise LegacyEvidenceError("IV_UNIT_UNVERIFIED:" + str((iv_verdict or {}).get("reason", "NO_VERDICT")))
    if iv_basis not in (IV_BASIS_RESOLVED, IV_BASIS_VENDOR):
        raise LegacyEvidenceError("IV_BASIS_UNSUPPORTED:" + str(iv_basis))
    scale = iv_verdict["scale_to_decimal"]
    obs, diag = [], {"snapshots_in": len(snapshots), "snapshots_ok": 0, "obs_out": 0,
                     "iv_unit": iv_verdict["unit"], "iv_scale_to_decimal": scale, "iv_basis": iv_basis,
                     "iv_solver_refused": 0, "iv_tau_refused": 0, "iv_nonpositive": 0, "iv_vendor_missing": 0}
    ratios = []
    for snap in snapshots:
        if snap.get("status") != "OK":
            diag.setdefault("snapshot_refusals", {})
            for r in snap.get("reasons") or ["UNKNOWN"]:
                k = str(r).split(":")[0]
                diag["snapshot_refusals"][k] = diag["snapshot_refusals"].get(k, 0) + 1
            continue
        diag["snapshots_ok"] += 1
        try:
            tau = ms.tau_years(snap["t_ms"], snap["expiry"], calendar)
        except ms.StateRefused as exc:
            diag["iv_tau_refused"] += len(snap["legs"])
            diag.setdefault("tau_refusal_reasons", {})
            diag["tau_refusal_reasons"][str(exc)] = diag["tau_refusal_reasons"].get(str(exc), 0) + 1
            continue
        for lg in snap["legs"]:
            raw = lg.get("iv_raw")
            vendor = None if raw is None else raw * scale
            if vendor is None:
                diag["iv_vendor_missing"] += 1
                if iv_basis != IV_BASIS_RESOLVED:         # the diagnostic vendor basis has nothing to use for this leg
                    continue
            if iv_basis == IV_BASIS_RESOLVED:
                try:
                    iv = fc.solve_iv(lg["mid"], snap["forward"], lg["strike"], tau,
                                     lg["option_type"], DISCOUNT_DF)
                except fc.EvidenceError as exc:
                    diag["iv_solver_refused"] += 1
                    diag.setdefault("solver_refusal_reasons", {})
                    k = str(exc).split(":")[0]
                    diag["solver_refusal_reasons"][k] = diag["solver_refusal_reasons"].get(k, 0) + 1
                    continue
            else:
                iv = vendor
            if not (math.isfinite(iv) and iv > 0):
                diag["iv_nonpositive"] += 1
                continue
            if vendor is not None and math.isfinite(vendor) and vendor > 0:
                ratios.append(vendor / iv)
            obs.append({"instrument_key": lg["instrument_key"], "expiry": snap["expiry"],
                        "session_date": snap["session_date"], "t_ms": snap["t_ms"],
                        "forward": snap["forward"], "iv": iv, "strike": lg["strike"],
                        "option_type": lg["option_type"], "expiry_regime": snap["expiry_regime"],
                        "iv_unit": IV_UNIT,
                        "source": SOURCE_ID, "clock_basis": CLOCK_BASIS, "iv_basis": iv_basis,
                        "execution_evidence": EXECUTION_EVIDENCE, "snapshot_id": snap["snapshot_id"],
                        "iv_raw": raw, "iv_vendor_decimal": vendor,
                        "bid": lg["bid"], "ask": lg["ask"], "mid": lg["mid"],
                        "dte_days": snap["dte_days"]})
    diag["obs_out"] = len(obs)
    if ratios:
        ratios.sort()
        diag["vendor_over_resolved_iv"] = {
            "median": statistics.median(ratios), "p05": _q(ratios, 0.05), "p95": _q(ratios, 0.95), "n": len(ratios),
            "note": "vendor IV divided by the engine-convention re-solve; 1.0 would mean the conventions agree"}
    if repeated_mark_scan:
        diag["repeated_marks"] = repeated_marks(obs)
    return obs, diag


def repeated_marks(obs):
    """A quote identical to the SAME contract's previous poll in the same session. On this clock a repeated mark and
    a fresh identical mark are indistinguishable, so these are reported, not dropped (dropping them would bias the
    IV-change distribution toward movement)."""
    by, rep = {}, 0
    for o in obs:
        by.setdefault((o["instrument_key"], o["session_date"]), []).append(o)
    total = 0
    for rows in by.values():
        rows.sort(key=lambda r: r["t_ms"])
        for a, b in zip(rows, rows[1:]):
            total += 1
            if (a["bid"], a["ask"], a["iv_raw"]) == (b["bid"], b["ask"], b["iv_raw"]):
                rep += 1
    return {"consecutive_pairs": total, "identical_bid_ask_iv": rep,
            "share": (rep / total) if total else None,
            "policy": "REPORTED_NOT_DROPPED_INDISTINGUISHABLE_ON_DEVICE_POLL_CLOCK"}


# ------------------------------------------------------------------------------------------------ conditioning
def dte_window_filter(obs, *, target_dte, half_width):
    """DECLARED DTE conditioning (B6). M2X does not rescale dIV across DTE, and its support is the observed per-expiry
    DTE range, so pooling DTE 0..32 would let near-expiry outcomes stand in for a DTE-25 contract. Evidence is
    therefore restricted to |DTE - target| <= half_width, and the window is recorded on the artifact's caller side.
    This narrows support; it never widens a bound to manufacture eligibility."""
    if not isinstance(target_dte, int) or isinstance(target_dte, bool) or target_dte < 0:
        raise LegacyEvidenceError("TARGET_DTE_INVALID")
    if not isinstance(half_width, int) or isinstance(half_width, bool) or half_width < 0:
        raise LegacyEvidenceError("DTE_HALF_WIDTH_INVALID")
    keep = [o for o in obs if abs(o["dte_days"] - target_dte) <= half_width]
    return keep, {"target_dte": target_dte, "half_width": half_width,
                  "dte_window": [target_dte - half_width, target_dte + half_width],
                  "obs_in": len(obs), "obs_kept": len(keep),
                  "sessions_kept": sorted({o["session_date"] for o in keep}),
                  "expiries_kept": sorted({o["expiry"] for o in keep}),
                  "basis": "CALENDAR_DTE_ABS_WINDOW_v1"}


def coverage(obs):
    """Session / expiry / DTE / log-moneyness coverage of a normalized observation set, per expiry series."""
    by = {}
    for o in obs:
        e = by.setdefault(o["expiry"], {"dte": set(), "sessions": set(), "lm": [], "contracts": set()})
        e["dte"].add(o["dte_days"])
        e["sessions"].add(o["session_date"])
        e["lm"].append(math.log(o["strike"] / o["forward"]))
        e["contracts"].add(o["instrument_key"])
    return {"n_obs": len(obs), "clock_basis": CLOCK_BASIS, "source": SOURCE_ID,
            "by_expiry": {k: {"dte_days": [min(v["dte"]), max(v["dte"])], "n_sessions": len(v["sessions"]),
                              "sessions": sorted(v["sessions"]), "n_contracts": len(v["contracts"]),
                              "log_moneyness": [min(v["lm"]), max(v["lm"])]}
                          for k, v in sorted(by.items())}}
