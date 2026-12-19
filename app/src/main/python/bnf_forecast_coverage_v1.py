"""Count actual successful repricings, unique scenario sets and contracts;
explicit expiry/horizon refusal reasons. Counts are descriptive, not sample sizes."""
from collections import Counter

VERSION = "bnf_forecast_coverage_v1"

def summarize(projections, selection=None, state_coverage=None):
    sets, contracts, buckets = set(), set(), Counter()
    for row in projections:
        e,h=row.get("expiry"),row.get("horizon")
        if isinstance(e,str) and isinstance(h,str):
            buckets[e,h]+=1
        sid=row.get("scenario_set_id")
        if isinstance(sid,str) and sid:
            sets.add(sid)
        for leg in row.get("forecast_exit_legs",[]):
            token=leg.get("instrument_key")
            if isinstance(token,str) and token and isinstance(e,str):
                contracts.add((e,token))
    refusals={}
    for e,rs in (selection or {}).get("horizon_refusals",{}).items():
        if not isinstance(rs,dict):
            continue
        for h,v in rs.items():
            if (e,h) in buckets:
                continue
            reason=v.get("reason") if isinstance(v,dict) else str(v)
            refusals.setdefault(e,{})[h]=reason or "HORIZON_UNAVAILABLE"
    return {"version":VERSION,"candidate_horizon_repricings":len(projections),
            "distinct_scenario_sets":len(sets),"distinct_expiry_horizons":len(buckets),
            "distinct_contracts":len(contracts),"refused_expiry_horizons":refusals,
            "expiry_state_coverage":state_coverage or {}}
