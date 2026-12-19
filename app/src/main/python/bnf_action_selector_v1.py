"""bnf_action_selector_v1 — Checkpoint 2 unified action selector (RESEARCH_ONLY; not wired into Paper).

Compares, on ONE shared scenario set per horizon (bnf_scenario_engine_v1), every eligible
  * long CE / long PE on the bounded grid K0, K0+-100, K0+-200 across supplied expiries (blueprint L133), and
  * fully hedged two-leg verticals BULL_CALL / BEAR_PUT (debit) and BULL_PUT / BEAR_CALL (credit) at widths
    {200, 300, 500} (blueprint L133 Phase 2),
against WAIT, using executable rupee outcomes, dated fees and session-clustered uncertainty.

Admission needs ALL of (else the candidate is refused with codes; no eligible candidate -> WAIT):
  Target / stop are forecast-supported thresholds (terminal q75 > 0 / q10 < 0 from >= min scenarios and sessions).
  Gemini B8: every economic gate is then computed on the PATH-DEPENDENT exit policy the monitor executes (seeded
  Brownian-bridge paths to each paired terminal draw at the monitor cadence; stop checked before target at each tick;
  gaps fill at the gapped value; deadline exit; full entry/exit fees and haircuts at every tick):
  LCB = mean of per-session policy means - t(0.95, S-1) * SE(session means) (x overnight multiplier) > 0  (L139, L141; B7)
  policy VaR10 >= -max_loss_budget                                                       (blueprint L140)
  No minimum reward-to-risk ratio is imposed.
  at least one path reaches the target (TARGET_UNREACHED_IN_FORECAST otherwise)
  affordability <= AVAILABLE capital (derived from the owner's free capital at the time; NOT an owner per-trade cap -- the owner removed
  that limit on 2026-12-07)                                                                (blueprint L136)
  worst-case loss <= max_worst_case_loss; open worst-case + new <= portfolio_max_loss    (owner: explicit budgets)
  fresh exact-contract broker-snapshot fill evidence on every leg; margin evidence for any short leg.
Budgets have NO defaults: an unset budget refuses explicitly (LOSS_BUDGET_UNSET:<name>). There is no blanket
10% / Rs 25,000 cap in this path. Ranking: highest LCB / |VaR10| (blueprint L141), then candidate id.
"""
from __future__ import annotations

import math
import time
from bisect import bisect_left

import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc
import bnf_budget as _bud
import bnf_scenario_engine_v1 as se

VERSION = "bnf_action_selector_v1"
STRIKE_OFFSETS = (-200, -100, 0, 100, 200)
SPREAD_WIDTHS = (200, 300, 500)
BUDGET_KEYS = ("max_loss_budget_rupees", "max_worst_case_loss_rupees", "portfolio_max_loss_rupees")      # the OWNER's risk limits
DERIVED_LIMIT_KEYS = ("available_capital_rupees",)      # computed from free capital, never entered, never persisted as a setting
REMOVED_OWNER_KEYS = ("max_per_trade_capital_rupees",)  # the per-trade capital cap was removed by the owner (2026-12-07): ignored if present
POLICY = {"uncertainty_method": se.UNCERTAINTY_METHOD, "lcb_critical_value": "STUDENT_T_ONE_SIDED_95_DF_S_MINUS_1",
          "target_quantile": "p75", "stop_quantile": "p10_var10", "min_reward_to_risk": None,
          "overnight_se_multiplier": 1.5, "min_scenarios": 32, "min_independent_sessions": 5,
          "margin_evidence_max_age_s": 300, "exit_policy": "PATH_DEPENDENT_TICK_RULE_STOP_FIRST_GAP_FILLS_AT_TICK",
          "monitor_cadence_ms": se.MONITOR_CADENCE_MS, "path_model": se.PATH_MODEL}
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


def budgets_record(budgets):
    """Gemini B11: strict-JSON budget record; an invalid (e.g. NaN / inf / bool / str) setting is kept as an explicit
    INVALID marker rather than serialized as a nonfinite token."""
    if not isinstance(budgets, dict):
        return {"invalid": repr(budgets)}
    return {k: (v if (v is None or (_finite_number(v) and (k in BUDGET_KEYS or k in DERIVED_LIMIT_KEYS)) or (isinstance(v, str) and k not in BUDGET_KEYS))
                else "INVALID:" + repr(v)) for k, v in budgets.items()}


def validate_open_risk(open_worst_case_rupees):
    """Open portfolio worst-case exposure must be a finite, non-boolean, nonnegative number."""
    if not _finite_number(open_worst_case_rupees) or open_worst_case_rupees < 0:
        return None, ["OPEN_RISK_INVALID"]
    return float(open_worst_case_rupees), []


def path_policy(tick_pnl_by_sid, sessions, s_terminal, weights=None):
    """Gemini B8: outcomes of the monitor's own exit rule at the forecast-supported thresholds."""
    target, stop = s_terminal[POLICY["target_quantile"]], s_terminal[POLICY["stop_quantile"]]
    outs = se.policy_outcomes(tick_pnl_by_sid, target, stop)
    sids = list(tick_pnl_by_sid)
    vals = [outs[sid][0] for sid in sids]
    if weights is None:
        ps = se.stats(vals, sessions=list(sessions))
    else:
        from bnf_joint_path_v1 import stats as weighted_stats
        ps = weighted_stats(vals, weights)
    supported = sids if weights is None else [sid for sid,w in zip(sids,weights) if w > 0]
    stops = [outs[sid][0] for sid in supported if outs[sid][1] == "EXIT_STOP"]
    if weights is not None and stops:
        stop_weights = [w for sid,w in zip(sids,weights) if w > 0 and outs[sid][1] == "EXIT_STOP"]
        positive_mass = math.fsum(stop_weights)
        realized_stop = min(stop, math.fsum(v*w for v,w in zip(stops,stop_weights))/positive_mass) if positive_mass > 0 else stop
    else:
        realized_stop = min(stop, math.fsum(stops) / len(stops)) if stops else stop
    counts = {k: sum(1 for sid in supported if outs[sid][1] == k) for k in ("EXIT_STOP", "EXIT_TARGET", "EXIT_DEADLINE")}
    probability = {k: math.fsum(w for sid,w in zip(sids,weights) if outs[sid][1] == k) for k in counts} if weights is not None else {k:v/len(sids) for k,v in counts.items()}
    return {"stats": ps, "planned_target_rupees": target, "planned_stop_rupees": stop,
            "realized_stop_rupees": realized_stop, "worst_stop_exit_rupees": min(stops) if stops else None,
            "exit_counts": counts, "exit_probability": probability, "outcome_by_sid": {sid: {"net_rupees": outs[sid][0], "exit": outs[sid][1],
                                                            "tick": outs[sid][2]} for sid in sids}}


BOOTSTRAP_REPLICATES = 200     # Monte Carlo resolution of the 5th percentile (10 replicates in the tail), not a model knob
BOOTSTRAP_METHOD = "SESSION_BLOCK_BOOTSTRAP_OF_THRESHOLD_FIT_AND_PATH_POLICY_v1"
BOOTSTRAP_SCOPE = "RESAMPLES_PRICED_PATHS_REFITS_STOP_TARGET_ONLY_NO_MODEL_REFIT_NO_OOS_CALIBRATION"


def _policy_index(path):
    """Index strict running extrema so repeated threshold fits reuse the original fill ticks."""
    highs, high_ticks, neg_lows, low_ticks = [], [], [], []
    for tick, value in enumerate(path):
        if not highs or value > highs[-1]:
            highs.append(value)
            high_ticks.append(tick)
        if not neg_lows or -value > neg_lows[-1]:
            neg_lows.append(-value)
            low_ticks.append(tick)
    return highs, high_ticks, neg_lows, low_ticks


def _indexed_fill(path, index, target, stop):
    highs, high_ticks, neg_lows, low_ticks = index
    hi, lo = bisect_left(highs, target), bisect_left(neg_lows, -stop)
    deadline = len(path) - 1
    # Match policy_outcomes: a nonpositive profit target is unsupported.
    target_tick = high_ticks[hi] if target > 0 and hi < len(highs) else deadline
    stop_tick = low_ticks[lo] if lo < len(neg_lows) else deadline
    return path[min(target_tick, stop_tick)]


def policy_bootstrap(tick_pnl_by_sid, sessions, seed):
    """Forecast completion B: session-block bootstrap of the EXIT-POLICY STAGE on already-priced scenario paths.
    Each replicate resamples independent sessions with replacement (all of a session's priced paths move together),
    re-fits the target/stop thresholds on the replicate's terminal values, re-runs the monitor rule
    (se.policy_outcomes) and takes the equal-session mean. LCB = one-sided 95% percentile of replicates.
    Scope (Codex review of 2c7cfce3): it does NOT refit the source-data model (M2/M2X draw construction), does NOT
    re-price or regenerate the scenario paths per replicate, and does NOT establish out-of-sample calibration.
    Assumptions: sessions are exchangeable blocks; the simulated paths (Brownian bridge, IV linear in variance time)
    are taken as given."""
    import random
    by = {}
    for sid, d in zip(tick_pnl_by_sid, sessions):
        by.setdefault(d, []).append(sid)
    labs = sorted(by)
    if len(labs) < 2:
        return {"method": BOOTSTRAP_METHOD, "status": "UNAVAILABLE_FEWER_THAN_2_SESSIONS", "lcb_rupees": None}
    rng = random.Random(int(se.hashlib.sha256(seed.encode()).hexdigest()[:16], 16))
    progress = _bud.poll_progress()
    if progress is not None:
        progress["bootstraps_started"] += 1
    indices = {sid: _policy_index(path) for sid, path in tick_pnl_by_sid.items()}
    reps = []
    for _ in range(BOOTSTRAP_REPLICATES):
        _bud.check("policy_bootstrap")
        draw = [rng.choice(labs) for _ in labs]
        sample, sess = [], []
        for i, d in enumerate(draw):
            for sid in by[d]:
                sample.append(sid)
                sess.append("%s#%d" % (d, i))
        st = se.stats([tick_pnl_by_sid[sid][-1] for sid in sample], sessions=sess)
        target, stop = st[POLICY["target_quantile"]], st[POLICY["stop_quantile"]]
        per = {}
        for sid, lab in zip(sample, sess):
            fill = _indexed_fill(tick_pnl_by_sid[sid], indices[sid], target, stop)
            per.setdefault(lab, []).append(fill)
        reps.append(math.fsum(math.fsum(v) / len(v) for v in per.values()) / len(per))
    reps.sort()
    return {"method": BOOTSTRAP_METHOD, "scope": BOOTSTRAP_SCOPE, "status": "OK", "replicates": BOOTSTRAP_REPLICATES, "n_sessions": len(labs),
            "lcb_rupees": reps[int(0.05 * BOOTSTRAP_REPLICATES)], "median_rupees": reps[BOOTSTRAP_REPLICATES // 2]}


def bootstrap_refusal(boot):
    if boot["status"] != "OK":
        return "BOOTSTRAP_" + boot["status"]
    return None if boot["lcb_rupees"] > 0 else "BOOTSTRAP_LCB_NOT_POSITIVE"


def gate(s, pol, *, crosses_close, worst, afford, budgets, open_worst_case_rupees, model_id):
    """Shared economic gates (selection AND Paper admission): LCB (L139, B7), VaR10 / stop / worst-case / portfolio
    budgets (L140), forecast-supported target/stop (B8), affordability (L136). s = terminal stats (threshold
    support); pol = path_policy(). Returns (metrics, refusals).

    The owner's fixed 1:2 reward-to-risk floor was removed (governing override 2026-12-06): a candidate is admitted
    on a strictly positive after-cost LCB after uncertainty, not on a reward ratio. `reward_to_risk` is reported as
    evidence only and never gates."""
    ps = pol["stats"]
    mult = POLICY["overnight_se_multiplier"] if crosses_close else 1.0
    R = []
    cal = se.uncertainty_calibration(model_id)                         # Codex R2: M1 proxy is not a calibrated bound
    if cal["status"] != "OK":
        lcb = None
        R.append("UNCERTAINTY_UNAVAILABLE:" + cal["status"])
    elif ps["uncertainty_status"] != "OK" or ps["se_session"] is None or ps["t_crit"] is None:
        lcb = None
        R.append("UNCERTAINTY_UNAVAILABLE:" + str(ps["uncertainty_status"]))
    else:
        lcb = ps["session_mean"] - ps["t_crit"] * ps["se_session"] * mult
    target, stop, rstop = pol["planned_target_rupees"], pol["planned_stop_rupees"], pol["realized_stop_rupees"]
    var10 = ps["p10_var10"]
    # A nonnegative sampled lower tail is not zero economic risk. For this
    # formerly undefined ranking case, use the explicit structural loss
    # bound. No return/risk threshold is added and negative-tail ranking is
    # unchanged. This conservative ranking extension needs new validation.
    denominator = (abs(var10) if _finite_number(var10) and var10 < 0 else
                   abs(worst) if _finite_number(worst) and worst < 0 else None)
    score = lcb / denominator if _finite_number(lcb) and denominator else None
    if score is not None and not _finite_number(score):
        score = None
    if _finite_number(lcb) and lcb > 0 and score is None:
        R.append("RANKING_SCORE_UNAVAILABLE")
    m = {"lcb_rupees": lcb, "uncertainty_calibration": cal, "var10_rupees": var10, "policy_mean_rupees": ps["mean"],
         "policy_session_mean_rupees": ps["session_mean"], "se_session_rupees": ps["se_session"], "t_crit": ps["t_crit"],
         "score": score,
         "planned_target_rupees": target, "planned_stop_rupees": stop, "realized_stop_rupees": rstop,
         "exit_counts": pol["exit_counts"], "worst_case_loss_rupees": worst,
         "affordability_capital_rupees": afford, "reward_to_risk": (target / abs(rstop) if rstop < 0 else None)}
    if _finite_number(var10) and var10 >= 0 and score is not None:
        m["score_basis"] = "LCB_OVER_STRUCTURAL_LOSS_BOUND_NONNEGATIVE_VAR10"
    n_sessions = ps["n_sessions"] or 0
    if s.get("effective_draws", s["n"]) + 1e-10 < POLICY["min_scenarios"] or n_sessions < POLICY["min_independent_sessions"] \
            or not (target > 0 and stop < 0):
        R.append("TARGET_STOP_UNSUPPORTED")
    else:
        if pol["exit_counts"]["EXIT_TARGET"] == 0:
            R.append("TARGET_UNREACHED_IN_FORECAST")
    if lcb is not None and not lcb > 0:
        R.append("LCB_NOT_POSITIVE")
    b, brefs = validate_budgets(budgets)
    R += brefs
    openr, orefs = validate_open_risk(open_worst_case_rupees)
    R += orefs
    if "max_loss_budget_rupees" in b:
        if var10 < -b["max_loss_budget_rupees"]:
            R.append("VAR10_BREACHES_MAX_LOSS_BUDGET")
        if rstop < -b["max_loss_budget_rupees"]:
            R.append("PLANNED_STOP_BREACHES_MAX_LOSS_BUDGET")
    if "max_worst_case_loss_rupees" in b and worst < -b["max_worst_case_loss_rupees"]:
        R.append("WORST_CASE_BREACHES_BUDGET")
    if "portfolio_max_loss_rupees" in b and openr is not None and (-worst + openr) > b["portfolio_max_loss_rupees"]:
        R.append("PORTFOLIO_LOSS_BUDGET_BREACH")
    avail = budgets.get("available_capital_rupees") if isinstance(budgets, dict) else None
    if _finite_number(avail) and afford is not None and afford > avail:
        R.append("AFFORDABILITY_EXCEEDS_CAPITAL")
    return m, R


def candidate_structures(states, k0_by_expiry, omitted=None, *, dynamic=False):
    """Bounded grid -> [{candidate_id, kind, legs:[{state, side}]}]. states keyed (expiry, strike, cp).
    Gemini B9: a structure whose leg/wing state is absent is appended to `omitted` (WING_STATE_MISSING) so the
    review shows which hedged structures could not be compared, instead of dropping them silently."""
    out = []
    for expiry, k0 in sorted(k0_by_expiry.items()):
        available = sorted({float(k) for e, k, cp in states if e == expiry})
        grid = available if dynamic else [k0 + d for d in STRIKE_OFFSETS]
        for k in grid:
            for cp in ("CE", "PE"):
                st = states.get((expiry, float(k), cp))
                if st is not None:
                    out.append({"candidate_id": "LONG_%s_%s_%d" % (cp, expiry, k), "kind": "LONG_" + cp,
                                "legs": [{"state": st, "side": "LONG"}]})
        for name, mk in SPREADS.items():
            for k in grid:
                widths = sorted({abs(other - k) for other in available if other != k}) if dynamic else SPREAD_WIDTHS
                for w in widths:
                    spec = mk(k, w)
                    legs = [states.get((expiry, float(s), cp)) for cp, s, _ in spec]
                    if not all(l is not None for l in legs) and omitted is not None:
                        omitted.append({"candidate_id": "%s_%s_%d_W%d" % (name, expiry, k, w), "kind": name,
                                        "reason": "WING_STATE_MISSING",
                                        "missing": ["%s_%d_%s" % (expiry, s_, cp) for (cp, s_, _), l in zip(spec, legs)
                                                    if l is None]})
                    if all(l is not None for l in legs):
                        out.append({"candidate_id": "%s_%s_%d_W%d" % (name, expiry, k, w), "kind": name, "width": w,
                                    "legs": [{"state": l, "side": sd} for l, (_, _, sd) in zip(legs, spec)]})
    return out


def _fill_evidence(legs, now_ms):
    """Gemini B4: side-specific entry evidence (LONG = BUY at ask with ask_qty, SHORT = SELL at bid with bid_qty) on a
    strictly two-sided, unlocked book within the L135 spread guard."""
    reasons = []
    for lg in legs:
        st = lg["state"]
        q = dict(st["quote"], snapshot=st.get("_snapshot"))
        f, why = ms.admission_fill(q, now_ms, st["lot"]["lot_size"], "BUY" if lg["side"] == "LONG" else "SELL",
                                   instrument_key=st["instrument_key"])
        why = why or ms.entry_book_refusal(f)
        if why:
            reasons.append("FILL_EVIDENCE_MISSING:%s:%s" % (st["instrument_key"], why))
    return reasons


def _margin(cand, margin_evidence, now_ms, units=None):
    if not any(lg["side"] == "SHORT" for lg in cand["legs"]):
        return 0.0, None                                   # no short leg: no margin; capital = debit + entry fee
    ev = (margin_evidence or {}).get(cand["candidate_id"]) if isinstance(margin_evidence, dict) else None
    if not isinstance(ev, dict) or ev.get("required_margin_rupees") is None or ev.get("as_of_ms") is None:
        return None, "MARGIN_EVIDENCE_MISSING"
    req, asof = ev["required_margin_rupees"], ev["as_of_ms"]
    if not _finite_number(req) or req < 0 or not isinstance(asof, int) or isinstance(asof, bool):
        return None, "MARGIN_EVIDENCE_INVALID"
    if not isinstance(ev.get("includes_debit"), bool):        # Gemini B8: the margin basis must be declared
        return None, "MARGIN_EVIDENCE_INVALID"
    if ev["as_of_ms"] > now_ms or now_ms - ev["as_of_ms"] > POLICY["margin_evidence_max_age_s"] * 1000:
        return None, "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL"
    from bnf_margin_identity_v1 import matches
    if not matches(ev, cand["legs"], units):
        return None, "MARGIN_EVIDENCE_IDENTITY_MISMATCH"
    return {"required_margin_rupees": float(req), "includes_debit": ev["includes_debit"]}, None


def affordability(net_debit_points, units, entry_fee, margin):
    """Capital needed: margin (declared to include the debit or not) + entry fee (+ debit when not included)."""
    if margin is None:
        return None
    if margin == 0.0:
        return max(0.0, net_debit_points) * units + entry_fee
    debit = 0.0 if margin["includes_debit"] else max(0.0, net_debit_points) * units
    return debit + entry_fee + margin["required_margin_rupees"]


def vertical_price_refusal(kind, width, net_debit_points):
    """Exact executable net debit/credit must match the named structure."""
    if kind not in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL"):
        return None
    if not _finite_number(width) or not _finite_number(net_debit_points):
        return "VERTICAL_PRICE_OUTSIDE_STRUCTURE"
    debit = kind in ("BULL_CALL", "BEAR_PUT")
    amount = net_debit_points if debit else -net_debit_points
    return None if 0 < amount < width else "VERTICAL_PRICE_OUTSIDE_STRUCTURE"


def _worst_case(cand, ev, fee_fn):
    """Structural loss bound in rupees (negative), including exit haircuts and a bounded exit fee."""
    units, legs = ev["units"], ev["legs"]
    hc = math.fsum((lg["ask"] - lg["bid"]) / 2.0 for lg in legs)
    d1 = fc._ist(ev["t1_ms"]).date().isoformat()
    if cand["kind"].startswith("LONG_"):
        exit_fee = fee_fn(0.05, 0., 1, units, d1)
        return -(units * legs[0]["entry_px"] + ev["entry_fee_rupees"] + exit_fee), "LONG_PREMIUM_PLUS_ENTRY_AND_EXIT_FEES"
    w = float(cand["width"])
    # Gemini B8: exit fees depend on leg premiums, not on the width; bound them by the larger of the width bound and
    # the maximum scenario/path exit premiums on each side.
    exit_fee = fee_fn(max(w + hc, ev.get("max_exit_sell_premium_points", 0.0)),
                      max(w + hc, ev.get("max_exit_buy_premium_points", 0.0)), len(legs), units, d1)
    # The structure determines the loss formula, NOT the observed net cash
    # sign. Invalid executable prices are explicitly refused by both callers.
    if cand["kind"] in ("BULL_CALL", "BEAR_PUT"):
        loss_pts = max(0.0, ev["net_debit_points"]) + hc
    else:
        loss_pts = max(0.0, w + ev["net_debit_points"]) + hc  # width - credit
    return -(units * loss_pts + ev["entry_fee_rupees"] + exit_fee), \
        "VERTICAL_WIDTH_BOUND_INCL_HAIRCUT_EXIT_FEE_ON_MAX(WIDTH,SCENARIO_LEG_PREMIUMS)"


# Direction the thesis is long: +1 profits when the forward rises, -1 when it falls. Credit verticals are directional
# too (a bull put spread is long the market), so every structure has a sign.
DIRECTION_SIGN = {"LONG_CE": 1, "LONG_PE": -1, "BULL_CALL": 1, "BEAR_PUT": -1, "BULL_PUT": 1, "BEAR_CALL": -1}


def _thesis(cand, ev, sset, pol, metrics):
    """Machine-readable entry thesis (Gemini design 1.3.4) plus executable stop/target prices.

    expected_* are the forecast means over the shared scenario draws; prob_target_first is the entry probability of
    reaching the target before the stop under the exact monitor rule, reused at monitor time as p_win(t0). stop_px /
    target_px are the net exit premium (points) at which close-now crosses each rupee threshold, DISPLAY ONLY and
    gross of the exit fee (the binding monitor check stays in rupees). entry_atm_iv is not yet available per contract
    (Gemini's atm_iv_state() is unbuilt), so it is reported absent with a reason rather than guessed."""
    f0 = None
    st0 = cand["legs"][0].get("state") if isinstance(cand["legs"][0], dict) else None
    if isinstance(st0, dict):
        f0 = (st0.get("forward") or {}).get("forward")
    draws = sset.get("scenarios") or []
    mean_r = math.fsum(d["r"] for d in draws) / len(draws) if draws else None
    mean_dv = math.fsum(d["div"] for d in draws) / len(draws) if draws else None
    counts = pol["exit_counts"]
    n = sum(counts.values()) or 1
    units, dpoints = ev["units"], ev["net_debit_points"]

    def _px(rupees):
        return None if units <= 0 else {"net_exit_premium_points": dpoints + rupees / units,
                                        "basis": "GROSS_OF_EXIT_FEE_DISPLAY_ONLY_BINDING_CHECK_IS_RUPEES"}

    return {
        "thesis": {
            "direction_sign": DIRECTION_SIGN.get(cand["kind"]),
            "expected_forward_move_pts": (f0 * (math.exp(mean_r) - 1.0) if (f0 and mean_r is not None) else None),
            "expected_iv_change_volpts": mean_dv,
            "initial_outlook_ms": sset["horizon"]["t1_ms"],
            "initial_lcb_rupees": metrics.get("lcb_rupees"),
            "initial_prob_profit": pol["stats"].get("prob_positive"),
            "initial_prob_target_first": pol.get("exit_probability", {}).get("EXIT_TARGET", counts["EXIT_TARGET"] / n),
            "initial_ev_rupees": metrics.get("policy_session_mean_rupees"),
            "entry_forward": f0,
            "entry_atm_iv": None,
            "entry_atm_iv_status": "ATM_IV_STATE_NOT_IMPLEMENTED",
        },
        "stop_px": _px(metrics["planned_stop_rupees"]),
        "target_px": _px(metrics["planned_target_rupees"]),
    }


def evaluate_candidate(cand, sset, *, fee_fn, budgets, margin_evidence=None, open_worst_case_rupees=0.0,
                       calendar=None):
    _bud.check("evaluate_candidate")
    rec = {"candidate_id": cand["candidate_id"], "kind": cand["kind"], "horizon_t1_ms": sset["horizon"]["t1_ms"],
           "horizon_t1_ist": sset["horizon"]["t1_ist"], "model_id": sset["model_id"],
           "scenario_set_id": sset["scenario_set_id"], "width": cand.get("width"),
           "n_independent_sessions": sset["n_independent_sessions"], "crosses_close": sset["crosses_close"],
           "refusals": [], "eligible": False}
    try:
        ev = se.evaluate_structure(cand["legs"], sset, fee_fn=fee_fn, calendar=calendar)
    except (fc.EvidenceError, ms.StateRefused) as e:
        rec["refusals"].append("NOT_EVALUABLE:" + str(e))
        return rec
    except (ValueError, TypeError, KeyError, ArithmeticError) as e:      # Gemini B1: isolate, never abort the grid
        rec["refusals"].append("CANDIDATE_EVAL_ERROR:" + type(e).__name__)
        return rec
    try:
        s, now = ev["stats"], ev["t0_ms"]
        rec.update(economics=ev, stats=s)
        if 'memory_candidate' in sset:
            rec['candidate_forecast'] = sset['memory_candidate']
            rec['candidate_seed'] = sset['path_seed_id']
        pol = path_policy(ev["tick_pnl_by_sid"], ev["scenario_sessions"], s, ev.get("scenario_weights"))
        rec["policy"] = {k: v for k, v in pol.items() if k != "outcome_by_sid"}
        worst, worst_basis = _worst_case(cand, ev, fee_fn)
        margin, mreason = _margin(cand, margin_evidence, now, ev["units"])
        afford = affordability(ev["net_debit_points"], ev["units"], ev["entry_fee_rupees"], margin)
        m, gref = gate(s, pol, crosses_close=sset["crosses_close"], worst=worst, afford=afford, budgets=budgets,
                       open_worst_case_rupees=open_worst_case_rupees, model_id=sset["model_id"])
        rec.update(m, worst_case_basis=worst_basis,
                   required_margin_rupees=(margin["required_margin_rupees"] if isinstance(margin, dict) else margin),
                   margin_includes_debit=margin.get("includes_debit") if isinstance(margin, dict) else None)
        rec.update(_thesis(cand, ev, sset, pol, m))
        R = rec["refusals"]
        R += _fill_evidence(cand["legs"], now)
        price_refusal = vertical_price_refusal(cand["kind"], cand.get("width"), ev["net_debit_points"])
        if price_refusal:
            R.append(price_refusal)
        if mreason:
            R.append(mreason)
        R += gref
    except (fc.EvidenceError, ms.StateRefused) as e:
        rec["refusals"].append("NOT_EVALUABLE:" + str(e))
    except (ValueError, TypeError, KeyError, ArithmeticError) as e:
        rec["refusals"].append("CANDIDATE_EVAL_ERROR:" + type(e).__name__)
    if not rec["refusals"]:                    # only candidates that pass every other gate (cost-bounded)
        ev = rec["economics"]
        boot = policy_bootstrap(ev["tick_pnl_by_sid"], ev["scenario_sessions"],
                                sset.get("path_seed_id",ev["scenario_set_id"]) + "|" + rec["candidate_id"])
        rec["bootstrap"] = boot
        why = bootstrap_refusal(boot)
        if why:
            rec["refusals"].append(why)
    rec["eligible"] = not rec["refusals"]
    if not rec["eligible"] and isinstance(rec.get("economics"), dict):
        # Memory bound: a refused candidate keeps its summary (stats, per-scenario terminal P&L, legs, forecast exit
        # prices) but not the per-tick path matrix (scenarios x ticks) that only an eligible candidate needs.
        rec["economics"] = {k: v for k, v in rec["economics"].items() if k != "tick_pnl_by_sid"}
    return rec


def expiry_eligibility(t0_ms, expiries, horizon_name, calendar=None):
    """Gemini B9: dynamic expiry eligibility from the calendar (fc.supported_horizons) for the scenario horizon; no
    DTE-minimum constant (Gemini's illustrative DTE values are deferred)."""
    out = {}
    for e in sorted(expiries):
        h = fc.supported_horizons(t0_ms, e, se._calendar(calendar), horizons=(horizon_name,))[horizon_name]
        out[e] = "OK" if h.get("status") == "OK" else "EXPIRY_NOT_ELIGIBLE:" + str(h.get("reason"))
    return out


def rank_eligible(rows, *, single_leg_first=False):
    """Rank the complete evaluated menu; preferences never bypass economic gates."""
    eligible = [row for row in rows if row.get("eligible") is True]
    if any(not _finite_number(row.get("score")) for row in eligible):
        raise ValueError("ELIGIBLE_SCORE_INVALID")
    eligible.sort(key=lambda row: (-row["score"], row["candidate_id"], row["horizon"]))
    if single_leg_first:
        singles = [row for row in eligible if row["kind"] in ("LONG_CE", "LONG_PE")]
        hedges = [row for row in eligible if row["kind"] not in ("LONG_CE", "LONG_PE")]
        return singles + hedges
    return eligible


def select(states, k0_by_expiry, scenario_sets, *, fee_fn, budgets, margin_evidence=None, open_worst_case_rupees=0.0,
           calendar=None, model_notes=None, dynamic=False):
    """scenario_sets: {horizon_name: scenario_set or {"status": "REFUSED"/"INSUFFICIENT_SUPPORT", "reason": ...}}.
    Returns the selection (ENTER best eligible, else WAIT) with every candidate's economics and refusals."""
    omitted = []
    cands = candidate_structures(states, k0_by_expiry, omitted, dynamic=dynamic)
    rows, horizon_refusals, eligibility = [], {}, {}
    for hname, sset in sorted(scenario_sets.items()):
        if not isinstance(sset, dict) or "scenario_set_id" not in sset:
            horizon_refusals[hname] = (sset or {}).get("reason", "NO_SCENARIO_SET")
            continue
        elig_e = expiry_eligibility(sset["cutoff_ms"], k0_by_expiry, sset["horizon_identity"]["name"], calendar)
        eligibility[hname] = elig_e
        progress = _bud.poll_progress()
        if progress is not None:
            began = time.monotonic()
            span = {"horizon": hname, "expiries": sorted(elig_e), "expected": len(cands), "completed": 0}
            progress["horizons"].append(span)
        for c in cands:
            exp = c["legs"][0]["state"].get("identity", {}).get("expiry") if isinstance(c["legs"][0]["state"], dict) else None
            exp = exp or c["candidate_id"].split("_")[2]
            if elig_e.get(exp, "OK") != "OK":
                r = {"candidate_id": c["candidate_id"], "kind": c["kind"], "width": c.get("width"),
                     "scenario_set_id": sset["scenario_set_id"], "refusals": [elig_e[exp]], "eligible": False}
            else:
                r = evaluate_candidate(c, sset, fee_fn=fee_fn, budgets=budgets, margin_evidence=margin_evidence,
                                       open_worst_case_rupees=open_worst_case_rupees, calendar=calendar)
            r["horizon"] = hname
            # Preserve identity even when horizon/price evaluation was refused.
            # No ranking or gate consumes this diagnostic field.
            r["candidate_legs"] = [{"instrument_key": leg["state"].get("instrument_key"),
                                    "side": leg["side"],
                                    "strike": leg["state"].get("identity", {}).get("strike"),
                                    "option_type": leg["state"].get("identity", {}).get("option_type")}
                                   for leg in c["legs"]]
            rows.append(r)
            if progress is not None:
                span["completed"] += 1
                span["through_last_ms"] = round((time.monotonic() - began) * 1000)
    elig = rank_eligible(rows)
    binding = {}
    for r in rows:
        for x in r["refusals"]:
            kx = x.split(":")[0] if x.startswith(("FILL_EVIDENCE_MISSING", "NOT_EVALUABLE", "CANDIDATE_EVAL_ERROR",
                                                  "EXPIRY_NOT_ELIGIBLE", "UNCERTAINTY_UNAVAILABLE")) else x
            binding[kx] = binding.get(kx, 0) + 1
    return {"version": VERSION, "authority": "RESEARCH_ONLY", "action": "ENTER" if elig else "WAIT",
            "chosen": elig[0] if elig else None, "n_candidates": len(rows), "n_eligible": len(elig),
            "binding_refusal_counts": dict(sorted(binding.items())), "horizon_refusals": horizon_refusals,
            "budgets": budgets_record(budgets), "policy": dict(POLICY), "model_notes": model_notes or {},
            "expiry_eligibility": eligibility, "omitted_structures": omitted, "candidates": rows}
