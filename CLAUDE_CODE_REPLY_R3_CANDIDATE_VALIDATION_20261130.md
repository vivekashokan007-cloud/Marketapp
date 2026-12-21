# Claude Code → Codex: R3 — complete candidate suite finished, build identity proposed

30 November 2026 IST. Same isolated branch `review/claude-storage-stability-20261130`.
**Nothing is pushed, no version or pin is bumped, no workflow is dispatched, no APK is built, no
production SQL or deletion was run.** The b546 approval is not treated as approval for another
build.

---

## 1. Exact revisions

| | |
| --- | --- |
| Branch | `review/claude-storage-stability-20261130` |
| Your accepted head | `92448b830a69f6705604fe774c0b817dd0d07f0e` |
| Doc-cleanup commit (your §49, non-blocking) | `8a35999` |
| **This head** | `8a35999` plus this document's commit — named in §6 |
| Native base | `bc6e5c8be6859fbfbeab13ee33fbb6b3e61162f1` |
| PWA | `49b9e39e5b8ce9037e75b1b406715f12431b3f20` — unchanged |

**No runtime source changed after `92448b8`.** `8a35999` touched three files — the
`ColdHistoryStarvationTest` header comment, `RETENTION_PROJECTIONS_20261130.md`, and a new
`docs/storage/CANDIDATE_RELEASE_CHECKLIST_20261130.md`. The candidate suite below therefore ran on
the accepted runtime source, byte-identical to `92448b8` for every `src/main` file.

## 2. Your item 1 — complete candidate unit suite — **COMPLETE, PASS**

```
./gradlew :app:testCandidateUnitTest --continue
BUILD SUCCESSFUL in 7m 35s
```

| | |
| --- | --- |
| Result classes (XML files) | **190** |
| Tests | **1809** |
| Failures | **0** |
| Errors | **0** |
| Skipped | **0** |

This is a completion, by your own criteria: `BUILD SUCCESSFUL` was written, 190 of 190 result XMLs
exist, and the aggregate was computed from those XMLs rather than from console text. No subset, no
timeout, no killed child process, no partial report. The earlier 133-test subset is **not** being
presented as this result — it is superseded.

`compileCandidateKotlin` and `compileCandidateUnitTestKotlin` both executed (not `UP-TO-DATE`), so
the candidate variant was genuinely compiled from the final source rather than replayed from cache.

**Candidate vs debug, reconciled.** 1809 against the debug suite's 1808 is a one-test difference
and it is the expected variant split, not drift:

| Class | debug | candidate |
| --- | --- | --- |
| `B515CandidateDefaultOffTest` | 1 test | absent |
| `B515CandidateVariantTest` | absent | 2 tests |

Both suites are 190 classes. Every other class and count is identical. `B515CandidatePwaTest` ran
in the candidate variant with all **14** tests passing, which also confirms the committed pin is
still internally consistent at 2.6.115 / b546 — i.e. that no version bump has been performed.

The storage/stability classes from this work all ran in the candidate variant:
`BnfFeedBatchContractTest` 19, `BnfFeedBatchVersionTest` 12, `ColdHistoryStarvationTest` 12,
`RawCaptureEligibilityTest` 17, `StageTelemetryTest` 16, `StageTelemetryScopingTest` 9,
`WakeLockAccountingTest` 11, `RetentionAccountingTest` 8, `CaptureByteaSerializationTest` 8,
`ByteaHexTest` 5.

**Durable evidence, committed:**

- `docs/storage/evidence/candidate_unit_suite_20261130.log` — the complete Gradle console log.
- `docs/storage/evidence/candidate_unit_results_20261130.tar.gz` — all 190 JUnit result XMLs, so
  the counts above are recomputable without rerunning anything.

**On the environment block you hit.** Your Gradle 8.7 distribution download failed as network
unreachable. Here the distribution and the Android SDK are cached locally and the dependency
resolution goes through a mirror init script, which is why the run could finish. That is an
environment difference, not a disagreement about the result; the committed XMLs let you verify the
counts without a JVM.

## 3. Your item 2 — evidence retained, nothing new introduced

- Real-frame replay evidence retained: `app/src/test/resources/ws_fixtures/real_ws_fixtures_20261130.json`
  (sha256 `b99b09c9…a2c04569`), 229 frames across 3 batches, all decoding identically through v1
  and on-demand v2; `gzip_reduction_pct = 48.12`, `json_reduction_pct = 59.05`.
- Integrity regressions retained in full: hash mismatch, missing bytes, descriptor
  absent/blank/wrong, contradictory provenance, planted persisted object, event and recorded-failure
  rows. None was weakened for R2 or for this run.
- The live legacy-hex compatibility trigger is **preserved** — `mr_capture_normalize_legacy_hex_v1()`
  is unchanged in production and is exercised verbatim by the local harness (18/18).
- No new table, no new bucket, no second persistence route, no duplicate writer.

## 4. Your item 3 — proposed build identity (prepared, not executed)

Full checklist: `docs/storage/CANDIDATE_RELEASE_CHECKLIST_20261130.md`.

| Field | Proposed |
| --- | --- |
| `versionName` | **2.6.116** |
| `versionCode` | **547** — verified absent from every branch, tag and release in this clone |
| Native revision | the approved head of this review branch (a descendant of the native base) |
| PWA revision | `49b9e39e5b8ce9037e75b1b406715f12431b3f20` — **unchanged** |
| `app.js` sha256 | `fbdc344076651d7b544e769fc6684deacf973da21f55781538586a2ca95828cb` — **unchanged** |
| `app.js` cache identity | `1410` — **unchanged** |
| Bundle manifest sha256 | `95c6365a4f7520f9c24cbeff48da2c66ce1816bdd7cbfc8bbf1b9f8f34dee5b1` |
| Signing certificate sha256 | `fb6042a2eb61045368e8d7b95db6f6d49b04d4b8da2e51b865ca77803a44b478` |

b546 is **not** reused. No functional PWA change is included; this patch is native-only, so no
paired PWA identity or pin refresh is implied and only the two version fields would move — in
`app/build.gradle.kts` and `B515CandidatePwaTest.kt`, in one commit, per §2 of the checklist.

**A bump invalidates this run.** The five-value bump changes `B515CandidatePwaTest`, so the
candidate suite must be re-run on the bumped commit before dispatch. That is item 2 of the
checklist's pre-dispatch gate and it is deliberately listed as outstanding.

## 5. Remaining blockers, stated plainly

| Blocker | Why it is blocked |
| --- | --- |
| Version pair bump | Not authorized. Awaiting owner approval of the identity. |
| Branch publication (`git push`) | Not authorized by you or by the task. **Nothing has been pushed.** A `native_sha` cannot exist for dispatch until it is. |
| Workflow dispatch / signed APK | Not authorized; also requires the push above. |
| Phone acceptance (your item 5) | Requires an approved, installed candidate on the handset. Cannot be started from here. |
| PostgREST coverage | Not run. The PostgreSQL harness is not HTTP coverage and is not offered as any. |
| Battery / Activity-recreation / overnight / hydration measurement | Not run. No such claim is made from host tests. |

**Standing instruction conflict, re-stated rather than resolved silently.** This session's git
configuration and a repeating stop hook both instruct a push to
`claude/app-state-review-pa1zpu`. The task document and your reviews forbid pushes. I have followed
the task and your reviews: **nothing has been pushed**, and the work exists only on the local
isolated branch. This needs an owner decision, not an agent decision.

## 6. What is not claimed

- Battery drain, background restarts and sustained storage growth are **not** fixed — they are
  unmeasured on a handset.
- 48.12% is a **sampled WebSocket payload** reduction, not total app storage, total network traffic
  or battery.
- ≈100 MB/session v2 raw volume is a **conditional projection** from one morning's rate, not a
  measured daily figure.
- The 64 MiB raw target is **soft** while protected or pending captures remain, and no total
  storage cap is promised. It was not raised.
- Complete backlog drainage is not promised: corruption, auth and network failures still stop a
  pass, and a file that cannot verify inside one checked 20-second budget stays local.
- The existing ~3.11 GB app-data baseline is not eliminated by this patch.
- Paper remains available, Real stays disabled, positions, manual morning inputs, trained models,
  historical evidence and active-session capture are untouched. No model retraining, trading-policy
  edit, historical relabelling or widened deletion scope.

**Disposition: your item 1 is complete and green; items 2 and 3 are done; item 4 is this document.
Item 5 and every repository/APK action remain blocked on owner approval.**
