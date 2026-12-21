# Codex hand-off — BNF Paper candidate, Checkpoints 1–2 (2026-12-06)

Branch `review/claude-bnf-paper-impl-20261206`, stacked on your outlook branch `c769f867`
(not force-pushed). Build on this; do not rebase it away.

## SHAs
- **HEAD `fb78b1e7`** (docs/manifest). **Code HEAD `87a044ae`.**
- CP1 `bb280840`, CP2 `87a044ae`, over your base `c769f867` → `cba15f5b` → `e29d1d9`.
- Candidate source bundle + per-file blob SHAs: `docs/bnf_paper_candidate/GEMINI_REVIEW_MANIFEST.md`.

## Done and verified here (253 BNF tests green, compileall OK)
- **CP1 lifecycle completion** on top of your work: machine-readable `thesis`, executable
  `stop_px`/`target_px`, and the full §2.2 invalidation — kept your 2-tick negative-edge rule and
  added the regime-break branch (incremental LCB<0 with VaR10 past the remaining risk limit, or
  close-now+VaR10 through L0 with win-prob collapsed below half entry) and the 1-tick gap/flash
  exception. `continuation_forecast` now returns LCB/VaR10/prob_target_first/forward, and
  **`_remaining()` preserves them** — without that the new branches were dead in
  `forecast_and_monitor`, so re-check if you touch `_remaining`.
- **CP2 Python bridges** the coordinator calls: `admit_json`, `close_json` (admit/paired-close
  from fresh V3 captures only; Real hard-disabled; close-at-most-once; no quotes → EXIT_PENDING).
  Round-trip tested on real `captures_20261204.json`.
- **Recommendation path stays unconditional M2X** (not the vol-scaled variant; it under-covered OOS).
  `project_json` records `allow_research_clock_forecast_artifacts` in provenance; admission is V3-only.
- **Expiry settlement fail-closed**: `ev_v12_fees.settlement_fee()` refuses, `settlement_available()`
  is False. CAS 2.0 / exercised-STT / Upstox NRML not verifiable from the review env — calendar
  split deliberately NOT hardcoded. Mechanism A (market exit) rides the existing deadline/close.
- **`BnfDecisionCoordinator.kt`** written to the codebase patterns but **NOT compiled** (no SDK here).

## Remaining integration (yours — needs compile / MarketVivi / device)
Full detail in `docs/bnf_paper_candidate/CP2_INTEGRATION.md`. In short:
1. Compile `BnfDecisionCoordinator.kt` via the signed-release workflow.
2. `MarketWatchService.kt`: construct it with `filesDir/bnf_decision_v1`; implement `PyBridge` via
   `PyTimeout.callWithTimeout` + `Python.getInstance().getModule(...).callAttr(...).toString()`;
   `Sink.capturesFor` from the poll's V3 {meta,body} records; after `runBrainAnalysis` call
   `decideAndRender`, then `admit` on ENTER with a real external-open-risk figure; `monitorTick`
   each tick; `recover()` on boot.
3. Build the `project_json` request (V3 states + off-phone fitted artifacts + owner budgets
   `UNSET→WAIT` + margin), the budget-settings UI, and the `Market`/`Sink` impls.
4. PWA Trade card in **MarketVivi** (separate repo) — one card, no parallel suggestion engine.
5. `SupabaseClient.upsert("trades_v2", …)` idempotent on `decision_id`; migration if columns are new.
6. Device end-to-end through the ordinary Trade entry point. **Not complete until the ordinary app
   path invokes the coordinator** (owner's bar).

## Owner authorizations encoded (2026-12-06)
Real disabled; manual Paper untouched (separate store); legacy-clock forecast may recommend,
execution V3-only; unattended exits on stop/target/thesis when market-open + fresh quotes,
09:45 is reassessment not a forced exit, no-quote → EXIT_PENDING. Mechanism B stays gated until
rules verified.

No APK from this branch; use the existing owner approval gate.
