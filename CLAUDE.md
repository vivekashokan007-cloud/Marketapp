# CLAUDE.md

Guidance for Claude Code when working in this repository.

> **Version**: 2.6.92 · `versionCode` 523 · **Updated**: November 4, 2026 (Paper position management + single-leg admission coordinator, dated broker-contract binding, PM1 draft-release gate, bundled-PWA `candidate` build type. Training still frozen; order execution hard-locked to the Upstox **sandbox**.)
>
> **Doc-drift warning (recorded 2026-11-04).** This header sat at `2.6.40 / 471` while the code reached `2.6.92 / 523` — 52 builds and ~7 weeks of drift — and every `brain.py` line reference in this file had moved by 2,000–3,000 lines. That is the second recurrence of the drift this file already warns about under "Conventions and gotchas". **Line numbers in this document are a snapshot, not an index**: `brain.py` is ~28k lines and moves constantly. Always `grep` the symbol name rather than trusting a line number here, and re-verify any version string against the source before relying on it.

## Project overview

**Market Radar** — Android app (package `com.marketradar.app`) that wraps a PWA hosted at `https://vivekashokan007-cloud.github.io/MarketVivi/` in a WebView and augments it with:

- A foreground service that polls the Upstox market-data API every 5 minutes during NSE market hours.
- A JavaScript ↔ Kotlin bridge (`window.AndroidBridge`) for state exchange between the PWA and native code.
- On-device ML inference via **Chaquopy** (Python 3.11 embedded) for trade-candidate scoring.
- **Supabase** REST backend for trade / baseline / poll-history persistence.
- Foreground notifications across six versioned channels (perfect / entry / update / warning / routine / urgent).
- **Paper position management**: a 60-second `PositionTickService`, a single-leg admission coordinator, dated broker-contract/lot binding, and a daily review ledger.

In the `debug` and `release` build types the WebView ships no bundled HTML — all UI is remote. **This is no longer universally true:** the `candidate` build type (`app/build.gradle.kts`) bundles a pinned PWA snapshot and serves it through `shouldInterceptRequest` (`MainActivity.kt`, `candidatePwa?.intercept(...)`). See "Build types" below — a candidate build is signed with the *release* key under the *same* `applicationId`, so it installs in place over production.

Native code exists only to run background jobs the web layer cannot, and `app/src/main/python/brain.py` is the canonical brain source.

## Build / toolchain

- Gradle 8.x, AGP `8.5.1`, Kotlin `1.9.22`, Chaquopy `16.0.0`.
- `compileSdk = 35`, `minSdk = 26`, `targetSdk = 35`, `jvmTarget = 17`.
- NDK ABIs: `armeabi-v7a`, `arm64-v8a`, `x86`, `x86_64`.
- Release signing reads env vars: `RELEASE_KEYSTORE_PATH`, `RELEASE_KEYSTORE_PASSWORD`, `RELEASE_KEY_ALIAS`, `RELEASE_KEY_PASSWORD`.
- Common commands (Windows bash):
  - `./gradlew assembleDebug`
  - `./gradlew assembleRelease`
  - `./gradlew installDebug`
  - `./gradlew clean`

See `APK_BUILD_KOTLIN.md` for the maintained native build walkthrough. `app/build.gradle.kts` is the version source of truth.

**How an app update is built and installed:** see `docs/APP_UPDATE_PROCESS.md` — the end-to-end process. Key points: Marketapp + MarketVivi are a **paired** build (the APK hash-pins one exact MarketVivi PWA commit), so **bump the version pair, never one side** (canonical values live in MarketVivi `app.js` `M0_PWA_IDENTITY`; native derives/pins to them). Two GitHub Actions routes — (1) `candidate-apk-artifact.yml`: **artifact-only**, `contents: read`, isolated `candidate-build/**` + `candidate/BUILD_AUTHORIZATION.json` route, gated on a successful `six-batch-validation.yml` run on the native SHA, installed by **manual sideload** (not the auto-update channel); (2) `release.yml`: the signed release that publishes to `releases/latest` (the in-app update channel). The doc also lists every file a version bump touches and the artifact-only guardrails (no release/tag/Pages/DB migration, publisher untouched, Paper-only).

### Build types

- `debug` / `release` — remote PWA, as described above.
- `candidate` — `initWith(release)`, **release signing config, same `applicationId` (no suffix), not debuggable**, and it **bundles the pinned PWA** (`PWA_SOURCE_HEAD` / `PWA_MANIFEST_SHA256` BuildConfig fields). It deliberately installs *in place* over the existing app and keeps its data. Treat a candidate APK as indistinguishable from production once installed — it is a pinning mechanism, not a sandbox.

### Release gate (PM1) — the in-app updater is NOT automatic

`.github/workflows/release.yml` publishes with `draft: true`, `prerelease: false`, `make_latest: "false"`, and performs no same-run promotion. The app's updater polls `https://api.github.com/repos/vivekashokan007-cloud/Marketapp/releases/latest` (`MainActivity.UPDATE_URL`), and **GitHub's `/releases/latest` excludes drafts**. So a new build will never reach a phone until someone manually publishes the draft and marks it latest. This is the intended human gate — do not "fix" the updater without deciding that promotion should become automatic.

## Source layout

```
app/src/main/
├── AndroidManifest.xml
├── assets/
│   ├── ml_model.json            # Pre-trained GBT + NN weights
│   ├── temporal_model.json      # Pre-trained GRU temporal model
│   └── backtest_trades.csv      # 41-column historical training baseline
├── java/com/marketradar/app/    # ~45k lines; only the load-bearing files are listed
│   ├── MainActivity.kt          # WebView host, bridge injection, settings dialog, update check
│   ├── MarketWatchService.kt    # 5-min polling foreground service + Supabase sync + brain invoke
│   ├── MarketMLService.kt       # ML training + post-close evaluation orchestration
│   ├── NativeBridge.kt          # @JavascriptInterface surface exposed as window.AndroidBridge
│   ├── NotificationHelper.kt    # Channel creation + send()
│   ├── SupabaseClient.kt        # OkHttp wrapper over Supabase REST
│   ├── PyTimeout.kt             # Effective timeout for blocking Chaquopy callAttr (see below)
│   ├── OrderExecutionService.kt # Upstox order APIs — HARD-LOCKED TO SANDBOX
│   ├── ExecutionModeResolver.kt # Derives paper|sandbox|live LABEL (does not route orders)
│   ├── PositionTickService.kt   # 60s position marking, exits, paper close quotes
│   ├── PositionTickDrain*.kt    # Tick drain/flush coordination
│   ├── PositionQuoteValidity.kt # Quote freshness/validity contract
│   ├── PositionExitPolicy.kt    # Exit thresholds (net), paired with position_exit_policy.py
│   ├── EvaluationLocalCache.kt  # Bounded local snapshot cache (trim markers, C3 fallback)
│   ├── EvaluationRunLedger.kt   # Durable evening-stage ledger
│   ├── C3*.kt                   # C3 paging, frame collection, fail-closed local fallback
│   ├── ContractLotTable.kt      # Dated NSE lot/contract resolution
│   ├── ContractIdentityPayload.kt
│   ├── ResearchCollector.kt     # Research M0 capture
│   ├── CaptureEngine.kt / CaptureStorage.kt
│   ├── Pc2TelemetryOutbox.kt / Pc2CompactBatch.kt
│   └── RuleBFillLedger.kt       # Implied-EV v1.2 Rule B ledger
├── python/                      # ~54k lines
│   ├── brain.py                 # ~28k lines. Poll orchestration + candidate generation
│   ├── ml_engine.py             # 38-feature GBT (200×d3) + NN (38→32→16→1) + k-means regime
│   ├── ml_temporal.py           # Mini-GRU over 6-poll sequences
│   ├── ml_train.py              # Retraining pipeline (scheduling disabled)
│   ├── canonical_net_profitability.py
│   ├── contract_lot_table.py / contract_identity_schema.py
│   ├── evaluation_metrics_ledger.py / evaluation_run_ledger.py
│   ├── implied_ev_v12.py / ev_v12_*.py   # Paper-only experiment, default off
│   ├── index_authority_v1.py / position_exit_policy.py
│   └── tests/                   # 156 test files
└── res/                         # icons, theme, styles
```

Test coverage: **134 Kotlin test files** (`app/src/test`) and **156 Python test files**.

## Runtime architecture

### Data flow per poll (every 5 minutes, 09:15–15:30 IST)

1. `MarketWatchService` wakes from coroutine delay, checks market hours.
2. Reads `auth_token` from SharedPreferences (`market_radar`).
3. `fetchSync()` → Upstox `/v2/market-quote/quotes` and `/option/chain` (BNF, NF).
4. Updates open-trade P&L, persists to SharedPreferences and Supabase (`trades_v2`, `poll_history`).
5. `runBrainAnalysis()` → Chaquopy invokes `brain.py`, which calls `ml_engine.predict()` per candidate.
6. Broadcasts `com.marketradar.POLL_TICK` with the result.
7. `MainActivity`'s receiver forwards results into the WebView via `evaluateJavascript`.

### JS ↔ Kotlin bridge (`NativeBridge`)

Exposed as `window.AndroidBridge` on page load by `MainActivity.injectNativeBridge()`. SharedPreferences (`market_radar`) is the shared state store — the service reads values the web layer writes.

- **Push (JS → native):** `setApiToken`, `setOpenTrades`, `setBaseline`, `setExpiries`, `setContext`, `setClosedTrades`.
- **Pull (native → JS):** `getLatestPoll`, `getPollHistory`, `getBrainResult`, `getServiceStatus`, `getCandidates`.
- **Control:** `startMarketService`, `stopMarketService`, `sendNotification(title, body, type)`.
- **ML:** `isMLModelReady`, `getMLModelStatus`, `triggerMLOnlineUpdate`, `triggerMLRetrain`.

### Backends

| Service | URL / base | Auth |
| --- | --- | --- |
| Upstox | `https://api.upstox.com/v2/` | Bearer token supplied by user via JS bridge |
| Supabase | `https://fdynxkfxohbnlvayouje.supabase.co/rest/v1/` | Anon JWT loaded from `BuildConfig` |
| GitHub (updates) | `api.github.com/repos/vivekashokan007-cloud/Marketapp/releases/latest` | none |
| PWA content | `vivekashokan007-cloud.github.io/MarketVivi/` | none |

Supabase tables (the set actually referenced from `app/src/main/java`, re-derived 2026-11-04): `trades_v2` (113 cols live, verified 2026-08-25 — earlier docs said 61), `paper_trades`, `paper_trades_export`, `app_config`, `poll_history`, `position_ticks`, `sandbox_orders`, `ml_brain_snapshots`, `ml_option_chain_snapshots`, `ml_generated_candidates`, `ml_evaluation_outcomes`, `ml_recommendation_outcomes`, `ml_rejected_candidate_outcomes`, `ml_context_percentile_history`, `ml_decisions`. Migrations live in `supabase/migrations/` — that directory, not this list, is authoritative.

### Order execution — hard-locked to the Upstox sandbox (read before touching)

`OrderExecutionService.kt` contains **real** Upstox order endpoints (`POST /v2/order/place`, `POST /v2/order/multi/place`, `PUT /v2/order/modify`, `DELETE /v2/order/cancel`). No real-money path is reachable, and that is enforced by two independent runtime assertions, both throwing `SecurityException`:

1. `assertSandboxOnly()` at the top of every `dispatch(...)` — refuses unless `EXECUTION_MODE == "SANDBOX"` **and** `SANDBOX_BASE_URL == "https://sandbox.upstox.com"`.
2. A second check that the composed URL starts with `"$SANDBOX_BASE_URL/"`.

Also: `dependent_live_short_entry_authorized` is always written `false`, there is exactly one transport call per dispatch (no retry loop), and the transport is a seam that JVM tests replace with a fake (never a live call).

**Important distinction:** `ExecutionModeResolver.derive()` can return `"live"` (explicit mode, or an `https://` order-proxy URL). That string is only a **label** used for context/evidence; it does **not** route orders. The label and the execution lock are decoupled, and the lock wins. Do not treat a `"live"` mode string as evidence that live trading is enabled — and do not remove either assertion to "make live work" without an explicit, separately-reviewed decision.

### Calling Python from Kotlin — use `PyTimeout`, never `withTimeoutOrNull`

`withTimeoutOrNull { py.callAttr(...) }` **does not work** and was a real shipped defect. `withTimeoutOrNull` cancels cooperatively at suspension points; `callAttr` is a blocking JNI call into CPython with none, and the `runBlocking` wrapping it had no dispatcher — so the timeout task could not even be scheduled until the call returned. It bounded nothing.

`PyTimeout.callWithTimeout(key, timeoutMs) { ... }` is the replacement (~14 call sites). It runs the block on a dedicated daemon thread and waits with a real `Future.get(timeout)`. Properties worth knowing:

- On timeout it returns `null`, so the caller's existing fallback branch runs.
- The Python call is **not** interrupted (CPython frames cannot be interrupted safely) — it keeps running in the background.
- A pile-up guard means that while a timed-out call for `key` is still running, later calls on that key return `null` immediately instead of starting a second Python call.
- All three poll-path calls share one key, because a stuck call holds the GIL and any other Python call would block anyway.

Two `runBlocking { withTimeoutOrNull { ... } }` sites survive in `MarketMLService` (`validateModel`, `predictCandidate`). Both are **dead code — zero callers**. Delete or migrate them if you touch that file; do not copy the pattern.

### ML pipeline (Chaquopy / Python 3.11)

- **Features:** 38-dim vector (VIX norm, sigma, DTE, credit, width, spreads, regime one-hot, weekday one-hot, direction, range, …) built in `ml_engine.py`.
- **Models:** pure-Python GBT (200 trees, depth-3, log-loss) + MLP (38→32→16→1, ReLU/sigmoid, SGD+momentum). K-means 4-state regime (CALM / TRENDING / CHOPPY / VOLATILE).
- **Serialization:** JSON in `filesDir` (`ml_model.json`, `temporal_model.json`). On version bump `MainActivity` copies assets → `filesDir` (seen at `MainActivity.kt` ~552-580), because Python can't read assets directly.
- **Training:** `ml_train.py` merges backtest CSV with `trades_v2` (replicated 3×); requires ≥500 rows; deploys only if accuracy improves by ≥0.5 %.
- **Scheduling:** nightly 11 PM AlarmManager is **currently disabled** — `MainActivity.kt:584` explicitly calls `MarketMLService.cancelNightlyTraining(this)`. Retraining is user-triggered via `ACTION_CONFIRM_TRAIN`.

### Notifications (`NotificationHelper`)

Six versioned channels (Android locks sound once a channel ID is created): `trade_perfect_v1` (HIGH), `trade_entry_v1` (DEFAULT), `trade_update_v1` (DEFAULT), `trade_warning_v1` (DEFAULT), `trade_routine_v1` (LOW, silent), `trade_urgent_v1` (HIGH). Type map: `perfect`→perfect; `entry`/`important`→entry; `update`→update; `warning`→warning; `routine`/`info`→routine; `urgent`/`ERROR`→urgent. Tapping routes via `openTab` in `MainActivity.handleIntent()`.

**D4 ownership (interim dual-engine):** `PositionTickService` (60s) owns Target Near / Stop Loss Near / Degraded / EOD (`SHADOW_TP` / `SHADOW_SL` / `SHADOW_DEGRADED` / `SHADOW_EOD`). Brain (5min) still owns `POS_BOOK_*` (needs force alignment the tick path cannot see). Brain still *generates* tick-owned alerts for UI/evidence but sets `notify_user=False` with `reason_code=POSITION_ALERT_OWNED_BY_TICK_SERVICE`.

**Published exit thresholds:** brain publishes rupee `target_pnl_at` / `stop_pnl_at` when live percentile authority holds; tick composes with `PositionPolicyV1` constants (`TP_MULT=0.50`, `SL_MULT=0.60`) so publication can only fire earlier or equal. Absent/stale (>20 min) → constants only.

**F4 entry window:** 09:15–15:15 IST and requires `morning_input`. Once-per-session audible morning-input-missing notice (D6: warning channel, stamped only after `postedToOs`).

**Next:** F5 (two-poll candidate-id stability + choppy mute) is **not** on tip — binding remaining notification P0 after F4 opened the morning window.

**Key version constants** (`brain.py`):
- `POSITION_ALERT_OWNERSHIP_VERSION = 'position_alert_ownership_v1_tick_service_authoritative'`
- `POSITION_EXIT_THRESHOLD_PUBLISH_VERSION = 'position_exit_thresholds_v1_published_from_brain'`
- `POSITION_ALERT_REENTRY_COOLDOWN_MS = 45 * 60 * 1000` (F3 genuine re-entry after clear+cooldown)

### Candidate selection — PC2 paper primary selector (v7, brain.py)

This is the live ranking authority for which single candidate becomes the "primary" recommendation. It replaced a fixed hard-constant gate waterfall by design: the percentile/lexicographic-tuple architecture exists because a dynamic market cannot be safely handled with static thresholds. Sort key, in order (`_pc2_paper_primary_sort_key`):

1. `safety_ineligible` (0/1) — direction-unsafe or capital-blocked candidates always sort last.
2. `rank_edge_effective` — **absolute net premium edge, after the symmetric sigma-band de-rate** (see below). This is the primary economic authority as of v7 (`PC2_PAPER_PRIMARY_SELECTOR_VERSION = "pc2_paper_primary_v7"`), replacing `adjustedEdgePerRisk`/composite score as tie-breaker-only signals. This was an explicit empirical decision, not a stylistic one: on a realistic top-2-picks/day basis (21 trading days, leave-one-day-out), net-edge selection beat edge-per-risk selection (which measured worst, -0.17R to -0.28R) and beat a look-ahead-contaminated "adaptive percentile" variant that only looked positive because its reference window could see future data — rebuilt causally (prior sessions only), it dropped to -0.0504. Telemetry note: `rankEdgeScale` now explicitly says this is absolute rupees after executable friction, not a per-risk ratio; gross fallback is labeled separately.
3. `context_percentile_score` (descending) — evidence-only signal now, not ordering authority.
4. `prob_profit` (descending).
5. `candidate_id` — deterministic tie-break.

Candidates missing net-economics fields fail closed (sort last, `rank_edge_effective = None`) rather than defaulting to eligible — see M3.3 below.

**Symmetric sigma-band de-rate** (`_sigma_distance_penalty_components`, `SIGMA_DISTANCE_PENALTY_VERSION = "sigma_distance_penalty_v2_symmetric_band"`, shipped 2026-08-31 in commit `2879ed2`, v2.6.10). Superseded the original one-sided version: candidates sold further OTM than `MAX_SIGMA_OTM` **or closer to the money than `MIN_SIGMA_OTM`** (percentile-contextual constants, hard fallback `0.5`–`1.15`) have `rank_edge` multiplied by an exponential half-life decay (`0.5 ** (|violation| / 0.5)`, floored at `0.05`) before ranking — it still **de-rates, never vetoes**, proportionally on both sides of the band rather than only above the ceiling. Two evidence bases, in sequence:
- The original far-OTM-only version (v1) came from `brain_audit/ORACLE_VS_BRAIN_SIGMA_20260824.md`: credit candidates beyond `MAX_SIGMA_OTM` won only 5.7% of the time historically, yet made up ~84% of generated supply and were repeatedly promoted to primary.
- The floor side was added after a 2026-08-31 live "OOD lock" audit found the opposite failure mode: near-ATM credit rows were promoted by raw premium, then blocked after the fact by the ML out-of-distribution guard because the strike distance was below training support — wasted cycles the ranking should have de-prioritized before promotion, not after.

Candidates with no `sigmaOTM` reading (e.g. `IRON_BUTTERFLY`, which sells ATM) are unaffected either way — `reason: missing_sigma`, `factor: 1.0` — absence of a signal is still never treated as a fault. Verified directly against a live 2026-09-03 production row (`pc2PaperSortComponents`).

`annotate_pc2_composite_shadow` / `PC2_COMPOSITE_SHADOW_VERSION` is a parallel, **shadow-only** (non-authoritative) composite score computed against a frozen historical reference — useful for research/monitoring, never used to pick the primary candidate.

Tests: `app/src/main/python/tests/test_pc2_paper_primary.py`, `test_pc2_composite_shadow.py`.

### Audit fixes shipped in v2.6.0 (god-mode line-by-line audit, execution-verified)

Full findings register: `brain_audit/AUDIT_FINDINGS.md` (raw findings) and `brain_audit/AUDIT_FINAL_VERIFIED.md` (execution-verified, Section A = correct-don't-touch, Section B = defects fixed below). Every finding below was confirmed by running real code against real data before being treated as fact, not by code-reading alone.

- **M2.2 — four-leg execution readiness.** `check_execution_readiness()` previously only validated the first leg pair's instrument keys for Iron Condor / Iron Butterfly candidates, so a 4-leg structure missing its second (protective) leg's keys could pass readiness. Now checks `sellInstrumentKey2`/`buyInstrumentKey2` are present whenever `type` is `IRON_CONDOR`/`IRON_BUTTERFLY`, with a new `four_leg_instrument_keys_missing` reason code. Also added a fail-closed holiday-calendar-coverage check (`nse_holiday_calendar_not_current`) so sandbox/live mode refuses readiness if `NSE_HOLIDAYS` doesn't cover the current year.
- **M3.3 — EV gate fails closed, not open.** `_build3_candidate_ev()` previously returned `passes=True` when a candidate had no economics data at all (nothing to evaluate against). It now returns `passes=False, missing=True, basis='ECONOMICS_UNAVAILABLE_FAIL_CLOSED'` — absence of evidence is no longer treated as evidence of safety.
- **M1.1 — lot size sourced from live chain metadata, not just the hardcoded constant.** `generate_candidates()` now prefers `chain['lotSize']`/`chain['lot_size']` when present and positive, falling back to the `NF_LOT`/`BNF_LOT` constants only when chain metadata is absent. A drift between the two is now logged (`LOT_SIZE_DRIFT` supply-state event) rather than silently ignored.

### Quote/friction fail-closed shipped in v2.6.3; selector telemetry persisted in v2.6.5

Release commit `751c289` fixed the executable quote contract that was still allowing some entry/teacher paths to reason from missing prices, zero-filled bid/ask values, or LTP-derived display mids. This is code-complete and pushed; production behavior still needs one full phone-update plus post-close cycle before treating it as field-verified.

- **Android quote bridge:** `MarketWatchService.optionQuote()` now preserves missing bid/ask as JSON `null` in the chain payload, full ML slice, and strike resolver. `optionMid()` can still use LTP for display-only mid price, but executable economics no longer inherit that fallback.
- **Python entry economics:** candidate net economics require executable prices: short entry bid, long entry ask, short close ask, and long close bid. Missing executable quotes now return `QUOTE_INCOMPLETE`, add entry reasons such as `quote_incomplete` / `friction_unavailable`, mark `NET_UNAVAILABLE_FAIL_CLOSED`, and prevent ranking/entry from silently using zero or LTP.
- **Teacher managed outcome:** `_teacher_candidate_leg_specs()` now accepts camelCase, snake_case, and compact `legs` payloads; `_normalize_teacher_quote_point()` maps compact leg arrays into explicit quote fields. `_managed_teacher_outcome()` drops candidates/points when the friction path is incomplete and uses net max-loss after friction for stop-loss thresholding.
- **Version markers:** `ENTRY_ELIGIBILITY_VERSION = entry_eligibility_v5_quote_friction_fail_closed`; `NET_ECONOMICS_VERSION = net_economics_v2_executable_quote_contract`; `TEACHER_FRICTION_VERSION = teacher_friction_v2_executable_bid_ask_charges`; `BRAIN_VERSION = "2.6.92"` (kept in lockstep with `versionName`); `POSITION_EXIT_POLICY_CONTRACT_VERSION = position_exit_policy_v1_net_20260912`; `NET_RANK_EDGE_SCALE = net_premium_edge_absolute_rupees_after_executable_friction`.
- **Validation before push:** `python -m py_compile app/src/main/python/brain.py`, `git diff --check`, and a zero-default bid/ask scan passed. Pytest remains unavailable in this environment.

### BNF strike-step blackout fixed in v2.6.12 (field-verified)

Bank Nifty generated **zero** candidates every session from 2026-08-26 through 2026-09-01 (5 straight sessions; NF was unaffected and kept generating normally). Root cause: `generate_candidates()` computed the strike step as `all_strikes[1] - all_strikes[0]` — the gap between the two *lowest* strikes, correct only for a uniformly-spaced chain. NSE monthly chains are dense near the money (100-pt) and sparse in the far wings (500–1500-pt); BNF's lowest two strikes sit in the sparse wing, so the old formula resolved to `1500`, which made `_pc2_batch_f_width_ladder` return an empty width list and silently built zero BNF candidates every poll. The trigger was BNF rolling off its last weekly expiry onto the wide Sep monthly on 2026-08-26 — NSE has discontinued Bank Nifty weeklies, so BNF now only ever carries the sparse chain, which exposed the latent bug. NF never hit it because its weeklies stayed uniformly 50-pt spaced.

Fix: `_infer_strike_step()` (`brain.py:7070`) now returns the smallest positive gap between adjacent strikes — the true NSE interval, robust to sparse wings, unchanged for uniform chains. Applied at both call sites: `generate_candidates` (call site `brain.py:14677`) and `_snapshot_teaching_band` (call site `brain.py:19991`, same latent bug, shadow-only). Guard test: `tests/test_strike_step_inference.py`.

**Production verification (not just code review):** confirmed directly against `ml_generated_candidates` for two full sessions after the phone updated (2026-09-02 and 2026-09-03) — `brain_version 2.6.12` on every row, BNF producing candidates across all four strategy types (BEAR_CALL/BULL_PUT/IRON_CONDOR/IRON_BUTTERFLY) at a healthy ~1,100–1,700/session versus NF's ~1,350–2,050, with BNF candidates also being surfaced by the selector (not just generated). The blackout is closed, not just patched.

### BNF monthly-DTE OOD — unmerged v2.6.13 proposal (entry-eligibility v6)

> **Status corrected 2026-09-09:** The section below describes an earlier proposal,
> not shipped behavior. The September 7 release deliberately excluded soft-OOD
> relaxation; current runtime remains `entry_eligibility_v5_quote_friction_fail_closed`.
> Do not treat the old “fixed/shipped” wording or proposed test count below as
> release evidence. September 9 production already contains eligible NF selections
> and ACTIONABLE final verdicts under v5. Any v6 change needs independent policy
> evaluation. See MarketVivi `REVIEW_CLAUDE_HANDOFF_20260909.md` for current evidence.

After the strike-step fix (v2.6.12) restored BNF *generation*, BNF was still **100% entry-ineligible** every poll on 09-02 and 09-03 — generated, top-ranked by `rank_edge_effective` (avg 2.2× NF, max 4×), then discarded at the entry gate. So every "New Setup Ready" notification named NF; BNF never appeared. Root cause was the **second** casualty of NSE discontinuing Bank Nifty weeklies: the shipped model's OOD bound `dte [0,6]` (learned entirely in the weekly era, trip point `p99 + 0.5*span = 9.0`) is violated by BNF's only remaining expiry, the monthly at **DTE ~26**. `ml_engine.py:308` sets `is_ood = violations > 0`, and the old entry gate (`annotate_candidate_entry_eligibility`, `brain.py`) treated *any* OOD as a fatal veto (`if ml_ood: reasons.append('ml_out_of_distribution')`, `eligible = not reasons`), nulling confidence. Verified in production: 100% of BNF OOD since 08-26; the natural experiment (BNF OOD 0–22% while weekly, step to 100% on the monthly roll, NF unaffected) is conclusive.

The OOD flag itself is *correct* — the model genuinely has no training support at DTE 26 — so the fix is a **policy change, not a bound widening** (widening would lie to the model). Entry-eligibility v6 (`ENTRY_ELIGIBILITY_VERSION = 'entry_eligibility_v6_soft_ood_graceful_derate'`) splits OOD into two policies:

- **Hard OOD** (`mlOodBlocked` / `is_strategy_blind` — `sigma_away` below 70% of the strategy's training minimum, the genuinely-dangerous near-ATM case): unchanged **fatal veto**, reason `ml_out_of_distribution_blocked`.
- **Soft OOD** (`mlOod`/`mlOodFlag` only — a non-critical feature out of range, e.g. monthly DTE): **de-rated, not vetoed**. Entry confidence is multiplied by the model's own `mlOodConf` (`ood_conf`), the candidate stays eligible, and the existing `ENTRY_CONFIDENCE_MIN = 55` floor then filters out anything the penalty pushes too low. Reason `ml_out_of_distribution_derated` is **non-blocking** (see `NON_BLOCKING_ENTRY_REASONS`; `eligible = not blocking_reasons`).
- **Soft OOD without a usable `ood_conf`**: fails **closed** (reason `ml_ood_confidence_unavailable`) — we don't guess a penalty we can't size (M3.3 principle).

This mirrors the PC2 sigma de-rate philosophy (proportional penalty, never a silent delete) and was Vivek's explicit choice over retraining or widening the bound. Production split on 09-03 confirmed the fix targets the right population: of 257 BNF candidates, 176 soft-only (rescued if confidence clears the floor) and 81 also strategy-blind (stay vetoed). New telemetry on `entryEligibility`: `candidate_ml_ood_soft`, `candidate_ml_ood_hard`, `candidate_ml_ood_conf`, `soft_ood_derate_applied`, `entry_confidence_pre_derate`, `ood_policy_contract`. Tests: `tests/test_entry_eligibility.py` (5 new cases). Gate: 349 tests OK. **Field verification pending** — confirm after the phone reports v2.6.13/b444 that BNF primaries and notifications appear, carrying `soft_ood_derate_applied: true` and a de-rated `entry_confidence`.

Known interaction left unchanged: the ranking-side p_ml zeroing (`brain.py:13678`, `ml_unsure or ml_ood_low_conf -> p_ml_effective = 0.0`) still applies, but v7 ranks on `rank_edge_effective` (edge), not p_ml, so it does not demote BNF. Out of scope for this fix.

### Teacher-research report OOM fixed in v2.6.14 (streaming outcomes read)

The **canonical** post-close evaluation (`ml_evaluation_outcomes`) is unaffected and completes normally — 2026-09-03 wrote 15,000 rows, 99.84% integrity, `ml_recommendation_outcomes` matching. What crashed was the **derived** on-phone teacher-research *report* rebuild: `NativeBridge.rebuildTeacherResearchReportIfPossible` called `compactTeacherResearchOutcomePayload(readJsonArrayFile(outcomesFile))`, and `readJsonArrayFile` did `file.readText()` + `JSONArray(raw)` — materialising the whole outcomes file as a String *and* a fully-parsed array at once. Once the v2.6.12 strike-step fix restored Bank Nifty supply, that file grew to ~4.2MB / ~15k rows (14,925 of 15k are `secondary` role, so the 500-row rejected cap does nothing), and on a 256MB heap already near the ceiling the parse OOMed (`java.lang.OutOfMemoryError` in `Double.parseDouble`, `mem used=255MB max=256MB`). This blocked the report, the Class A Correctness Gate, and the Stage 2A Shadow Audit (all coupled to the report), showing the UI as "Day evaluation: RETRYABLE" — but nothing was lost.

Root cause was an asymmetry: `buildTeacherResearchSnapshotPayload` already streamed via `streamJsonArrayFile` (Android `JsonReader`), but the outcomes side never got the same treatment. Fix: `buildTeacherResearchOutcomePayload(file)` streams the outcomes file row-by-row, applying the same whitelist/rejected-cap/FAIL-scrub compaction (extracted into the shared `compactTeacherResearchOutcomeRow`), so only the compacted output accumulates — never the raw string or the full parsed array. The remote path (`compactTeacherResearchOutcomePayload(JSONArray)`) is refactored onto the same shared helper and is behavior-identical. Dead `readJsonArrayFile` removed. Kotlin-only change; **could not be compile-tested in the analysis sandbox** (no kotlinc/Android SDK) — the GitHub signed-release workflow is the compile gate, and the rebuild is wrapped in try/catch that degrades to the pre-existing "report pending" state on any failure, so a mistake cannot crash the app or corrupt data. **Field-verify** after the phone reports v2.6.14/b445: reopen the ML tab post-close and confirm the log line `teacher research outcome payload compacted (streamed) ...` and a READY teacher-research report (no OOM). Future hardening if volume grows several-fold: stream the compacted rows directly to the temp file (O(1) memory) instead of accumulating the compacted array — deferred as it needs hand-rolled JSON-array serialization.

### VIX regime history v2 (2026-10-01)

`pc2_vix_regime_context_live_v2`. The relative VIX regime, verdict `vix_z` and the C3 daily windows previously read `premium_history`, which stopped on 2026-06-29 when its PWA writer was removed. From 2026-08-10 every regime was therefore ranked against Feb–Jun closes.

The fix has three parts:

- **History source.** The app now builds dated daily closes (`VixDailyHistory`, ctx `vixDailyHistory`) from `app_config` `poll_history_<date>`.
- **Validation.** The brain validates them in `_pc2_vix_daily_history`.
- **Fail closed.** `VIX_HISTORY_MAX_SESSIONS_BEHIND = 2` trading sessions; `_fresh_daily_history_rows` applies the same rule to every dated daily series.

Paper uses absolute guards (`VIX_REGIME_*_ABS_*`) before the relative rank affects decisions; sandbox/live keep their pre-fix inputs. See `docs/VIX_REGIME_HISTORY_FIX_20261001.md`.

### Still open / deferred (deliberate scope boundary)

These were scoped but explicitly NOT implemented — they require a build (multi-session evaluator) or further explicit confirmation before touching production ranking:

- **Multi-session (multi-day) holding-period evaluator.** Phase 1 offline analysis (`brain_audit/SCOPE_multi_session_evaluator.md`, against `historical_option_candles`, zero production risk) shows holding past same-day materially improves win rate and R (40.7%→71.4% win rate day 0→7) but at real cost (max-loss realization 0.56%→10.71%). Not yet built. Also documents a critical data-quality finding (C4): 9-19% of longer-horizon option prints in that table are impossible/stale values that must be filtered before any live use.
- **`MIN_SIGMA_OTM` reduction for the near-money bucket** — flagged as worth investigating, not changed.
- **Unblocking IC/IB overnight (F0.6)** — currently blocked; sigma-block behavior proven correct by execution, not changed.

## Conventions and gotchas

- **Single-activity app, singleTask launch mode, portrait-locked.** Back button navigates WebView history, then minimizes (does not finish the activity).
- All long work runs in coroutines on `Dispatchers.IO`. The service uses a partial `WakeLock` across each poll.
- SharedPreferences file is always `"market_radar"` — do not invent new names. Cross-process use relies on `commit()` in `NativeBridge` so the service sees writes immediately.
- Python modules are loaded lazily via `Python.getInstance().getModule("...")`. Chaquopy initialization happens in `MarketWatchService.onCreate()` / `MarketMLService`; don't call Python from the main thread.
- WebView has `mixedContentMode = MIXED_CONTENT_ALWAYS_ALLOW`, but all live endpoints are HTTPS and the manifest blocks cleartext traffic — don't introduce HTTP calls.
- The PWA is authoritative for UI; native code should not render its own screens beyond the loading/error overlays and the settings dialog already present in `MainActivity`.
- Logging tag = class name (`MainActivity`, `MarketWatchService`, `MarketMLService`, `SupabaseClient`). Follow the pattern.
- Version comparison for updates is in `MainActivity.isNewer()` (~`MainActivity.kt:1038`) and does lexicographic fallback — be careful when bumping past `2.9.x`.
- **Keep this file current — it has now drifted twice, the second time badly.** On 2026-11-04 the header still read `2.6.40 / 471` (Sept 12) while the code was `2.6.92 / 523`, and *every* `brain.py` line reference was 2,000–3,000 lines stale. Minimum discipline when you ship: bump the header `Version`/`versionCode`/`Updated` line in the same commit as the `versionCode` bump, and re-`grep` any symbol line number you quote. Prefer citing **symbol names** over line numbers in new text — `brain.py` is ~28k lines and every number here decays.
- **Keep this file current with ranking-authority constants.** `PC2_PAPER_PRIMARY_SELECTOR_VERSION` and `SIGMA_DISTANCE_PENALTY_VERSION` drifted for 4 days (v6→v7, v1→v2) after commit `2879ed2` (2026-08-31) shipped a real behavioral change without a doc update — caught 2026-09-03 by cross-checking the version strings this file claims against `grep` on `brain.py` and a live production row, not by reading the commit log first. When you bump either constant, or change what a version string actually names, update the "Candidate selection" section in the same commit.

## Known issues / bugs

> **Selector telemetry note (corrected 2026-09-03 against live production rows).** Before v2.6.5, `primary_candidate_json` dropped the PC2/net fields entirely even when they were computed correctly. As of v2.6.12 the substance is fully present and rich, but **not** as the flat top-level camelCase mirrors this file previously claimed (`netPremiumEdge`, `rankEdgeEffective`, `rankEconomicsBasis`, `sigmaPenaltyFactor`, `sigmaExcessOverCeiling`, `frictionCost`, `netEconomicsVersion`) — checked a live 2026-09-03 row and only `entryEligible`/`entryConfidence` actually made it to the flat top level. Everything else lives **nested**, snake_case, under `pc2PaperSortComponents` (`net_premium_edge`, `rank_edge_effective`, `rank_economics_basis`, `sigma_penalty_factor`, `sigma_excess_over_ceiling`, `friction_cost`, `selector_version`, …) and `entryEligibility` (`net_premium_edge`, `friction_cost`, `entry_confidence`, `gross_premium_edge`, …) — which is exactly the fallback path this note already told you to use for older rows; it just turned out to be the *only* path, not a fallback. No data loss, just a wrong claim about where to find it — read from the nested objects, not the flat keys.

Items fixed by the v2.6.0 audit (M2.2, M3.3, M1.1, the sigma de-rate, the v6 selector) have been removed from this list — see "Audit fixes shipped in v2.6.0" above. The v2.6.3 executable quote/friction fix is also closed at code level; v2.6.4 corrected the rank-edge telemetry label and added resumable research tooling; v2.6.5 closed P1 selector observability at code level; v2.6.10 shipped the symmetric sigma band (v6→v7 selector); v2.6.12 closed the BNF strike-step blackout. Remaining live gaps:

1. **Teacher research artifact is still unreliable** — canonical persisted inputs can exist while the derived `teacher_research_<date>.json` view still fails to materialize or reload.
2. **Evaluation completion is still too coupled to derived artifacts** — snapshots + evaluation outcomes should remain canonical completion evidence; teacher/report views should stay recomputable.
3. **Local evaluation cache is best-effort only** — it should assist recovery, but never become the sole source of truth for post-close evaluation.
4. **§C four-leg recording corruption (historical, closed)** — `trades_v2` rows from the 2026-03-30→04-16 window contain corrupted 4-leg IC/IB recordings. Root-caused to the pre-migration PWA-embedded-brain era; the current Android/Chaquopy `brain.py` path builds correct 4-leg structures (confirmed by execution). Do not "fix" old rows without re-confirming this scope — it is a closed fossil, not a live defect.
5. **Multi-session evaluator and IC/IB-overnight unblock** — see "Still open / deferred" above; deliberately not implemented pending Phase 1 evidence and explicit sign-off. `MIN_SIGMA_OTM` near-money tuning is partially superseded: the v2 symmetric sigma band (above) now de-rates below-floor candidates in *ranking*, but the threshold value itself (`0.5`) is still unchanged, and this is a ranking de-rate, not the separate hard entry-eligibility gate — reducing the threshold value remains a distinct, unexplored change.
6. **P1 selector observability — closed and production-verified as of 2026-09-03, but not as originally documented.** Fresh `ml_brain_snapshots.primary_candidate_json` rows do persist the full net-economics/sigma telemetry, `entryEligibility`, and `pc2PaperSortComponents` — confirmed against live 2026-09-03 rows. The fields are nested/snake_case, not flat/camelCase as earlier versions of this file claimed — see the corrected telemetry note above. Use `pc2PaperSortComponents` / `entryEligibility`, not the flat keys.
7. **Teacher coverage collapsed to 100% `unseen` from 2026-08-11 — still active as of 2026-09-03.** `_stage2a_annotate_candidates` (`brain.py:274`) does an exact 4-tuple bucket lookup `(strategy_type, regime_bucket, vix_bucket, dte_bucket)`; any miss → `unseen`. VIX fell below 12 around 08-11 and the teacher table has no `VIX_LT_12` history, so every live candidate maps to an empty bucket (`teacher_bucket_n=0`). Re-confirmed live: 2026-09-03 session VIX ranged 10.97–11.44, and a sampled primary row showed `teacher_bucket_n: 0`, `teacher_coverage: "unseen"`. This is a hard VIX-band gate that fails to zero rather than degrading — the pattern the percentile architecture exists to avoid. Impact is bounded (the teacher signal is evidence-only, not ordering authority) but a nearest-covered-band fallback is still worth building. **Note:** net economics do NOT depend on teacher coverage — `_apply_net_economics` (`brain.py:12736`) computes from gross economics + friction regardless.
8. **Production verification is current as of 2026-09-03 for v2.6.12** (superseding the old v2.6.5 pending item): phone confirmed on `brain_version`/`app_version` 2.6.12 for two full sessions, BNF blackout closed (see above), selector telemetry confirmed present (item 6). Still unverified from this repo's working environment: GitHub Actions/release-workflow status — the sandbox used for these checks has no GitHub API access (`add_repo` not granted), so "the signed release actually built" is inferred from `origin/main` having the commit and the phone running it, not from watching CI directly. Confirm manually if that gap matters to you.
9. **`Error` (not `Exception`) can still escape the JS bridge — open.** `NativeBridge.kt` exposes **134** `@JavascriptInterface` methods; **67** guard with `catch (e: Exception)` and only **12** with `catch (Throwable)` (counts re-derived 2026-11-04). An `OutOfMemoryError` is an `Error`, so it escapes the bridge, WebView reports *"Java exception was raised during method invocation"*, and **the entire calling JS function aborts**. This already shipped once as a user-visible outage (b321, 2026-07-01): `renderAll` died mid-render and every tab rendered blank. Only `getMLTeacherResearchReport` was hardened at the time. The surface has since grown from 91 to 134 methods. Any bridge method that can allocate large payloads should catch `Throwable`, not `Exception`.
10. **No origin gate on the WebView bridge — open, architectural.** `addJavascriptInterface(NativeBridge(...), "AndroidBridge")` binds all 134 methods to the WebView, and Android has no per-origin scoping. `shouldOverrideUrlLoading` returns `false` (no navigation allowlist) and `injectNativeBridge()` runs on **both** `onPageStarted` and `onPageFinished` with **no URL check** — so whatever origin the WebView lands on inherits the full bridge, even though `persistCurrentWebUrl`/`restoredWebUrl` *do* check `startsWith(APP_URL)`. Mitigations that genuinely exist: the Upstox `auth_token` is write-only across the bridge (only `setApiToken` writes; status is exposed as a boolean), `setSupabaseUserSession` rejects disallowed credentials, cleartext is disabled, and order execution is sandbox-locked (above). Residual risk concentrates on `setOrderProxyUrl` / sandbox token. Fix is to gate both navigation and injection on an `APP_URL` allowlist.
11. **Fixed and merged (for the record):** the non-functional Chaquopy timeouts (now `PyTimeout`, see above) and the needlessly-exported tick receiver (now `ContextCompat.RECEIVER_NOT_EXPORTED` in `MainActivity`). Note that below API 33 Android cannot mark a dynamically-registered receiver non-exported at all, so on API 26–32 a foreign sender can still reach it — a platform limit, not a code defect. **Not re-verified as of 2026-11-04:** the shared-monitor contention between heavy `EvaluationLocalCache` reads and `appendBrainSnapshot`, the bare `except:` clauses that swallow `MemoryError`, and `_EVAL_JOB_CACHE` cleanup not being in a `finally`. The ~15k lines of new Paper/admission Kotlin have **not** been audited at all.

### Sigma de-rate — verified behavior and known blind spots (2026-08-25, pre-dates the v2 symmetric band — re-verify before relying on the quantitative claims below)

Execution-verified against live data on the original **v1, far-OTM-only** de-rate: the de-rate fired exactly as coded (formula, excess, and the negative-edge `raw × (2 − factor)` amplification all matched to 4 decimals). Two structural limits worth knowing before expecting it to change outcomes — the first is re-confirmed current as of 2026-09-03; the other two describe v1 specifically and have not been re-measured against v2:

- **It never touches IRON_BUTTERFLY — still true in v2.** Butterflies sell at-the-money and carry no `sigmaOTM`, so `_sigma_distance_penalty_components` returns `factor: 1.0`, `reason: missing_sigma` regardless of which side of the band would apply. IB has historically taken ~39% of primary picks — the de-rate is blind to all of them by design (absence of a sigma reading is deliberately not treated as a fault). Confirmed directly against a live 2026-09-03 IRON_BUTTERFLY primary row.
- **On an all-negative-EV menu it barely reorders (v1 finding, not re-measured for v2).** On 2026-08-25 it changed the #1 pick in only 2 of 34 snapshots. Its intended effect — demoting far-OTM candidates when *positive* edges compete — cannot manifest when nothing on the menu is positive. The v2 symmetric band adds a floor-side penalty that didn't exist when this was measured, so the reorder rate should be re-run before quoting this figure again.
- **It affects ranking only, never generation — still architecturally true.** Sole call site is `_pc2_paper_primary_sort_components` (`brain.py:15697`, calling `_sigma_distance_penalty_components` at `brain.py:15736`). Any change in *which candidates get generated* has another cause (e.g. 0-DTE expiry days generate only neutral structures at ~¼ normal volume).

GitHub Actions/CI status for this repo still cannot be verified from a working sandbox — see item 8 above.

## Typical tasks and where to touch

- **Change polling cadence / market hours** → `MarketWatchService.kt` (`startPolling`, `performPoll`).
- **New JS-exposed method** → add `@JavascriptInterface` to `NativeBridge.kt`, then re-inject via `MainActivity.injectNativeBridge()`. Keep it JSON-string in/out.
- **New Supabase table** → extend `SupabaseClient.kt` using `select/upsert/update` helpers; don't inline new OkHttp calls.
- **New notification type** → add a channel to `NotificationHelper.createChannels()` and a branch in `send()`.
- **Tweak ML features / model** → `ml_engine.py` (inference path) and `ml_train.py` (training path) must stay in sync on feature order; regenerate `app/src/main/assets/ml_model.json` and bump `versionCode` so the asset-copy block in `MainActivity` re-copies it.
- **Change PWA URL** → `MainActivity.kt` (search for `github.io/MarketVivi`).


## Implied-EV v1.2 Paper experiment (b504 / 2.6.73)
Paper-only, default off (`ev_experiment_mode`). Engine modules `app/src/main/python/implied_ev_v12.py` and
`ev_v12_*.py`; called from `brain.analyze` only for explicit Paper + observe/active (result key `implied_ev_v12`,
detached by `EvExperiment.detach` before anything else reads the result). Rule B exit = `RuleBExitPolicy.kt`
(parity vectors `app/src/test/resources/ev_v12/rule_b_vectors.json`, regenerate with `tools/ev_rule_b_vectors.py`).
Server contract: `supabase/migrations/20261013150000_ev_v12_paper_experiment.sql` (scratch suite
`tools/ev_db_suite/run.sh`). Design, storage bounds and phone checklist: `docs/ev_v12/README.md`.
Do not change v7 ranking/gates/sizing/exits/teacher fee from this code path.

### Implied-EV v1.2 review R2 (14 Oct 2026)
See docs/ev_v12/README.md "Review R2 corrections": native-owned acceptance (EvAcceptance), `entry_snapshot.ev_trade_uid` + unique index (trades_v2.id is bigint), Rule B ledger v2 ACK-after-readback, telemetry error contract, experiment trades excluded from all learning.

### Implied-EV v1.2 re-review C1–C5 (14 Oct 2026)
See docs/ev_v12/README.md "Re-review C1–C5 corrections": accepted outcome stays PENDING_ARBITRATION until remote proof (UNKNOWN_PENDING_ARBITRATION at the bounded timeout); manual and Rule B closes share one digest-proven conditional arbitration; PERSISTED acceptances are reconciled into native open_trades; durable acceptance-ledger quarantine; G5b forecast residual vs conditional pricing residual; checked FORWARD provenance; deterministic parity test.

### Implied-EV v1.2 re-review D1–D4 (14 Oct 2026)
See docs/ev_v12/README.md "Re-review D1–D4 corrections": atomic native manual close request (intent + patch in one save, refusal changes nothing, patchless legacy intent offered and withdrawn), RuleBExitPolicy.step never throws on MANUAL_CLOSED; canonical close-evidence digest; outcome ≤ 4096 B via staged compaction metadata; pricing diagnostic tau at the actual exit time.


## 2.6.77 / b508 — evening evaluation recovery (2026-10-16)

The 16 October phone logs showed 45-minute continuations followed by an OOM in `readJsonArrayFile` after local outcome computation. Evaluation now preflights the complete outcome file using per-identity content hashes, keeps the original evidence, persists bounded batches, and assesses compact produced identities against exact server readback (including the rejected-outcome table when required). Returned batches commit their local cursor before the cooperative budget check. Java reporting/aggregation and the G6 bridge consume files rather than loading the complete raw outcomes array. G6 retains its full-input canonical fingerprint while projecting metric fields. Python batches reuse a streaming snapshot cursor and batch-local chain indexes; the NF/BNF quote and path semantics are parity-tested. Fatal evaluation errors are recorded as actionable failure states; they do not mark labels saved or start C3.

Validation includes a >256 MiB outcome file replayed in a 64 MiB Java process. Historical outcome files remain recoverable; the update does not clear app data or change live trade ranking.

## 2.6.78 / b509 — chosen identity readback timeout (2026-10-17, prepared)

The b508 recovery read and validated all 19,320 outcomes for 16 October, but the companion identity query timed out (PostgREST HTTP 500 / PostgreSQL 57014). Read-only SQL confirmed 18,750 evaluation rows and 570 rejected rows; all 52 labelable frozen chosen identities matched both required tables. All 75 produced primary evaluation identities also had exact companion matches. Querying only companion `role=primary` succeeded with 75 rows, using the existing session/role index. The repair narrows only that companion proof; every primary/secondary/rejected produced identity still requires its authoritative table readback, and any readback error still blocks labels saved and C3.

Failure status now distinguishes unreadable proof from identities proven missing, retains the readback error code, and uses the current persistence assessment's count/preview together rather than mixing snapshot and candidate counts. APK, brain, PWA version labels and cache key are aligned. No database schema or production data was changed. This patch is prepared locally; GitHub publishing and full Android CI were blocked by write access during this session. Phone completion and signed release remain unverified.
