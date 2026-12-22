"""Observational summary of every evaluated candidate; never admission authority."""
import math
from collections import Counter


_PARAMETERIZED_REFUSAL_PREFIXES = (
    "FILL_EVIDENCE_MISSING",
    "NOT_EVALUABLE",
    "CANDIDATE_EVAL_ERROR",
    "EXPIRY_NOT_ELIGIBLE",
    "UNCERTAINTY_UNAVAILABLE",
)


def _normalize_refusal(code):
    if isinstance(code, str) and code.startswith(_PARAMETERIZED_REFUSAL_PREFIXES) and ":" in code:
        return code.split(":", 1)[0]
    return code


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def summarize(selection):
    rows = selection.get("candidates", [])
    expected = selection.get("n_candidates")
    partitions = Counter()
    refusals = Counter()
    raw_refusals = Counter()
    only_refusals = Counter()
    intersections = Counter()
    groups = {}
    sessions = Counter()
    examples = {}
    for row in rows:
        mean, lcb = row.get("policy_session_mean_rupees"), row.get("lcb_rupees")
        if not _finite(mean):
            category = "EXPECTED_RETURN_UNAVAILABLE"
        elif mean <= 0:
            category = "EXPECTED_RETURN_NONPOSITIVE"
        elif not _finite(lcb):
            category = "UNCERTAINTY_BOUND_UNAVAILABLE"
        elif lcb <= 0:
            category = "POSITIVE_RETURN_ABSORBED_BY_UNCERTAINTY"
        else:
            category = "POSITIVE_LOWER_BOUND"
        partitions[category] += 1
        raw_reasons = set(row.get("refusals") or [])
        raw_refusals.update(raw_reasons)
        reasons = {_normalize_refusal(r) for r in raw_reasons}
        refusals.update(reasons)
        if len(reasons) == 1:
            only_refusals.update(reasons)
        other = reasons - {"LCB_NOT_POSITIVE"}
        if other:
            intersections[category] += 1
        # Fixed selector kinds and horizons only; no paths, raw captures or secrets.
        group = str(row.get("kind")) + "/" + str(row.get("horizon"))
        groups.setdefault(group, Counter())[category] += 1
        n = row.get("n_independent_sessions")
        sessions[str(n) if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else "UNAVAILABLE"] += 1
        # One closest-to-passing row per economic partition. This is an example,
        # not the basis of the counts, which always traverse the entire menu.
        if _finite(lcb) and (category not in examples or lcb > examples[category]["lcb_rupees"]):
            deduction = mean - lcb if _finite(mean) else None
            examples[category] = {k: row.get(k) for k in ("candidate_id", "kind", "horizon",
                "n_independent_sessions", "crosses_close", "policy_session_mean_rupees", "lcb_rupees",
                "se_session_rupees", "t_crit")}
            boot = row.get("bootstrap") or {}
            examples[category]["bootstrap"] = {k: boot.get(k) for k in ("status", "lcb_rupees", "n_sessions", "replicates")}
            examples[category].update(uncertainty_deduction_rupees=deduction, refusals=sorted(raw_reasons))
    return {"version": "bnf_wait_diagnostics_v1", "authority": "NONE_DIAGNOSTIC_ONLY",
        "scope": "EVALUATED_MENU_ONLY_PRESTATE_AND_HORIZON_REFUSALS_REPORTED_SEPARATELY",
        "status": "COMPLETE" if isinstance(expected, int) and not isinstance(expected, bool) and expected == len(rows) else "COUNT_MISMATCH",
        "expected_candidates": expected, "accounted_candidates": len(rows),
        "eligible_candidates": sum(r.get("eligible") is True for r in rows),
        "economic_partitions": dict(partitions), "refusal_counts_overlap": dict(sorted(refusals.items())),
        "raw_refusal_counts_overlap": dict(sorted(raw_refusals.items())),
        "exclusive_refusal_counts": dict(sorted(only_refusals.items())),
        "partitions_with_other_refusals": dict(intersections),
        "by_kind_horizon": {k: dict(v) for k, v in sorted(groups.items())},
        "source_session_count_histogram": dict(sorted(sessions.items())),
        "closest_lower_bound_examples": examples}
