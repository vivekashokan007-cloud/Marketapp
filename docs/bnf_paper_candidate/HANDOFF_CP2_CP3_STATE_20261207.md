# Handoff checkpoints 2 and 3 — authority, deployment state, end-to-end trace (2026-12-07)

Evidence classes: **Fixture** (Python/JVM, labelled synthetic or re-timed real captures), **Browser-substitute** (real PWA in headless Chromium → real Python through a local bridge), **JVM** (kotlinc + JUnit), **CI** (the repository's review-validation workflow: Gradle compile + full Python/Android unit suites), **Read-only live** (SELECT-only against the production Supabase project, today), **Not run** (device, emulator, live Upstox, signed build).

## CP2 — one authority (see AUTHORITY_MAP_20261207.md)
Index-direction authority (Bank Nifty-only by scope) is demoted to evidence; all legacy entry/notification paths are closed or removed; existing positions keep their own owners. Evidence: `test_bnf_single_authority_v1` (10 tests: one decision id across card/event/admission/position/uploads; closed gate; no IDX alerts; agent cannot announce an entry; position alerts still routed; **a pre-cutover single-leg position and a new BNF plan each close exactly once under their own owner and do not touch each other's store**; import isolation), Kotlin coordinator refusal test, full Python suite (2523 at the time of the run) and all PWA node tests (3 failures identical at the base commit: `test_ev_v12_pwa` 1, `test_open_trade_commands_protocol` 2). CI compile caught one unqualified helper call (fixed in `0e80ca75`).

## CP3 — present deployment state, verified (not assumed)
| Item | State today | How verified |
|---|---|---|
| `public.bnf_paper_events` (owner-scoped Paper event table) | **absent** in production; 0 policies | read-only SELECT on information_schema / pg_policies |
| Forecast publisher workflow `bnf-artifact-publisher.yml` | **not on `main`**; only on the review branch, inert (no cron, enable variable) | Actions API: not among the repository's workflows; file 404 on `main` |
| Repository variable / secrets for the publisher | **unknown** — the proxy refuses the Actions variables API (403) | GitHub API |
| Forecast bundle rows `app_config.bnf_artifacts_*` | **none** | read-only SELECT |
| Production **input compatibility** of the publisher | **was broken, now fixed in code**: `ml_brain_snapshots.context_json` has carried no `bnfChain` since 2026-08-14 (0 of 77 polls on 2026-12-04). Chains live in `ml_option_chain_snapshots` (≈450 rows/poll: expiry, strike, CE/PE, bid, ask, instrument_key, `option_greeks_json.iv`; 26 polls already on 2026-12-07). The job now reads that table (paged, one panel row per slot and expiry; the table's `poll_ts` is the availability clock because `context_json.now_ms` is null) | read-only SELECTs; `test_bnf_artifact_job_v1::ProductionTableSource` (3 tests: table-only run reproduces the research bundle numerically; paging at 37 rows; literal production rows parse) |
| Native consumption | `BnfDecisionCoordinator.prepareInputs` → `SupabaseClient.getAppConfigString` → `BnfAppConfigCodec` → installer; card shows own/reused/refused artifacts with original fit session, cutoff, age, DTE | JVM + Fixture; the OkHttp call is **Not run** |

**Automatic delivery path (no evening upload):** GitHub Actions publisher (nightly, after the session) → `app_config` `bnf_artifacts_<next session>` → phone fetches at the first poll of the session → installs and shows provenance. It is complete in code and tested against production-shaped input; **it is not deployed**. The deployment actions are the owner's (existing approval gate): merge the workflow to `main`, set the two secrets and `BNF_ARTIFACT_PUBLISHER_ENABLED`, run once with `publish=false`, then enable the cron. Until then the card WAITs with `FORECAST_ARTIFACT_UNAVAILABLE`, open positions are still managed.

**Migration and authenticated sync:** `supabase/migrations/20261206120000_bnf_paper_events.sql` is prepared and verified against real PostgREST 12.2.3 + JWT (owner isolation, refreshed/expired/tampered sessions, restart, idempotent retry, immutable payload); **not applied**. Note for the owner: it uses `create policy`/`create trigger` without `if not exists`, so apply it once (re-running it would error rather than duplicate).

## CP3 — end-to-end trace (Browser-substitute; `E2E_TRACE_20261207.json`, 48 checks, 0 failed)
Forecast artifact installed → live-shaped captures → WAIT with named binding reason (no rate) → owner enters limits and the Paper account through the card → ENTER card with exact legs, managed value + bound, margin, thesis → tap (bridge returns at once, worker refreshes quotes) → admitted under the decision id → upload interrupted (rows queued, visible) → restart → retry sends each row once → HOLD beyond the original outlook → exit on target, one close row → hedged position: exit pending while one leg lacks a quote, then one paired close → changed recommendation expires an old tap → expiry/settlement booked once → manual close from the screen → Paper-account regression (₹245,000). Honest reasons appear whenever inputs are missing. Real Python authority; fake local network sink; the Android service, WebView, Chaquopy and notifications are **Not run**.

## Operational measurements
Poll time/memory: container only (CPython 3.11, 4 vCPU): 4.0 s / 78 MB for the real 8-horizon bundle at 8 strikes each side (was 38.4 s / 264 MB), with work budget 60 s < the 90 s Python timeout; dynamic strike widths and stop/target crossing checks are unchanged. **Target phone: not measured.**
CI compile: see the chat message for the run on the final commit.

## Not complete
Hold-to-settlement in production (rules unverified; see HANDOFF_CP1…); publisher and migration deployment; device/emulator lifecycle; live Upstox margin response; target-phone timing; signed candidate. The blueprint is **not** complete.
