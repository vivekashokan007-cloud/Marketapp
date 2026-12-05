"""bnf_action_selector_v1 — Checkpoint 2 unified action selector (RESEARCH_ONLY; not wired into Paper).

Compares, on ONE shared scenario set per horizon (bnf_scenario_engine_v1), every eligible
  * long CE / long PE on the bounded grid K0, K0+-100, K0+-200 across supplied expiries (blueprint L133), and
  * fully hedged two-leg verticals BULL_CALL / BEAR_PUT (debit) and BULL_PUT / BEAR_CALL (credit) at widths
    {200, 300, 500} (blueprint L133 Phase 2),
against WAIT, using executable rupee outcomes, dated fees and session-clustered uncertainty.

Admission needs ALL of (else the candidate is refused with codes; no eligible candidate -> WAIT):
  LCB = mean - z * SE_session (x overnight multiplier when the horizon crosses a close) > 0  (blueprint L139, L141)
  VaR10 >= -max_loss_budget                                                              (blueprint L140)
  forecast-supported target (q75 > 0) and stop (q10 < 0) from >= min scenarios/sessions  (owner: target/stop need support)
  target >= 2 x |stop|                                                                  (owner 1:2 floor)
  affordability <= max_per_trade_capital                                                (blueprint L136; explicit)
  worst-case loss <= max_worst_case_loss; open worst-case + new <= portfolio_max_loss    (owner: explicit budgets)
  fresh exact-contract broker-snapshot fill evidence on every leg; margin evidence for any short leg.
Budgets have NO defaults: an unset budget refuses explicitly (LOSS_BUDGET_UNSET:<name>). There is no blanket
10% / Rs 25,000 cap in this path. Ranking: highest LCB / |VaR10| (blueprint L141), then candidate id.
"""
from __future__ import annotations

import math

import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc
import bnf_scenario_engine_v1 as se

VERSION = "bnf_action_selector_v1"
STRIKE_OFFSETS = (-200, -100, 0, 100, 200)
SPREAD_WIDTHS = (200, 300, 500)
BUDGET_KEYS = ("max_per_trade_capital_rupees", "max_loss_budget_rupees", "max_worst_case_loss_rupees",
               "portfolio_max_loss_rupees")
POLICY = {"z_alpha": 1.645, "target_quantile": "p75", "stop_quantile": "p10_var10", "min_reward_to_risk": 2.0,
          "overnight_se_multiplier": 1.5, "min_scenarios": 32, "min_independent_sessions": 5,
          "margin_evidence_max_age_s": 300}
SPREADS = {   # name: [(option_type, strike offset from anchor K, side)], width w
    "BULL_CALL": lambda k, w: [("CE", k, "LONG"), ("CE", k + w, "SHORT")],
    "BEAR_PUT": lambda k, w: [("PE", k, "LONG"), ("PE", k - w, "SHORT")],
    "BULL_PUT": lambda k, w: [("PE", k, "SHORT"), ("PE", k - w, "LONG")],
    "BEAR_CALL": lambda k, w: [("CE", k, "SHORT"), ("CE", k + w, "LONG")],
}


def unset_budgets():
    """Actual owner settings: every budget explicitly UNSET until Vivek sets it."""
    return {**{k: None for k in BUDGET_KEYS}, "settings_source": "UNSET"}


def _finite_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def validate_budgets(budgets):
    """Explicit per-key status. None stays LOSS_BUDGET_UNSET:<key>; anything that is not a finite, non-boolean,
    strictly positive number is BUDGET_INVALID:<key> (NaN, inf, bool, str, 0, negatives). Only valid keys are
    returned for comparisons, so an invalid setting can never pass a gate by comparing False."""
    if not isinstance(budgets, dict):
        return {}, ["BUDGETS_NOT_A_MAPPING"]
    valid, refusals = {}, []
    for k in BUDGET_KEYS:
        v = budgets.get(k)
        if v is None:
            refusals.append("LOSS_BUDGET_UNSET:" + k)
        elif not _finite_number(v) or v <= 0:
            refusals.append("BUDGET_INVALID:" + k)
        else:
            valid[k] = float(v)
    return valid, refusals


def validate_open_risk(open_worst_case_rupees):
    """Open portfolio worst-case exposure must be a finite, non-boolean, nonnegative number."""
    if not _finite_number(open_worst_case_rupees) or open_worst_case_rupees < 0:
        return None, ["OPEN_RISK_INVALID"]
    return float(open_worst_case_rupees), []


def gate(s, *, n_sessions, crosses_close, worst, afford, budgets, open_worst_case_rupees):
    """Shared economic gates (selection AND Paper admission): LCB (L139), VaR10 / stop / worst-case / portfolio
    budgets (L140), forecast-supported target/stop with the owner 1:2 floor, affordability (L136).
    Returns (metrics, refusals)."""
    mult = POLICY["overnight_se_multiplier"] if crosses_close else 1.0
    lcb = s["mean"] - POLICY["z_alpha"] * s["se_session"] * mult
    target, stop = s[POLICY["target_quantile"]], s[POLICY["stop_quantile"]]
    m = {"lcb_rupees": lcb, "var10_rupees": s["p10_var10"],
         "score": (lcb / abs(s["p10_var10"]) if s["p10_var10"] < 0 else None),
         "planned_target_rupees": target, "planned_stop_rupees": stop, "worst_case_loss_rupees": worst,
         "affordability_capital_rupees": afford, "reward_to_risk": (target / abs(stop) if stop < 0 else None)}
    R = []
    if s["n"] < POLICY["min_scenarios"] or n_sessions < POLICY["min_independent_sessions"] \
            or not (target > 0 and stop < 0):
        R.append("TARGET_STOP_UNSUPPORTED")
    elif target < POLICY["min_reward_to_risk"] * abs(stop):
        R.append("REWARD_TO_RISK_BELOW_1_2")
    if not lcb > 0:
        R.append("LCB_NOT_POSITIVE")
    b, brefs = validate_budgets(budgets)
    R += brefs
    openr, orefs = validate_open_risk(open_worst_case_rupees)
    R += orefs
    if "max_loss_budget_rupees" in b:
        if s["p10_var10"] < -b["max_loss_budget_rupees"]:
            R.append("VAR10_BREACHES_MAX_LOSS_BUDGET")
        if stop < -b["max_loss_budget_rupees"]:
            R.append("PLANNED_STOP_BREACHES_MAX_LOSS_BUDGET")
    if "max_worst_case_loss_rupees" in b and worst < -b["max_worst_case_loss_rupees"]:
        R.append("WORST_CASE_BREACHES_BUDGET")
    if "portfolio_max_loss_rupees" in b and openr is not None and (-worst + openr) > b["portfolio_max_loss_rupees"]:
        R.append("PORTFOLIO_LOSS_BUDGET_BREACH")
    if "max_per_trade_capital_rupees" in b and afford is not None and afford > b["max_per_trade_capital_rupees"]:
        R.append("AFFORDABILITY_EXCEEDS_CAPITAL")
    return m, R


def candidate_structures(states, k0_by_expiry):
    """Bounded grid -> [{candidate_id, kind, legs:[{state, side}]}]. states keyed (expiry, strike, cp)."""
    out = []
    for expiry, k0 in sorted(k0_by_expiry.items()):
        grid = [k0 + d for d in STRIKE_OFFSETS]
        for k in grid:
            for cp in ("CE", "PE"):
                st = states.get((expiry, float(k), cp))
                if st is not None:
                    out.append({"candidate_id": "LONG_%s_%s_%d" % (cp, expiry, k), "kind": "LONG_" + cp,
                                "legs": [{"state": st, "side": "LONG"}]})
        for name, mk in SPREADS.items():
            for k in grid:
                for w in SPREAD_WIDTHS:
                    spec = mk(k, w)
                    legs = [states.get((expiry, float(s), cp)) for cp, s, _ in spec]
                    if all(l is not None for l in legs):
                        out.append({"candidate_id": "%s_%s_%d_W%d" % (name, expiry, k, w), "kind": name, "width": w,
                                    "legs": [{"state": l, "side": sd} for l, (_, _, sd) in zip(legs, spec)]})
    return out


def _fill_evidence(legs, now_ms):
    reasons = []
    for lg in legs:
        st = lg["state"]
        q = dict(st["quote"], snapshot=st.get("_snapshot"))
        ok, why = ms.admission_evidence(q, now_ms, st["lot"]["lot_size"])
        if not ok:
            reasons.append("FILL_EVIDENCE_MISSING:%s:%s" % (st["instrument_key"], why))
    return reasons


def _margin(cand, margin_evidence, now_ms):
    if not any(lg["side"] == "SHORT" for lg in cand["legs"]):
        return 0.0, None
    ev = (margin_evidence or {}).get(cand["candidate_id"]) if isinstance(margin_evidence, dict) else None
    if not isinstance(ev, dict) or ev.get("required_margin_rupees") is None or ev.get("as_of_ms") is None:
        return None, "MARGIN_EVIDENCE_MISSING"
    req, asof = ev["required_margin_rupees"], ev["as_of_ms"]
    if not _finite_number(req) or req < 0 or not isinstance(asof, int) or isinstance(asof, bool):
        return None, "MARGIN_EVIDENCE_INVALID"
    if ev["as_of_ms"] > now_ms or now_ms - ev["as_of_ms"] > POLICY["margin_evidence_max_age_s"] * 1000:
        return None, "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL"
    return float(ev["required_margin_rupees"]), None


def _worst_case(cand, ev, fee_fn):
    """Structural loss bound in rupees (negative), including exit haircuts and a bounded exit fee."""
    units, legs = ev["units"], ev["legs"]
    hc = sum((lg["ask"] - lg["bid"]) / 2.0 for lg in legs)
    d1 = fc._ist(ev["t1_ms"]).date().isoformat()
    if cand["kind"].startswith("LONG_"):
        return -(units * legs[0]["entry_px"] + ev["entry_fee_rupees"]), "LONG_PREMIUM_PLUS_ENTRY_FEE"
    w = float(cand["width"])
    exit_fee = fee_fn(w + hc, w + hc, len(legs), units, d1)
    if ev["net_debit_points"] > 0:
        loss_pts = ev["net_debit_points"] + hc
    else:
        loss_pts = w + ev["net_debit_points"] + hc        # width - credit
    return -(units * loss_pts + ev["entry_fee_rupees"] + exit_fee), "VERTICAL_WIDTH_BOUND_INCL_HAIRCUT_AND_EXIT_FEE"


def evaluate_candidate(cand, sset, *, fee_fn, budgets, margin_evidence=None, open_worst_case_rupees=0.0,
                       calendar=None):
    rec = {"candidate_id": cand["candidate_id"], "kind": cand["kind"], "horizon_t1_ms": sset["horizon"]["t1_ms"],
           "horizon_t1_ist": sset["horizon"]["t1_ist"], "model_id": sset["model_id"],
           "scenario_set_id": sset["scenario_set_id"], "width": cand.get("width"),
           "n_independent_sessions": sset["n_independent_sessions"], "crosses_close": sset["crosses_close"],
           "refusals": []}
    try:
        ev = se.evaluate_structure(cand["legs"], sset, fee_fn=fee_fn, calendar=calendar)
    except (fc.EvidenceError, ms.StateRefused) as e:
        rec["refusals"].append("NOT_EVALUABLE:" + str(e))
        return rec
    s, now = ev["stats"], ev["t0_ms"]
    rec.update(economics=ev, stats=s)
    worst, worst_basis = _worst_case(cand, ev, fee_fn)
    margin, mreason = _margin(cand, margin_evidence, now)
    afford = None
    if margin is not None:
        afford = max(0.0, ev["net_debit_points"]) * ev["units"] + ev["entry_fee_rupees"] + margin
    m, gref = gate(s, n_sessions=sset["n_independent_sessions"], crosses_close=sset["crosses_close"], worst=worst,
                   afford=afford, budgets=budgets, open_worst_case_rupees=open_worst_case_rupees)
    rec.update(m, worst_case_basis=worst_basis, required_margin_rupees=margin)
    R = rec["refusals"]
    R += _fill_evidence(cand["legs"], now)
    if mreason:
        R.append(mreason)
    R += gref
    rec["eligible"] = not R
    return rec


def select(states, k0_by_expiry, scenario_sets, *, fee_fn, budgets, margin_evidence=None, open_worst_case_rupees=0.0,
           calendar=None, model_notes=None):
    """scenario_sets: {horizon_name: scenario_set or {"status": "REFUSED"/"INSUFFICIENT_SUPPORT", "reason": ...}}.
    Returns the selection (ENTER best eligible, else WAIT) with every candidate's economics and refusals."""
    cands = candidate_structures(states, k0_by_expiry)
    rows, horizon_refusals = [], {}
    for hname, sset in sorted(scenario_sets.items()):
        if not isinstance(sset, dict) or "scenario_set_id" not in sset:
            horizon_refusals[hname] = (sset or {}).get("reason", "NO_SCENARIO_SET")
            continue
        for c in cands:
            r = evaluate_candidate(c, sset, fee_fn=fee_fn, budgets=budgets, margin_evidence=margin_evidence,
                                   open_worst_case_rupees=open_worst_case_rupees, calendar=calendar)
            r["horizon"] = hname
            rows.append(r)
    elig = sorted((r for r in rows if r["eligible"]), key=lambda r: (-r["score"], r["candidate_id"], r["horizon"]))
    binding = {}
    for r in rows:
        for x in r["refusals"]:
            binding[x.split(":")[0] if x.startswith(("FILL_EVIDENCE_MISSING", "NOT_EVALUABLE")) else x] = \
                binding.get(x.split(":")[0] if x.startswith(("FILL_EVIDENCE_MISSING", "NOT_EVALUABLE")) else x, 0) + 1
    return {"version": VERSION, "authority": "RESEARCH_ONLY", "action": "ENTER" if elig else "WAIT",
            "chosen": elig[0] if elig else None, "n_candidates": len(rows), "n_eligible": len(elig),
            "binding_refusal_counts": dict(sorted(binding.items())), "horizon_refusals": horizon_refusals,
            "budgets": dict(budgets) if isinstance(budgets, dict) else {"invalid": repr(budgets)}, "policy": dict(POLICY), "model_notes": model_notes or {},
            "candidates": rows}
