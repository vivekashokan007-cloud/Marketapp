# Final candidate fixes (assignment "Finish the BankNifty Paper candidate", start 5b75ec1e / bd6490ee)

Real stays disabled, manual Paper is untouched, there is no per-trade rupee cap, 10 % cap, R:R filter or fixed entry cutoff, no production write, no
merge, no release. Environments are labelled on every result: **[py]** Python authority on a Linux host, **[jvm]** Kotlin coordinator on the JVM
against the real Python, **[db]** throwaway PostgreSQL 16 + real PostgREST, **[browser]** headless Chromium on the real PWA against the real Python
(a browser substitute, not the Android WebView), **[ci]** GitHub Actions review workflow. Nothing here ran on an Android device.

## 1. A managed position opens only after server admission

**Defect (confirmed):** `_admit_decision` wrote an OPEN plan and emitted `admission:` (→ "BNF Paper position opened") before `bnf_admit` was ever sent.
During a Supabase-only outage the app announced, monitored and could exit a position the shared account had never accepted.

**Now:** an entry is a durable **request**. `plans.admit(pending=True)` writes a plan in `ADMISSION_PENDING` whose sealed admission carries
`request.requested_ms / expires_ms` (expiry = the 90 s freshness of the executable quotes the fills came from). The immutable evidence is in the outbox
before anything is sent. The plan **reserves capital and worst-case exposure** (a second tap cannot overspend, duplicates and `max_open_positions` count it)
but it is **not** in `OPEN_STATES/HELD_STATES`: never monitored, never exited (a manual "close now" is a no-op), no result, no evening outcome, no
"position opened" notice (only `admission_requested:` is emitted and it notifies nothing).

One local transition to OPEN — `plans.confirm_admission` / `open_in_place` — happens only when the server accepted *that operation*:
the `bnf_admit` answer, a replay after a lost response, a lookup by operation id, or the owner's restored event. The verdict is persisted before the
retry row is removed, and the "position opened" notice follows it.

| Case | Behaviour | Evidence |
|---|---|---|
| unsent / expired request | `admission_gate`: never attempted and past expiry → `ADMISSION_EXPIRED`, row dropped, capital released; the server **also** refuses an expired request on its own clock (`ADMISSION_REQUEST_EXPIRED`) | [py] `test_a_stale_offline_request_…`, [jvm] `aStaleOfflineRequestIsNeverSent…`, [db] expiry checks |
| response lost after the server committed | attempted + past expiry + clock skew → **lookup by operation id**; found ⇒ OPEN (a position, even though expired locally), not found ⇒ void. A replay of a *committed* admission is still answered after expiry | [py] `test_response_lost_…`, [jvm] `responseLostAfterTheServerCommitted…`, [db] "late recovery" + lookup checks |
| restore | server record holds the admission ⇒ a pending (or locally expired) local plan opens once; a new device restores OPEN | [py] `test_pending_request_survives_a_restart…`, `…expired_locally_but_committed…` |
| two-device contention | server refuses ⇒ `ADMISSION_REJECTED`: no open position, no held capital, no notice, no outcome | [db] 2×60,000 of 100,000 ⇒ exactly one admitted; [jvm] `twoDeviceContention…` |
| process death between server acceptance and the local transition | row stays queued; next flush replays idempotently ⇒ exactly one OPEN, one notice | [jvm] `processDeathBetweenTheServerAccepting…` |
| tap path | the tap's ledger entry stays `PENDING / AWAITING_SERVER_ADMISSION` and follows the server; it is never reported ADMITTED early | [py] `test_tap_creates_a_pending_request…` |
| previously confirmed position, Supabase down | keeps the **approved provisional exit** (capital reserved, P&L provisional) | [py] `ExistingPositionsKeepTheApprovedOfflineExit`, `test_bnf_offline_exit_v1.py` |

**Screen / notifications / monitor / capital / evening count**, before → after confirmation, checked in [browser] `tests/browser/bnf_paper_trace.mjs`
and [jvm]: before — card says "Entry requested - waiting for the server", state is not HOLD, no *Close now*, capital held, evening count 0, one
notification ("new recommendation"); after — HOLD, *Close now* present, same reservation, evening count 1, "position opened" notified once. A verdict
rewrites the card immediately (`refresh_card_after_transition`) instead of waiting for the next 5-minute poll.

## 2. Close confirmation is safe across process death

`flushOutbox` used to `ack` the retry row and only then record the confirmation. Now the local verdict is written **and verified first**
(`close_row_outcome_json` → `record_close_confirmation`, idempotent) and the row is removed only after it. An immutable-payload refusal is
reconciled against the stored owner/decision event (`reconcile_close_conflict`): identical ⇒ a lost response ⇒ confirmed; different ⇒ `CONFLICT`
and the owner's record is re-read so the server's close is adopted; unreadable ⇒ nothing is decided. Any other permanent error keeps the close
`PENDING` with its **actual cause** on the plan (visible in the card note) and the row quarantined, never mislabelled a conflict.
[jvm] fault injection: process death after the server commit and **before** the verdict write, **after** the verdict and before removing the row,
and while removing the row — each recovers to one confirmation, one released reservation, one realized outcome in the original fill session.

## 3. A retry is bound to its original admission payload

`bnf_admit` compared nothing on replay. It now returns `ALREADY_ADMITTED` only when the stored admission payload equals the replayed one; the same
owner/operation/decision with a changed fill, quantity or reserved capital returns `CONFLICT ADMISSION_EVIDENCE_CHANGED_UNDER_SAME_OPERATION`, and
the original reservation and event are byte-for-byte unchanged. [db] `atomic_suite.py` (48 checks).

## 4. Restore confirms a verified identical server close (found by review after 1a0f03fd)

**Defect (reproduced):** open a server-confirmed plan, close offline on fresh quotes, save the outbox bodies as the simulated server events, remove the
close retry row, call `restore.apply_rows`: the plan stayed `PENDING` with ₹36,039.81 reserved, through any number of restores, because two CLOSED
records with the same close hash fell through to `already_present`.

**Fix:** `restore()` now recognises a locally PENDING/CONFLICT close whose hash equals the (already verified) server close and confirms it **in place,
under the existing store lock**, through the single `plans.confirm_close_in_place` mutation shared with `record_close_confirmation` — one hash-chain
record, idempotent. A second restore finds it confirmed and changes nothing; an already confirmed close is left byte-for-byte as it is; the different-close
adoption / conflict path is unchanged. After a restore the card is refreshed at once (`refresh_card_json`).
**Tests [py]** (`RestoreConfirmsAnIdenticalServerClose`, run with and without the fix: they fail without it): PENDING → CONFIRMED, reserved 0 (released
once), realized exactly the close's net once, one evening row in the **original fill session**, `close`/`admission` (fills, fees, times) identical,
hash chain unchanged by repeat restores; repeat on an already confirmed close; CONFLICT-state close with the identical event; a different/tampered server
close is still refused and leaves the local provisional close untouched.

## Candidate acceptance

* **Test results** (details in the hand-off): [py] full suite; [jvm] `BnfDecisionCoordinatorTest` 36; [db] atomic 48, lifecycle 39 and the other suites;
  [browser] trace ALL PASSED; PWA node suite 415 tests / 0 fail with the workflow's `MARKETAPP_DIR`.
* **The two "known PWA failures" — corrected account.** (a) `tests/test_open_trade_commands_protocol.mjs` fails only when `MARKETAPP_DIR` is unset;
  the candidate workflow sets it and it passes (environment, not code). (b) `tests/test_ev_v12_pwa.mjs` test 5 was **caused by my own PWA commit
  `1cabd86`** (it inserted the BNF card render between two lines the test requires adjacent). I earlier called it a pre-existing base failure; that was
  wrong, and the candidate workflow (`grep '^# fail 0'`) would have rejected it. Fixed by reordering the render lines; neither failure touches
  trading logic, and both are now green.
* **Single managed path:** `bnf_paper_entry_v1` is the only decision writer (isolation test unchanged); admission → server verdict → OPEN is one path
  for auto-admit, tap and restore.
* **Direct matched Max Pain context:** unchanged and still zero decision weight (`max_pain_direct`, tests green).
* **Original offline exit policy:** preserved for confirmed positions (tests above).
* **Manual Paper / Real:** manual Paper store untouched; Real disabled (no live path added); **no per-trade cap** (grep + tests `OwnerPerTradeCap`).
* **Limitations kept visible:** the post-15:30 forecast disclosure is on the card (`POST_1530_NO_NEW_FORECAST`); 2027 trading holidays are not yet
  published by NSE so every 2027 date stays fail-closed (`CALENDAR_YEAR_NOT_COVERED`).

## Versions and the candidate pin

Android `versionCode 555` / `versionName 2.6.124`, `BRAIN_VERSION 2.6.124`, PWA `2.6.124 · b555 · app.js v1419`; the candidate manifest
`app/src/candidate/pwa_expected_manifest.json` pins MarketVivi **`4b3574447b17b77498373052c13f26a92e8fa712`** (app.js sha256
`a920f6b4…c081293`). The pin test and `B515CandidatePwaTest` were updated to the same commit.

## Gates that remain (owner decisions, not taken here)

1. Apply migrations in order `20261206120000`, `20261207120000`, `20261208090000` (rollback script for the last) — each with the readback in
   `DEPLOYMENT_STATE_AND_READBACK_20261207.md`; **verify owner-scoped readback and restore before hosted managed trading is used.**
2. Approve the signed candidate in the `candidate-apk` environment; publication of any release stays a separate decision (draft, `make_latest: false`).
3. On a device with the candidate, verify (and record per environment): sign-in, WebView render of the pending-request state, restart, background/resume,
   offline entry → reconnect (request opens or expires per the rules above), offline provisional exit → reconnect. **None of these has been observed on
   a device.**
