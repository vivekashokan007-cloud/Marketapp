"""Bank Nifty premium projection and joint contract/holding-period selection.

The caller supplies validated current states and causal, sealed forecast artifacts.
Model fitting belongs off the phone. This entry point neither fetches history nor
opens positions. One result covers all supplied expiries, holding periods and structures.
"""
from __future__ import annotations

import math

import bnf_action_selector_v1 as selector
import bnf_decision_plan_v1 as plans
import bnf_market_state_v1 as market
import bnf_premium_forecaster_v1 as forecast
import bnf_scenario_engine_v1 as scenarios

VERSION = "bnf_projection_v1"


def holding_opportunities(states, *, cutoff_ms, calendar):
    """List every pre-expiry session horizon for each supplied expiry."""
    expiries = sorted({state["identity"]["expiry"] for state in states.values()})
    return {expiry: forecast.projection_horizons(cutoff_ms, expiry, calendar) for expiry in expiries}


def fit_projection_artifacts(observations, *, cutoff_ms, expiries, calendar, evidence_time_basis, overnight_shares=None):
    """Offline model-building API, using direct paired changes at each holding period.

    Availability is causal. Separate horizons require their own matured labels and
    overnight variance estimate. Short-window draws are never stretched to month-end.
    Returns sealed artifacts or explicit insufficient-evidence results.
    """
    prior = [o for o in observations if isinstance(o.get("t_ms"), int)
             and not isinstance(o["t_ms"], bool) and o["t_ms"] < cutoff_ms]
    session = market.ms_to_ist(cutoff_ms).date().isoformat()
    artifacts = {}
    pairs_by_horizon = {}
    for expiry in sorted(set(expiries)):
        artifacts[expiry] = {}
        horizons = forecast.projection_horizons(cutoff_ms, expiry, calendar)
        for name, horizon in horizons.items():
            if horizon["status"] != "OK":
                artifacts[expiry][name] = horizon
                continue
            if name not in pairs_by_horizon:
                pairs_by_horizon[name] = scenarios.m2_pairs_from_observations(
                    prior, horizon_name=name, calendar=calendar)
            share = (overnight_shares or {}).get(name)
            artifacts[expiry][name] = scenarios.fit_m2_cross_expiry(
                pairs_by_horizon[name], cutoff_ms=cutoff_ms, session_date=session,
                horizon_name=name, expiry=expiry, expiry_regime="MONTHLY", calendar=calendar,
                overnight_variance_share=share,
                evidence_time_basis=evidence_time_basis)
    return artifacts


RESEARCH_CLOCK_BASES = ("DEVICE_POLL_CLOCK_RESEARCH_PROXY", "POLL_SLOT")


def is_research_clock(artifact):
    """True when the artifact's evidence clock is the device poll clock (a research proxy), not exact HTTP-receipt time."""
    return isinstance(artifact, dict) and artifact.get("evidence_time_basis") in RESEARCH_CLOCK_BASES


def project(states, artifacts, *, cutoff_ms, calendar, fee_fn, budgets=None,
            margin_evidence=None, open_worst_case_rupees=None,
            allow_research_clock_forecast_artifacts=False, memory=None, paper_experimental=False):
    """Price CE, PE and fully hedged verticals under shared paths for every holding period.

    This API is the common foreground/background coordinator boundary. Research
    authority is carried to the decision. Actual position admission is a separate
    lifecycle operation. Missing owner budgets remain explicit.
    """
    if paper_experimental and memory is not None:
        raise ValueError("EXPERIMENTAL_PAPER_AND_MEMORY_RESEARCH_MUTUALLY_EXCLUSIVE")
    if not states:
        raise forecast.EvidenceError("CURRENT_CONTRACT_STATES_MISSING")
    if any(state.get("cutoff_ms") != cutoff_ms for state in states.values()):
        raise forecast.EvidenceError("PROJECTION_CUTOFF_MISMATCH")
    if memory is not None:
        import bnf_memory_candidate_v1 as candidate
        states = {key: state for key,state in states.items() if candidate.exact_clocks(state,cutoff_ms)}
    opportunities = holding_opportunities(states, cutoff_ms=cutoff_ms, calendar=calendar)
    rows, omissions, refusals, eligibility = [], [], {}, {}
    for expiry, horizons in opportunities.items():
        subset = {key: state for key, state in states.items() if key[0] == expiry}
        forward = next(iter(subset.values()))["forward"]["forward"]
        anchor = min((key[1] for key in subset), key=lambda strike: (abs(strike - forward), strike))
        ssets = {}
        for name, horizon in horizons.items():
            artifact = artifacts.get(expiry, {}).get(name)
            if horizon["status"] != "OK":
                ssets[name] = horizon
            elif not artifact or artifact.get("status") != "OK":
                ssets[name] = {"status": "REFUSED", "reason": "FORECAST_ARTIFACT_UNAVAILABLE:" + name}
            elif is_research_clock(artifact) and not allow_research_clock_forecast_artifacts:
                # Enforced, not just labelled: without the owner's authorization a device-poll-clock (research proxy) forecast
                # cannot drive a recommendation. Nothing else about the path changes.
                ssets[name] = {"status": "REFUSED", "reason": "FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED:" + name}
            else:
                try:
                    ssets[name] = scenarios.scenario_set(
                        artifact, cutoff_ms=cutoff_ms, horizon=dict(horizon, name=name), calendar=calendar)
                    if memory is not None:
                        ssets[name] = candidate.condition(ssets[name],memory.get(expiry))
                except forecast.EvidenceError as error:
                    ssets[name] = {"status": "REFUSED", "reason": str(error)}
        selected = selector.select(
            subset, {expiry: anchor}, ssets, fee_fn=fee_fn,
            budgets=selector.unset_budgets() if budgets is None else budgets,
            margin_evidence=margin_evidence, open_worst_case_rupees=open_worst_case_rupees,
            calendar=calendar, dynamic=True)
        rows.extend(selected["candidates"])
        omissions.extend(selected["omitted_structures"])
        refusals[expiry] = selected["horizon_refusals"]
        eligibility[expiry] = selected["expiry_eligibility"]
    # Frozen control keeps score-only order; the isolated memory challenger
    # applies the owner's single-leg preference across every horizon/expiry.
    eligible = selector.rank_eligible(rows, single_leg_first=memory is not None)
    chosen = eligible[0] if eligible else None
    binding = {}
    exclusive = {}
    for row in rows:
        reasons = set(row["refusals"])
        for reason in reasons:
            exclusive.setdefault(reason, 0)
            binding[reason] = binding.get(reason, 0) + 1
        if len(reasons) == 1:
            reason = next(iter(reasons))
            exclusive[reason] = exclusive.get(reason, 0) + 1
    from bnf_selector_policy_review_v1 import compare as review_selection
    policy_review = review_selection(rows, chosen)
    experimental_review = None
    if paper_experimental:
        import bnf_experimental_paper_authority_v1 as experimental
        experimental_review = experimental.compare(rows, chosen)
        chosen = experimental.select(rows, experimental_review)
        if chosen is None and eligible:
            if experimental_review["menu_excluded"]:
                binding[experimental.MENU_REFUSAL] = experimental_review["menu_excluded"]
            unscored = experimental_review["policy_excluded"] - experimental_review["menu_excluded"]
            if unscored:
                binding[experimental.RISK_REFUSAL] = unscored
    selection = {"version": VERSION, "authority": "RESEARCH_ONLY",
                 "action": "ENTER" if chosen else "WAIT", "chosen": chosen,
                 "n_candidates": len(rows), "n_eligible": len(eligible), "candidates": rows,
                 "binding_refusal_counts": binding, "exclusive_refusal_counts": exclusive, "horizon_refusals": refusals,
                 "policy_review": policy_review,
                 "omitted_structures": omissions, "expiry_eligibility": eligibility,
                 "policy": dict(selector.POLICY), "budgets": selector.budgets_record(
                     selector.unset_budgets() if budgets is None else budgets),
                 "model_notes": {"holding_horizon": "DIRECT_FORECAST_PER_SESSION_DURATION",
                                 "strike_width_source": "AVAILABLE_VALIDATED_CONTRACTS",
                                 "forecast_model": "M2X_UNCONDITIONAL_DIRECT_MULTI_HORIZON",
                                 "vol_scaling": ("NOT_APPLIED_IN_RECOMMENDATION_PATH: the entry-IV-scaled variant "
                                                 "(M2X_VOL_SCALED_v1) narrowed intervals and under-covered out of "
                                                 "sample, so per the 2026-12-06 governing override it is kept out "
                                                 "of the recommendation path and used only as a research comparator"),
                                 "paths_are_observed": ("DIRECT_SAME_CONTRACT_MULTI_HORIZON_PAIRS_ONLY; horizons "
                                                        "without M2_MIN support are reported, never interpolated or "
                                                        "chained from shorter horizons"),
                                 # Owner authorization 2026-12-06: a research-clock forecast MAY drive the
                                 # recommendation. It is recorded here for the Trade card and the review; it does
                                 # NOT relax admission, which still requires a fresh exact-contract V3 snapshot.
                                 "forecast_clock_authorization": (
                                     "RESEARCH_CLOCK_FORECAST_PERMITTED_EXECUTION_STILL_REQUIRES_BROKER_SNAPSHOT_V3"
                                     if allow_research_clock_forecast_artifacts
                                     else "RESEARCH_CLOCK_FORECAST_NOT_AUTHORIZED")}}
    if paper_experimental:
        selection["version"] = experimental.VERSION
        selection["experimental_review"] = experimental_review
        selection["model_notes"]["recommendation_policy"] = experimental.provenance()
    if memory is not None:
        selection['model_notes'].update(candidate_version=candidate.VERSION, memory_by_expiry=memory,
            selection_order='ELIGIBLE_LONG_FIRST_THEN_ELIGIBLE_HEDGE',
            uncertainty_scope='EXPERIMENTAL_SESSION_CLUSTER_PROXY_REQUIRES_PHASE4',
            forecast_model=candidate.VERSION)
        if not states:
            selection['binding_refusal_counts']['NO_STRICTLY_CAUSAL_MATCHED_FUTURES_STATE']=1
    return {"version": VERSION, "holding_opportunities": opportunities,
            "premium_projections": [_premium_projection(row) for row in rows if row.get("economics")],
            "selection": selection,
            "decision": plans.build_decision(selection, cutoff_ms=cutoff_ms,
                                              session_date=market.ms_to_ist(cutoff_ms).date().isoformat())}


def _premium_projection(row):
    economics = row["economics"]
    values = sorted(economics["pnl_by_sid"].values())
    quantile = lambda fraction: values[round((len(values) - 1) * fraction)]
    return {"candidate_id": row["candidate_id"], "structure": row["kind"], "horizon": row["horizon"],
            "expiry": economics["expiry"], "exit_ms": economics["t1_ms"],
            "scenario_set_id": economics.get("scenario_set_id"),
            "entry_net_premium_points": economics["net_debit_points"],
            "entry_fee_rupees": economics["entry_fee_rupees"],
            "forecast_exit_legs": economics["forecast_exit_legs"],
            "net_return_mean_rupees": math.fsum(values) / len(values),
            "net_return_p10_rupees": quantile(.1), "net_return_p50_rupees": quantile(.5),
            "net_return_p90_rupees": quantile(.9),
            "probability_positive_after_costs": sum(value > 0 for value in values) / len(values),
            "managed_exit_lcb_rupees": row.get("lcb_rupees"),
            "managed_policy": {"basis": "MANAGED_STOP_TARGET_POLICY_NET_RUPEES_AFTER_COSTS",
                               "mean_rupees": row.get("policy_mean_rupees"),
                               "session_mean_rupees": row.get("policy_session_mean_rupees"),
                               "p10_rupees": row.get("var10_rupees"), "lcb_rupees": row.get("lcb_rupees"),
                               "target_rupees": row.get("planned_target_rupees"), "stop_rupees": row.get("planned_stop_rupees"),
                               "exit_counts": row.get("exit_counts"),
                               "prob_target_first": (row.get("thesis") or {}).get("initial_prob_target_first"),
                               "n_independent_sessions": row.get("n_independent_sessions")},
            "eligible": row["eligible"], "reasons": row["refusals"]}


def project_json(request_json):
    """JSON entry point for the existing native/PWA bridge or offline model service.

    The request supplies states produced by bnf_market_state_v1 and sealed artifacts.
    Calendar and dated fee authority are shared with the current application.
    """
    import json
    import ev_v12_calendar
    import ev_v12_fees

    request = json.loads(request_json)
    cutoff = request.get("cutoff_ms")
    if not scenarios._int_ms(cutoff):
        raise forecast.EvidenceError("PROJECTION_CUTOFF_INVALID")
    states = {}
    for state in request.get("states", []):
        identity = state["identity"]
        key = (identity["expiry"], float(identity["strike"]), identity["option_type"])
        if key in states:
            raise forecast.EvidenceError("DUPLICATE_CONTRACT_STATE")
        states[key] = state
    result = project(states, request.get("artifacts", {}), cutoff_ms=cutoff,
                     calendar=ev_v12_calendar.DEFAULT_CALENDAR, fee_fn=ev_v12_fees.one_side_fee,
                     budgets=request.get("budgets"), margin_evidence=request.get("margin_evidence"),
                     open_worst_case_rupees=request.get("open_worst_case_rupees"),
                     allow_research_clock_forecast_artifacts=bool(
                         request.get("allow_research_clock_forecast_artifacts", False)))
    return scenarios.strict_dumps(result)
