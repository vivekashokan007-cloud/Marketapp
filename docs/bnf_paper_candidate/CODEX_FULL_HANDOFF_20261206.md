# BNF Paper candidate — full Codex hand-off (2026-12-06)

This is the complete, self-contained explanation of the Bank Nifty Paper work on branch
`review/claude-bnf-paper-impl-20261206`: where it came from, what it does, what is verified,
what is deliberately gated, and exactly what integration remains. Read this top to bottom before
continuing; it assumes no prior context.

---

## 0. One-paragraph summary

There is now **one** BNF recommendation + position-lifecycle authority, implemented in Python
and driven from Android through JSON bridges. It forecasts exact-contract premiums from joint
forward/IV scenarios, compares bought CE, bought PE and fully hedged debit/credit verticals on
the same decision basis, and emits a single ENTER/WAIT decision with stop, target, outlook and
reasons. An admitted Paper position is monitored on a dual P&L basis and exits on stop, target,
confirmed thesis invalidation, or the expiry deadline, holding for hours/days as the forecast
supports. The Python is complete and tested (253 BNF tests green). The Android coordinator is
written but not compiled here; the PWA (MarketVivi) and the device end-to-end run remain. Real is
disabled throughout; manual Paper is untouched; expiry cash-settlement is fail-closed until its
rules are verified.

---

## 1. Repo, branch, SHAs

- Repo `vivekashokan007-cloud/Marketapp`.
- Branch `review/claude-bnf-paper-impl-20261206`, stacked on the Codex outlook branch
  `c769f867` (**not** force-pushed — keep building on it).
- Commit chain: `e29d1d9` (section-8 research) → `cba15f5b` (section-8 revision) → `c769f867`
  (Codex outlook: `bnf_projection_v1`, continuation monitor, JSON bridges) →
  **`bb280840`** (CP1 lifecycle completion) → **`87a044ae`** (CP2 bridges + coordinator + fail-closed
  settlement) → docs commits (`fb78b1e7` manifest, `35aa9c3b` terse hand-off, this file on top).
- **Code HEAD to build from: `87a044ae`.** Any file's bytes: `git show 87a044ae:<path>`.
- PWA repo **MarketVivi** is separate and not in this session's scope. Phone candidate per the
  handoff: native `f4bdd9ea`, PWA `5a7196ca`, v2.6.123 / b554 — confirm and preserve its
  stability fixes when integrating.

---

## 2. How this came to be (context you need)

1. **Section 8 research (Gemini REVISE review)** produced the legacy BNF evidence adapter, the
   27-session panel, a walk-forward out-of-sample scorer, and a frozen challenger comparison. Two
   results matter here:
   - The "intervals 3–6× too wide" claim was **retracted** — the `sd_ratio` metric was invalid.
     Corrected scoring showed the `next_session` return distribution is roughly calibrated and the
     *same-day* horizons were the over-wide ones.
   - The entry-IV-scaled challenger (`M2X_VOL_SCALED_v1`) **lost**: it narrowed intervals ~25–30%
     and **under-covered** at every horizon out of sample. So it is kept **out of the
     recommendation path** (governing override). The recommendation path uses **unconditional M2X**.
2. **Owner governing assignment (2026-12-06)** then asked for a working Paper candidate: one BNF
   recommendation in the existing Trade card; remove the fixed 1:2 reward floor and the blanket
   10%/₹25,000 capital cap; dynamic holding through sessions (09:45 and the outlook are
   reassessment points, not forced exits); stop/target fixed at entry; exit on stop/target/confirmed
   thesis break; preserve both spread legs, pending intents and restart recovery; keep manual
   Paper, keep Real disabled.
3. **Codex outlook branch (`c769f867`)** already implemented most of the forecasting/lifecycle
   scaffolding (per-session horizons, incremental continuation basis, the JSON bridges). This
   branch **builds on it** rather than reimplementing.

---

## 3. Architecture — the single authority

```
             (off-phone fit)                     (native poll, every ~5 min)
  historical evidence ──► sealed forecast        V3 option-chain captures ──┐
                          artifacts  ──────────────────────────────────────┤
                                                                            ▼
 bnf_projection_v1.project_json(request) ─► ONE decision (ENTER/WAIT) ─► Trade card + Supabase
                    │  uses unconditional M2X per horizon; fail-closed on unsupported durations
                    ▼
 bnf_action_selector_v1.select(dynamic=True)  CE / PE / hedged verticals on SHARED scenario paths
                    │  gates: positive after-cost LCB (NO 1:2 floor), VaR10/worst-case/portfolio
                    ▼                           budgets (owner, UNSET→WAIT), affordability, support
 bnf_decision_plan_v1.build_decision ─► exit_contract {thesis, stop_px/target_px, outlook≠deadline}
                    │
   admit_json ─────┼─► admit()   Paper position from fresh V3 snapshots only (Real disabled)
   monitor_captures_json ─► forecast_and_monitor()  dual P&L basis, §2.2 invalidation
   close_json ─────┼─► close()   paired two-leg close; EXIT_PENDING if any leg lacks liquidity
   recover_json ───┘   restart recovery of pending plans
```

Module roles (all under `app/src/main/python/`):

| Module | Role |
| --- | --- |
| `bnf_market_state_v1.py` | exact-contract master, V3 broker snapshots, `build_state`, `admission_evidence`/`admission_fill` (V3-only), `tau_years`, `normalize_capture`, `expiry_close`. |
| `bnf_premium_forecaster_v1.py` | `black76`, `solve_iv`, `supported_horizons`, `projection_horizons` (the per-session ladder to expiry), `_require_evaluable`. |
| `bnf_scenario_engine_v1.py` | `m2_pairs_from_observations`, `fit_m2_cross_expiry` (M2X; **optional sealed `overnight_variance_share`**), `scenario_set(..., calendar=)`, `evaluate_structure`, `policy_outcomes`, session-clustered `stats`, `surface_refusal`, strict JSON hashing. |
| `bnf_action_selector_v1.py` | `candidate_structures` (CE/PE/verticals), `evaluate_candidate`, `gate` (**no 1:2 floor**; positive LCB), `path_policy`, `policy_bootstrap`, `_thesis` (thesis + stop_px/target_px), `unset_budgets`. |
| `bnf_decision_plan_v1.py` | `build_decision`, `admit`, `continuation_forecast`, `monitor`, `forecast_and_monitor`, `close`, `recover`, and the JSON bridges `project`-side consumes. Durable hash-chained plan store. |
| `bnf_projection_v1.py` | `project`/`project_json`: the foreground/background coordinator boundary; one result over all expiries/horizons/structures. |
| `bnf_legacy_evidence_v1.py` | legacy bnfChain → normalized evidence (research clock); used to fit artifacts off-phone. |
| `ev_v12_fees.py` | dated `one_side_fee`; **fail-closed `settlement_fee` + `settlement_available()`** (Mechanism B gate). |
| `ev_v12_calendar.py` | sessions, expiry rule, `CalendarUnavailable` (2027 fails closed). |

`app/src/main/java/com/marketradar/app/BnfDecisionCoordinator.kt` is the Android coordinator
(details in §7).

---

## 4. Decision & lifecycle semantics (what to preserve)

**Decision (`build_decision`).** Produces `exit_contract` with:
- `initial_outlook_ms` (the forecast's chosen holding horizon) **decoupled from** `deadline_ms`
  (expiry guard). The outlook is an expectation, never a forced exit.
- `thesis` (machine-readable): `direction_sign`, `expected_forward_move_pts`,
  `expected_iv_change_volpts`, `initial_outlook_ms`, `initial_lcb_rupees`, `initial_prob_profit`,
  `initial_prob_target_first`, `initial_ev_rupees`, `entry_forward`, `entry_atm_iv`
  (currently `null` with `entry_atm_iv_status=ATM_IV_STATE_NOT_IMPLEMENTED` — Gemini's
  `atm_iv_state()` is unbuilt; do not guess it).
- `stop_px`/`target_px`: executable net-exit-premium points, **display only**; the binding stop/
  target checks are in **rupees** (`planned_stop_rupees`/`planned_target_rupees`).

**Monitor (`monitor` / `forecast_and_monitor`).** Two strictly separate P&L bases per tick:
1. **Total-from-entry `V_now(t)`** (close right now, after actual entry + current exit fee) — the
   ONLY basis for the binding stop (`V_now ≤ L0`) and target (`V_now ≥ T0`).
2. **Incremental-from-now `ΔΠ_hold(t)`** (continuation) — hold-from-here vs close-now, with
   incremental mean, session LCB, VaR10 and continuing win-probability.

**Exit precedence (unchanged, keep this order):**
`EXIT_DEADLINE`/intent → `EXIT_STOP` (checked before target; a gap fills at the gapped quote,
never at L0) → `EXIT_TARGET` → `EXIT_THESIS_INVALIDATED` → `HOLD`.

**§2.2 thesis invalidation (completed in CP1).** On the incremental basis:
- (1) negative continuation edge: `μ_Δ < -N_spread` (round-trip spread only; fees already in both
  bases), **OR**
- (2) regime break: incremental `LCB_Δ < 0` **and** (`VaR10_Δ < -remaining_risk_limit`, or
  `V_now + VaR10_Δ < L0` with `p_win(t) < 0.5·p_win(t0)`),
- confirmed over **2 consecutive fresh ticks** (anti-whipsaw), **except** a **1-tick gap/flash**
  exit when `μ_Δ < -2·N_spread` **and** the forward crossed the thesis direction.
- **Critical plumbing:** `continuation_forecast` returns `lcb_rupees`/`var10_rupees`/
  `prob_target_first`/`forward`, and `_remaining()` **preserves** them. If you edit `_remaining`,
  keep those keys or the regime/gap branches silently die.

**Two-leg integrity & restarts.** A hedged spread never closes one leg: `_fills` requires
simultaneous liquidity on all legs; otherwise the plan stays `EXIT_PENDING` with a durable
hash-chained `EXIT_INTENT`, retried next tick. `recover()` verifies the chain and re-arms pending
plans. Close is at-most-once.

---

## 5. JSON bridges (the Android↔Python contract)

All take the plan-store dir (`filesDir/bnf_decision_v1`) where stateful, and a native `now_ms`.

| Bridge | In | Out |
| --- | --- | --- |
| `bnf_projection_v1.project_json(request_json)` | `{cutoff_ms, states[], artifacts{}, budgets, margin_evidence, open_worst_case_rupees, allow_research_clock_forecast_artifacts}` | `{holding_opportunities, premium_projections[], selection, decision}` |
| `bnf_decision_plan_v1.admit_json(d, request_json, now_ms)` | `{decision, captures[], external_open_risk_rupees}` | `admit()` result (ADMITTED / ALREADY_ADMITTED / refusal) |
| `bnf_decision_plan_v1.quote_targets_json(d)` | — | `{plans:[{plan_id,status,expiry,instrument_keys}]}` |
| `bnf_decision_plan_v1.monitor_captures_json(d, request_json, now_ms)` | `{plan_id, captures[], rate, rate_provenance, scenario_set?}` | `forecast_and_monitor` result + `state_refusals`/`continuation_refusal` |
| `bnf_decision_plan_v1.close_json(d, request_json, now_ms)` | `{plan_id, close_id, trigger, captures[]}` | `close()` result (CLOSED / EXIT_PENDING / ALREADY_CLOSED) |
| `bnf_decision_plan_v1.recover_json(d, now_ms)` | — | `recover()` result |

`captures[]` are raw `{meta, body}` V3 records, normalized by `bnf_market_state_v1.normalize_capture`.
`admit_json`/`close_json` build **fresh exact-contract V3 quotes** from captures; a key with no
fresh two-sided snapshot is simply absent, so admit/close **fail closed** rather than fabricate.

---

## 6. Owner authorizations encoded (2026-12-06)

- **Real disabled.** `admit_json` passes `real_enabled=False`; no real path exists.
- **Manual Paper untouched.** This authority owns only the `bnf_decision_v1` store, a different
  directory from the manual single-leg Paper store.
- **Legacy-clock forecast may recommend; execution V3-only.** `project_json` accepts
  `allow_research_clock_forecast_artifacts` and records it in `model_notes.forecast_clock_authorization`.
  Admission/close still require a fresh `BROKER_SNAPSHOT_V3`. (Set the flag true in the coordinator.)
- **Unattended exits.** Auto-close on `EXIT_STOP`/`EXIT_TARGET`/`EXIT_THESIS_INVALIDATED` when the
  market is open with fresh quotes (including before 10:00 IST). **09:45 is a reassessment, never a
  forced exit.** No quotes → `EXIT_PENDING`, retried. The coordinator gates this on
  `Market.unattendedExitsEnabled()` (owner toggle; default on per the authorization) and
  `Market.isOpenWithFreshQuotes(now)`.
- **No 1:2 floor, no blanket cap.** Admission is on a positive after-cost LCB; budgets are explicit
  owner settings (`UNSET → WAIT`); ₹2.5 lakh is reference only, never a fallback balance.
- **Expiry.** Mechanism A (market exit) works via the deadline/close. Mechanism B (hold through
  official cash settlement) is **unavailable** until verified; see §8.

---

## 7. `BnfDecisionCoordinator.kt` (written, NOT compiled here)

One decision + lifecycle authority driving the bridges. Self-contained: depends only on the
bridge contract plus four injected seams you implement in `MarketWatchService`:
- `PyBridge.call(module, fn, *args)` → `PyTimeout.callWithTimeout(PY_KEY, PY_TIMEOUT_MS) {
  Python.getInstance().getModule(module).callAttr(fn, *args).toString() }` (null on timeout).
- `Clock.nowMs()`.
- `Market.isOpenWithFreshQuotes(now)`, `unattendedExitsEnabled()`, `externalOpenWorstCaseRupees()`.
- `Sink.renderTradeCard(decision)`, `persist(kind, decisionId, body)`, `capturesFor(keys, now)`.

Methods: `decideAndRender(projectionRequest)`, `admit(decision, externalOpenWorstCase)`,
`monitorTick(rate, rateProvenance, scenarioSetByPlan)` (auto-closes per the unattended rules),
`recover()`. It catches `Throwable` (not `Exception`) so a Python/JNI error or OOM can't abort the
poll or the WebView bridge (known-issue #9).

---

## 8. Remaining integration (yours)

1. **Compile** `BnfDecisionCoordinator.kt` via the signed-release workflow (no Android SDK in the
   review env).
2. **`MarketWatchService.kt` call sites:** construct the coordinator with
   `File(filesDir,"bnf_decision_v1").absolutePath`; implement the four seams; after
   `runBrainAnalysis` call `decideAndRender`, then `admit` on ENTER (pass a **real**
   external-open-risk figure = legacy + manual Paper worst case, never a guess); `monitorTick` each
   poll; `recover()` on boot.
3. **Projection request builder:** V3 `states` (from `build_state`), off-phone **fitted artifacts**
   (sealed, causal), owner `budgets` (`UNSET→WAIT`), `margin_evidence`, `open_worst_case_rupees`.
   Fitting the artifacts and the budget-settings UI are their own tasks.
4. **`Market`/`Sink` impls:** market-hours/quote-age from existing logic; unattended toggle;
   Trade-card render via the existing single-card WebView path showing entry price/spread, forecast
   exit range + supported duration, expected net rupees, stop/target (rupees **and** px), direction
   and the ENTER/HOLD/EXIT/WAIT reason; `persist` via `SupabaseClient.upsert("trades_v2", body,
   onConflict=<decision_id key>)` idempotent, plus a `supabase/migrations/` entry if columns are new.
5. **PWA (MarketVivi, separate repo):** render the one card; **no parallel suggestion engine**.
6. **Device end-to-end** through the ordinary Trade entry point: one decision → one persisted Paper
   position → managed exit, with restart + sync retries keeping a single position and one close.
   **CP2 is not complete until the ordinary app path actually invokes the coordinator** (owner's bar).

See `docs/bnf_paper_candidate/CP2_INTEGRATION.md` for the same list with signatures.

---

## 9. Expiry — what's done and what to verify

- **Done (rule-independent):** `ev_v12_fees.settlement_fee()` is fail-closed (raises
  `SETTLEMENT_RULES_UNVERIFIED_MECHANISM_B_UNAVAILABLE`), `settlement_available()` is `False`,
  `SETTLEMENT_UNVERIFIED_ITEMS` lists what's missing. Mechanism A rides the existing deadline/close.
- **To verify before enabling Mechanism B** (could not be confirmed from the review env):
  - SEBI CAS 2.0 split index-F&O close times (15:45 non-expiry vs 15:30 expiry day) and the
    effective date — then update `ev_v12_calendar`/`expiry_close`; the split is **not** hardcoded now.
  - Exercised-ITM option STT on intrinsic (design says 0.15%; the 0.15% **sell-side premium** STT
    from 2026-04-01 is already in the rate table) and 0% on short assignment / OTM expiry.
  - Upstox NRML exercise/assignment brokerage + RMS auto-square-off rules.
  - An automated source for NSE's official BANKNIFTY 15:00–15:30 VWAP final settlement value
    (distinct from the CAS 15:30–15:40 close).
  Then set `SETTLEMENT_RULES_VERIFIED=True`, implement `settlement_fee` against the reviewed rates,
  and add the Paper ledger fields (`close_mechanism`, `settlement_index_price`, `settlement_source`,
  `per_leg_settlement_status`, `exercise_stt_rupees`, `slippage_vs_trigger_rupees`).
- **Multi-session horizon exit convention:** `session_exit_ms` currently exits at the same clock
  time on D+N, not the design's 09:45 / close-guard ladder, and expiry-day checkpoints (E 15:15 /
  15:30) are not in the ladder. Deferred to the verified-calendar work. On current evidence most
  multi-session durations report UNSUPPORTED (fail-closed), so recommendations are short-horizon or
  WAIT until fresh V3 capture accumulates — correct, not a defect.

---

## 10. Verification — how to reproduce

```
cd app/src/main/python
python3 -m compileall -q .
python3 -m unittest discover -s tests -p "test_bnf*.py"      # 253 tests OK
```
Key new tests: `tests/test_bnf_paper_lifecycle_v2.py` (lifecycle + bridge round-trip on real
`captures_20261204.json`), `tests/test_bnf_expiry_settlement_gate_v1.py`,
`tests/test_bnf_s8_revision_v1.py`. Pytest is unavailable in the review env; `unittest` is the gate
here, the signed-release workflow is the Kotlin/Android gate.

---

## 11. Design points to confirm (Gemini / owner)

1. Recommendation path stays **unconditional M2X** until a scaled variant demonstrably improves
   coverage out of sample.
2. Legacy research-clock forecast authorized to recommend with V3-only execution (vs stay WAIT
   until fresh V3 capture).
3. Unattended-exit trigger set and the no-quote → EXIT_PENDING rule.
4. Mechanism A vs B default once the expiry rules are verified.

Nothing here is activated; decisions carry `RESEARCH_ONLY` / `NOT_ACTIVATED_OWNER_APPROVAL_REQUIRED`.
No APK from this branch — use the existing owner approval gate.
