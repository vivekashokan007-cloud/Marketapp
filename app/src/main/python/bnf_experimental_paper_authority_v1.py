"""Paper-only activation of the frozen structural-risk selection review.

No forecasting, eligibility, execution, or continuation gate lives here.
The incumbent is a counterfactual rank on the very same evaluated rows.
"""
import bnf_selector_policy_review_v1 as review

VERSION = "BNF_EXPERIMENTAL_PAPER_LONG_FIRST_V1"
QUALIFICATION = "EXPERIMENTAL_NOT_ECONOMICALLY_QUALIFIED"
MENU_REFUSAL = "EXPERIMENTAL_PAPER_MENU_EXCLUDED"
RISK_REFUSAL = "EXPERIMENTAL_PAPER_RISK_SCORE_UNAVAILABLE"


def provenance():
    return {"authority": VERSION, "qualification": QUALIFICATION,
            "review_version": review.VERSION,
            "forecast_change": "NONE_EXISTING_VALIDATED_ARTIFACTS",
            "incumbent_scope": "SILENT_COMPARISON_ONLY"}


def select(rows, comparison):
    """Resolve the exact frozen review winner, without a second ranking or fallback."""
    ref = comparison["challenger"]
    if ref is None:
        return None
    matches = [r for r in rows if (r["candidate_id"], r["horizon"], r["kind"]) ==
               (ref["candidate_id"], ref["horizon"], ref["kind"])]
    if (len(matches) != 1 or matches[0].get("eligible") is not True
            or matches[0]["kind"] not in review.ALLOWED
            or review.stable_score(matches[0]) != ref["score"]):
        raise ValueError("EXPERIMENTAL_PAPER_SELECTION_INCONSISTENT")
    return matches[0]


def comparison_evidence(selection, states, cutoff_ms):
    """Bounded exact selection evidence, never a live decision or a fill."""
    from bnf_poll_evidence_v1 import freeze_candidate
    comparison = selection["policy_review"]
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
    return {"version": VERSION, "qualification": QUALIFICATION,
            "cutoff_ms": cutoff_ms, "status": "SAME_EVALUATED_MENU",
            "scope": "PRE_ADMISSION_COUNTERFACTUAL_NOT_FILLS_OR_PNL",
            "candidate_count": selection["n_candidates"],
            "eligible_count": selection["n_eligible"],
            "active_eligible_count": comparison["eligible_review"],
            "incumbent": arm(comparison["incumbent"]),
            "experimental": arm(comparison["challenger"])}
