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

Hold-value estimate (decision-time, no model): at ~15 minutes to expiry the executable MID is the market's own
expectation of the settlement payoff, so hold_gross = mid-based value; it is NOT an executable price and is labelled so.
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
    y, m, d = (int(x) for x in expiry.split("-"))
    return ms.ist_to_ms(datetime(y, m, d, 15, 30, tzinfo=ms.IST))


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


def decide(plan, quotes, now_ms, *, fee_fn, rules=None):
    """Hold-or-close at the pre-expiry deadline. Decision-time inputs only."""
    rules = rules or PRODUCTION_RULES
    ec = plans._ec(plan)
    out = {"version": VERSION, "now_ms": now_ms, "expiry": ec["expiry"], "rules": rules.label,
           "unverified_items": rules.unverified(), "hold_value_basis": "EXECUTABLE_MID_AT_DECISION_NOT_AN_EXECUTABLE_PRICE"}
    if now_ms >= expiry_close_ms(ec["expiry"]):
        return dict(out, action="TOO_LATE_NO_EXIT_POSSIBLE", reasons=["EXPIRING_INDEX_CONTRACTS_CEASED_TRADING_1530"])
    fills, why = plans._fills(ec, quotes, now_ms, plans.EXIT_ORDER_SIDE)
    if not fills:
        return dict(out, action="MARKET_EXIT_PENDING", reasons=["NO_EXECUTABLE_QUOTES:" + str(why)])
    close = plans._close_now(ec, fills, now_ms, fee_fn)
    mids = {k: (f["bid"] + f["ask"]) / 2.0 for k, f in fills.items()}
    cash_pts = math.fsum((mids[l["instrument_key"]] - l["entry_px"]) if l["side"] == "LONG"
                         else (l["entry_px"] - mids[l["instrument_key"]]) for l in ec["legs"])
    hold_gross = ec["units"] * cash_pts - ec["entry_fee_rupees"]
    out.update(close_now_net_rupees=close["net_rupees"], hold_gross_estimate_rupees=hold_gross)
    if not rules.hold_available():
        return dict(out, action="MARKET_EXIT", hold_net_rupees=None, advantage_rupees=None,
                    reasons=["SETTLEMENT_HOLD_UNAVAILABLE:" + ",".join(rules.unverified())])
    costs = settlement_costs(ec, mids, rules)                # E[intrinsic] ~ mid at the deadline (documented above)
    hold_net = hold_gross - costs["total_rupees"]
    adv = hold_net - close["net_rupees"]
    out.update(hold_net_rupees=hold_net, advantage_rupees=adv, settlement_costs=costs)
    if adv > 0:
        return dict(out, action="HOLD_TO_SETTLEMENT", reasons=["HOLD_BEATS_CLOSE_NET_OF_COSTS"])
    return dict(out, action="MARKET_EXIT", reasons=["CLOSE_BEATS_OR_EQUALS_HOLD_NET_OF_COSTS"])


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
