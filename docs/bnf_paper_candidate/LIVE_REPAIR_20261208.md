# BNF Paper live repair — 8 Dec 2026

Scope: the 09:39 IST incident on candidate `native 00c83ef0 · pwa 4b357444` (v2.6.124 / b555): `WAIT — REMOTE_RESTORE_NOT_COMPLETED:FAILED`,
`ARTIFACT_FILE_MISSING:2026-12-08`, "Broker quotes & chain MISSING", "1 candidates". Paper only; Real stays disabled. This note records what was
proved, what was changed, what is verified, and what is **not** (no profitability claim of any kind is made here).

## 1. Root causes (each with its evidence)

| # | Symptom | Cause | Evidence |
|---|---------|-------|----------|
| 1 | Restore never completed; every poll WAIT | `BnfPaperAndroidWiring` gated every owner-scoped call on the legacy `AuthAccess.isSessionEnabled() && hasUserJwt()`. That flag is **off by default** and is not how the app signs in (the app account is `CloudSession`, used by CloudRecovery and the raw uploader). Result: `remotePage()` returned `no_session` without sending anything. | Phone log: `BNF_RESTORE_PAGE_FAILED status=no_session offset=0` at 09:15:04, 09:20:12, 09:25:28, 09:35:29 (the 09:30 cycle was inside the 60 s backoff). `CloudRecovery` ran normally in the same window, so the account session existed. |
| 2 | `ARTIFACT_FILE_MISSING:2026-12-08` | **No forecast bundle has ever been published.** Production `app_config` holds zero `bnf_*` keys. The publisher workflow `bnf-artifact-publisher.yml` exists only on review/candidate branches (it is not on `main`, so GitHub does not list or dispatch it), is manual-only with its cron commented out, and is gated on a repo variable and service-role secrets. | `select … from app_config where key like 'bnf_%'` → 0 rows; `gh api …/actions/workflows` lists no `bnf-artifact-publisher`. |
| 3 | Only one expiry could ever get a bundle; history after mid-August unusable | `ml_option_chain_snapshots` stores the **front monthly only** (1 expiry per poll). `expiries=auto` was derived from expiries *seen in that table*, so it could only yield one. Separately, the vendor `iv` is **100 % null for 2026-08-15 … 2026-11-26** and 0 % null from 2026-11-27; `extract_row` and `normalize_snapshot` dropped every leg with a null vendor IV even though the engine re-solves IV from the leg's own executable mid. | 135 BNF sessions, 3,056,752 rows, 2,810,314 null `iv` (92 %). Per-session null % query (0.0 from 11-27, 100.0 for 11-26 and earlier). The two disagreeing claims ("~32 % missing" vs "zero null in 2,280 rows") each describe a different window. |
| 4 | "Broker quotes & chain MISSING", "1 candidates" | When restore-gated, `_poll_impl` skipped building contract states, so the input table reported captures as absent although 35 V3 quotes were captured. "1 candidates" was `binding_refusal_counts[reason]` = 1, i.e. the number of *missing inputs*, rendered by the PWA as candidates. | Screenshot 09:39 vs the 09:15–09:40 capture counts in the handoff. |
| 5 | Max Pain never reached the lifecycle | `/v2/market/max-pain` was absent from `bnf_device_captures_v1.USED_ENDPOINTS`; every capture was ignored, so `max_pain_direct` always said `MAX_PAIN_NOT_CAPTURED`. The request also names its expiry `expiry=` (not `expiry_date=`). | Log: `GET …/v2/market/max-pain?…&expiry=2027-09-28&date=2026-12-08&bucket_interval=60` returns 200 (60 such lines), yet no state used it. |

Restore paging was also offset-based, so another device writing during the read could shift a row across a page boundary.

## 2. What changed

* **Auth** — `BnfCloudAuth` (+ `BnfCloudSessionProvider`): token and owner id from `CloudSession`; one bounded 401 refresh-and-repeat (all BNF writes are
  idempotent); a refresh that yields a different account is refused; service-role/secret credentials are refused; precise states
  (`APP_SIGN_IN_REQUIRED`, `SESSION_REFRESH_REJECTED`, `SESSION_NETWORK_UNAVAILABLE`, …) that map to `no_session` / `auth_expired` / `network`. Token is cached until
  2 min before expiry and is never logged. `SupabaseClient` raw calls take an explicit `bearer`; every legacy caller keeps its anonymous/legacy resolution unchanged.
* **Owner binding** — `BnfCloudAuth.ownerId()` drives `bnf_owner_scope_v1.bind` (first bind of an unbound cache keeps local settings/balance; a different account moves stores aside).
* `remote_restore_override` is device-local: no longer in `REMOTE_KEYS`, not pushed, not adopted from a remote record.
* **Restore** — session failures (`NO_SESSION`, `AUTH_EXPIRED`) do not escalate the 60 s…1 h backoff, so the gate reopens at the first poll after sign-in. Reads are now
  keyset + `txid` tail (`bnf_sync_cursor()` taken before the scan; rows committed during the scan are picked up by the tail; identical repeats are deduplicated, a differing
  repeat is refused). The offset path remains only as a fallback seam.
* **Card honesty** — a restore-gated poll still builds states and loads the artifact, reports real inputs, sets `evaluation.status = SKIPPED_PENDING_RESTORE`
  (`candidates_evaluated: 0`), names the cause in `binding_reason.meaning`, and emits no candidate count. PWA shows "Candidates were not evaluated…".
* **Forecast publication** — vendor IV optional end to end (`normalize_snapshot`, `iv_unit_verdict`, `observations`, job `extract_row`); IV is always re-solved from the mid. A present
  non-positive vendor IV is still dropped; a window with no vendor IV anywhere cannot settle the unit and is refused. Job: target expiries from the dated NSE calendar, per
  expiry/horizon `coverage` in the report, `produced_ms` = real production time, `--ensure` (idempotent catch-up), evening + morning schedules (still inert until enabled).
* **Max Pain** — read per requested expiry (newest *usable* capture, structurally validated, 3 h window; an unusable capture never consumes the slot).

## 3. Verification (what actually ran)

Python: see the full-suite file referenced in the report; focused new/changed tests — `test_bnf_restore_v1` (22), `test_bnf_legacy_evidence_v1` (71), `test_bnf_artifact_job_v1` (11),
`test_bnf_max_pain_capture_v1` (6). Kotlin (JVM, real Python): `BnfDecisionCoordinatorTest` (40), `BnfCloudAuthTest` (12), `BnfPaperSettingsTest` (11); the wiring was
exercised against a recording Supabase stand-in (token on every call, 401→refresh→repeat, no anonymous fallback, keyset/txid filter text, watermark parsing).
Not run here: the Gradle/Android build, instrumented tests, and any call to Supabase REST from this sandbox (the egress proxy refuses it); production data was read only through the SQL connector.

## 3b. Disposition of the Gemini "Live Readiness Handoff" (9544ccd8)

Agreed and done: D1 (CloudSession on every BNF call, one bounded 401 refresh, no token logging, `getBaseRequest()` untouched for legacy callers), D2/U1 (gated card; no count), D3 (Max Pain reader),
D4 (null-IV tolerant `extract_row`, derivative-close `next_session`, per-expiry/horizon readiness), D5.2 (`remote_restore_override` device-local), D5.3 (`txid` cursor + keyset).
Done differently, on purpose:
* D2/U2 — a gated poll reports the **real** inputs (states ARE built from the captures) rather than a blanket `SKIPPED_GATED`; only what was genuinely not evaluated is labelled (`evaluation: SKIPPED_PENDING_RESTORE`, `hedged_margin: NOT_EVALUATED`).
* D3 — retention is per requested expiry (a single `REFERENCE_KEEP` slot would starve five of the six expiries); the request `date` is validated from the capture's own URL.
* D5.4 — rate guard is the **unit boundary** `0 <= rate < 1` (`RATE_OUT_OF_RANGE`), not 0.30: the point is to refuse an undivided percentage (6.1081) or a negative rate, not to opine on plausible rates.
* D5.3 — restore does a full keyset scan + `txid >= watermark` tail each time it runs (rare: first install / daily recheck) instead of persisting an incremental cursor.
Not done: `CloudSession.signOut()`/explicit 15 s timeouts (no sign-out feature exists; `signIn` already refuses a different account against the recorded owner, so account A→B cannot occur
between a save and the next poll's `bindOwner`; OkHttp's 10 s defaults already bound the calls) and a `bindOwner()` inside `setBnfPaperSettings`/`resetBnfPaperAccount` (it needs Python, which must not run on the bridge thread).
Publisher cron is now **16:15 IST weekday** (after the 15:45 derivative close) plus an **08:01 IST** catch-up, cloud only; both remain inert until the owner enables them (owner decision #1 in the handoff).

## 3c. Pair and post-install verification (for the owner-approved candidate)

Pair (SUPERSEDED by the second-round commit below): Marketapp `fix/bnf-live-repair-20261208` @ `7a15b04ad25b7d9a4f8d2bbfb81cb0048994f147` (2.6.125 / 556, based on the installed `00c83ef0` with its WebView-bridge fix intact) +
MarketVivi `fix/bnf-live-repair-20261208` @ `9706cb694c011ee9b63f39bce28fd99c21549215` (2.6.125 / b556, `app.js?v=1420`); the committed candidate pin
(`app/src/candidate/pwa_expected_manifest.json`) names that exact PWA commit. Install **in place** (same applicationId and signing key); do **not** clear app data — pending local data and the
approved offline-exit behaviour depend on it. The update channel is not touched (the artifact is a workflow artifact; nothing is published or promoted).

After install, in order — each line is a check that is **not yet met** until someone has observed it:
1. Cloud setup shows the app account signed in; phone log shows **no** `BNF_RESTORE_PAGE_FAILED status=no_session`, and shows `BNF_RESTORE keyset rows=… watermark=…`.
2. Owner-JWT SELECT readback: `bnf_paper_settings` 1 row (rate 0.061081, provenance, budgets 50000/50000/100000, no `max_per_trade_capital_rupees`, no `remote_restore_override`); `bnf_paper_account` 1 row (250000 as of the 8 Dec stamp, portfolio limit 100000).
3. Restore state `COMPLETE`, `refused = 0`, `last_error = null`; card: `evaluation.status = EVALUATED`, `broker_captures: OK`.
4. Forecast bundle: `app_config` key `bnf_artifacts_<session>` exists (needs the owner-enabled publisher or a manual dispatch), phone log `BNF_ARTIFACT_INSTALL` with `installed` non-empty and `rejected = {}`; card `forecast_artifacts: OK`.
5. A real, ungated, priced `ENTER` or an economic `WAIT` (never `REMOTE_RESTORE_NOT_COMPLETED` / `ARTIFACT_FILE_MISSING`).
6. One supervised Paper cycle: admit → `bnf_paper_reservations` RESERVED + `bnf_paper_events` decision+admission → close → close row + reservation RELEASED; restart and cache-clear-style restore (isolated install) reproduce the same plan once; the evening evaluation counts it exactly once.


## 3d. Codex review of 99586e93 — corrections (8 Dec 2026, second round)

**1. Restore consistency.** The txid watermark + tail scan could omit an event that committed behind the *tail's* cursor while COMPLETE was reported. It is replaced
by a protocol with a one-line proof and no migration: events are append-only (select/insert/update grants only, an immutability trigger, no DELETE), so the scan set R is
always a subset of the server's set S_t at any later t; one statement returns the exact count |S_t| (`Prefer: count=exact`); `|S_t| == |R|` therefore means `R == S_t`.
*Included:* every event committed before the verifying statement, in any commit order — a transaction that commits behind the scan cursor, a long-running transaction with
the lowest txid that commits last, several events written by one transaction (visible to a statement entirely or not at all, so a half-read shows as a count that is too small).
A mismatch re-scans (at most `RESTORE_VERIFY_ROUNDS = 3`), then FAILS: the gate stays closed, nothing is applied, nothing is reported COMPLETE; a count below what was read
is refused. *Later commits* (after the verifying statement) are reconciled by the scheduled forward re-check (`RECHECK_MS`, 24 h), by `request_recheck` on any conflict, and
meanwhile by the server's atomic admission/close idempotence (no duplicate exposure). Duplicate payloads are collapsed by the applier; a differing repeat is refused.
Tested on real PostgreSQL 16 + PostgREST 12 (`tools/bnf_db_suite/restore_suite.py`, 33 checks, run by CI) and in `BnfDecisionCoordinatorTest`.

**2. Gated-poll budget.** The restore-held path now runs under the same cooperative `work_budget` as a normal poll (`budget.check` also inside the capture-normalisation and
state-key loops). On expiry: an honest WAIT whose binding reason stays the restore reason, the budget stated beside it, `broker_captures: NOT_EVALUATED`, no partial state, no
thread left behind. Tested with deliberately slow `build_state`, a 400× capture set, and the ordinary path (`test_bnf_gated_poll_budget_v1`).

**3. Owner binding at the real entry points.** `BnfSettingsOwner` (pure SharedPreferences) is what the bridge's Save and Reset call: it binds the stored settings to the signed-in
account from the *stored session only* (no network, no Python, on the bridge thread). First binding adopts the installed phone's record unchanged (₹2,50,000 and its original
`as_of_ms`, 6.1081 %, 50,000/50,000/100,000, auto-admit off); no session keeps the save local and pushes nothing; account A→B archives A's record and starts B blank; the
poll's later SWITCHED is idempotent. `reconcileSettings` refuses to push unless the marker names the signed-in account. The coordinator's `ownerGate()` (VERIFIED /
NO_SESSION / BIND_FAILED) sits in front of settings sync, restore and the whole outbox flush (rows, admissions, lookups, stored-event reads): a failed or missing binding leaves
every queued row byte-identical (no attempt counted) and sends/reads nothing, while local polling and offline exits continue. Tests: `BnfSettingsOwnerTest`,
the coordinator gate tests (first bind of an installed phone, no session, binding failure then recovery, restart, A→B), and same-owner settings/account readback of the installed
values on real PostgREST (the other owner reads nothing; an older save is refused).

**4. Forecast publication.** The publish step takes dispatch inputs only through environment variables and validates them in bash (`auto` | a real ISO date; `true|false`); the
job re-validates (real NSE session, not past). `test_bnf_publisher_workflow_v1` runs the *real* step script with hostile inputs (negative control: 6 of 7 tests fail against the
old workflow). The report now states evidence-through session, model cutoffs against the session open, the true production time and whether it was produced after the open.
On the phone a bundle is available only to decisions made after its installation (`ARTIFACT_NOT_YET_INSTALLED` otherwise); production and installation times are on the card.
*Dry run against production data was NOT possible here* (no service credential; the sandbox's egress refuses Supabase REST). What production does show, by SQL: for the 29 Dec
target (DTE 16–26) six completed cycles contribute 6–8 in-window sessions each (Jun 7, Jul 7, Aug 7, Sep 7, Oct 6, Nov 8) plus 4 from the current cycle, 99.3–99.9 % two-sided
legs in the window. These are inputs to the fit, not the job's own per-horizon pair counts — only the workflow dry run (`publish=false`) produces those.

**Candidate pair after the second round:** Marketapp `0a319bb877ee111567d732819c0867b53dacd65b` (ref `candidate-build/b556-r2-20261208`; CI run 48021514952 green:
2,684 Python tests, Gradle unit suites, candidate-variant suite, scratch-DB suites incl. `restore_suite` 33/33) + MarketVivi `9706cb694c011ee9b63f39bce28fd99c21549215` (unchanged).
Later commits on the branch are documentation only.

## 4. Known limits and decisions left to the owner

* The publisher needs `main` to contain the workflow, repo variable `BNF_ARTIFACT_PUBLISHER_ENABLED=true`, and secrets `SUPABASE_URL` + `SUPABASE_SERVICE_ROLE_KEY`. Until then **no bundle exists and every poll is a stated WAIT (`ARTIFACT_FILE_MISSING`)**. I did not and cannot set those.
* NSE 2027 holidays are not sourced, so dated monthly expiries after 2026-12-29 are unverifiable and are not targeted (the live chain lists expiries through 2027-09; the evidence only supports DTE ≈ 0–30 anyway, so later expiries would be refused for support, not extrapolated).
* `overnight_f1.json` is a research estimate (`status: ESTIMATED`, 19 session pairs from the May–June context sessions, device poll clock proxy). It predates the IV fix; re-measuring it on the now-usable August–November sessions is a research task, not done here.
* The Android release pipeline, signing and the in-place install are owner-gated; nothing was published or promoted.

## 5. Publisher deployment (8 Dec 2026, after the 15:50 IST readback showed zero `bnf_artifacts_*` rows)

Why nothing was published: `main` (92cebae7) contains none of the publisher's tree — `tools/bnf_artifact_job.py`, `tools/bnf_artifact_producer.py`, `overnight_f1.json`
and 29 of the 73 Python modules in its import closure are new on this branch, and ~14 more differ from `main` (`ev_v12_calendar.py`, `ev_v12_fees.py`,
`index_single_leg_v1.py`, `brain.py`, …). A workflow-only cherry-pick therefore cannot run *from main*. Scheduled workflows always run the file on `main`,
so the schedule cannot work until the integration stack lands on `main`.

Gating (see the header of `.github/workflows/bnf-artifact-publisher.yml`): a first, secret-free **Gate** step. Dry runs (`publish=false`) need no enable
variable; publishing needs `BNF_ARTIFACT_PUBLISHER_ENABLED=true`; schedules need the variable and `main`; a manual run from a non-`main` ref is accepted
only from `candidate-build/<name>` with `reviewed_sha` equal to the commit the ref points at. A workflow file must exist on the default branch for GitHub to
offer `workflow_dispatch`, but the version that runs is the one at the dispatched ref — so merging only the workflow file to `main` (inert there) lets the
dry run and the first publication be dispatched from a reviewed candidate-build ref.

### 5a. Production-data dry run for 2026-12-09 (publish=false) — run 48046205704 @ 921d5f3d, 11:06–11:14 UTC
Full report: `DRYRUN_20261209_run48046205704.json`. Result: expiry 2026-12-29, all 14 horizons OK, `rejected={}`, installer self-check passed, payload sha256 `61cd17ba5f06d58ab02542bd87a86907c10d36710b30e9bd8adcefebe92a623b` (identical to the preceding run 48044443167: deterministic),
`published_after_session_open=false`, nothing written, schedules/variable untouched.

Four production defects were found and fixed on the way (runs 1–5 failed or were incomplete):
1. `ml_brain_snapshots` listing projected ~0.8 MB `context_json` per row → PostgREST 57014 statement timeout (8 s) at every page size; listing is now jsonb-free, heavy reads are by id for slot candidates only, with split-on-5xx.
2. `ml_option_chain_snapshots.instrument_key` is NULL for 100% of rows 2026-08-17..2026-11-26 → job crashed on `int('None')`; keys are now passed through as None and the adapter drops those legs (`leg_missing_key`), never invented.
3. The report only counted pre-adapter rows ("131 sessions with legs"); it now carries the adapter's own accounting.

Adapter accounting: 774 snapshots, 357 with usable legs, 63 usable sessions (2026-05: 1, 06: 21, 07: 23, 08: 10, 11: 2, 12: 6), 9,969 observations; 11,228 of 21,224 legs dropped for missing key (no usable evidence at all for 2026-08-17..2026-11-26), 27 for non-positive vendor IV.
Observation expiries are 2026-06-30, 07-28, 08-25 and 12-29: the target expiry's own cycle contributes only the 8 sessions from 2026-11-27 onward; the horizons pool older cycles by DTE (the design accepted in the research phase). Long horizons are thin (sessions_10/11/12: 10/8/5 independent sessions).
`overnight_f1.json` remains an ESTIMATED historical parameter.
