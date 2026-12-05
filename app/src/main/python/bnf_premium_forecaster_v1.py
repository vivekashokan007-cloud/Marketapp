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
        out["m1"] = {"draw_count": len(values), "mean_net_rupees": sum(values) / len(values),
                     "p10_net_rupees": ordered[max(0, math.ceil(.1 * len(values)) - 1)],
                     "model_cutoff_ms": model_cutoff_ms}
    return out
