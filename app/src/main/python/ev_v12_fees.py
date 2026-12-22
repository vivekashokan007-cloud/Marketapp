"""Pure dated canonical option fee contract, extracted for the implied-EV v1.2 experiment (C2).

Economics are IDENTICAL to brain._teacher_default_config() + brain._teacher_option_charge_rates()
+ the charge block of the teacher friction function (brain.py, 'brokerage = rates[...] * leg_count * 2.0'):
    brokerage = 20 per executed order before 2026-12-30, 30 from
    exchange  = turnover * exchange_rate      (0.0003503 before 2026-03-01, 0.0003553 from)
    ipft      = turnover * 1e-9
    gst       = 18% * (brokerage + exchange + ipft)      <- GST is NOT applied to SEBI
    stt       = short-sell premium * stt_rate          (0.0010 before 2026-04-01, 0.0015 from)
    stamp     = buy-side premium * 0.00003
    sebi      = turnover * 1e-6
The research ev_ref.fees_rupees adds GST to SEBI and omits IPFT; it is NOT used.

Differences from the teacher function, all fail-closed:
  * the date is REQUIRED (no default to the STT cutover, no wall-clock fallback);
  * dates before FEE_SUPPORTED_FROM are rejected;
  * orders are counted per executed order (legs per side), independent of the number of lots;
    turnover scales with the actual quantity (units).
brain.py is not modified; tests/test_ev_v12_fees.py asserts equality with the teacher function.
"""
from __future__ import annotations

import math
from datetime import date

FEE_CONTRACT_VERSION = "ev_v12_fee_teacher_v2_dated_20261013"
TEACHER_ECONOMICS_REF = "teacher_friction_v2_executable_bid_ask_charges"
FEE_SUPPORTED_FROM = date(2026, 1, 1)
# Extend only with a reviewed rate-table entry. 2027-01 review (2026-12-22): the rates in force were read back from the
# broker's charges API for a BNF option (30 units @ 575): STT 25.88 on the sell side only (0.15%), transaction 6.13
# (0.03553%), stamp 0.52 on the buy side only (0.003%), GST 18%. They match this table. No change effective before March 2027 was
# found, so the same rates carry to 2027-02-28, which covers the 2027-01-25 and 2027-02-23 monthly expiries. The end
# date is deliberate: re-verify after the Union Budget (1 Feb) and any exchange charge circular before extending. Brokerage is unchanged here (20 per order,
# parity with the teacher); the broker reported 30 per order for this account, which is a separate owner decision.
FEE_SUPPORTED_TO = date(2027, 2, 28)

_BASE = {
    "brokerage_per_order": 20.0,
    "gst_rate": 0.18,
    "stamp_duty_buy_rate": 0.00003,
    "sebi_rate": 0.000001,
    "ipft_rate": 0.000000001,
}
_EXCHANGE_CUTOVER = date(2026, 3, 1)
_STT_CUTOVER = date(2026, 4, 1)
# Owner decision 2026-12-22: the account is charged 30 per order (read from the broker's charges API at several prices
# and sizes), not 20. Dated, never retroactive: restore re-computes a stored close from its own date, so records made
# before this date must keep 20. 2026-12-30 is the first session after the last expiry the previous build can price.
_BROKERAGE_CUTOVER = date(2026, 12, 30)
_BROKERAGE_FROM_CUTOVER = 30.0


class FeeUnavailable(ValueError):
    pass


def _parse_date(d):
    if isinstance(d, date):
        return d
    if isinstance(d, str) and len(d) >= 10:
        try:
            return date.fromisoformat(d[:10])
        except ValueError:
            return None
    return None


_RATES_CACHE = {}


def _rates_cached(trade_date):
    """Read-only dated rates, memoized by the date key (string or date). Never hand this dict to a caller."""
    key = trade_date if isinstance(trade_date, (str, date)) else None
    if key is not None:
        hit = _RATES_CACHE.get(key)
        if hit is not None:
            return hit
    r = rates_for(trade_date)
    if key is not None and len(_RATES_CACHE) < 512:
        _RATES_CACHE[key] = r
    return r


def rates_for(trade_date):
    d = _parse_date(trade_date)
    if d is None:
        raise FeeUnavailable("FEE_DATE_UNAVAILABLE")
    if d < FEE_SUPPORTED_FROM or d > FEE_SUPPORTED_TO:
        raise FeeUnavailable("FEE_DATE_OUTSIDE_RATE_TABLE")
    r = dict(_BASE)
    r["exchange_rate"] = 0.0003553 if d >= _EXCHANGE_CUTOVER else 0.0003503
    r["stt_rate"] = 0.0015 if d >= _STT_CUTOVER else 0.0010
    if d >= _BROKERAGE_CUTOVER:
        r["brokerage_per_order"] = _BROKERAGE_FROM_CUTOVER
    r["rate_date"] = d.isoformat()
    r["exchange_rate_version"] = "exch_from_2026-03-01" if d >= _EXCHANGE_CUTOVER else "exch_pre_2026-03-01"
    r["stt_rate_version"] = "stt_from_2026-04-01" if d >= _STT_CUTOVER else "stt_pre_2026-04-01"
    return r


def one_side_fee(sell_premium_points, buy_premium_points, orders, units, trade_date):
    """Fee in rupees for ONE side (entry or exit) of a multi-leg order set.

    sell_premium_points / buy_premium_points: sums over legs of |qty_ratio| * price, points per unit.
    orders: executed orders on this side (one per leg; NOT multiplied by lots).
    units: contract lot size * number of lots.
    """
    for name, v in (("sell", sell_premium_points), ("buy", buy_premium_points), ("units", units)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise FeeUnavailable("FEE_BAD_INPUT_" + name.upper())
    if isinstance(orders, bool) or not isinstance(orders, int) or orders <= 0:
        raise FeeUnavailable("FEE_BAD_ORDER_COUNT")
    r = _rates_cached(trade_date)
    sell_r = sell_premium_points * units
    buy_r = buy_premium_points * units
    turnover = sell_r + buy_r
    brokerage = r["brokerage_per_order"] * orders
    exchange = turnover * r["exchange_rate"]
    ipft = turnover * r["ipft_rate"]
    gst = (brokerage + exchange + ipft) * r["gst_rate"]
    stt = sell_r * r["stt_rate"]
    stamp = buy_r * r["stamp_duty_buy_rate"]
    sebi = turnover * r["sebi_rate"]
    return brokerage + exchange + ipft + gst + stt + stamp + sebi


def prepare_one_side_fee(orders, units, trade_date):
    """Closure f(sell_pts, buy_pts) == one_side_fee(sell_pts, buy_pts, orders, units, trade_date), BIT-IDENTICAL (same
    operations in the same order), with the per-call date parsing, rate lookup and constant products hoisted. Used by the
    scenario engine's inner loop, which prices the same (orders, units, date) millions of times per poll."""
    return _prepare_fee(orders, units, trade_date, engine_floats=False)


def _prepare_fee(orders, units, trade_date, *, engine_floats):
    for name, v in (("units", units),):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise FeeUnavailable("FEE_BAD_INPUT_" + name.upper())
    if isinstance(orders, bool) or not isinstance(orders, int) or orders <= 0:
        raise FeeUnavailable("FEE_BAD_ORDER_COUNT")
    r = _rates_cached(trade_date)
    brokerage = r["brokerage_per_order"] * orders
    ex, ip, gstr, sttr, stp, sebi = (r["exchange_rate"], r["ipft_rate"], r["gst_rate"], r["stt_rate"],
                                     r["stamp_duty_buy_rate"], r["sebi_rate"])
    inf = math.inf

    def engine_fee(sell_premium_points, buy_premium_points):
        if not (0 <= sell_premium_points < inf and 0 <= buy_premium_points < inf):
            return one_side_fee(sell_premium_points, buy_premium_points, orders, units, trade_date)
        sell_r = sell_premium_points * units
        buy_r = buy_premium_points * units
        turnover = sell_r + buy_r
        exchange = turnover * ex
        ipft = turnover * ip
        gst = (brokerage + exchange + ipft) * gstr
        return brokerage + exchange + ipft + gst + sell_r * sttr + buy_r * stp + turnover * sebi
    def fee(sell, buy):
        if not (0 <= sell < inf and 0 <= buy < inf) or isinstance(sell, bool) or isinstance(buy, bool):
            return one_side_fee(sell, buy, orders, units, trade_date)
        return engine_fee(sell, buy)

    return engine_fee if engine_floats else fee


one_side_fee.prepare = prepare_one_side_fee


def fee_identity(trade_date):
    r = rates_for(trade_date)
    return {"fee_contract_version": FEE_CONTRACT_VERSION, "teacher_economics": TEACHER_ECONOMICS_REF,
            "rate_date": r["rate_date"], "exchange_rate_version": r["exchange_rate_version"],
            "stt_rate_version": r["stt_rate_version"]}


# --------------------------------------------------------------- expiry cash settlement (Mechanism B), fail-closed
# Holding an option to official cash settlement needs charges this module cannot yet assert: the exercised-ITM STT
# (the 0.15% sell-side premium STT from 2026-04-01 is present above, but the ITM-exercise STT on intrinsic value and
# the Upstox NRML exercise / assignment brokerage and RMS auto-square-off rules are NOT independently verified here).
# Until a reviewed rate entry is loaded, settlement is UNAVAILABLE and settlement_fee() refuses, so the lifecycle can
# only take the verified market-exit path (Mechanism A). This is the owner's "keep any unverified settlement path
# unavailable until confirmed" (2026-12-06), expressed as code that fails closed rather than a guessed number.
import bnf_settlement_rules_v1 as _settlement_rules          # the ONE registry (shared with bnf_expiry_v1)

SETTLEMENT_RULES_VERIFIED = _settlement_rules.PRODUCTION_RULES.hold_available()
SETTLEMENT_STATUS = ("VERIFIED_MECHANISM_B_AVAILABLE" if SETTLEMENT_RULES_VERIFIED
                     else "UNVERIFIED_MECHANISM_B_UNAVAILABLE")
SETTLEMENT_UNVERIFIED_ITEMS = tuple(_settlement_rules.PRODUCTION_RULES.unverified())


def settlement_available():
    """Whether expiry cash-settlement charges are verified and Mechanism B may run."""
    return SETTLEMENT_RULES_VERIFIED


def settlement_fee(intrinsic_points, units, trade_date, *, per_leg_status):
    """Rupee charge to settle one leg at official cash settlement. FAIL-CLOSED until the rules are verified.

    per_leg_status is EXERCISED_ITM / ASSIGNED_ITM / EXPIRED_OTM. When the rules are verified a reviewed
    implementation computes the 0.15% ITM-exercise STT on intrinsic plus the confirmed Upstox exercise/assignment
    brokerage (0% STT on short assignment and OTM expiry); until then every call refuses so no settlement P&L can be
    booked on unverified charges."""
    if not SETTLEMENT_RULES_VERIFIED:
        raise FeeUnavailable("SETTLEMENT_RULES_UNVERIFIED_MECHANISM_B_UNAVAILABLE")
    raise FeeUnavailable("SETTLEMENT_RATE_TABLE_NOT_LOADED")   # reviewed rate entry required before this returns
