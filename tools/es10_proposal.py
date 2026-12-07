"""ES10 -- PROPOSAL, DISPLAY-ONLY PROTOTYPE (review 2026-12-07 item 6). Not imported by the app, not a gate, not a ranking input.

ES10 = the signed average NET rupee P&L in the worst 10% of the joint, fee-adjusted scenario set (a negative number is a loss), with
FRACTIONAL boundary weighting so it is continuous in the sample (no jump when one scenario crosses the 10% line), plus the number of
distinct SESSIONS that make up that tail (a tail built from one session is a single-episode statement, however large the set).
It sits beside, never in place of, the operative values: VaR10 (`p10_var10`, a quantile) and the session-block bootstrap LCB
(`policy_bootstrap`, which can refuse admission)."""
import math


def es_tail(values, sessions=None, q=0.10):
    """-> {"es": mean of the worst q fraction (fractional weight on the boundary scenario), "var": the q-quantile used by the app,
    "tail_weight_scenarios": q*n, "tail_sessions": distinct sessions with positive weight in the tail, "n": n}."""
    if not isinstance(values, list) or not values or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in values):
        raise ValueError("ES_VALUES_INVALID")
    if not 0.0 < q < 1.0:
        raise ValueError("ES_Q_INVALID")
    n = len(values)
    order = sorted(range(n), key=lambda i: (values[i], i))
    k = q * n
    full = int(math.floor(k + 1e-12))
    frac = k - full
    acc, weights = 0.0, {}
    for rank, i in enumerate(order[:full]):
        acc += values[i]
        weights[i] = 1.0
    if frac > 1e-12 and full < n:
        i = order[full]
        acc += frac * values[i]
        weights[i] = frac
    es = acc / k
    var = sorted(values)[min(n - 1, max(0, math.ceil(q * n) - 1))]          # same convention as bnf_scenario_engine_v1.stats p10_var10
    ts = None
    if sessions is not None:
        if len(sessions) != n:
            raise ValueError("ES_SESSIONS_LENGTH")
        ts = len({sessions[i] for i, w in weights.items() if w > 0})
    return {"es": es, "var": var, "tail_weight_scenarios": k, "tail_sessions": ts, "n": n}
