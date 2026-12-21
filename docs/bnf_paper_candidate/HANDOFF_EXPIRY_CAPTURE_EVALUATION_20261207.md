# Expiry boundary, 15:45 session clock, evening evaluation — response to the 7 Dec 2026 handoff

Bases reviewed: Marketapp `070f1d6c` (CI green, run 47761607031), MarketVivi `02317f5`. Branch heads verified equal to those SHAs before editing.

## 1. Confirmed defect: manual close after expiry — fixed at the final execution point
**Reproduced** on `070f1d6c`: position expiring 2026-12-29, quote stamped 15:29:59, `request_close_json` at 15:30:01 -> `EXIT` / CLOSED (the new test fails on the old code: `- EXIT / + SETTLEMENT_PENDING`).
**Cause**: `_manage_plan` checked expiry, `request_close_json -> _process_manual_close -> plans.close` did not, and `plans.close` accepted any non-CLOSED status (it would even close a SETTLEMENT_PENDING plan).
**Fix** (`bnf_market_state_v1.execution_window_refusal`, `bnf_decision_plan_v1`):
* one definition of "contract is trading": window `[09:15:00, close)` IST on a session day; close = 15:30:00 for the contract expiring that day, otherwise 15:45:00 from 2026-12-07 (15:40:00 before). The close instant is outside the window; fails closed on an uncovered year.
* `plans._fills` (shared by admit, monitor, close, expiry market-exit evaluation) refuses every entry/exit fill outside the window, whoever calls.
* `plans.close` and `plans.monitor`: inside the store lock, an open plan at/after its cessation becomes `SETTLEMENT_PENDING` (no fill, no P&L, `EXPIRED_WITHOUT_EXIT`); a SETTLEMENT_PENDING plan is never market-closed; other states raise `PLAN_NOT_OPEN`.
* `_process_manual_close` records the request as `REJECTED_NOT_CLOSABLE`, returns action `SETTLEMENT_PENDING`; settlement booking is unchanged (one official value, once).
Tests `tests/test_bnf_expiry_boundary_v1.py` (15): 15:29:59 closes; 15:30:00 and 15:30:01 (quote age 1–2 s) -> settlement pending, no close row in outbox; stale quote before cessation -> EXIT_PENDING then the post-cessation poll wins; replay/restart/late polls/recover/direct `plans.close`/`plans.monitor`; entry fills refused; a contract expiring LATER on the same day is still fillable at 15:30:01 and 15:44:59 and refused at 15:45:00; historical 15:40 rule on 2026-12-04; after-expiry, before-open, weekend, 2027; hedged two-leg: not closed after cessation, both legs closed at 15:29:58.

## 2. Session and capture: one date-aware clock
New `SessionClock.kt` (reads the dated regimes already in `ResearchCalendar`: R0 15:30, R1 15:40 to 2026-12-04, R2 15:45 from 2026-12-07; R2b unknown -> keeps 15:45, `regimeVerified=false`). Contract closes: expiring 15:30, others 15:45. The owner's 15:40 exit preference is `SessionClock.OWNER_EXIT_PREFERENCE_HH_MM` — a preference, not an exchange rule and not an entry cutoff (none is applied).

| Site (was 15:40 constant) | Now |
|---|---|
| `MarketWatchService` isMarketOpen / next slot / slot key / post-close handoff / session integrity + expected slots | `SessionClock` by date (78 slots to 2026-12-04, 79 from 2026-12-07) |
| `NativeBridge` coverage, expected-by-now, final-slot integrity | same |
| `MarketOpenScheduler.currentStatus` | dated close |
| `CaptureContracts` slot identity / `sessionOfKey` / origin bucket | ordinal range by DATE (`2026-12-04|79` rejected, `2026-12-07|79` valid) |
| `PositionTickService` session active (legacy open-position marks) | dated close |
| `PositionQuoteValidity` session gate | unchanged 15:30 before 2026-12-07; from then the contract's own close (expiring 15:30, others 15:45), 15:30 where unstated; basis string recorded |
| `SpotProvenance.sessionPhase` | `DERIVATIVES_ONLY_TO_15_45` from 2026-12-07 |
| `ResearchCalendar.liveDriverGap` | no longer excuses the 15:45 slot (the driver polls it); R1 value kept as `APP_POLL_DRIVER_LAST_MINUTE_R1` |
| Evening review due (`IndexAuthorityContext.dailyReviewDue`, Python `daily_review_ledger_v1.due_hm`) | after the dated last slot (15:45 from 2026-12-07) |
Late/absent data stays reported by the existing counters (`MISSED_SLOTS`, `FINAL_SLOT_MISSING`, restart/delayed poll semantics unchanged); only the expected set is date-aware.
**Not changed, said plainly**: entry by the forecaster is refused at/after 15:30 (`ENTRY_AT_OR_AFTER_SESSION_CLOSE`, variance clock = cash index session; the index is CAS-frozen 15:15–15:35 and unobserved after 15:30), so non-expiring contracts are *tradable* to 15:45 but the model only *enters* before 15:30; this is a model limitation, not a 15:40 cutoff. `CloseOpenCapture` windows (15:10–15:30) are cash-close evidence, unchanged. Brain H2 teacher evaluation windows (15:15–15:40) are historical labelling windows, unchanged. Special sessions: only the sourced 8 Nov 2026 Muhurat is encoded; no other special session after 7 Dec was found in a primary source (searches returned press coverage of the 15:45 change only), so any other special day is `PENDING_CIRCULAR`/no slots by the existing calendar; the holiday calendar covers 2026 only and fails closed for 2027.

## 3. Evening evaluation
**Finding (verified in source)**: `NativeBridge.dailyReviewRun` / `IndexAuthorityIo` read only `prefs.closed_trades`; the BNF plan store (`bnf_paper_v1/plans`) and its outbox were not an input, and the PWA does not write BNF plan closes to `closed_trades`. So a BNF close never reached the review.
**Fix**: `bnf_paper_entry_v1.review_outcomes(files_dir, session)` reads the plan store (hash-verified) as of the END of the session; `brain.daily_review_run` merges it through the neutral read-only reader `daily_review_bnf_source_v1` (brain keeps no import edge into the BNF authority; `daily_review_merge_bnf`) with the manual input and single-leg outcomes. Rules: only admitted plans are rows (an unchosen recommendation is never P&L); closed that session -> resolved row with the close's own net and `entry_fee + exit_fee`; open/EXIT_PENDING/SETTLEMENT_PENDING at session end -> unresolved row (visible daily, counted nowhere); closed on an earlier day -> no row, so a multi-day position counts once, in its exit session; official settlement with unverified costs keeps its net but fees = unknown -> the segment's net is `UNKNOWN`, never invented; a manual row carrying the same position/decision id is dropped and listed (`bnf_manual_duplicates_dropped`); unreadable store is `UNREADABLE:<error>` in the report inputs; if the (evidence-only) index authority history is missing but BNF positions exist the review is still written with `authority_history_status=UNAVAILABLE_BNF_ONLY`. Deterministic in the store: reruns, duplicate close events, interrupted upload, restart cannot change it (the outbox is not read).
PWA: the Daily-review card already renders any group; its inputs line now names the BNF store status/rows/dropped duplicates (`tests/test_bnf_review_inputs.mjs`).
Trace (real Dec-4 captures, synthetic clock): `EVENING_REVIEW_TRACE_20261207.json` (`tools/bnf_review_trace.py`): decision `bnfd1_6930…` ENTER LONG_CE -> admission `bnfa1_d451…` -> manual close -> outbox keys `decision__/admission__/close__` -> review row (net -192.42, fees 132.42) -> report group `BNF_PAPER:LONG_CE`.
**Learning (verified)**: the report states `learning_status = NOT_APPLICABLE_NO_MODEL_TRAINING`; `ml_train.py`/`ml_engine.py` do not read BNF plans, and BNF forecast artifacts are fitted offline by `tools/bnf_artifact_job.py` from captures, not from Paper outcomes. Feeding outcomes into any model is future work and not enabled.
Tests `tests/test_bnf_review_outcomes_v1.py` (10).

## 4. Single authority / owner requirements (unchanged and re-verified)
No decision path was added or reconnected. Per-trade cap: the owner's ₹25,000 is the `max_per_trade_capital_rupees` budget, enforced at selection and re-gated at admission from settings (test: a 25,000 cap blocks the ₹36,040 LONG_CE; no hard-coded number or blanket percentage). Note the earlier handoff said "no blanket ₹25,000 cap"; both are consistent only if ₹25,000 is the owner's setting, which is how it is implemented — please confirm.

## 5. Not verified
No device/emulator/WebView run; Kotlin beyond `SessionClock` (compiled and tested locally with kotlinc: 4 tests) relies on the Gradle CI; no live Upstox/Supabase; the MarketWatchService poll loop was edited but not executed on a phone; special sessions beyond Muhurat unsourced; 2027 calendar absent.
