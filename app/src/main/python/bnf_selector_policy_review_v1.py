"""Versioned policy challenger on the exact same already-evaluated candidate rows.
Research only; does not grant entry, loosen a gate, change incumbent scores,
or write an artifact. Long CE/PE first; approved protected credit verticals
second; debit verticals remain offline comparators.
"""
import math

VERSION = "BNF_LONG_FIRST_STRUCTURAL_RISK_REVIEW_V1"
ALLOWED = ("LONG_CE", "LONG_PE", "BULL_PUT", "BEAR_CALL")
LONGS = ALLOWED[:2]

def finite(x):
    return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)

def stable_score(row):
    lcb = row.get("lcb_rupees")
    var10 = row.get("var10_rupees")
    worst = row.get("worst_case_loss_rupees")
    if not (finite(lcb) and lcb>0 and finite(var10) and finite(worst) and worst<0):
        return None
    # Use the existing all-in structural loss (including fees) as risk floor.
    # This is a deliberately conservative comparator, not an arbitrary capital
    # threshold. max is continuous through VaR10=0 and guards noisy tails.
    score = lcb / max(-worst, max(0.0,-var10))
    # Finite inputs can still overflow when the structural loss is tiny.
    # An unrepresentable score is not valid evidence for ranking a candidate.
    return score if math.isfinite(score) else None

def compare(rows, incumbent):
    ranked, excluded = [], {}
    for r in rows:
        if r.get("eligible") is not True:
            continue
        key=(r["candidate_id"],r["horizon"])
        if r.get("kind") not in ALLOWED:
            excluded[key]="NOT_IN_APPROVED_REVIEW_MENU"
            continue
        score=stable_score(r)
        if score is None:
            excluded[key]="RISK_SCORE_UNAVAILABLE"
            continue
        ranked.append((0 if r["kind"] in LONGS else 1,-score,key,r["kind"]))
    ranked.sort()
    chosen=ranked[0] if ranked else None
    def ref(row):
        return None if not row else {"candidate_id":row["candidate_id"],"horizon":row["horizon"],"kind":row["kind"],"score":row["score"]}
    return {"version":VERSION,"authority":"RESEARCH_ONLY_NOT_ADMISSION",
            "incumbent":ref(incumbent),"challenger":None if chosen is None else
                {"candidate_id":chosen[2][0],"horizon":chosen[2][1],"kind":chosen[3],"score":-chosen[1]},
            "eligible_review":len(ranked),"policy_excluded":len(excluded),
            "menu_excluded":sum(x=="NOT_IN_APPROVED_REVIEW_MENU" for x in excluded.values())}

