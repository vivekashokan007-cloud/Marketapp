# CP2 integration hand-off — BNF Paper single-authority wiring

Branch `review/claude-bnf-paper-impl-20261206`. This records exactly what is wired, what is
verified in this Python-only session, and the precise remaining work that needs Android
compilation, the PWA (MarketVivi) repo, Supabase, and on-device end-to-end checks — none of
which can be done in this environment.

## What is done and verified here (Python)

The Android side talks to ONE authority through these JSON bridges, all exercised by tests on
real Dec-4 capture bytes:

| Bridge (module) | Purpose | Verified by |
| --- | --- | --- |
| `bnf_projection_v1.project_json(request)` | one BNF decision (ENTER/WAIT) over CE/PE/verticals on shared paths; `allow_research_clock_forecast_artifacts` recorded in provenance | existing projection tests |
| `bnf_decision_plan_v1.admit_json(dir, request, now_ms)` | admit an ENTER as Paper from fresh V3 captures; Real hard-disabled; idempotent by decision_id | `test_bnf_paper_lifecycle_v2.NativeBridges` |
| `bnf_decision_plan_v1.quote_targets_json(dir)` | exact open / exit-pending contracts to re-quote | same |
| `bnf_decision_plan_v1.monitor_captures_json(dir, request, now_ms)` | build states from captures, run dual-basis monitor (stop/target/thesis/deadline) | existing + lifecycle tests |
| `bnf_decision_plan_v1.close_json(dir, request, now_ms)` | paired two-leg close from fresh V3 captures; pending (never fabricated) if a leg lacks liquidity; close-at-most-once | `NativeBridges` |
| `bnf_decision_plan_v1.recover_json(dir, now_ms)` | restart recovery of pending plans | existing recover tests |

`BnfDecisionCoordinator.kt` (new, **not compiled here**) drives those bridges and owns only the
`bnf_decision_v1` plan store — a different directory from the manual single-leg Paper store, so
manual Paper is untouched. It depends only on the bridge contract above plus four injected
interfaces (`PyBridge`, `Clock`, `Market`, `Sink`).

Owner rules already encoded:
- **Real disabled** — `admit_json` passes `real_enabled=False`; the coordinator has no real path.
- **Legacy-clock forecast allowed to recommend, execution on V3 only** — the recommendation may
  use research-clock artifacts (authorization recorded in `model_notes.forecast_clock_authorization`),
  but `admit_json`/`close_json` quote exclusively from `BROKER_SNAPSHOT_V3` captures.
- **Unattended exits** — `monitorTick` auto-closes on `EXIT_STOP`/`EXIT_TARGET`/`EXIT_THESIS_INVALIDATED`
  only when `Market.unattendedExitsEnabled()` and `Market.isOpenWithFreshQuotes(now)`; no quotes →
  stays `EXIT_PENDING`, retried next tick. **09:45 is not a forced exit** anywhere.
- **Expiry** — Mechanism A (market exit) rides the existing deadline/close. Mechanism B
  (settlement) is **unavailable**: `ev_v12_fees.settlement_fee()` fails closed and
  `settlement_available()` is `False` until the rules are verified (see CP3 notes).

## Remaining work (cannot be done or verified in this session)

1. **Compile.** Kotlin has no SDK here; the signed-release GitHub workflow is the compile gate.
   `BnfDecisionCoordinator.kt` is written to the codebase's patterns (catch `Throwable`, one
   shared `PyTimeout` key, `org.json`) but has not been type-checked.
2. **Call sites in `MarketWatchService.kt`** (the 5-minute poll already fetches BNF option-chain
   V3 quotes and invokes Python via `PyTimeout.callWithTimeout` + `Python.getInstance().getModule(...)`):
   - Construct the coordinator once with `storeDir = File(filesDir, "bnf_decision_v1").absolutePath`.
   - Implement `PyBridge.call` as `PyTimeout.callWithTimeout(PY_KEY, PY_TIMEOUT_MS) { Python.getInstance().getModule(module).callAttr(fn, *args).toString() }`.
   - Implement `Sink.capturesFor(keys, now)` from the poll's own V3 capture records ({meta, body}).
   - After `runBrainAnalysis`, call `decideAndRender(projectionRequest)`; then `admit(...)` when the
     decision is ENTER and the owner has a Paper position slot free, passing
     `Market.externalOpenWorstCaseRupees()` (legacy + manual Paper worst case — must be real, never a guess).
   - Each poll tick: `coordinator.monitorTick(rate, rateProvenance, scenarioSetByPlan)`; on boot call `recover()`.
3. **Projection request builder.** Assemble `project_json` input: current V3 `states` (from
   `bnf_market_state_v1.build_state`), pre-fitted causal `artifacts` (off-phone fit), budgets
   (owner settings; `UNSET -> WAIT`), `margin_evidence`, `open_worst_case_rupees`. Fitting the
   artifacts and the owner budget-settings UI are their own tasks.
4. **`Market` implementation.** `isOpenWithFreshQuotes` from the existing market-hours/quote-age
   logic; `unattendedExitsEnabled()` from an owner setting (the owner authorized unattended exits
   on 2026-12-06, so default it on, but keep the toggle); `externalOpenWorstCaseRupees()` wired to
   the legacy + manual Paper exposure.
5. **`Sink.renderTradeCard`** → the existing single Trade-card WebView path (`evaluateJavascript`),
   showing entry price/spread, forecast exit range + supported duration, expected net rupees,
   stop/target (rupees **and** `stop_px`/`target_px`), direction and the ENTER/HOLD/EXIT/WAIT reason.
   **PWA change in MarketVivi** (separate repo, not in this session's scope) renders the card and
   must not add a parallel suggestion engine.
6. **`Sink.persist`** → `SupabaseClient.upsert("trades_v2", body, onConflict=...)` keyed on
   `decision_id` for idempotent decision/admission/close sync; add a `supabase/migrations/` entry
   if new columns are needed. Verify restart + sync retries keep a single position and one close.
7. **End-to-end.** A device/emulator run through the ordinary Trade entry point producing one
   decision, one persisted Paper position and a managed exit. **Not done until the ordinary app
   path actually invokes this coordinator** (owner's explicit bar).

## Reproducible functional trace available now (Python)

`admit_json → quote_targets_json → close_json` on the real `captures_20261204.json` bytes:
ADMITTED → one open plan for the exact contract → CLOSED (paired) → ALREADY_CLOSED on retry;
and with empty captures the close is `EXIT_PENDING`, never fabricated. See
`tests/test_bnf_paper_lifecycle_v2.py::NativeBridges`.
