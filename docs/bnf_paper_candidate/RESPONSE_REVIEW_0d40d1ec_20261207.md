# Response to "Claude review of 0d40d1ec / 8555c5bf" (revised item 5 applied) — 2026-12-07

Reviewed: Marketapp `0d40d1ec`, MarketVivi `8555c5bf`. This round's commits are listed in the final report with the CI
run id. No credentials, no production write, no migration applied, no merge, no version bump, no APK/PWA publication.
Real remains disabled; manual Paper remains accessible; no fixed 15:40 entry cutoff was added.

## 1. Durable settlement-transition event (restore preserves involuntary SETTLEMENT_PENDING)

Defect confirmed: a plan pushed into `SETTLEMENT_PENDING` by session end/expiry cessation had no remote event, so a restore
rebuilt it as `OPEN` and relied on a later poll.
Fix: `bnf_decision_plan_v1._enter_settlement` is the single transition; `bnf_paper_entry_v1.sync_lifecycle_events` enqueues
a sealed `settlement` event exactly once per plan (`bnf_sync_outbox_v1.enqueue_once`, durable ledger), called from `cycle`
and `request_close_json`; the migration kind set includes `settlement`; `bnf_paper_restore_v1` rebuilds the plan **in
`SETTLEMENT_PENDING`** from it, validating the seal and official-settlement fields (`verify_settlement`).
Tests (`test_bnf_restore_v1.py`, `ReviewDefects`/`RestoreGate`): original vs restored evening rows are identical before any
poll; restart/retry of the enqueue is idempotent; a late poll then closes the restored plan once; an **unknown settlement
value** stays `UNKNOWN`/net unknown (no invented number). Hosted: `lifecycle_suite.py` settlement scenario.

## 2. Sealed, linked close validated on restore

Defect confirmed: a modified remote close could be accepted. Fix: the close event is a sealed wrapper
`{plan_id, decision_hash, admission_hash, close, close_hash}`; `verify_close` recomputes identity hashes and `close_hash`,
checks timestamps, that every exit fill is executable on the correct side/book/size, recomputes the exit fee
(`ev_v12_fees.one_side_fee`) and net economics. A foreign (other plan/hash), modified (fill, fee, net, time) or malformed
close is **refused with its precise reason and does not abort independent rows** (`restore()` returns `restored /
advanced / already_present / conflicts / refused`). Tests: one test per tampered field plus a mixed batch.

## 3. Android normal entry point for restore

`BnfDecisionCoordinator.ensureRestored` runs before the recommendation and before admission: owner-scoped paged readback
(`RESTORE_PAGE=200`, up to `MAX_RESTORE_PAGES=100`, `RESTORE_PAGE_ATTEMPTS=3` with backoff), raw-text transport
(`SupabaseClient.selectRawPage` → Python `apply_pages_json`; `upsertRawJsonStatus` for writes — required because an
org.json round trip turns `64300.0` into `64300` and breaks sealed hashes; a test proves lossy transport is refused). An
empty cache without a COMPLETE readback does not recommend or admit (`bnf_paper_restore_v1.gate`); refused plans keep the
gate closed; a partly restored cache is reconciled **forward only** (OPEN → SETTLEMENT_PENDING → CLOSED; local-ahead is
reported, never overwritten); no second exposure is admitted while recovery is incomplete; auth isolation (no token →
no read, another owner's rows never applied); repeat/restart idempotent. There is no PWA control for the explicit
fresh-start `remote_restore_override` (settings-file only). Tests: `BnfDecisionCoordinatorTest` (16) on the JVM against the
real Python authority.
**Limit:** the HTTP/auth code (`BnfPaperAndroidWiring`, `SupabaseClient`) needs the Android SDK and is compiled only by
the review CI; nothing was run on a device.

## 4. Owner settings + Paper account remote; ₹25,000 cap removed everywhere

Per the owner's instruction there is **no per-trade rupee cap**. Removed from recommendation (`bnf_action_selector_v1`,
`BUDGET_KEYS` now the three loss budgets), admission (`effective_budgets` drops removed/derived keys; tighten-only against
the owner's *current* loss budgets), defaults, the PWA form/save field list, `funds_info` (`owner_per_trade_cap =
REMOVED_BY_OWNER_2026_12_07`) and **restored legacy settings** (`BnfPaperSettings.stripRemoved`, applied in
`liveSettings`, `getBnfPaperSettings`, merge and remote payload): an older saved `max_per_trade_capital_rupees` is
ignored/stripped and cannot reinstate a cap. What still limits a trade: **available Paper capital** (derived
`available_capital_rupees`; refusal `AFFORDABILITY_EXCEEDS_CAPITAL`) and the owner's loss limits (`max_loss_budget`,
`max_worst_case_loss`, `portfolio_max_loss`). A trade above ₹25,000 therefore passes when capital and those limits allow
(tests `OwnerPerTradeCap`, entry/cycle tests). Manual Paper unchanged.
Remote persistence: migration `20261207120000_bnf_paper_settings.sql` (**drafted, not applied**): owner-scoped
`bnf_paper_settings` (one row per owner, whitelisted payload ≤64 KiB, monotonic `updated_ms`, stale update refused).
`BnfPaperSettings.reconcile` → Push / Adopt / NoOp; `NativeBridge` save/reset hooks trigger it. Because anonymous reads are
empty under RLS, sync requires the signed-in owner JWT; with none, the local copy stays authoritative and nothing is
claimed synced. Tests: `BnfPaperSettingsTest` (10), `lifecycle_suite.py`.
One stale test (`test_wait_when_owner_budgets_unset`) still demanded the removed cap key; corrected in this round.

## 5. Context-input roles (using the existing definitions; no redesign)

See `ROLE_TO_CODE_MAP_20261207.md`: per input (PCR, max pain, OI/change-OI, FII/DII, India VIX, Nifty context,
breadth/weights, futures/basis, contract IV/Greeks) the agreed role, where it is implemented, the implemented use, and the
missing integration/outstanding data qualification. Result: the BNF authority decides on core executable price/IV only;
all optional context is carried at zero weight with a status and no decision writer or additive score exists. Measured
usable IV at 14:45 IST on 7 Dec: December 2026 expiry 207 of 457 quoted contracts (refusals are wide far-wing spreads);
January and every later expiry 0 — constrained by calendar coverage (`CALENDAR_YEAR_NOT_COVERED`, and no stated close
rule from 2027-02-08), not by data. Forecast-artifact coverage per expiry is phone-local and **not measured**.

## 6. Device/hosted path and deployment state

See `DEPLOYMENT_STATE_AND_READBACK_20261207.md`. In short: production has **neither** `bnf_paper_events` nor
`bnf_paper_settings`; both migrations are drafts; no device has run this code; therefore **it is not established that the
phone is only a cache**. A SELECT-only, owner-scoped post-deploy readback and a phone-as-cache demonstration sequence are
specified there. The hosted path is demonstrated on a throwaway PostgreSQL 16 + PostgREST 12.2.3 stack and in CI.

## Remaining limits

* No device or emulator run; Android-SDK-dependent Kotlin compiled by CI only.
* Migrations unapplied; owner approval needed for production writes, candidate APK and any publication.
* Two PWA node tests (`test_ev_v12_pwa.mjs`, `test_open_trade_commands_protocol.mjs`) fail identically on the unmodified
  base `8555c5bf` in this environment; unrelated to this round and not changed.
* ES10 and the bootstrap diagnostic remain prospective, display-only (existing single authority; owner decision).
* Context inputs are unproven for decision use; this is a role map, not a profitability claim.
