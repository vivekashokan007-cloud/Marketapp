"""Separate, sampled counterfactual for an admitted plan's immutable original endpoint.

Never writes a ledger or substitutes counterfactual P&L for the recorded close.
Only exact-contract V3 books and the effective admitted quantities/costs qualify.
"""
import math

import bnf_decision_plan_v1 as plans
import bnf_market_state_v1 as market
import ev_v12_calendar
import ev_v12_fees


def replay(plan, captures, as_of_ms, calendar=None):
    plan = plans.verify_plan(plan)
    ec = plans._ec(plan)
    start = plan["admission"]["admitted_ms"]
    end = ec["initial_outlook_ms"]
    cap = min(as_of_ms, end)
    keys = {leg["instrument_key"] for leg in ec["legs"]}
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    times = set()
    selected = []
    for c in market.causal(captures,cap,"/v3/market-quote/quotes"):
        rows = [r for r in (c.get("body") or {}).get("data",{}).values()
                if isinstance(r,dict) and r.get("instrument_token") in keys]
        if not rows:
            continue
        selected.append(c)
        for r in rows:
            gen = market._pbs.parse_generation_ts(r.get("timestamp"))
            if gen is not None:
                t = max(c["receipt_ms"], math.ceil(gen.timestamp()*1000))
                if start < t <= cap:
                    times.add(t)
    if cap == end:
        times.add(end)
    observations, gaps = [], []
    for t in sorted(times):
        quotes = plans._exec_quotes_from_captures(selected,keys,t,calendar)
        # No tolerance permits a source timestamp after the historical evaluation clock.
        quotes = {k:q for k,q in quotes.items()
                  if (market._pbs.parse_generation_ts(q["snapshot"]["generation_ts_raw"]) is not None
                      and market._pbs.parse_generation_ts(q["snapshot"]["generation_ts_raw"]).timestamp()*1000 <= t)}
        fills, why = plans._fills(ec,quotes,t,plans.EXIT_ORDER_SIDE)
        if why:
            gaps.append({"evaluated_ms":t,"reason":why})
            continue
        result = plans._close_now(ec,fills,t,ev_v12_fees.one_side_fee)
        result.update(evaluated_ms=t, clock_basis="CAUSAL_CAPTURE_AND_FEED", barrier=None)
        if result["net_rupees"] <= ec["planned_stop_rupees"]:
            result["barrier"] = "EXIT_STOP"
        elif result["net_rupees"] >= ec["planned_target_rupees"]:
            result["barrier"] = "EXIT_TARGET"
        observations.append(result)
    first = next((r for r in observations if r["barrier"]),None)
    endpoint = next((r for r in observations if r["evaluated_ms"] == end),None)
    spacings = [b-a for a,b in zip([start]+[r["evaluated_ms"] for r in observations],
                                   [r["evaluated_ms"] for r in observations]+[cap])]
    close = plan.get("close") or {}
    actual = ({k:close.get(k) for k in ("closed_ms","trigger","net_rupees","exit_fee_rupees","exit_prices")}
              if isinstance(close.get("closed_ms"),int) and close["closed_ms"]<=as_of_ms else None)
    return {"plan_id":plan["plan_id"],"basis":"SAMPLED_COUNTERFACTUAL_NOT_REALIZED_PNL",
            "admitted_ms":start,"original_outlook_ms":end,"as_of_ms":as_of_ms,
            "status":("NOT_MATURED" if as_of_ms<end else "ENDPOINT_BOOK_AVAILABLE" if endpoint else "ENDPOINT_BOOK_UNAVAILABLE"),
            "actual_close":actual,"sampled_first_barrier":first,"original_endpoint":endpoint,
            "sampled_policy_outcome":first or endpoint,"observations":observations,
            "unavailable_samples":gaps,"max_observation_gap_ms":max(spacings,default=0),
            "barrier_order":"UNOBSERVABLE_BETWEEN_SAMPLES"}
