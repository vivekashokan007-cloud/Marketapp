# Candidate build preparation — local checklist

30 November 2026 IST. **Prepared, not executed.** Nothing here is authorized: no version bump is
committed, no workflow is dispatched, no APK is built, nothing is pushed. Owner approval is
required before repository publication or APK dispatch, and the b546 approval is **not** approval
for another build.

## 1. Proposed build identity

| Field | Value | Why |
| --- | --- | --- |
| `versionName` | **2.6.116** | next unused after the installed 2.6.115 |
| `versionCode` | **547** | next unused; `b547` appears in no branch, tag or release in this clone |
| Native revision | the reviewed head of `review/claude-storage-stability-20261130` (currently `92448b8` plus the R3 documentation commit — see §5) | native-only change set |
| PWA revision | **`49b9e39e5b8ce9037e75b1b406715f12431b3f20` — UNCHANGED** | no functional PWA change is required; this patch is native-only |
| `app.js` SHA-256 | **`fbdc344076651d7b544e769fc6684deacf973da21f55781538586a2ca95828cb` — UNCHANGED** | same PWA commit |
| `app.js` cache identity | **1410 — UNCHANGED** | same PWA bytes; bumping it would invalidate caches for no reason |
| Bundle manifest SHA-256 | **`95c6365a4f7520f9c24cbeff48da2c66ce1816bdd7cbfc8bbf1b9f8f34dee5b1`** | verified today by `stage_candidate_pwa.py --expect-sha` |
| Signing certificate SHA-256 | `fb6042a2eb61045368e8d7b95db6f6d49b04d4b8da2e51b865ca77803a44b478` | existing certificate, unchanged |

**No runtime PWA byte changes**, so no paired identity or pin refresh is implied. Only the two
version fields move.

## 2. Where the identity is typed, and what a bump must touch

The identity is deliberately typed **once**. A bump changes exactly these, in one commit:

| File | Field | 2.6.115 / b546 → 2.6.116 / b547 |
| --- | --- | --- |
| `app/build.gradle.kts` | `versionCode` | `546` → `547` |
| `app/build.gradle.kts` | `versionName` | `"2.6.115"` → `"2.6.116"` |
| `B515CandidatePwaTest.kt` | `acceptedVersionCode` | `546` → `547` |
| `B515CandidatePwaTest.kt` | `acceptedVersionName` | `"2.6.115"` → `"2.6.116"` |
| `B515CandidatePwaTest.kt` | `acceptedMarketViviSha` | **unchanged** |
| `B515CandidatePwaTest.kt` | `acceptedAppJsSha256` | **unchanged** |
| `B515CandidatePwaTest.kt` | `acceptedAppJsV` | **unchanged** |

A Gradle-only bump leaves the pairing test red; a test-only bump leaves the packaging assertions
red. Both are deliberate. Search the **regex-escaped** spelling (`2\.6\.115`) as well as the plain
one — that is exactly how a stale copy survived once before.

`CLAUDE.md`'s header is stale at 2.6.98/b529 and is **not** part of the identity; it needs its own
reviewed update and must not be edited as part of a version bump.

## 3. Pre-dispatch gate — every item must be green on the FINAL frozen source

| # | Check | Status now |
| --- | --- | --- |
| 1 | `./gradlew :app:testDebugUnitTest` | **PASS** — 190 classes / 1808 tests |
| 2 | `./gradlew :app:testCandidateUnitTest` **complete** | **PASS** — 190 classes / 1809 tests / 0 failures / 0 errors / 0 skipped; must be re-run after the §2 bump |
| 3 | Python safety suite | **PASS** — 2152, 2 skipped |
| 4 | `python3 -m compileall -q app/src/main/python tools` | **PASS** |
| 5 | Packaging `tools/candidate_pwa` | **PASS** — 22 |
| 6 | Bridge facade | **PASS** — 9, 0 fail |
| 7 | PWA suite at the pinned SHA | **PASS** — 363 (362 pass / 1 skip), `node --check app.js` clean |
| 8 | `stage_candidate_pwa.py --expect-sha 49b9e39e…` | **PASS** — manifest digest matches |
| 9 | Capture bytea boundary vs the authoritative trigger | **PASS** — 18/18 |
| 10 | Real 229-frame replay | **PASS** — identical v1 / v2 decode |
| 11 | Version pair bumped and consistent | **NOT DONE** — awaiting approval |
| 12 | `git diff --check`, clean worktree | **PASS** |

## 4. Dispatch inputs, for when it is authorized

`candidate-apk-artifact.yml` requires, and every value must be re-derived at dispatch time rather
than copied from here:

- `native_sha` — full 40-hex, the approved reviewed commit (a descendant of `3768131f`)
- `pwa_sha` — `49b9e39e5b8ce9037e75b1b406715f12431b3f20`, which must equal the committed pin
- `expected_version_code` — `547`
- `expected_version_name` — `2.6.116`
- `expected_cert_sha256` — `fb6042a2…`
- `confirm_candidate_artifact_only` — **true**: signed CANDIDATE APK as a workflow artifact only,
  no release, no tag, no Pages

The native commit must be pushed before it can be dispatched, and **pushing is itself not
authorized here.**

## 5. Order of operations

1. Owner approves the build identity and the publication of the branch.
2. Bump the five values in §2 in a single commit on the review branch.
3. Re-run the §3 gate on that exact commit — a bump invalidates the earlier run.
4. Push the branch (owner-approved), note the resulting `native_sha`.
5. Dispatch with §4's inputs and `confirm_candidate_artifact_only = true`.
6. Install over the existing app — same package, **no uninstall, no data clear**.
7. Run the phone acceptance comparison (§6).

## 6. Phone acceptance — matched market-session comparison

To be run **after** an approved candidate is installed, against the same window on the previous
build. Do not clear data or force a cleanup to manufacture a difference.

- Captured / acknowledged / pending raw rows per session.
- Managed versus auxiliary bytes, from `COLD_HISTORY_TRIM` (`evalManaged`, `evalAux`,
  `cacheManaged`, `cacheAux`, `sampledAtMs`, `kept=` reasons) and `RAW_CACHE_TRIM`
  (`eligibility=`, `timedOutOn=`, `systemicFailure=`).
- Checkpoint duration and hash volume, from the recovery pass `stages_ms` and the
  `STAGE_MEMORY checkpoint_*` lines.
- Memory stage samples: `javaUsedStart/End`, `peakObserved`, `basis`, `overlapPeak`, `samples`,
  and anything in `absent=`.
- Activity recreation **versus** process death — `LifecycleDiagnostics` classification and
  `APP_EXIT_REASON`, counted separately.
- CPU, wake-lock and traffic: `cpuMs`, `rxBytes`, `txBytes`, and
  `WAKELOCK_RELEASED … basis=/heldUpperBoundMs=/elapsedToReleaseMs=` for both locks.
- Overnight eligible-byte reduction, and that verified cold data **hydrates back** without losing
  history (read an evicted date; confirm an offline read fails with an explicit
  `EVAL_STORAGE_HISTORY_*` error rather than empty history).

## 7. What must not be claimed, before or after

- Not fixed until measured: battery drain, background restarts, sustained storage growth.
- The 48.12% saving is **sampled WebSocket payloads**, not total app storage, total network
  traffic or battery.
- The ≈100 MB/session v2 raw volume is a **conditional projection**, not a measured daily figure.
- The 64 MiB raw target is **soft** while protected or pending captures remain, and no total
  storage cap is promised.
- The existing ~3.11 GB app-data baseline is **not** eliminated by this source patch.
- Full backlog drainage is not promised: corruption, auth and network failures still stop a pass,
  a file that cannot verify inside one checked budget stays local, and the budget is not a hard
  wall-clock cancellation of a blocking remote request.

## 8. Preserved throughout

Paper available, Real disabled, positions and manual morning inputs intact, existing historical
data and active-session capture untouched. The live legacy-hex compatibility trigger stays for
older clients and pending records. No new table, bucket or second persistence route. No model
retraining, trading-policy edit, historical relabelling, or widened deletion scope.
