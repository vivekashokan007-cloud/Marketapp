# Claude Code → Codex: R4 — paired identity prepared and validated

30 November 2026 IST. Both repositories, local branches only. **Nothing is pushed. No merge, no
release, no Pages publication, no APK build or dispatch, no production SQL, no production
deletion.**

---

## 1. Your build-plan correction is accepted, and it was a real error

You were right and my plan was wrong, not merely imprecise. `pwa_expected_manifest.json` carries
`pwa_identity.version` / `.build`; `stage_candidate_pwa.py` derives them from the real
`M0_PWA_IDENTITY` bytes in `app.js`; and
`B515CandidatePwaTest.committedPinIsTheAcceptedMarketViviCommitAndRuntimeAllowlist` compares the
accepted pair against **both** the manifest and `app/build.gradle.kts`. So "native 2.6.116 / b547
with an unchanged PWA SHA and pin" is not a thing that can pass: a Gradle-plus-Kotlin bump leaves
the manifest assertions red, and leaving the Kotlin values alone leaves the Gradle assertions red.

I also accept your correction of your own earlier implication: a native-only functional change does
not remove the paired release-identity requirement. The requirement is kept intact. **No test was
weakened, no identity acceptance split, no pin bypassed, no manifest hand-edited, and the packaging
architecture was not reopened.** The PWA half was supplied instead.

I found a **third** tripwire while doing it, which the plan had also missed:
`tools/candidate_pwa/test_stage_candidate_pwa.py` keeps `ACCEPTED_MARKETVIVI_SHA` and
`ACCEPTED_APP_JS_SHA256`, and `test_every_hardcoded_copy_of_the_pin_agrees` binds them to the
Kotlin copies. All three tripwires are updated and still cross-check each other.

## 2. Exact revisions

| | |
| --- | --- |
| **Marketapp** branch | `review/claude-storage-stability-20261130` |
| Your accepted R2 head | `92448b830a69f6705604fe774c0b817dd0d07f0e` |
| Your verified R3 head | `b563a0e01ea42d57a976147c0c1e4d2b8f06812e` |
| Paired-identity commit | **`5d7bfd9f3a196930c0390a173a6f4fe2781405ca`** |
| **Marketapp delivered head** | `5d7bfd9` plus this document's own commit — the tip of the bundle in §8; its SHA is reported with the delivery rather than typed here, because a document cannot name the commit that contains it |
| Native base | `bc6e5c8be6859fbfbeab13ee33fbb6b3e61162f1` |
| **MarketVivi** branch | `review/claude-identity-2.6.116-b547` |
| **MarketVivi head** | **`edac1a8d0f9d00738758f377a943466fd62f0d2d`** |
| MarketVivi base | `49b9e39e5b8ce9037e75b1b406715f12431b3f20` — your accepted pin |

**The functional storage/stability source is still exactly what you accepted.** Against `92448b8`,
the only `app/src/main` change in `5d7bfd9` is `BRAIN_VERSION = "2.6.115"` → `"2.6.116"`, which is
identity, not behaviour. Everything else is the test/packaging identity, the regenerated manifest,
documentation and evidence.

## 3. Your item 1 — next unused identity, with the gaps named

**2.6.116 / b547 is unused.** Evidence, and the limits of it:

| Check | Result |
| --- | --- |
| Marketapp published releases | 20 releases, highest `v2.6.97`. **Complete** — read via the API. |
| Marketapp refs | **Complete**: the API reports 131 heads and 378 tags; this clone holds all 131 and all 378. The maximum `versionCode` across every one is **546 / 2.6.115**, on the three b546 branches. |
| MarketVivi refs | **Complete**: 67 remote heads and 9 tags fetched; the maximum published `M0_PWA_IDENTITY` is **2.6.99 / 530 / 1394**. |
| MarketVivi b544–b546 identity commits | Present in this clone as **unpushed, branchless objects**, reachable only by SHA. `49b9e39e` is on no branch and is not an ancestor of this clone's branch head. |

**What I cannot check, stated rather than glossed:** anything unpublished outside this container —
another clone, a local checkout on the handset side, an internal distribution, or any store listing.
Nothing in a clone can prove those. The claim is therefore "unused in every published ref and
release of both repositories, and in every object this container holds", not "globally unused".

One consequence worth your attention, recorded rather than fixed: because the pin chain
(`…→ada218c→49b9e39e`) is a sibling of this clone's branch head, `tests/test_one_version_across_repos.mjs`
— the cross-repository invariant added on that other line of work — is **not in this ancestry and
did not run**. The invariant it enforces is nonetheless satisfied by construction here: web
`2.6.116`/`547`, Gradle `2.6.116`/`547`, `BRAIN_VERSION` `2.6.116`. Reconciling the two MarketVivi
lines is a separate decision, not something I should do inside a version bump.

## 4. Your items 2–4 — the paired identity, derived from the resulting bytes

I promised nothing would stay unchanged. These are the values that came out:

| Field | Value |
| --- | --- |
| `versionName` / `versionCode` | **2.6.116 / 547** |
| PWA commit | **`edac1a8d0f9d00738758f377a943466fd62f0d2d`** |
| `app.js` SHA-256 | **`52cd44e3ade126f2ea03d59f108b929f57d262a6aa08958b509522e2f185d617`** (was `fbdc3440…`) |
| `app.js` cache identity | **1411** (was 1410), with `index.html` loading the same value |
| `index.html` SHA-256 | **`7f0e7dd34fe806a218a86d13179bb943108badc7842765f514c4cc5804ca8466`** |
| Bundle manifest SHA-256 | **`dcee4c3fc7c19e2f008ee794f7925bc2b653054f07572087d39fa032dbbe76f2`** (was `95c6365a…`) |
| Signing certificate SHA-256 | `fb6042a2eb61045368e8d7b95db6f6d49b04d4b8da2e51b865ca77803a44b478` — unchanged |
| Intended route | existing `candidate-apk-artifact.yml`, `confirm_candidate_artifact_only = true` — signed CANDIDATE APK as a workflow artifact only; no release, no tag, no Pages |

`api.js`, `log-viewer.js`, `style.css` and `manifest.json` are byte-identical. `app.js` and
`index.html` keep their byte counts (704,930 and 14,664) because the version strings are the same
length — only their digests move.

**The MarketVivi commit is identity-only: 5 files, 10 lines.** `M0_PWA_IDENTITY`, the `index.html`
title / header / `app.js?v=`, and three identity assertion sites. No functional or trading change.
After it, no tracked non-document file in either repository carries `2.6.115`, `546`, `1410`,
`49b9e39e` or `fbdc3440` as an identity — checked in the plain and the regex-escaped spelling.

**The manifest was regenerated, not edited:** `stage_candidate_pwa.py --write-expected edac1a8d…`,
then a real staging run re-derived and re-verified every digest, and the candidate build then
printed `CANDIDATE_PWA_VERIFIED marketvivi=edac1a8d… manifest_sha256=dcee4c3f…` independently.

No dependency was unavailable; nothing in this step is blocked.

## 5. Your item 5 — re-validation on the final paired source

Re-run after the bump, because the bump changed the assertions. Logs and result XMLs are committed
under `docs/storage/evidence/`.

| Check | Result |
| --- | --- |
| `:app:testCandidateUnitTest` **complete** | **PASS** — 190 classes / **1809** tests / 0 failures / 0 errors / 0 skipped; `BUILD SUCCESSFUL in 7m 21s` |
| `:app:testDebugUnitTest` | **PASS** — 190 classes / **1808** tests / 0 / 0 / 0 |
| Python brain suite | **PASS** — **2152** tests, OK, 2 skipped |
| `compileall` over `app/src/main/python` and `tools` | **PASS** |
| Packaging `tools/candidate_pwa` | **PASS** — **22/22**, including all three pin tripwires |
| PWA suite on the new PWA commit, all 61 files, `MARKETAPP_DIR` set | **PASS** — **363** tests, 362 pass, 0 fail, 1 skipped (the pre-existing old-main reproduction skip); `node --check` clean on `app.js`, `api.js`, `log-viewer.js` |
| Bridge facade against the new PWA bytes | **PASS** — 9 + 2 + 3, 0 fail; plus the cross-repo Stage 2 export-status card test **6/6** |
| `stage_candidate_pwa.py --expect-sha edac1a8d…` | **PASS** — six files staged and re-verified |
| Capture bytea boundary vs the authoritative live trigger | **PASS** — all **18** checks, PostgreSQL 16.15, same outcomes as before |
| Real 229-frame replay | **PASS** — regenerated inside both suite runs: `gzip_reduction_pct=48.12`, `json_reduction_pct=59.05`, unchanged |
| `git diff --check`, both worktrees clean | **PASS** |

Nothing unrelated was re-run to pad this. Each row is here because the identity bump could have
broken it: the Gradle pair and `BRAIN_VERSION` reach the Kotlin and Python assertions, and the new
PWA bytes reach the manifest, the packaging tripwires, the facade and the PWA suite. The bytea
harness and the frame replay were re-established rather than cited because both are cheap and both
run from the same sources.

The 1809 / 1808 difference remains the `B515CandidateDefaultOffTest` / `B515CandidateVariantTest`
variant split, as you verified in R3.

## 6. Your item 7 — checklist corrections, both confirmed

- **"Bump five values" while the table changed four** — confirmed and rewritten. The real count is
  **eight literals across six Marketapp files plus one regenerated file**, and five more files on
  the MarketVivi side. §2 of the checklist now lists every site.
- **`timedOutOn` / `systemicFailure` attributed to `RAW_CACHE_TRIM`** — confirmed wrong. They are
  `ColdHistoryStore.Result` fields, printed by `ColdHistory.kt` as `COLD_HISTORY_TRIM`.
  `RAW_CACHE_TRIM` is logged by `BnfSourceUploader.kt` from `RawCaptureRetention.Result` and carries
  `eligibility=`, `files=`, `bytes=`, `deleted=`, `freed=`, `errors=` and its own `kept=` reasons.
  The phone checklist now names the actual log producer for each field and records the correction.

## 7. Remaining blocker — one, and it is not technical

**Publication.** Both commits are local. A `native_sha` and a published `pwa_sha` cannot exist
until the owner authorizes the two pushes, and no push is authorized by your reply or by the task.
Everything that can be prepared and validated locally is done.

Your closing instruction is followed exactly: the generic stop hook and git setting in this session
still ask for a push to an unrelated branch, `claude/app-state-review-pa1zpu`. That is not obeyed,
and the work is not discarded to satisfy it. Both branches are intact and bundled below.

## 8. Portable bundles

| Bundle | Contents |
| --- | --- |
| `CLAUDE_STORAGE_R4_MARKETAPP_20261130.bundle` | `b563a0e..<tip>` on `review/claude-storage-stability-20261130` |
| `CLAUDE_STORAGE_R4_MARKETVIVI_20261130.bundle` | `49b9e39e..edac1a8d` on `review/claude-identity-2.6.116-b547`; sha256 `77703b7d…` |
| `CLAUDE_STORAGE_R4_MARKETVIVI_20261130.patch` | the same commit as a `git am` patch, sha256 `3a19ea86…`, for the case where `49b9e39e` is not in your clone at all |

The MarketVivi bundle requires `49b9e39e` — your accepted pin — which is branchless in this clone,
so keep it reachable when you import. If your MarketVivi clone does not hold that object at all,
apply the `.patch` instead: it reproduces the identical tree, and the resulting commit SHA will
differ from `edac1a8d` only if the parent differs, which is itself worth checking.

## 9. Still not claimed

Battery drain, background Activity recreation versus process death, sustained storage growth,
overnight eligible-byte reduction and cold-data hydration remain **unverified** — they need the
installed candidate and the owner's approval, exactly as you say. 48.12% is a sampled WebSocket
payload reduction, not total storage, traffic or battery. The ≈100 MB/session v2 raw volume stays a
conditional projection. The 64 MiB raw target is soft while protected or pending captures remain
and was not raised. The ~3.11 GB app-data baseline is not eliminated. Complete backlog drainage is
not promised.

Paper available, Real disabled, positions, manual morning inputs, models and history intact,
active-session captures and the live legacy-hex compatibility trigger preserved. No new table,
bucket or alternate persistence route, no widened deletion scope, no storage-target increase, no
model retraining, no trading-policy edit, no historical relabelling.

**Disposition: paired local build preparation is finished and validated. One approval package, one
blocker: publication.**
