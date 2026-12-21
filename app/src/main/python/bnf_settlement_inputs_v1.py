"""Decision-time inputs for an expiry-day HOLD-TO-SETTLEMENT valuation, from what the phone actually captures.

The official settlement value (SEBI circular, see bnf_settlement_rules_v1) is an index value built from CONSTITUENT VWAPs over
15:00-15:30. This module derives an APPROXIMATION of the part of that window already observed and states -- as numbers, not
adjectives -- what the approximation assumes. It never returns an "exact" grade: the grade is APPROX_QUANTIFIED, and whether an
approximation may drive a hold is an explicit rules decision (bnf_settlement_rules_v1 `settlement_approximation_authorized`),
unverified in production.

Information used (all causal: receipt <= decision time):
  spot      the V3 index last price, fresh (<= 90 s), generated at or before the decision;
  window    constituent quotes in the poll captures: day-cumulative turnover = average_price x volume; the turnover and volume that
            traded between the poll nearest 15:00 and the latest poll give each constituent's VWAP over the observed part of the
            window, exactly (no interpolation);
  weights   the archived monthly index weights the app already validates (bnf_reference_v1/weights_latest.json).

Assumptions, each quantified in the result:
  1. Index level from constituent VWAPs: A = spot x sum_i w_i * (VWAP_i / LTP_i) over covered members, with the MONTHLY weights standing
     in for the current effective weights. Error bound = spot x sum_i w_i*|VWAP_i/LTP_i - 1| x WEIGHT_DRIFT_BOUND (relative drift of an
     effective weight in a month, 25% assumed), in index points. Refused when above PROXY_ERROR_MAX_POINTS or coverage < 95%.
  2. Remaining-window volume is unknown. It is modelled as k x (observed rate) x (remaining minutes) for k in VOLUME_RATE_MULTIPLES;
     the observed share of window volume is then elapsed / (elapsed + k x remaining). The decision must hold for EVERY k.
  3. The unobserved part of the window uses the forecast scenario's terminal level (the window average of a path has smaller
     dispersion than its endpoint, so variance is overstated -- conservative for a hold).
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime

import bnf_market_state_v1 as market

VERSION = "bnf_settlement_inputs_v1"
METHOD = "APPROX_CONSTITUENT_VWAP_PROXY_MONTHLY_WEIGHTS_VOLUME_RATE_GRID_v1"
GRADE = "APPROX_QUANTIFIED"
VOLUME_RATE_MULTIPLES = (0.5, 1.0, 2.0)
WEIGHT_DRIFT_BOUND = 0.25
PROXY_ERROR_MAX_POINTS = 10.0
MIN_WEIGHT_COVERAGE = 0.95
WINDOW_START_TOL_MS = 150_000
ALIGNMENT_TOL_MS = 20_000
WINDOW_MINUTES = 30
CAPTURE_LOOKBACK_MS = 40 * 60_000        # window start (<= 30 min back) + start tolerance + margin
WEIGHTS_REL = os.path.join("bnf_reference_v1", "weights_latest.json")


def window_start_ms(expiry):
    close = market.expiry_close(expiry)
    return int(round(close.timestamp() * 1000)) - WINDOW_MINUTES * 60_000


def _num(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def spot_input(captures, now_ms):
    """({value, ts_ms, age_ms, capture_id, source}, None) or (None, reason). Fresh, causal, finite, positive."""
    try:
        sp = market.spot(captures, now_ms)
    except market.StateRefused as error:
        return None, "SPOT_UNAVAILABLE:" + str(error)
    ts = sp["times"]["feed_server_ts_ms"]
    return {"value": float(sp["spot"]), "ts_ms": ts, "age_ms": now_ms - ts, "capture_id": sp["capture_id"],
            "source": sp["source"]}, None


def read_weights(files_dir, now_ms):
    """Validated monthly weights as {instrument_key: weight (fraction)} plus provenance, or (None, reason)."""
    from bnf_weight_freshness_v1 import local_status
    path = os.path.join(files_dir, WEIGHTS_REL)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        status = local_status(doc, now_ms)
        if status != "CURRENT_LOCAL_VALIDATED":
            return None, status
        members = doc["members"]
        if doc.get("schema") != "bnf_monthly_weights_v1" or doc.get("status") != "VALIDATED" or len(members) < 10:
            return None, "WEIGHTS_NOT_VALIDATED"
        w = {m["instrument_key"]: float(m["weight_pct"]) / 100.0 for m in members}
    except (OSError, ValueError, KeyError, TypeError):
        return None, "WEIGHTS_UNAVAILABLE"
    if not all(math.isfinite(v) and 0 < v <= 1 for v in w.values()) or abs(math.fsum(w.values()) - 1.0) > 0.002:
        return None, "WEIGHTS_INVALID"
    return {"weights": w, "as_of_date": doc.get("as_of_date"), "source": "bnf_monthly_weights_v1"}, None


def _row_at_or_after(captures, key, target_ms, tol_ms, cutoff_ms):
    best = None
    for c in captures:
        if c["endpoint"] != "/v3/market-quote/quotes" or c["receipt_ms"] > cutoff_ms:
            continue
        row = ((c["body"] or {}).get("data") or {})
        for r in row.values():
            if isinstance(r, dict) and r.get("instrument_token") == key:
                d = abs(c["receipt_ms"] - target_ms)
                if d <= tol_ms and (best is None or d < best[0]):
                    best = (d, c, r)
    return best


def window_observation(captures, weights, expiry, now_ms, spot):
    """Observed-part constituent VWAP proxy for 15:00 -> now, with its quantified assumptions, or (None, reason)."""
    start = window_start_ms(expiry)
    elapsed_ms = now_ms - start
    if elapsed_ms <= 0:
        return None, "SETTLEMENT_WINDOW_NOT_STARTED"
    if elapsed_ms >= WINDOW_MINUTES * 60_000:
        return None, "SETTLEMENT_WINDOW_ALREADY_ENDED"
    covered, num, err, vols = 0.0, 0.0, 0.0, 0.0
    missing = []
    for key, w in weights["weights"].items():
        a = _row_at_or_after(captures, key, start, WINDOW_START_TOL_MS, now_ms)
        rows, _ = market._v3_rows(captures, key, now_ms)
        if a is None or not rows:
            missing.append(key)
            continue
        b_c, _sym, b = rows[0]
        a_c, a_row = a[1], a[2]
        if b_c["receipt_ms"] <= a_c["receipt_ms"] or now_ms - b_c["receipt_ms"] > market.MAX_QUOTE_AGE_S * 1000:
            missing.append(key)
            continue
        va, vb = _num(a_row.get("volume")), _num(b.get("volume"))
        pa, pb = _num(a_row.get("average_price")), _num(b.get("average_price"))
        ltp = _num(b.get("last_price"))
        if None in (va, vb, pa, pb, ltp) or ltp <= 0 or vb <= va:
            missing.append(key)
            continue
        vwap = (pb * vb - pa * va) / (vb - va)                       # exact window VWAP of this constituent so far
        if not (vwap > 0 and math.isfinite(vwap)) or abs(vwap / ltp - 1.0) > 0.05:
            missing.append(key)                                     # a >5% VWAP/LTP gap in 15 minutes is a data fault, not a move
            continue
        covered += w
        num += w * (vwap / ltp)
        err += w * abs(vwap / ltp - 1.0)
        vols += w * (vb - va)
    if covered < MIN_WEIGHT_COVERAGE:
        return None, "CONSTITUENT_COVERAGE_BELOW_%d_PCT:%.1f_PCT_COVERED" % (int(MIN_WEIGHT_COVERAGE * 100), covered * 100)
    ratio = num / covered
    level = spot["value"] * ratio
    bound = spot["value"] * (err / covered) * WEIGHT_DRIFT_BOUND
    if bound > PROXY_ERROR_MAX_POINTS:
        return None, "PROXY_ERROR_BOUND_TOO_LARGE:%.1f_POINTS" % bound
    return {"observed_index_vwap": level, "observed_minutes": elapsed_ms / 60_000.0, "weight_coverage": covered,
            "members_missing": sorted(missing), "proxy_error_bound_points": bound, "vwap_to_ltp_ratio": ratio,
            "weights_as_of": weights.get("as_of_date"), "window_start_ms": start}, None


def build(files_dir, captures, expiry, now_ms, scenario_set, *, window_override=None):
    """(settlement_variants dict, None) or (None, reason). `scenario_set` must cover the window end (checked by the caller's
    horizon logic). `window_override` is for LABELLED TEST INPUTS only and is recorded as such in the provenance."""
    spot, why = spot_input(captures, now_ms)
    if spot is None:
        return None, why
    close_ms = int(round(market.expiry_close(expiry).timestamp() * 1000))
    if now_ms >= close_ms:
        return None, "SETTLEMENT_WINDOW_ALREADY_ENDED"
    if window_override is not None:
        obs, src = dict(window_override), "LABELLED_TEST_INPUT_NOT_A_PRODUCTION_SOURCE"
    else:
        w, why = read_weights(files_dir, now_ms)
        if w is None:
            return None, why
        obs, why = window_observation(captures, w, expiry, now_ms, spot)
        if obs is None:
            return None, why
        src = "POLL_CAPTURES_CONSTITUENT_AVERAGE_PRICE_X_VOLUME"
    elapsed = obs["observed_minutes"]
    remaining = (close_ms - now_ms) / 60_000.0
    variants = []
    for k in VOLUME_RATE_MULTIPLES:
        share = elapsed / (elapsed + k * remaining)
        scen = [{"sid": x["sid"], "session": x["session"],
                 "value": float(share * obs["observed_index_vwap"] + (1.0 - share) * spot["value"] * math.exp(x["r"]))}
                for x in scenario_set["scenarios"]]
        variants.append({"volume_rate_multiple": k, "observed_volume_share": share, "scenarios": scen})
    return {"method": METHOD, "method_grade": GRADE, "method_exact": False, "variants": variants, "as_of_ms": now_ms,
            "scenarios": variants[1]["scenarios"],
            "provenance": {"module": VERSION, "spot": spot, "window_source": src, "window": obs,
                           "scenario_set_id": scenario_set.get("scenario_set_id"), "horizon_t1_ms": scenario_set.get("t1_ms"),
                           "assumptions": {"volume_rate_multiples": list(VOLUME_RATE_MULTIPLES),
                                           "weight_drift_bound": WEIGHT_DRIFT_BOUND,
                                           "proxy_error_bound_points": obs.get("proxy_error_bound_points"),
                                           "unobserved_part": "SCENARIO_TERMINAL_LEVEL_VARIANCE_OVERSTATED"}}}, None
