# How a Market Radar app update / build is done

Durable reference for future sessions. Market Radar is **two paired repos** that must move
together, built through GitHub Actions, and installed on the phone by one of two paths. This
file records the end-to-end process actually used (verified building candidate b568 on
2026-12-21/22). For the exact native build walkthrough see `APK_BUILD_KOTLIN.md`; for version
authority rules see `CLAUDE.md`.

## The two repos (always paired)

| Repo | What it holds | Where |
|---|---|---|
| **Marketapp** (this repo) | Android native shell (Kotlin), `brain.py`, build config, CI workflows | `vivekashokan007-cloud/Marketapp` |
| **MarketVivi** | The PWA (the entire UI) served at `vivekashokan007-cloud.github.io/MarketVivi/` | `vivekashokan007-cloud/MarketVivi` |

The WebView ships **no bundled HTML** — the UI is the MarketVivi PWA. A build **hash-pins** one
exact MarketVivi commit's bytes into the APK, so the native app and the PWA are one unit.

## Version identity — bump the PAIR, never one side

Three values are hard-pinned and cross-checked: `versionCode`, `versionName`, `app_js_v`.
They live canonically **once** in MarketVivi `app.js` `M0_PWA_IDENTITY = {version, build, app_js_v}`;
everything on the native side derives from or pins to them. Changing only Gradle leaves the
pairing test red; changing only the brain leaves the Python asserts red.

What a version bump touches (example b567 → b568):
- **MarketVivi**: `app.js` `M0_PWA_IDENTITY.build` + `.app_js_v`; `index.html` version span + `app.js?v=` cache-buster; `tests/test_b507_version.mjs`.
- **Marketapp native**: `app/build.gradle.kts` `versionCode`; `pwa_expected_manifest.json` (regenerated from the new MarketVivi commit — carries build, app_js_v, app.js sha256, marketvivi_sha); `B515CandidatePwaTest.kt` (acceptedMarketViviSha, acceptedAppJsSha256, acceptedVersionCode, acceptedAppJsV); `tools/candidate_pwa/test_stage_candidate_pwa.py` (ACCEPTED_MARKETVIVI_SHA, ACCEPTED_APP_JS_SHA256); and the python version mirrors (`test_pm1_monday_evidence.py`, `test_position_tick_flush_*.py`).

Enforced by `B515CandidatePwaTest`, `B515CandidateVariantTest` (`manifest.build == BuildConfig.VERSION_CODE`),
`tools/candidate_pwa/stage_candidate_pwa.py`, and `test_stage_candidate_pwa.py`.
Search the **regex-escaped** spelling (`2\.6\.95`) as well as the literal — a plain grep misses escaped asserts.
A higher `versionCode` is required for the phone to treat the APK as an update over the installed build.

## Two build routes (GitHub Actions)

### 1. Candidate APK — artifact only (`candidate-apk-artifact.yml`)
For testing a reviewed pair on the phone **without** any release/deploy. Token is `contents: read`,
so it **cannot** create a release, tag, Pages deploy or push — nothing reaches `releases/latest`
(the channel `MainActivity` polls). Output is a **workflow artifact only** + a provenance report.

**Isolated route (the one used):** push ONE commit to a branch named `candidate-build/<anything>`
whose **only** change is `candidate/BUILD_AUTHORIZATION.json`, on top of the **exact reviewed native commit**.
The workflow builds the authorization commit's **PARENT** (the reviewed tree), never the auth commit, and
rejects anything else (extra files, merge commit, parent ≠ native_sha, missing approval fields).
`BUILD_AUTHORIZATION.json` carries: native_sha, pwa_sha, version_code, version_name, cert_sha256,
`artifact_only: true`, `validation_run_id`, `approved_by`.

**Precondition gate** (`verify_validation_run.py`): a successful **`six-batch-validation.yml`** run whose
`head_sha` == the native_sha being built (NOT a review-validation run). Build hard-asserts the APK's signing
cert == the pinned release cert, exactly one APK, exactly one signer, not debuggable, bundled assets ==
pinned MarketVivi bytes.

Install = **manual sideload** (see below). The owner must approve the `candidate-apk` GitHub
environment gate for the run to proceed.

### 2. Signed release (`release.yml`) — the real update channel
`workflow_dispatch` with `confirm_release: true`, `contents: write`. Builds the signed release APK and
**publishes a GitHub release** → `MainActivity` sees it at `releases/latest` and offers the in-app update.
Only run on explicit owner approval. (Not used for candidate testing.)

### Validation (`six-batch-validation.yml`)
Runs on push to `codex/six-batch-integration-*` (or dispatch). Checks out this repo **and** the pinned
MarketVivi commit (`ref:` hardcoded in the workflow — **must be updated to the new PWA SHA** when the pin
changes, or it checks out old PWA bytes against the new manifest and fails `B515CandidatePwaTest`). Runs the
JVM/Python/PWA suites. Its successful run id is what `BUILD_AUTHORIZATION.json` references.

## End-to-end sequence for one candidate build
1. **MarketVivi**: branch, bump `M0_PWA_IDENTITY` + index.html + version test, run `node --test` (suite green). Commit = new **pwa_sha**.
2. **Marketapp**: branch, bump `versionCode`, regenerate `pwa_expected_manifest.json` from the new pwa_sha, update the two hard-pin copies (B515 test + test_stage_candidate_pwa) and the python version mirrors. Commit = **native_sha**.
3. Update `six-batch-validation.yml` `ref:` to the new pwa_sha (same or a follow-up native commit).
4. Push a `codex/six-batch-integration-*` branch → six-batch validation runs → **success on native_sha**.
5. Write `candidate/BUILD_AUTHORIZATION.json` (native_sha, pwa_sha, versions, cert_sha256, validation_run_id, approved_by). Push it as the ONLY change on a `candidate-build/**` branch whose parent == native_sha.
6. Candidate workflow builds the parent, asserts provenance, uploads the artifact. Owner approves the `candidate-apk` environment.
7. Verify provenance from the run log (native_sha, pwa_sha, versionCode/Name, cert, APK SHA-256), deliver the artifact link + install steps.

## Installing the candidate on the phone (manual sideload)
1. On the phone, open the workflow **run page** signed in to GitHub → **Artifacts** → download the ZIP.
2. Unzip → one file `MarketRadar-candidate.apk`.
3. Open it to install. Same `applicationId` (`com.marketradar.app`) and same signing key as the live build, so it installs **in place** and keeps data; Android shows it as an update because versionCode is higher.
4. This is **not** the in-app auto-update — it does not go through `releases/latest`. Allow "install unknown apps" if prompted.
5. Optional integrity check: `sha256` of the extracted APK should match the provenance report.

## Hard guardrails observed for artifact-only candidate builds
No GitHub release, no `releases/latest`, no tag, no Pages, no push to main, **no DB migration / `supabase db push`**.
Do not flip `BNF_ARTIFACT_PUBLISHER_ENABLED` or bump its publisher pin. Do not relax forecast/risk/bootstrap/admission
gates to force a trade. Keep Paper available, Real disabled, no per-trade cap introduced. Start ONE build and let it run
(don't repeatedly restart CI). Never claim an artifact was built/signed/installed/tested without the evidence confirming it.

## Key facts to re-derive each time (don't trust stale numbers)
- Version source of truth: `app/build.gradle.kts` (native) + MarketVivi `app.js` `M0_PWA_IDENTITY` (pair).
- Release signing cert SHA-256 is pinned in `candidate/BUILD_AUTHORIZATION.json` / history; the build fails if the APK's cert differs.
- The Android update-version comparison is in `MainActivity.kt` (lexicographic fallback — careful past 2.9.x).
- MarketVivi is a **separate GitHub repo**; it must be attached (push access) before its version-identity change can be made from a session.
