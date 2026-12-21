"""Paper-only experimental recommendation authority.

No forecasting, eligibility, execution, or continuation gate lives here.
The incumbent is a counterfactual rank on the very same evaluated rows.

V2 (owner decision, 20 Dec 2026): long CE/PE first; then every fully
protected vertical (credit BULL_PUT/BEAR_CALL and debit BULL_CALL/BEAR_PUT)
ranked together by the same structural-risk score. The frozen research review
(bnf_selector_policy_review_v1, credit verticals only) is NOT modified; it is
still computed as research evidence but no longer chooses the live Paper trade.
"""
import bnf_selector_policy_review_v1 as review

VERSION = "BNF_EXPERIMENTAL_PAPER_LONG_FIRST_V2"
MENU_VERSION = "BNF_EXPERIMENTAL_PAPER_MENU_V2_LONG_FIRST_ALL_PROTECTED_VERTICALS"
QUALIFICATION = "EXPERIMENTAL_NOT_ECONOMICALLY_QUALIFIED"
MENU_REFUSAL = "EXPERIMENTAL_PAPER_MENU_EXCLUDED"
RISK_REFUSAL = "EXPERIMENTAL_PAPER_RISK_SCORE_UNAVAILABLE"
LONGS = ("LONG_CE", "LONG_PE")
VERTICALS = ("BULL_PUT", "BEAR_CALL", "BULL_CALL", "BEAR_PUT")
MENU = LONGS + VERTICALS


def provenance():
    return {"authority": VERSION, "qualification": QUALIFICATION,
            "menu_version": MENU_VERSION, "menu": list(MENU),
            "score": "LCB / max(all-in structural loss, adverse VaR10) via " + review.VERSION + ".stable_score",
            "frozen_review_version": review.VERSION,
            "forecast_change": "NONE_EXISTING_VALIDATED_ARTIFACTS",
            "incumbent_scope": "SILENT_COMPARISON_ONLY"}


def compare(rows, incumbent):
    """Same shape and ordering rule as the frozen review, with the V2 menu.
    Only eligible rows are ranked; longs first, then all protected verticals,
    each stage by descending structural score, then (candidate_id, horizon)."""
    ranked, excluded = [], {}
    for r in rows:
        if r.get("eligible") is not True:
            continue
        key = (r["candidate_id"], r["horizon"])
        if r.get("kind") not in MENU:
            excluded[key] = "NOT_IN_EXPERIMENTAL_PAPER_MENU"
            continue
        score = review.stable_score(r)
        if score is None:
            excluded[key] = "RISK_SCORE_UNAVAILABLE"
            continue
        ranked.append((0 if r["kind"] in LONGS else 1, -score, key, r["kind"]))
    ranked.sort()
    chosen = ranked[0] if ranked else None

    def ref(row):
        return None if not row else {"candidate_id": row["candidate_id"], "horizon": row["horizon"],
                                     "kind": row["kind"], "score": row["score"]}
    return {"version": MENU_VERSION, "authority": "EXPERIMENTAL_PAPER_ONLY",
            "incumbent": ref(incumbent),
            "challenger": None if chosen is None else
                {"candidate_id": chosen[2][0], "horizon": chosen[2][1], "kind": chosen[3], "score": -chosen[1]},
            "eligible_review": len(ranked), "policy_excluded": len(excluded),
            "menu_excluded": sum(x == "NOT_IN_EXPERIMENTAL_PAPER_MENU" for x in excluded.values())}


def select(rows, comparison):
    """Resolve the exact experimental winner, without a second ranking or fallback."""
    ref = comparison["challenger"]
    if ref is None:
        return None
    matches = [r for r in rows if (r["candidate_id"], r["horizon"], r["kind"]) ==
               (ref["candidate_id"], ref["horizon"], ref["kind"])]
    if (len(matches) != 1 or matches[0].get("eligible") is not True
            or matches[0]["kind"] not in MENU
            or review.stable_score(matches[0]) != ref["score"]):
        raise ValueError("EXPERIMENTAL_PAPER_SELECTION_INCONSISTENT")
    return matches[0]


def comparison_evidence(selection, states, cutoff_ms):
    """Bounded exact selection evidence, never a live decision or a fill."""
    from bnf_poll_evidence_v1 import freeze_candidate
    frozen = selection["policy_review"]
    active = selection["experimental_review"]
    rows = selection["candidates"]
    def arm(ref):
        if ref is None:
            return {"action": "WAIT", "outcome": "NOT_EVALUATED"}
        matches = [r for r in rows if (r["candidate_id"], r["horizon"], r["kind"]) ==
                   (ref["candidate_id"], ref["horizon"], ref["kind"])]
        if len(matches) != 1 or matches[0].get("eligible") is not True:
            raise ValueError("EXPERIMENTAL_PAPER_COMPARISON_INCONSISTENT")
        return {"action": "ENTER", "rank_score": ref["score"],
                "candidate": freeze_candidate(matches[0], states),
                "outcome": "NOT_EVALUATED"}
    fr = frozen["challenger"]
    return {"version": VERSION, "qualification": QUALIFICATION,
            "cutoff_ms": cutoff_ms, "status": "SAME_EVALUATED_MENU",
            "scope": "PRE_ADMISSION_COUNTERFACTUAL_NOT_FILLS_OR_PNL",
            "candidate_count": selection["n_candidates"],
            "eligible_count": selection["n_eligible"],
            "active_eligible_count": active["eligible_review"],
            "incumbent": arm(frozen["incumbent"]),
            "experimental": arm(active["challenger"]),
            # Reference only (no economics copy): the frozen credit-only review pick.
            "frozen_review_choice": None if fr is None else {k: fr[k] for k in ("candidate_id", "horizon", "kind", "score")}}
