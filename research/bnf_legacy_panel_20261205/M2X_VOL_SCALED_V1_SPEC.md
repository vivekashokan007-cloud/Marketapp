# M2X_VOL_SCALED_v1 — frozen challenger specification

**Frozen 2026-12-06, before any comparison was run.** Nothing below may change once a score
exists. The comparison tool refuses to run unless the hash of this file matches the hash
recorded in its own source (`FROZEN_SPEC_SHA256`).

Status: research challenger only. It does not touch v7 ranking, gates, sizing, exits or the
teacher fee path, and it is not wired into any production code path.

## Motivation, stated before the comparison

The rebuilt out-of-sample scoring (`tools/legacy_oos_score.py`, run 2026-12-06) measured a
monotone failure across pre-entry ATM IV terciles on the `next_session` horizon: empirical
coverage of the 80% central interval for the forward log-return falls

| entry ATM IV tercile | sessions | coverage_r_80 |
| --- | --- | --- |
| low  | 4 | 1.000 |
| mid  | 4 | 0.708 |
| high | 4 | 0.500 |

The baseline pools absolute shocks, so its predictive width is the same whatever the entry
regime. The hypothesis this challenger tests is narrow and falsifiable: **shocks are closer to
proportional in entry-time ATM IV than they are to constant, so standardizing by entry IV and
rescaling by decision-time IV should improve interval score and coverage in the high-IV
stratum without ruining the low-IV stratum.**

A losing challenger is an acceptable result and will be reported as such.

## Specification

Let a pair be a same-contract entry→exit observation as `m2_pairs_from_observations` already
produces: `r = ln(F1/F0)` and `div = IV1 - IV0`, both in the engine's conventions, with IV the
Black-76 re-solve on trading time (`IV_BASIS_RESOLVED`), never the vendor value.

**1. Entry-IV reference.** For a pair entering at `t0` on snapshot `S0`, define `sigma0` as the
ATM implied volatility of `S0`: the ordinary least-squares line of leg IV on `ln(K/F)` across
all legs of `S0`, evaluated at `ln(K/F) = 0`. This is the same estimator used by
`tools/overnight_variance_share.py`, reused unchanged.

**2. Standardize.** Replace the pair's shocks by
```
r_std   = r   / sigma0
div_std = div / sigma0
```
A pair whose `sigma0` is missing, non-finite, or `<= SIGMA0_FLOOR` is **refused**, not
defaulted: reason `VOL_SCALE_SIGMA0_UNAVAILABLE`. `SIGMA0_FLOOR = 0.01` (1 vol point in
decimal), declared here as a degeneracy guard, not a tuned parameter.

**3. Fit.** Pass the standardized pairs to `bnf_scenario_engine_v1.fit_m2_cross_expiry` with
**identical** arguments to the baseline: same `cutoff_ms`, `session_date`, `horizon_name`,
`expiry`, `expiry_regime`, `k`, `calendar`, `evidence_time_basis`. Same DTE conditioning
window, same minimum-pairs and minimum-sessions gates, same equal-per-session draw allocation.
No parameter is retuned.

**4. Rescale the draws.** Define `sigma_star` as the ATM IV, by the same estimator, of the
snapshot nearest the decision cutoff among snapshots at or before that cutoff on the target
session. The challenger's predictive draws are
```
r_draw   = r_std_draw   * sigma_star
div_draw = div_std_draw * sigma_star
```
If `sigma_star` is unavailable or `<= SIGMA0_FLOOR` the fold is **refused** with reason
`VOL_SCALE_SIGMA_STAR_UNAVAILABLE`. It is never backfilled from the training set: a decision
that could not read its own entry IV is not a decision this challenger is allowed to make.

**5. Support gate.** Unchanged. The engine's own `surface_refusal` is consulted on the
artifact's `surface_support` at the target DTE and moneyness, exactly as for the baseline. A
gate-refused fold is refused for both models.

## What is deliberately NOT in this specification

- No corrective multiplier on predictive width. Neither `6.36` nor `1.01` nor the
  `implied_width_factor` measured by the scorer is applied anywhere, by either model.
- No clamp on the overnight variance share, and no session-count rule for retirement. The
  review's suggested values are research suggestions, not settings.
- No change to the pair construction, the horizon definitions, the fee contract, the lot
  table, or the eligible structure set.
- No refit on held-out data and no threshold tuning.

## Comparison protocol, also frozen here

- Both models see the **same** eligible contracts and the **same** chronological decisions.
  A fold refused for either model is excluded from both and counted.
- Weighting: **equal per entry slot, then equal per session.** The session is the independent
  unit; `se.stats(..., sessions=...)` supplies the Student-t interval at df = S-1.
- Reported per horizon: interval coverage at 80% and 90%, interval width, Winkler interval
  score, pinball loss at q = 0.10/0.50/0.75/0.90, CRPS of `r` and `div`, and CRPS of the
  **after-cost option P&L** of each eligible structure repriced against the observed outcome.
- Structures: bought CE, bought PE, debit vertical, credit vertical. Fully hedged two-leg
  only; no naked short leg and no four-leg structure.
- Entry economics use executable quotes (buy at ask, sell at bid). Exit marks are classified
  and counted as `executable_quote`, `proxy_mark`, or `missing_exit`; a structure with any
  missing exit leg is excluded from both models and counted.
- Fees come from `ev_v12_fees.one_side_fee` on both entry and exit, at the dated contract.
- Distinct session counts are reported for every number.
- 2026-08-04 and 2026-08-05 are treated as known stress cases and reported separately as well
  as inside the aggregate.
- Fresh raw-capture sessions are reserved for prospective validation and are not used here.
