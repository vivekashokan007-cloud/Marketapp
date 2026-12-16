"""Read-only exact held-contract outlook on the existing Paper card.

Marginal leg bands cannot establish a spread's joint payoff. This component
never changes the plan, deadlines, stop/target, or actual protection actions.
"""
from bnf_rolling_projection_v1 import view


def held_view(files_dir,position,session,now_ms):
    if position.get("status")!="OPEN":
        return {"status":"NOT_OPEN"}
    outlook=view(files_dir,session,now_ms)
    if outlook.get("status")!="AVAILABLE":
        return {"status":outlook.get("status","MISSING"),"scope":"RESEARCH_ONLY"}
    if outlook["expiry"]!=position.get("expiry"):
        return {"status":"EXPIRY_NOT_COVERED","scope":"RESEARCH_ONLY"}
    legs=[]
    for leg in position.get("legs",[]):
        side=leg.get("option_type")
        if side not in ("CE","PE"):return {"status":"INVALID_HELD_IDENTITY"}
        column=1 if side=="CE" else 2
        offset=0 if side=="CE" else 3
        matches=[band[offset:offset+3] for pair,band in zip(outlook["pairs"],outlook["premium_quantiles"])
                 if pair[0]==leg.get("strike") and pair[column]==leg.get("instrument_key")]
        if len(matches)!=1:
            return {"status":"HELD_CONTRACT_NOT_COVERED","scope":"RESEARCH_ONLY"}
        legs.append({"instrument_key":leg["instrument_key"],"strike":leg["strike"],"option_type":side,
                     "side":leg.get("side"),"premium_quantiles":matches[0]})
    if len(legs) not in (1,2):return {"status":"INVALID_HELD_STRUCTURE"}
    return {"status":"AVAILABLE","scope":"RESEARCH_ONLY","target_ms":outlook["target_ms"],
            "issued_ms":outlook["issued_ms"],"sha256":outlook["sha256"],"legs":legs,
            "remaining_clocks":outlook["remaining_clocks"],"last_target_ms":outlook["last_target_ms"],
            "position_value_status":"MARGINAL_LEG_OUTLOOK_ONLY" if len(legs)==1 else "JOINT_SPREAD_VALUE_NOT_INFERRED",
            "action_authority":"NONE"}
