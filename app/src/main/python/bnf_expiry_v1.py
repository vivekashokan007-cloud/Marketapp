"""Expiry path for BNF Paper: close at an executable price, or hold through OFFICIAL cash settlement when that is
justified AFTER costs -- and book the official value exactly once.

Two outcomes at the pre-expiry deadline (15:15 IST on expiry day, before the 15:30 cessation of expiring index options):
  MARKET_EXIT        close both legs at fresh executable quotes (the default; needs no settlement verification);
  HOLD_TO_SETTLEMENT leave the position to settle at the exchange's official final value. ONLY when every rule in
                     RULES is VERIFIED *and* holding beats closing net of every cost, using decision-time information
                     only (the executable book at the deadline; no later price is ever read).

In production RULES has unverified items (listed below), so HOLD_TO_SETTLEMENT is unavailable and the lifecycle
market-exits. A position the exchange settles anyway (never exited before 15:30) goes to SETTLEMENT_PENDING and is
booked from the official value, with the unverified cost items named on the close record (never silently zero).

Hold value (decision-time only): the scenario-wise INTRINSIC payoff of the exact legs at the official settlement value, minus
verified settlement costs, compared with the executable close from the same decision time. The current option mid is NOT used
(it would assume the market's own expectation and could not disagree with it). If no exact settlement distribution can be built
from decision-time inputs, the decision is MARKET_EXIT with the named reason.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime

import bnf_decision_plan_v1 as plans
import bnf_settlement_rules_v1 as rules_mod
import bnf_market_state_v1 as ms
import ev_v12_fees as fees

VERSION = "bnf_expiry_v1"
SETTLEMENT_VALUES_FILE = "bnf_settlement_values_v1.json"
ALLOWED_VALUE_SOURCES = ("OWNER_ENTERED_FROM_NSE_PUBLICATION", "NSE_OFFICIAL_FEED")

# ----------------------------------------------------------------------------------------------------------------------
# The rules registry. status VERIFIED means: read from the cited, dated source and reflected in code. Everything else is
# named exactly so the card can say what is missing. Reviewed 2026-12-06.
RULES = rules_mod.RULES

Rules = rules_mod.Rules

PRODUCTION_RULES = rules_mod.PRODUCTION_RULES


def expiry_close_ms(expiry):
    return ms.ist_to_ms(ms.expiry_close(expiry))


def settlement_costs(ec, intrinsic_by_key, rules):
    """Rupee settlement charges for ONE position at official cash settlement.
    Only VERIFIED items are priced (STT on exercised long legs: 0.15% of intrinsic, rounded UP to the rupee per leg,
    which can only over-state it). Every other item is returned in `unverified` and priced at 0 -- never hidden."""
    stt_rate = rules.stt_rate()
    stt, items = 0.0, {}
    for lg in ec["legs"]:
        iv = intrinsic_by_key[lg["instrument_key"]]
        if lg["side"] == "LONG" and iv > 0 and stt_rate is not None:
            leg_stt = math.ceil(stt_rate * iv * ec["units"])
            items[lg["instrument_key"]] = leg_stt
            stt += leg_stt
    return {"total_rupees": float(stt), "stt_exercised_long_rupees": float(stt), "items": items,
            "unverified": rules.unverified(), "rules": rules.label,
            "complete": rules.hold_available() and stt_rate is not None}


REQUIRED_SETTLEMENT_FIELDS = ("method", "method_exact", "scenarios", "as_of_ms", "provenance")


def _intrinsic(leg, s_value):
    return max(s_value - leg["strike"], 0.0) if leg["option_type"] == "CE" else max(leg["strike"] - s_value, 0.0)


def hold_valuation(ec, settlement, rules):
    """Per-scenario net rupees of HOLDING to official settlement for the exact legs: intrinsic payoff at that scenario's settlement
    value minus the entry cost already paid (premium + entry fee) minus the VERIFIED settlement charges. No option mid enters."""
    rows = []
    for sc in settlement["scenarios"]:
        s_val = sc["value"]
        intr = {lg["instrument_key"]: _intrinsic(lg, s_val) for lg in ec["legs"]}
        pts = math.fsum((intr[lg["instrument_key"]] - lg["entry_px"]) if lg["side"] == "LONG"
                        else (lg["entry_px"] - intr[lg["instrument_key"]]) for lg in ec["legs"])
        costs = settlement_costs(ec, intr, rules)
        rows.append({"sid": sc["sid"], "session": sc["session"], "settlement_value": s_val, "intrinsic": intr,
                     "net_rupees": ec["units"] * pts - ec["entry_fee_rupees"] - costs["total_rupees"],
                     "costs": costs["total_rupees"]})
    return rows


def active_rules(settings=None):
    """The rules the lifecycle decides with. PRODUCTION_RULES unless this PROCESS was started with BNF_ALLOW_TEST_RULES=1 (set only by
    the test harness) AND the settings ask for the labelled test registry. A settings flag alone -- which an owner screen or a stale
    file could carry -- can never enable an unverified settlement."""
    if os.environ.get("BNF_ALLOW_TEST_RULES") == "1" and isinstance(settings, dict) and settings.get("test_rules_all_verified") is True:
        return rules_mod.test_rules()
    return PRODUCTION_RULES


def rules_for_label(label):
    """The rules a HELD position was decided under, for booking its settlement costs. Anything but the labelled test registry (and that only
    when the process opted in) books under PRODUCTION_RULES, so a recorded label can never upgrade an unverified production rule."""
    if label == rules_mod.TEST_RULES_LABEL and os.environ.get("BNF_ALLOW_TEST_RULES") == "1":
        return rules_mod.test_rules()
    return PRODUCTION_RULES


def _variant_valuation(ec, close, scenarios, rules):
    rows = hold_valuation(ec, {"scenarios": scenarios}, rules)
    adv = [r["net_rupees"] - close["net_rupees"] for r in rows]
    sess = [r["session"] for r in rows]
    hold_stats, adv_stats = se_stats([r["net_rupees"] for r in rows], sess), se_stats(adv, sess)
    lcb = None
    if adv_stats.get("uncertainty_status") == "OK":
        lcb = adv_stats["session_mean"] - adv_stats["t_crit"] * adv_stats["se_session"]
    return {"rows": rows, "hold_stats": hold_stats, "adv_stats": adv_stats, "lcb": lcb}


def decide(plan, quotes, now_ms, *, fee_fn, rules=None, settlement=None, settlement_reason=None):
    """Hold-or-close at the pre-expiry deadline, from decision-time information only.

    HOLD_TO_SETTLEMENT requires ALL of: every rule verified; a settlement distribution whose method the rules accept (EXACT, or
    APPROX_QUANTIFIED only when rules.approximate_settlement_authorized); and for EVERY assumption variant of that distribution
    (e.g. each remaining-volume-rate multiple) the same after-cost policy as entry/continuation: a strictly positive session-LCB of
    (hold net - executable close net, both from this decision time) AND a hold downside (p10) no worse than the plan's stop.
    Otherwise MARKET_EXIT (needs only executable quotes). `hold_net` is never derived from the option mid."""
    rules = rules or PRODUCTION_RULES
    ec = plans._ec(plan)
    out = {"version": VERSION, "now_ms": now_ms, "expiry": ec["expiry"], "rules": rules.label,
           "unverified_items": rules.unverified(), "hold_value_basis": "SCENARIO_INTRINSIC_AT_OFFICIAL_SETTLEMENT",
           "hold_value_method": (settlement or {}).get("method"), "settlement_method_grade": (settlement or {}).get("method_grade"),
           "settlement_scenarios": None, "settlement_provenance": (settlement or {}).get("provenance")}
    if now_ms >= expiry_close_ms(ec["expiry"]):
        return dict(out, action="TOO_LATE_NO_EXIT_POSSIBLE", reasons=["EXPIRING_INDEX_CONTRACTS_CEASED_TRADING_1530"])
    fills, why = plans._fills(ec, quotes, now_ms, plans.EXIT_ORDER_SIDE)
    if not fills:
        return dict(out, action="MARKET_EXIT_PENDING", reasons=["NO_EXECUTABLE_QUOTES:" + str(why)])
    close = plans._close_now(ec, fills, now_ms, fee_fn)
    out.update(close_now_net_rupees=close["net_rupees"], hold_gross_estimate_rupees=None, hold_net_rupees=None,
               advantage_rupees=None)
    blockers = []
    if not rules.hold_available():
        blockers.append("SETTLEMENT_HOLD_UNAVAILABLE:" + ",".join(rules.unverified()))
    if settlement is None:
        blockers.append("SETTLEMENT_FORECAST_UNAVAILABLE:" + str(settlement_reason or "NOT_SUPPLIED"))
    else:
        grade = settlement.get("method_grade") or ("EXACT" if settlement.get("method_exact") is True else None)
        variants = settlement.get("variants") or ([{"scenarios": settlement.get("scenarios")}] if settlement.get("scenarios") else [])
        if not (all(k in settlement for k in ("method", "as_of_ms", "provenance")) and variants and settlement["as_of_ms"] <= now_ms
                and all(v.get("scenarios") for v in variants)):
            blockers.append("SETTLEMENT_FORECAST_UNAVAILABLE:INVALID_DISTRIBUTION")
        elif grade == "EXACT":
            pass
        elif grade == "APPROX_QUANTIFIED":
            if not rules.approximate_settlement_authorized:
                blockers.append("SETTLEMENT_APPROXIMATION_NOT_AUTHORIZED:" + str(settlement.get("method")))
        else:
            blockers.append("SETTLEMENT_FORECAST_UNAVAILABLE:UNKNOWN_METHOD_GRADE")
    if blockers:
        return dict(out, action="MARKET_EXIT", reasons=blockers)
    stop = ec.get("planned_stop_rupees")
    results = [_variant_valuation(ec, close, v["scenarios"], rules) for v in variants]
    reasons = []
    for v, r in zip(variants, results):
        tag = "" if len(variants) == 1 else "@k=%s" % v.get("volume_rate_multiple")
        if r["lcb"] is None:
            reasons.append("HOLD_ADVANTAGE_UNCERTAINTY_UNAVAILABLE%s:%s" % (tag, r["adv_stats"].get("uncertainty_status")))
        elif not r["lcb"] > 0:
            reasons.append(("HOLD_ADVANTAGE_LCB_NOT_POSITIVE" if r["adv_stats"]["mean"] > 0 else "CLOSE_BEATS_OR_EQUALS_HOLD_NET_OF_COSTS") + tag)
        if isinstance(stop, (int, float)) and r["hold_stats"]["p10_var10"] < stop:
            reasons.append("HOLD_DOWNSIDE_EXCEEDS_STOP" + tag)
    mid = results[min(len(results) - 1, 1)] if len(results) > 1 else results[0]
    worst_lcb = min((r["lcb"] for r in results if r["lcb"] is not None), default=None)
    worst_p10 = min(r["hold_stats"]["p10_var10"] for r in results)
    rows = mid["rows"]
    out.update(hold_net_rupees=mid["hold_stats"]["mean"], advantage_rupees=mid["adv_stats"]["mean"],
               hold_advantage_lcb_rupees=worst_lcb, hold_p10_rupees=worst_p10,
               settlement_costs={"unverified": rules.unverified(), "rules": rules.label,
                                 "per_scenario_mean": math.fsum(r["costs"] for r in rows) / len(rows)},
               settlement_scenarios={"n": len(rows), "variants": len(results), "method": settlement["method"],
                                     "grade": settlement.get("method_grade"), "provenance": settlement["provenance"],
                                     "close_now_net_rupees": close["net_rupees"],
                                     "per_variant": [{"volume_rate_multiple": v.get("volume_rate_multiple"),
                                                      "hold_net_rupees": r["hold_stats"]["mean"], "advantage_lcb_rupees": r["lcb"],
                                                      "hold_p10_rupees": r["hold_stats"]["p10_var10"]} for v, r in zip(variants, results)],
                                     "sample": [{k: r[k] for k in ("sid", "settlement_value", "net_rupees")} for r in rows[:5]]})
    if reasons:
        return dict(out, action="MARKET_EXIT", reasons=reasons)
    return dict(out, action="HOLD_TO_SETTLEMENT", reasons=["HOLD_BEATS_CLOSE_NET_OF_COSTS_AT_CONFIDENCE"])


def evaluate_market_exit(plan, quotes, now_ms, *, fee_fn):
    """Explicit expiry-day MARKET-EXIT endpoint: what closing now at executable prices nets, or the named reason it cannot. Needs
    no settlement rule and no forecast, so it keeps working through the final hour until the contract ceases trading."""
    ec = plans._ec(plan)
    out = {"endpoint": "MARKET_EXIT", "expiry": ec["expiry"], "now_ms": now_ms, "ceases_trading_ms": expiry_close_ms(ec["expiry"])}
    if now_ms >= out["ceases_trading_ms"]:
        return dict(out, available=False, net_rupees=None, reason="EXPIRING_INDEX_CONTRACTS_CEASED_TRADING")
    fills, why = plans._fills(ec, quotes, now_ms, plans.EXIT_ORDER_SIDE)
    if not fills:
        return dict(out, available=False, net_rupees=None, reason="NO_EXECUTABLE_QUOTES:" + str(why))
    c = plans._close_now(ec, fills, now_ms, fee_fn)
    return dict(out, available=True, net_rupees=c["net_rupees"], exit_fee_rupees=c["exit_fee_rupees"], exit_prices=c["exit_prices"],
                reason=None)


def evaluate_settlement(plan, quotes, now_ms, *, fee_fn, rules=None, settlement=None, settlement_reason=None):
    """Explicit expiry-day SETTLEMENT endpoint: the scenario-wise hold valuation vs the executable close, or the NAMED unsupported
    reasons (unverified rules, no forecast horizon covering the settlement window, missing constituent-VWAP inputs, inexact method)."""
    d = decide(plan, quotes, now_ms, fee_fn=fee_fn, rules=rules, settlement=settlement, settlement_reason=settlement_reason)
    unsupported = [r for r in d.get("reasons", []) if r.startswith(("SETTLEMENT_HOLD_UNAVAILABLE", "SETTLEMENT_FORECAST_UNAVAILABLE"))]
    return {"endpoint": "SETTLEMENT", "expiry": d["expiry"], "now_ms": now_ms, "available": not unsupported and d["action"] in (
            "HOLD_TO_SETTLEMENT", "MARKET_EXIT") and d.get("hold_net_rupees") is not None, "unsupported_reasons": unsupported,
            "hold_net_rupees": d.get("hold_net_rupees"), "close_now_net_rupees": d.get("close_now_net_rupees"),
            "advantage_rupees": d.get("advantage_rupees"), "hold_advantage_lcb_rupees": d.get("hold_advantage_lcb_rupees"),
            "hold_p10_rupees": d.get("hold_p10_rupees"), "recommended_action": d["action"], "reasons": d.get("reasons"),
            "unverified_rules": d.get("unverified_items")}


def se_stats(values, sessions):
    import bnf_scenario_engine_v1 as se
    return se.stats(values, sessions=sessions)


# ------------------------------------------------------------------------------------------ official value ingestion
def _path(files_dir):
    return os.path.join(files_dir, SETTLEMENT_VALUES_FILE)


def read_values(files_dir):
    try:
        with open(_path(files_dir), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc.get("values", {}) if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def ingest_settlement_value_json(files_dir, value_json, now_ms):
    """Record an OFFICIAL final settlement value for (BNF, expiry). Accepted only if: known source label, finite positive
    value, published at/after 15:30 IST on the expiry date and not in the future. The first accepted value for an expiry
    is kept; a later DIFFERENT value is stored as a discrepancy (never overwritten, never re-booked)."""
    try:
        v = json.loads(value_json)
        expiry, val, pub, src = v["expiry"], v["value"], v["published_ms"], v["source"]
        ok = (isinstance(expiry, str) and len(expiry) == 10 and isinstance(val, (int, float)) and not isinstance(val, bool)
              and math.isfinite(val) and val > 0 and isinstance(pub, int) and not isinstance(pub, bool)
              and src in ALLOWED_VALUE_SOURCES and pub >= expiry_close_ms(expiry) and pub <= now_ms)
    except (TypeError, ValueError, KeyError):
        ok = False
    if not ok:
        return json.dumps({"stored": False, "reason": "SETTLEMENT_VALUE_REJECTED"})
    rec = {"expiry": expiry, "value": float(val), "published_ms": pub, "source": src,
           "source_ref": str(v.get("source_ref", ""))[:200], "received_ms": now_ms}
    values = read_values(files_dir)
    if expiry in values:
        if abs(values[expiry]["value"] - rec["value"]) > 1e-9:
            values[expiry].setdefault("discrepancies", []).append(rec)
            status = "DISCREPANCY_RECORDED_ORIGINAL_KEPT"
        else:
            status = "ALREADY_RECORDED"
    else:
        values[expiry] = rec
        status = "STORED"
    os.makedirs(files_dir, exist_ok=True)
    tmp = _path(files_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"version": VERSION, "values": values}, sort_keys=True))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, _path(files_dir))
    return json.dumps({"stored": status == "STORED", "status": status})
