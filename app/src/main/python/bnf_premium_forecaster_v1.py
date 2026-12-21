"""BNF exact-contract premium research core (M0a/M0b/M1), no decision authority.

The caller supplies the trading-time clock, dated costs, and causal M1 return
draws. Missing inputs are refusals, never neutral values or synthetic fills.
All IVs here are decimal annualised values (0.20 means 20%).
"""
from __future__ import annotations

import math

VERSION = "bnf_premium_research_v1"


class EvidenceError(ValueError):
    pass


def is_finite_number(x):
    """Gemini B2: a finite, non-boolean int/float."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _positive(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise EvidenceError("INVALID_" + name)
    return float(value)


def _nonnegative(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise EvidenceError("INVALID_" + name)
    return float(value)


def black76(forward, strike, tau, sigma, option_type, discount):
    """European option midpoint; tau is explicit years to expiry."""
    f = _positive(forward, "FORWARD")
    k = _positive(strike, "STRIKE")
    t = _positive(tau, "EXPIRY_TIME")
    vol = _positive(sigma, "IV")
    df = _positive(discount, "DISCOUNT")
    if df > 1:
        raise EvidenceError("INVALID_DISCOUNT")
    if option_type not in ("CE", "PE"):
        raise EvidenceError("INVALID_OPTION_TYPE")
    st = vol * math.sqrt(t)
    d1 = (math.log(f / k) + 0.5 * st * st) / st
    d2 = d1 - st
    cdf = lambda x: 0.5 * math.erfc(-x / math.sqrt(2))
    if option_type == "CE":
        return df * (f * cdf(d1) - k * cdf(d2))
    return df * (k * cdf(-d2) - f * cdf(-d1))


def black76_prevalidated(f, k, t, vol, option_type, df):
    """black76 for a grid whose strike, tau, discount factor and option type the CALLER has already validated once.
    The arithmetic is character-for-character the same as black76 (bit-identical results; asserted by test); only the
    per-call input validation of invariants is hoisted. Forward and vol are still checked because they vary per call."""
    if not (f > 0.0 and f < math.inf):
        raise EvidenceError("INVALID_FORWARD")
    if not (vol > 0.0 and vol < math.inf):
        raise EvidenceError("INVALID_IV")
    st = vol * math.sqrt(t)
    d1 = (math.log(f / k) + 0.5 * st * st) / st
    d2 = d1 - st
    if option_type == "CE":
        return df * (f * (0.5 * math.erfc(-d1 / math.sqrt(2))) - k * (0.5 * math.erfc(-d2 / math.sqrt(2))))
    return df * (k * (0.5 * math.erfc(d2 / math.sqrt(2))) - f * (0.5 * math.erfc(d1 / math.sqrt(2))))


def validate_black76_grid(strike, taus, discounts, option_type):
    """The once-per-grid checks black76() would repeat on every call."""
    _positive(strike, "STRIKE")
    for t in taus:
        _positive(t, "EXPIRY_TIME")
    for d in discounts:
        if _positive(d, "DISCOUNT") > 1:
            raise EvidenceError("INVALID_DISCOUNT")
    if option_type not in ("CE", "PE"):
        raise EvidenceError("INVALID_OPTION_TYPE")


def solve_iv(mid, forward, strike, tau, option_type, discount):
    """Refuse an impossible midpoint instead of clipping it to a fake IV."""
    price = _positive(mid, "MID")
    f = _positive(forward, "FORWARD")
    k = _positive(strike, "STRIKE")
    t = _positive(tau, "EXPIRY_TIME")
    df = _positive(discount, "DISCOUNT")
    if df > 1 or option_type not in ("CE", "PE"):
        raise EvidenceError("INVALID_CONTRACT")
    intrinsic = df * (max(f - k, 0) if option_type == "CE" else max(k - f, 0))
    upper = df * (f if option_type == "CE" else k)
    if price <= intrinsic or price >= upper:
        raise EvidenceError("MID_OUTSIDE_BLACK_BOUNDS")
    lo, hi = 1e-8, 5.0
    if black76(f, k, t, hi, option_type, df) < price:
        raise EvidenceError("IV_ABOVE_SOLVER_RANGE")
    for _ in range(70):
        m = (lo + hi) / 2
        if black76(f, k, t, m, option_type, df) < price:
            lo = m
        else:
            hi = m
    return (lo + hi) / 2


def _quote(state, decision_ms, max_age_ms):
    if state.get("index_key") != "BNF":
        raise EvidenceError("NOT_BNF")
    key = state.get("instrument_key")
    expiry = state.get("expiry")
    if not isinstance(key, str) or not key.startswith("NSE_FO|") or not isinstance(expiry, str) or not expiry:
        raise EvidenceError("MISSING_CONTRACT_IDENTITY")
    if state.get("forward_expiry") != expiry:
        raise EvidenceError("FORWARD_EXPIRY_MISMATCH")
    age = _nonnegative(max_age_ms, "AGE_LIMIT")
    now = _positive(decision_ms, "DECISION_TIME")
    for field in ("quote_receipt_ms", "forward_receipt_ms"):
        received = _positive(state.get(field), field.upper())
        if received > now or now - received > age:
            raise EvidenceError("STALE_OR_FUTURE_" + field.upper())
    bid = _positive(state.get("bid"), "BID")
    ask = _positive(state.get("ask"), "ASK")
    if ask <= bid:
        raise EvidenceError("CROSSED_QUOTE")
    if _positive(state.get("bid_qty"), "BID_QTY") < _positive(state.get("lot_size"), "LOT_SIZE"):
        raise EvidenceError("INSUFFICIENT_BID_QTY")
    if _positive(state.get("ask_qty"), "ASK_QTY") < state["lot_size"]:
        raise EvidenceError("INSUFFICIENT_ASK_QTY")
    return bid, ask


def forecast_long(state, *, decision_ms, max_quote_age_ms, exit_tau,
                  discount_entry, discount_exit, exit_spread_multiplier,
                  entry_fee_rupees, exit_fee_rupees, return_draws=None,
                  model_cutoff_ms=None):
    """Research forecasts on one named contract; costs are explicit dated rupees.

    M1 draws must be fitted/selected before this decision and represent paired
    forward log returns for the chosen horizon. No draw is inferred from prices
    after decision_ms. This method does not evaluate admission or place orders.
    """
    bid, ask = _quote(state, decision_ms, max_quote_age_ms)
    f = _positive(state.get("forward"), "FORWARD")
    k = _positive(state.get("strike"), "STRIKE")
    tau0 = _positive(state.get("entry_tau"), "ENTRY_TAU")
    tau1 = _positive(exit_tau, "EXIT_TAU")
    if tau1 >= tau0:
        raise EvidenceError("EXIT_NOT_BEFORE_EXPIRY")
    qty = _positive(state["lot_size"], "LOT_SIZE")
    entry_fee = _nonnegative(entry_fee_rupees, "ENTRY_FEE")
    exit_fee = _nonnegative(exit_fee_rupees, "EXIT_FEE")
    mult = _positive(exit_spread_multiplier, "SPREAD_MULTIPLIER")
    df0 = _positive(discount_entry, "DISCOUNT_ENTRY")
    df1 = _positive(discount_exit, "DISCOUNT_EXIT")
    iv = solve_iv((bid + ask) / 2, f, k, tau0, state.get("option_type"), df0)
    haircut = mult * (ask - bid) / 2

    def one(exit_bid):
        return qty * (exit_bid - ask) - entry_fee - exit_fee

    aged = max(0.0, black76(f, k, tau1, iv, state["option_type"], df1) - haircut)
    out = {"version": VERSION, "authority": "RESEARCH_ONLY", "instrument_key": state["instrument_key"],
           "expiry": state["expiry"], "entry_receipt_ms": state["quote_receipt_ms"],
           "decision_ms": decision_ms, "solved_iv_decimal": iv,
           "m0a": {"exit_bid": bid, "net_rupees": one(bid)},
           "m0b": {"exit_bid": aged, "net_rupees": one(aged)}}
    if return_draws is not None:
        if model_cutoff_ms is None or _positive(model_cutoff_ms, "MODEL_CUTOFF") >= decision_ms:
            raise EvidenceError("NONCAUSAL_MODEL_CUTOFF")
        draws = tuple(return_draws)
        if not 2 <= len(draws) <= 512 or any(isinstance(x, bool) or not isinstance(x, (int, float))
                                               or not math.isfinite(x) for x in draws):
            raise EvidenceError("INVALID_RETURN_DRAWS")
        values = [one(max(0.0, black76(f * math.exp(r), k, tau1, iv,
                                       state["option_type"], df1) - haircut)) for r in draws]
        ordered = sorted(values)
        out["m1"] = {"draw_count": len(values), "mean_net_rupees": math.fsum(values) / len(values),
                     "p10_net_rupees": ordered[max(0, math.ceil(.1 * len(values)) - 1)],
                     "model_cutoff_ms": model_cutoff_ms}
    return out


# ============================================================================================================
# Step-1 extension (blueprint L120-L130, L174): supported horizons, causal M1 fitting from prior-only spot/RV
# evidence, and one rupee P&L evaluator shared by M0a / M0b / M1 (same contract, horizon, fees, haircut).
# Still RESEARCH_ONLY: no recommendation, admission or order authority.
# ============================================================================================================
from datetime import datetime as _dt, timedelta as _td, timezone as _tz

STEP1_VERSION = "bnf_premium_research_v1_step1"
_IST = _tz(_td(hours=5, minutes=30))
CLOSE_GUARD_MIN = 15                 # blueprint L127: t0 + h <= session_close - 15 min
NEXT_SESSION_EXIT = (9, 45)          # blueprint L128: overnight_open + 30 m (09:15 open + 30)
M1_K = 64                            # deterministic quantile draws
M1_MIN_PRIOR_SESSIONS = 5
M1_LOOKBACK_SESSIONS = 10
M1_MAX_STEP_MIN = 6.0                # consecutive polls only (5-min cadence)
HAR_LITE_WEIGHTS = (1 / 3, 1 / 3, 1 / 3)   # FIXED, not fitted: (last session, last 5, last 10) per-minute RV


def _ist(ms):
    return _dt.fromtimestamp(ms / 1000.0, _tz.utc).astimezone(_IST)


def _ms(d):
    return int(round(d.timestamp() * 1000))


def _entry_session_refusal(t0, calendar, expiry=None):
    """Entry must fall inside a supported exchange session: a calendar session day (ev_v12_calendar.is_session;
    unknown years return a typed refusal) and SESSION_OPEN_S <= time-of-day < SESSION_CLOSE_S (09:15-15:30 IST, the
    same boundaries trading_seconds uses). No other entry cutoff: feasible exits are judged per horizon."""
    import ev_v12_calendar as cal
    try:
        if not calendar.is_session(t0.date()):
            return "ENTRY_NOT_A_SESSION_DAY"
    except cal.CalendarUnavailable as exc:
        return "ENTRY_" + str(exc)
    tod = t0.hour * 3600 + t0.minute * 60 + t0.second + t0.microsecond / 1e6
    if tod < cal.SESSION_OPEN_S:
        return "ENTRY_BEFORE_SESSION_OPEN"
    if tod >= cal.SESSION_CLOSE_S:
        # Precise reasons (review 2026-12-07 item 2). The variance clock is the cash index session 09:15-15:30; after it the index is
        # not observed (closing auction 15:30-15:40), so a forecast needs a variance clock the evidence does not support. Whether the
        # CONTRACT still trades is a different fact and is named separately; cash-index observations are never synthesized.
        try:
            close_s, _rule = cal.derivative_close_s(t0.date(), expiry)
        except cal.CalendarUnavailable:
            return "ENTRY_AFTER_CASH_CLOSE_SESSION_RULE_NOT_STATED"
        if tod >= close_s:
            return "ENTRY_AFTER_CONTRACT_CLOSE_EXPIRING_CEASED" if expiry is not None and str(expiry)[:10] == t0.date().isoformat() \
                else "ENTRY_AFTER_DERIVATIVES_CLOSE"
        return "ENTRY_AFTER_CASH_CLOSE_VARIANCE_CLOCK_UNSUPPORTED"
    return None


def session_horizon_count(name):
    """sessions_N means N subsequent trading sessions, exiting at the entry's wall-clock time."""
    if isinstance(name, str) and name.startswith("sessions_"):
        value = name[len("sessions_"):]
        if value.isdigit() and 1 <= int(value) <= 366 and str(int(value)) == value:
            return int(value)
    raise EvidenceError("UNSUPPORTED_HORIZON")


def session_exit_ms(t0_ms, count, calendar):
    t0 = _ist(t0_ms)
    day = t0.date()
    for _ in range(count):
        day = calendar.next_session(day)
    return _ms(t0.replace(year=day.year, month=day.month, day=day.day))


def projection_horizons(t0_ms, expiry, calendar):
    """Enumerate holding opportunities through the last trading session before expiry.

    Multi-session targets use the entry time, with no fixed next-morning exit assumption.
    Each duration is fitted independently, never extrapolated from the 60-minute model.
    """
    names = ["60m", "120m"]
    day = _ist(t0_ms).date()
    expiration = _dt.fromisoformat(expiry).date()
    for count in range(1, 367):
        try:
            day = calendar.next_session(day)
        except ValueError:
            names.append("sessions_%d" % count)
            break
        if day >= expiration:
            break
        names.append("sessions_%d" % count)
    return supported_horizons(t0_ms, expiry, calendar, horizons=names)


def supported_horizons(t0_ms, expiry, calendar, horizons=("60m", "120m", "next_session")):
    """Planned exit time per horizon, or the refusal code. Uses the b554 calendar (2027 fails closed)."""
    import ev_v12_calendar as cal
    t0 = _ist(t0_ms)
    out = {}
    try:
        entry_refusal = _entry_session_refusal(t0, calendar, expiry)
    except cal.CalendarUnavailable as e:
        entry_refusal = "CALENDAR_UNAVAILABLE:" + str(e)
    for h in horizons:
        if entry_refusal is not None:      # no horizon (intraday or next_session) is planned from a closed market
            out[h] = {"status": "REFUSED", "reason": entry_refusal}
            continue
        try:
            exp_close = cal.expiring_contract_close(expiry)         # date/contract-aware (SEBI 2026-10-15 rule from 2026-12-07)
            if h.endswith("m"):
                mins = int(h[:-1])
                t1 = t0 + _td(minutes=mins)
                guard = t0.replace(hour=15, minute=30 - CLOSE_GUARD_MIN, second=0, microsecond=0)
                if t1 > guard:
                    raise EvidenceError("HORIZON_AFTER_CLOSE_GUARD")
            elif isinstance(h, str) and h.startswith("sessions_"):
                t1 = _ist(session_exit_ms(t0_ms, session_horizon_count(h), calendar))
            elif h == "next_session":
                nd = calendar.next_session(t0.date())
                t1 = _dt(nd.year, nd.month, nd.day, NEXT_SESSION_EXIT[0], NEXT_SESSION_EXIT[1], tzinfo=_IST)
            else:
                raise EvidenceError("UNSUPPORTED_HORIZON")
            if t1 >= exp_close:
                raise EvidenceError("EXIT_NOT_BEFORE_EXPIRY")
            calendar.is_session(exp_close.date())
            out[h] = {"status": "OK", "t1_ms": _ms(t1), "t1_ist": t1.isoformat(),
                      "trading_minutes": calendar.trading_seconds(t0, t1) / 60.0, "crosses_close": t1.date() != t0.date()}
        except cal.CalendarUnavailable as e:
            out[h] = {"status": "REFUSED", "reason": "CALENDAR_UNAVAILABLE:" + str(e)}
        except EvidenceError as e:
            out[h] = {"status": "REFUSED", "reason": str(e)}
    return out


def fit_m1(spot_path, *, cutoff_ms, session_date, horizon, k=M1_K, calendar=None):
    """Causal M1 return draws R_h = mu + sqrt(RV_h) * z_k (blueprint L124) from PRIOR-ONLY evidence.

    spot_path rows: {session_date, slot_ms, spot} (brain poll spot; availability = POLL_SLOT). Scale uses sessions
    strictly before session_date (blueprint L107). z_k are deterministic quantiles of standardized prior 5-min
    returns. mu = 0 (no causal drift model fitted yet). HAR weights are FIXED, not fitted (open dependency: HAR-RV
    fit on 1-min candles, blueprint L93/L107). next_session adds the prior close->next-open gap variance.

    Gemini B9: an overnight gap is used only between calendar-ADJACENT sessions (calendar.next_session) whose last poll
    is at/after 15:30 - M1_MAX_STEP_MIN (polls continue past 15:30 to the date's derivatives close: 15:40, 15:45 from 2026-12-07) and whose first poll is within
    M1_MAX_STEP_MIN after the 09:15 open
    (the same consecutive-poll tolerance as intraday steps); other gaps are reported, not used. Drift convention:
    forward martingale, draws shifted so mean(exp(R)) = 1 (declared, not a fitted drift). Each draw keeps the session
    of the standardized return it came from (B6/B7)."""
    if calendar is None:
        import ev_v12_calendar as _calmod
        calendar = _calmod.DEFAULT_CALENDAR
    rows = [r for r in spot_path if is_finite_number(r.get("slot_ms")) and r["slot_ms"] < cutoff_ms
            and r["session_date"] < session_date and is_finite_number(r.get("spot")) and r["spot"] > 0]
    by = {}
    for r in sorted(rows, key=lambda r: r["slot_ms"]):
        by.setdefault(r["session_date"], []).append(r)
    days = sorted(by)[-M1_LOOKBACK_SESSIONS:]
    if len(days) < M1_MIN_PRIOR_SESSIONS:
        raise EvidenceError("M1_INSUFFICIENT_PRIOR_SESSIONS")
    rv_min, std_rets, gaps, gap_rejects = [], [], [], []
    tol = M1_MAX_STEP_MIN * 60000.0
    for i, d in enumerate(days):
        pts = by[d]
        rets = []
        for a, b in zip(pts, pts[1:]):
            dm = (b["slot_ms"] - a["slot_ms"]) / 60000.0
            if 0 < dm <= M1_MAX_STEP_MIN:
                rets.append((math.log(b["spot"] / a["spot"]), dm))
        if len(rets) < 20:
            raise EvidenceError("M1_SESSION_PATH_INCOMPLETE:" + d)
        v = math.fsum(r * r for r, _ in rets) / math.fsum(dm for _, dm in rets)
        if not (math.isfinite(v) and v > 0.0):
            raise EvidenceError("M1_DEGENERATE_REALIZED_VARIANCE:" + d)
        rv_min.append(v)
        std_rets += [(r / math.sqrt(v * dm), d) for r, dm in rets]
        if i > 0:
            pd_ = days[i - 1]
            prev_last, first = by[pd_][-1], pts[0]
            pdate = _dt.fromisoformat(pd_).date()
            close_ms = _ms(_dt(pdate.year, pdate.month, pdate.day, 15, 30, tzinfo=_IST))
            ddate = _dt.fromisoformat(d).date()
            open_ms = _ms(_dt(ddate.year, ddate.month, ddate.day, 9, 15, tzinfo=_IST))
            if calendar.next_session(pdate) != ddate:
                gap_rejects.append(d + ":NOT_ADJACENT_SESSIONS")
            elif prev_last["slot_ms"] < close_ms - tol:      # post-close polls (to 15:40) carry the close
                gap_rejects.append(d + ":NO_CLOSE_EVIDENCE")
            elif abs(first["slot_ms"] - open_ms) > tol:
                gap_rejects.append(d + ":NO_OPEN_EVIDENCE")
            else:
                gaps.append(math.log(first["spot"] / prev_last["spot"]))
    last1, last5, last10 = rv_min[-1], math.fsum(rv_min[-5:]) / len(rv_min[-5:]), math.fsum(rv_min) / len(rv_min)
    rv = HAR_LITE_WEIGHTS[0] * last1 + HAR_LITE_WEIGHTS[1] * last5 + HAR_LITE_WEIGHTS[2] * last10
    if not (math.isfinite(rv) and rv > 0.0):
        raise EvidenceError("M1_DEGENERATE_REALIZED_VARIANCE")
    xs = [x for x, _ in std_rets]
    mean = math.fsum(xs) / len(xs)
    sd = math.sqrt(math.fsum((x - mean) ** 2 for x in xs) / (len(xs) - 1))
    if not (math.isfinite(mean) and math.isfinite(sd) and sd > 1e-12):
        raise EvidenceError("M1_DEGENERATE_STANDARDIZED_RETURNS")
    zs = sorted(((x - mean) / sd, d) for x, d in std_rets)
    picks = [zs[min(len(zs) - 1, int((i + 0.5) / k * len(zs)))] for i in range(k)]
    z = [x for x, _ in picks]
    var_gap = None
    if horizon.get("crosses_close"):
        if len(gaps) < M1_MIN_PRIOR_SESSIONS - 1:
            raise EvidenceError("M1_OVERNIGHT_GAP_EVIDENCE_INSUFFICIENT")
        var_gap = math.fsum(g * g for g in gaps) / len(gaps)
        var_h = var_gap + rv * horizon["trading_minutes"]
    else:
        var_h = rv * horizon["trading_minutes"]
    if not (math.isfinite(var_h) and var_h > 0.0):
        raise EvidenceError("M1_DEGENERATE_HORIZON_VARIANCE")
    raw = [math.sqrt(var_h) * x for x in z]
    shift = math.log(math.fsum(math.exp(x) for x in raw) / len(raw))   # forward martingale: mean(exp(R)) = 1
    draws = [x - shift for x in raw]
    return {"draws": draws, "draw_sessions": [d for _, d in picks], "mu": 0.0, "drift_shift_applied": -shift,
            "mu_basis": "FORWARD_MARTINGALE_RECENTERED_NO_CAUSAL_DRIFT_MODEL",
            "drift_convention": "FORWARD_MARTINGALE_MEAN_EXP_R_EQ_1",
            "overnight_variance_share": (var_gap / var_h) if var_gap is not None else None,
            "overnight_gap_rejects": gap_rejects, "rv_per_minute": rv,
            "har_lite_weights": list(HAR_LITE_WEIGHTS), "har_basis": "FIXED_WEIGHTS_NOT_FITTED",
            "var_horizon": var_h, "sessions_used": days, "n_standardized_returns": len(std_rets),
            "n_overnight_gaps": len(gaps), "model_cutoff_ms": max(r["slot_ms"] for r in rows),
            "evidence_time_basis": "POLL_SLOT", "k": k}


def _stats(values):
    v = sorted(values)
    n = len(v)
    q = lambda p: v[min(n - 1, max(0, math.ceil(p * n) - 1))]
    return {"n": n, "mean": math.fsum(v) / n, "median": (v[(n - 1) // 2] + v[n // 2]) / 2, "p10_var10": q(0.10),
            "p90": q(0.90), "prob_positive": sum(1 for x in v if x > 0) / n}


EVALUABLE_STATES = {"OK": "BROKER_SNAPSHOT_V3", "RESEARCH_ONLY": "RECEIPT_RESEARCH_V2_CHAIN"}


def _require_evaluable(state, horizon, ms):
    """Refusal boundary, checked before any pricing or fee call. Only an OK state (broker snapshot quote) or a
    deliberately labelled RESEARCH_ONLY state (research quote; still refused at Paper admission by
    bnf_market_state_v1.admission_evidence) with no recorded reasons may be priced. REFUSED, unknown or missing
    status, a status/quote-basis mismatch, or a refused/unknown horizon raise EvidenceError."""
    if not isinstance(state, dict):
        raise EvidenceError("STATE_NOT_EVALUABLE:NOT_A_STATE")
    status = state.get("status")
    if status not in EVALUABLE_STATES:
        raise EvidenceError("STATE_NOT_EVALUABLE:%s" % (status if isinstance(status, str) else "UNKNOWN"))
    if state.get("reasons"):
        raise EvidenceError("STATE_NOT_EVALUABLE:REASONS_PRESENT:" + ";".join(map(str, state["reasons"])))
    if (state.get("quote") or {}).get("quote_basis") != EVALUABLE_STATES[status]:
        raise EvidenceError("STATE_NOT_EVALUABLE:QUOTE_BASIS_MISMATCH")
    if not isinstance(horizon, dict) or horizon.get("status") != "OK":
        reason = horizon.get("reason") if isinstance(horizon, dict) else None
        raise EvidenceError("HORIZON_NOT_EVALUABLE:%s" % (reason or "UNKNOWN"))
    if not isinstance(horizon.get("t1_ms"), int) or horizon["t1_ms"] <= state["cutoff_ms"]:
        raise EvidenceError("HORIZON_NOT_EVALUABLE:EXIT_NOT_AFTER_ENTRY")


def evaluate_arms(state, horizon, *, fee_fn, m1=None, haircut_multiplier=1.0, calendar=None):
    """Executable rupee P&L for one exact contract and one supported horizon, identical for every arm:
    entry at ask (one lot), exit at the arm's forecast bid, dated entry and exit fees, exit spread haircut
    = multiplier x observed entry half-spread (blueprint L27-L28)."""
    import bnf_market_state_v1 as ms
    _require_evaluable(state, horizon, ms)
    q, ident = state["quote"], state["identity"]
    units = state["lot"]["lot_size"]
    t0_ms, t1_ms = state["cutoff_ms"], horizon["t1_ms"]
    df0 = state["discount"]["df"]
    tau1 = ms.tau_years(t1_ms, ident["expiry"], calendar)
    cal_days1 = (ms.expiry_close(ident["expiry"]) - _ist(t1_ms)).total_seconds() / 86400.0
    df1 = math.exp(-state["discount"]["rate"] * cal_days1 / 365.0)
    f, k, cp = state["forward"]["forward"], ident["strike"], ident["option_type"]
    iv = solve_iv(q["mid"], f, k, state["tau_entry_years"], cp, df0)
    ask, bid0 = q["ask"], q["bid"]
    d0, d1 = _ist(t0_ms).date().isoformat(), _ist(t1_ms).date().isoformat()
    entry_fee = fee_fn(0.0, ask, 1, units, d0)
    haircut = haircut_multiplier * (ask - bid0) / 2.0

    def pnl(exit_bid):
        exit_fee = fee_fn(exit_bid, 0.0, 1, units, d1) if exit_bid > 0 else 0.0
        return units * (exit_bid - ask) - entry_fee - exit_fee

    m0b_bid = max(0.0, black76(f, k, tau1, iv, cp, df1) - haircut)
    out = {"version": STEP1_VERSION, "authority": "RESEARCH_ONLY", "state_status": state["status"],
           "instrument_key": state["instrument_key"],
           "expiry": ident["expiry"], "strike": k, "option_type": cp, "horizon_t1_ist": horizon["t1_ist"],
           "units": units, "entry_ask": ask, "entry_bid": bid0, "entry_fee_rupees": entry_fee,
           "exit_haircut_points": haircut, "haircut_multiplier": haircut_multiplier, "forward": f,
           "forward_source": state["forward"]["forward_source"], "solved_iv_decimal": iv,
           "tau_entry_years": state["tau_entry_years"], "tau_exit_years": tau1,
           "planned_worst_case_loss_rupees": -(units * ask + entry_fee),
           "m0a": {"exit_bid": bid0, "net_rupees": pnl(bid0)},
           "m0b": {"exit_bid": m0b_bid, "net_rupees": pnl(m0b_bid)}}
    if m1 is not None:
        if m1["model_cutoff_ms"] >= t0_ms:
            raise EvidenceError("NONCAUSAL_MODEL_CUTOFF")
        vals = [pnl(max(0.0, black76(f * math.exp(m1["mu"] + r), k, tau1, iv, cp, df1) - haircut)) for r in m1["draws"]]
        out["m1"] = dict(_stats(vals), model_cutoff_ms=m1["model_cutoff_ms"])
    return out
