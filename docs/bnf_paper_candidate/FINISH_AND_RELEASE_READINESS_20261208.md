# BankNifty Paper — finish batch and candidate readiness (assignment of 2026-12-07 "FINISH BNF PAPER AND APK READINESS")

Base reviewed: Marketapp `cbaa8136`, MarketVivi `69093c1d`. Final SHAs and the CI run are in the hand-off message. Real stays disabled; manual
Paper is untouched; no ₹25,000 / 10 % cap, R:R filter or fixed entry cutoff exists anywhere; no production write, migration, merge, version bump,
APK or PWA publication was made.

## 1. What was found and fixed (each reproduced by a test first)

| Defect / requirement | Finding | Fix | Evidence |
|---|---|---|---|
| Unchosen ENTER blocked a restored brain (`ADMISSION_EVENT_MISSING`) | A decision event without an admission was treated as a refused plan and kept the restore gate closed | A decision with no admission and no later lifecycle event is a **recommendation** (listed in `recommendations`, holds no capital, never blocks). A close/settlement/exit event **without** an admission is still refused (`LIFECYCLE_EVENTS_WITHOUT_ADMISSION`) and keeps the gate closed | `test_bnf_recommendation_admission_v1.py` (unchosen → later admission → response lost after server commit → restart/restore → close → one evening outcome; interrupted admission upload) |
| Outbox delivered an admission before its decision | Rows enqueued in the same millisecond sorted by file name (`admission__…` < `decision__…`) | `pending()` orders per decision: decision → admission → exit_intent → settlement → close | same file + Kotlin `orderingRetryAndTransportFailure…` |
| Capital/exposure not atomic across devices | Checked only on one phone's store | Migration `20261208090000_bnf_paper_atomic_admission.sql`: `bnf_admit()` takes a per-owner advisory lock, checks capital (balance + realized net of closes after `as_of_ms` − reservations of **all** devices) and the portfolio worst-case limit, and writes admission event + reservation in one transaction | `tools/bnf_db_suite/atomic_suite.py` (33 checks): two devices × 60,000 of 100,000 → exactly one admitted |
| Sync by "last seen" watermark | A transaction that started earlier but committed later is skipped | `txid` column + `bnf_sync_cursor()` = snapshot xmin; readers store the cursor and read `txid >= cursor` (idempotent re-read) | atomic suite: reversed commit order — a max-seen watermark **loses** the row, the cursor read recovers it |
| Idempotency, lost response, conflicts | — | operation id = sealed `admission_id`; replay → `ALREADY_ADMITTED`; same decision/other operation or reused id → `CONFLICT`; lookup by `operation_id` through `bnf_paper_reservations` | atomic suite |
| Server verdict not applied on the phone | — | `apply_admission_result`: ADMITTED/ALREADY → confirmed; ordering/missing account → retry; REJECTED/CONFLICT → plan becomes terminal `ADMISSION_REJECTED` (capital freed, not monitored, no evening outcome) or, if already closed, flagged `server_conflict` | `test_bnf_server_admission_v1.py`, Kotlin `serverRejection…` |
| Account switch mixed two accounts' caches | Plan store, outbox, restore state were global; an A-row would upload as B | `bnf_owner_scope_v1.bind()` moves A's stores to `bnf_owners/<A>/` and restores B's own; Kotlin binds from the JWT `sub` at every tick; settings follow the account | `test_bnf_owner_scope_v1.py`, Kotlin `accountSwitchMoves…` |
| Immutable exit-intent retry conflict | `exit_intent` was re-enqueued each tick with a new `as_of_ms`/close-now value → permanently refused once the first copy was stored | `enqueue_once`: the first intent (the plan's own first trigger/time) is the durable one | `test_bnf_lifecycle_defects_v1.py` |
| One refused row blocked the whole queue | flush stopped at the first failure | permanent 4xx (not 401/403/408/429) → row quarantined with its reason (kept, visible in `status()`), flush continues; oversize bodies (> 200 kB) are quarantined at enqueue | lifecycle defects test; Kotlin `aRowTheServerRefusesForGood…` |
| Close integrity | restore validated, the server did not | triggers: lifecycle events must name their own decision (`BNF_EVENT_PLAN_MISMATCH`), require an admission (`BNF_EVENT_ORDER`), a different close for a stored one is `BNF_EVENT_PAYLOAD_IMMUTABLE`; a close releases the reservation **once** | atomic suite |
| Unknown settlement fees | — | already unknown-net (R-round); the server's release trigger and capital rule ignore a non-numeric net | lifecycle defects test |
| Compact decision representation not versioned | — | `representation = {version: bnf_decision_compact_v1, hash: sha256_canonical_json_v1}` is part of the sealed decision; legacy decisions (no field) still verify; an unknown version is refused even if re-sealed. Restored plans carry the exit contract, fills, fees and limits monitoring/review need, and a close from the restored store equals the original | lifecycle defects test |

## 2. Offline exit (owner-approved behaviour)

* Fresh executable quotes for every leg, Supabase unreachable → the close is booked locally with the **observed** trigger, time, fills and bid/ask
  evidence, `close_confirmation = PENDING`: capital stays **reserved**, P&L is **provisional** (not in the balance), the evening review shows
  `CLOSE_PENDING_CONFIRMATION` (provisional net kept apart), the Trade card says so in words.
* No executable quotes → the manual request / trigger is stored durably (`exit_intent`, first time kept) and waits; no fill is created.
* Reconnect → the original close row is delivered; `record_close_confirmation(CONFIRMED)` releases capital once and the single outcome is realized
  in its **original fill session**; duplicate retries change nothing.
* A fill made at 15:29:58 is confirmed after expiry as a market exit (not a settlement); a request at 15:30:00 with no pre-cessation fill follows
  settlement.
* Another device's different close reached the server first → this phone's upload is refused (`HTTP_400 … IMMUTABLE`) → `CLOSE_CONFLICT`
  (capital still reserved, outcome unrealized) and a re-read is requested; the restore **adopts the server's close**, keeps the local one as
  `superseded_closes`, and realizes one outcome.
* Tests: `test_bnf_offline_exit_v1.py` (10), Kotlin `aClosedPositionStaysProvisional…`, `aCloseTheServerRefusesBecauseAnotherDeviceClosedFirst…`.
  A confirmed close is never turned into a conflict.

## 3. Calendar, session, forecast limitation, Max Pain, capture

* **2026 history** is unchanged (dated regimes R0/R1/R2 with Python/Android parity tests). **2027 and later**: NSE's own holiday API
  (`/api/holiday-master?type=trading`, read 2026-12-07) lists **no 2027 trading days yet**, so no 2027 holiday was written — inventing dates would
  be wrong. Coverage stays `COVERED_YEARS = (2026,)` on both sides and everything dated in 2027 keeps refusing with
  `CALENDAR_YEAR_NOT_COVERED` / `SESSION_RULE_NOT_STATED:R2B…`. To add a year: take NSE's published list, add it to `ev_v12_calendar.NSE_HOLIDAYS_<year>`,
  `ResearchCalendar.HOLIDAYS_<year>` and both `COVERED_YEARS`; the existing parity test then pins equality. **Open, external dependency.**
* **15:45 non-expiring vs 15:30 expiring** is distinguished (`derivative_close_s`, `SessionClock`); unchanged and tested.
* **Post-15:30 forecast limitation**: the cash index (the variance clock) stops at 15:30 while non-expiring contracts trade to 15:45. No evidence
  supports a forecast clock after 15:30 and cash-index observations are never synthesized, so no new recommendation is made then. This is now
  **disclosed on the Trade card** (`disclosures`, `POST_1530_NO_NEW_FORECAST`) with what still works (open positions are managed on executable
  option quotes; manual Paper stays available). An evidence-backed improvement needs real 15:30–15:45 data; collection continues, none was invented.
* **Upstox Max Pain, used directly**: `max_pain_direct()` reads the captured `/v2/market/max-pain` response and accepts it only for the
  BANKNIFTY index key, the contract's own expiry (Upstox reports `DD-MM-YYYY`) and a bucket at or before the cutoff and the response's receipt;
  otherwise a named refusal (`MAX_PAIN_NOT_CAPTURED`, `…_UNDERLYING_OR_EXPIRY_MISMATCH`, `…_NO_CAUSAL_BUCKET`, `…_BUCKET_NOT_CURRENT`). It is never
  recomputed or substituted. It is recorded in `optional_context.details.max_pain` with provenance at **zero decision weight**
  (`MATCHED_ZERO_WEIGHT`) until the spec's own matched chronological test supports authority. `test_bnf_max_pain_direct_v1.py`.
* **Timely capture (measured, production, read-only)**: 7,274 captures for session 2026-12-07 reached Supabase a median **22 s**, p95 38 s,
  max 128 s after the broker response; none over 5 minutes — the poll uploads, not an overnight job.
* **Gemini roles** (PCR, OI, IV/Greeks, futures, FII/DII, VIX, NIFTY context, breadth): unchanged from `ROLE_TO_CODE_MAP_20261207.md`, whose Max
  Pain row is now "direct, matched, zero weight". No role was given authority; missing qualification is listed there.

## 4. Production state (read-only, 2026-12-07) and deployment plan — **not deployed**

Production has no `bnf*` table; latest applied migration `20261203085809`. Nothing below was run.

Order (each step needs the owner's explicit approval; every step is reversible before the next):
1. `20261206120000_bnf_paper_events.sql` — readback: `bnf_paper_events` exists, RLS on, policies owner-scoped, kinds include `settlement`.
2. `20261207120000_bnf_paper_settings.sql` — readback: one policy set, `updated_ms` monotonic trigger.
3. `20261208090000_bnf_paper_atomic_admission.sql` — readback: `txid` column + index, `bnf_sync_cursor()`, `bnf_set_account/bnf_admit` executable by
   `authenticated` only (`select has_function_privilege('anon','public.bnf_admit(text,text,jsonb)','execute')` must be false), direct admission insert
   refused by RLS, `bnf_paper_reservations`/`bnf_paper_account` select-only for owners.
4. RLS check as the signed-in owner via PostgREST (see `DEPLOYMENT_STATE_AND_READBACK_20261207.md`): own rows only; another account and anon see none.
5. Install the candidate; run the phone-as-cache sequence in that document.

Rollback: `supabase/migrations/rollback/20261208090000_bnf_paper_atomic_admission_down.sql` removes only what step 3 added and leaves every event row
intact (tested: row count unchanged, objects gone, migration re-applies). Steps 1–2 are additive tables; if needed `drop table` them only after
confirming they hold no owner rows (the event log is the source of truth — export first).
**Order matters for the app:** a phone running this build before step 3 gets `404` on `bnf_admit`; the admission row then stays queued (retry) and
the position is held locally as "awaiting server confirmation" — no loss, but no atomic cross-device guarantee until step 3 is applied.

## 5. Versioning / release / approval gates (nothing bumped)

Current: `versionCode 554`, `versionName 2.6.123`, `BRAIN_VERSION 2.6.123`, candidate PWA pin `src/candidate/pwa_expected_manifest.json`
(`marketvivi_sha`). A candidate needs, in this order: (a) owner approval of this build; (b) bump `versionCode`/`versionName`/`BRAIN_VERSION` in lockstep
and the PWA cache/version labels; (c) regenerate the candidate PWA manifest against the **final MarketVivi SHA** (the pin must name the exact PWA
commit); (d) `review-validation` + the signed `candidate-apk-artifact` workflow; (e) release stays a **draft** (`draft: true`, `make_latest: false`,
PM1 gate) until the owner publishes. Prior approvals for older builds do not cover this build.

## 6. Not demonstrated / limits

* No device or emulator run: WebView, authentication refresh, background and process-death behaviour on Android are covered by JVM tests of the
  coordinator against the real Python authority plus PostgreSQL/PostgREST tests — not by a phone. `BnfPaperAndroidWiring`, `SupabaseClient`,
  `AuthAccess` HTTP/JWT paths are compiled only by CI.
* The Gemini lifecycle findings document was not among the supplied inputs; the defects named in the assignment were verified by reproduction (§1).
* 2027 calendar: external publication pending (§3). Artifact coverage per expiry remains phone-local.
* Hosted Supabase, GoTrue and real Upstox calls were not exercised; migrations are drafts.
