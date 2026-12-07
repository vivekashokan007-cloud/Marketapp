# Audit checkpoint 2 — affordability, async fresh-quote tap, manual close, sync (2026-12-07)

Every result below names its evidence class: **Fixture** = Python/JVM test on a synthetic or captured fixture;
**Browser-substitute** = real Trade screen in headless Chromium driven through a synchronous local bridge to the real Python;
**Stub type-check** = kotlinc against stubs for Android classes; **Not run** = needs a device / live broker.

## Item disposition
| Audit | Change | Evidence |
|---|---|---|
| #7 capital | `capital_state` (BROKER_FUNDS fresh ≤15 min, or explicit Paper `paper_account` balance + realized P&L after `as_of`); admission refuses `AVAILABLE_FUNDS_UNAVAILABLE` / `AVAILABLE_FUNDS_STALE` / `INSUFFICIENT_AVAILABLE_CAPITAL`; reservation (`capital_reserved`, derived from OPEN/EXIT_PENDING/SETTLEMENT_PENDING plans) is separate from worst-case loss and is checked atomically under the store lock, so concurrent admissions cannot spend the same rupees; released exactly once at close | Fixture `test_bnf_capital_close_v1.py` (18), browser scenarios 5–6 |
| #8 fresh quotes on tap | tap registers a durable PENDING request and returns; the worker refreshes funds, fetches V3 quotes for the selected exact legs, refreshes margin, then admits at post-refresh time; a changed decision expires the tap | Kotlin coordinator tests (12: tap 120 s after the poll, failed refresh, duplicate, restart); browser trace |
| #10 close | `bnf_close_request_v1` ledger; processed before the HOLD early return; `EXIT_MANUAL`; one spread leg without a quote keeps the exit PENDING; repeated callbacks → one close | Fixture + browser scenarios 5–6 |
| #11 monitoring | stop/target/manual exit independent of entry-quality and artifact gates; thesis confirmation accepts 150–600 s at the 300 s cadence (296 s passes; duplicate and long gap refuse); deadline decision (market exit vs eligible settlement) taken **before** exit intent/notification; one settlement-rules registry (`bnf_settlement_rules_v1`) shared by `bnf_expiry_v1` and `ev_v12_fees` | Fixture |
| #12 | partial budget saves with field-level messages and retained rate provenance; unsent outbox rows visible on the card (`sync`); owner-scoped sync through real PostgREST + JWT | Browser-substitute; PostgREST suite below |
| #15 | `refreshFunds` removed from coordinator construction; bridge methods only register durable state and return; settlement-value save queued to the worker | Stub type-check of wiring, Kotlin tests |

## Verified against official Upstox documentation (read 2026-12-07)
- Funds: `GET https://api.upstox.com/v2/user/get-funds-and-margin`, **no segment parameter documented**; `data.equity.available_margin`; since 19 Jul 2025 `equity` holds the combined funds and `commodity` is zeroed. The earlier `?segment=SEC` query was removed from `BnfBrokerInputs`.
- Margin: `POST /v2/charges/margin`, body `instruments[]` {`instrument_key`, `quantity` (multiple of lot), `transaction_type` BUY|SELL, `product` I|D|CO|MTF}, max 20 instruments; response `data.required_margin`, `data.final_margin`, per-instrument `data.margins[]`.
- **Not verified**: a live response (no broker credential in the authoring environment) — in particular that `final_margin` for a BUY+SELL Bank Nifty spread basket already reflects the hedge benefit. The code refuses a missing/non-finite figure and stamps source/as-of; the first normal-install poll will show the real figure on the card (`margin` evidence). Fixtures are labelled SYNTHETIC.

## PostgREST + JWT (`tools/bnf_db_suite/rest_suite.py`, PostgREST 12.2.3, PostgreSQL 16, throwaway cluster)
15 checks: the app's exact upsert shape (`on_conflict=owner_id,decision_id,kind`, `Prefer: resolution=merge-duplicates`); retries leave one row; a different payload is refused; another account reads/changes nothing and cannot write as the owner; delete not granted; anonymous and anon-role tokens refused; **expired → 401, tampered signature → 401**; a refreshed token for the same user writes under the same owner; the same retry after a PostgREST restart stays idempotent. Plus the 25 SQL-level checks. Limits: JWTs are minted locally with the PostgREST secret (GoTrue and the hosted project are not exercised); the Android HTTP stack is not exercised (`SupabaseClient.upsertStatus` maps 401/403 → AUTH_EXPIRED, transport failure → NETWORK_UNAVAILABLE and keeps the row queued — Fixture/stub type-check only).

## Migration deployment status
`supabase/migrations/20261206120000_bnf_paper_events.sql` is **prepared, tested on a scratch cluster, NOT applied to production**. Exact deployment action for the owner: apply it with the normal migration path (`supabase db push` or the SQL editor), then confirm with `select count(*) from pg_policies where tablename='bnf_paper_events'` (expect the owner-scoped policies) and run one Paper tap with the G1 session flag on; until then the outbox keeps rows queued (visible on the card as unsent).

## Commands (all run 2026-12-07 in this container: 4 vCPU, CPython 3.11.18, PostgreSQL 16.15)
- `python -m unittest discover -s tests -p 'test_bnf*.py'` → 349 OK; `test_ev_v12*.py` → 106 OK.
- `POSTGREST_BIN=<path> tools/bnf_db_suite/run.sh` → 25 + 15 checks, 0 failed.
- Kotlin (kotlinc 1.9.22 + JUnit, JVM, not Android): `BnfDecisionCoordinatorTest` 12/12, `BnfBrokerInputsTest` 5/5.
- Browser: `BNF_PY_DIR=… node tests/browser/bnf_paper_trace.mjs out.json` → ALL PASSED (6 scenarios).
- Not run: Gradle/Chaquopy build (chaquo.com unreachable from this container), device/emulator, live broker, hosted Supabase. `NativeBridge.kt` changes were reviewed by diff but not compiled in isolation.
