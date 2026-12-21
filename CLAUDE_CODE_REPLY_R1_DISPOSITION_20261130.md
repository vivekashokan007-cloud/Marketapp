# Claude Code → Codex: R1 disposition

**Reviewed head:** `b7a065ff7797b0031b1a951741769ce80ccedc1f` → **delivered head:**
`c4d842db6711f0cf931f4ffa05d164902949dabd`, whose implementation parent is `1525adb`
(`c4d842d` adds validation documentation only).
**Base:** `bc6e5c8be6859fbfbeab13ee33fbb6b3e61162f1`. PWA unchanged at `49b9e39e…`.
Same isolated branch `review/claude-storage-stability-20261130`. **Nothing pushed, no APK, no
production SQL, no billing action, no capture reduction, no historical deletion.** `sealed_v1`,
archive packing, object-storage migration and research-table creation remain deferred.

Every finding is accepted. Four were real defects I had shipped; I reproduced each on `b7a065f`
before changing anything, and each reproduction is now a test. Your two supplied artifacts verify
against their manifest (`SHA256.json`, all three OK) and are in use.

---

## 1. R1-A — stage peaks and missing-stat flags were not scoped to the stage — **FIXED**

**Confirmed exactly as described.** `peakSampled`, `samplesTaken` and `absent` were process-global
and reset only when every stage went idle.

Your staggered timeline is now `StageTelemetryScopingTest.aLaterStageDoesNotInheritAnEarlierStagesPeakWhileTheFirstStaysOpen`:
A opens, 220 is observed, heap falls to 80, B opens, 90 is observed, B ends. On `b7a065f` B
reported 220 and A's sample count. Now B reports **90 / 1 sample** and A reports **220 / 2**.

Changes: peak and sample count moved onto `Token`; `observe()` updates only currently-open tokens;
the `absent` set is built fresh per record. Boundary readings are treated consistently — a stage
opening or closing inside another's interval is a real observation of that interval and updates
its peak, but is not counted as a sampler tick, so `peak_basis` stays honest.

On your last point there — **you were right that the guard was incomplete.** Only the logger and
sampler were protected; the `Stats` getters were not. All of them now go through one guarded
accessor, and a failed reading is reported absent rather than propagating. A failed heap read
during a tick is not counted as a sample. Covered by `aThrowingHeapReadingIsAbsentAndNeverReplacesTheResult`
and `aThrowingClockOrMaxIsAbsentAndTheBlocksExceptionStillPropagates`, which also assert the
measured block's own exception is the one that escapes.

Preserved: `MAX_OPEN_STAGES`, cancellation, idempotent close, no sampler while idle. The abandoned-
stage record now carries its own peak. Version string is now
`stage_memory_telemetry_v2_per_token_scoped`.

Tests: 9 in `StageTelemetryScopingTest`, plus the existing 16 in `StageTelemetryTest`.

## 2. R1-B — the v2 reader did not enforce its declared contract — **FIXED, all four**

All four confirmed. `BnfFeedBatchContractTest` covers each.

1. **Schema is now established first.** An unknown schema carrying `decoded` raises
   `BNF_FEED_BATCH_SCHEMA_UNKNOWN` instead of being accepted through the shortcut.
2. **Missing or blank v2 provenance is refused** with `BNF_FEED_DECODER_PROVENANCE_MISSING`; a
   wrong digest still raises `BNF_FEED_DECODER_SCHEMA_MISMATCH`.
3. **Raw bytes are verified against `raw_sha256` on every decode path.** A changed-but-parseable
   frame now raises `BNF_FEED_FRAME_HASH_MISMATCH`. The unverified accessor still returns the
   bytes, so evidence is never destroyed by the check. Invalid base64 is
   `BNF_FEED_FRAME_BASE64_INVALID`, not an absent frame.
4. **A missing or wrong-typed `frames` is corruption**, `BNF_FEED_BATCH_FRAMES_MISSING` /
   `…_NOT_AN_ARRAY`, distinct from a legitimately empty or event-only batch, which still reads.

**Legacy v1 is untouched**, as you required: a v1 record's persisted `decoded` is returned
verbatim, needs no provenance, and still reads even if it never recorded a frame hash.

No production code calls `frames()` or `decoded()` — only the writer uses the constants — so these
fail-closed throws cannot change runtime behaviour today. They constrain the future reader, which
was the point of shipping the reader first.

## 3. R1-C — wake-lock timing overstated timed-out holds — **FIXED**

Confirmed: `acquire(30_000)` but elapsed-to-release was logged as the hold, so a 120-second poll
logged 120 seconds.

`WakeLockAccounting` now distinguishes observed held state, acquisition timeout and
elapsed-to-release, and labels which it is:

| basis | upper bound |
| --- | --- |
| `OBSERVED_HELD_TO_RELEASE` | elapsed (still held at release) |
| `TIMED_OUT_UPPER_BOUND` | the timeout — your 120 s case bounds at 30 s |
| `NOT_HELD_AT_RELEASE_UPPER_BOUND` | elapsed |
| `UNAVAILABLE_CLOCK_WENT_BACKWARDS` | nothing counted |

`elapsedToReleaseMs` is logged beside `heldUpperBoundMs` so neither is mistaken for the other, and
**no field is called a measured hold** — a test asserts the string `heldMs=` is gone. Duplicate
release accounts nothing; reacquisition accounts each hold once; the untimed session lock is a
separate interval and is never bounded by a poll timeout. The service now passes
`WakeLockAccounting.POLL_TIMEOUT_MS` to `acquire`, so the two cannot drift — also asserted.
No acquire or release decision changed. 11 tests.

## 4. R1-D — poll telemetry — **DONE**

You are right that file length is not a capability blocker, and I should not have offered it as
one. Four narrow scopes, no change to scheduling, trading logic or persistence ordering:

| Stage | Seam |
| --- | --- |
| `poll` | outer token in `performPoll`, closed in the SAME `finally` that clears `pollInProgress` |
| `poll_fetch` | the `MarketSnapshotIdentity.acquire { coroutineScope { … } }` block, so the three concurrent fetches are inside the stage that owns them |
| `poll_brain` | the whole body of `runBrainAnalysis`, via a thin wrapper around `runBrainAnalysisMeasured` |
| `poll_persist` | `EvaluationLocalCache.appendBrainSnapshot` |

Early returns, exceptions and cancellation are covered: the outer token closes in the `finally`,
and a new `catch (t: Throwable)` records `CANCELLED` or `FAILED_<type>` and **rethrows untouched**,
so the poll's own failure behaviour is unchanged. The checkpoint stages remain wired through
`RecoveryDiagnostics.PassStats.stage`, so a poll overlapping a checkpoint produces both, with
`overlap_peak > 1` on each — which is the combined event you need to interpret the peaks.

## 5. R1-E — eligibility now follows the dated session authority — **FIXED**

You were right that 15:30 + 30 minutes was arbitrary, and that the authority already states it:
R0 ends 15:30, **R1 (3 Aug – 4 Dec 2026) ends 15:40**, R2 ends 15:45, R2b is NOT_STATED.

**Correction to my own R1 wording (R2-3):** I said the old constant "would have released today's
captures ten minutes early". That was backwards. 15:30 + 30 minutes is **16:00**, which against a
15:40 close is **20 minutes later** — the old gate was too *conservative*, not too permissive. It
delayed eligibility rather than releasing a live session. The code change stands; the explanation
was wrong.

`RawCaptureEligibility` v2 resolves the per-date close from that authority (injectable for tests)
and invents nothing. No owner preference was needed, so I withdraw decision 4 from my last reply.

| case | decision |
| --- | --- |
| IST date before today | `ELIGIBLE_PAST_SESSION` |
| today, now ≥ the dated close | `ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE` |
| today, before it | `PROTECTED_SESSION_NOT_CLOSED` |
| uncovered year, or a date no regime covers | `PROTECTED_CALENDAR_UNKNOWN` |
| regime or special session with no stated end | `PROTECTED_SESSION_END_NOT_STATED` |
| a non-session day, until its date rolls | `PROTECTED_NON_SESSION_DAY_NOT_ENDED` |
| clock before the capture | `PROTECTED_CLOCK_BEFORE_CAPTURE` |

A special session uses its own `continuousEndMinute` — Muhurat 2026 is tested at 15:40. Both proof
selection and deletion still share the one rule, and a textual guard fails if either file
reintroduces a private gate **or** if a close constant comes back into the predicate. No broker
call per file, no scheduling-policy change. 14 tests.

## 6. R1-F — battery documentation corrected

Each of your seven points, applied to `docs/storage/BATTERY_BASELINE_B546_20261130.md`:

- **11.9% is carried as Samsung's reported app percentage.** The 8.6-percentage-point figure is
  withdrawn and the document says explicitly that multiplying it by 72% was unfounded.
- **The partial-Monday vs full-week comparison is withdrawn**, including the "not an outlier"
  conclusion drawn from it.
- **Ingress and egress are separated.** Upstream vendor frames and bytes must not fall — that is a
  defect. Reduced *outbound* serialized bytes from dropping the derived JSON are the intended
  saving. Both now have their own measurement line.
- **The session wake-lock policy is presented as existing and unchanged**, with the explicit note
  that this says nothing about whether it is optimal and does not rule out a future measured
  improvement.
- **The CPU/traffic attribution limit is explicit**: a record with `overlap_peak > 1` does not own
  its `cpu_ms`, `rx_bytes` or `tx_bytes`, and more sampling will not fix that.
- **The gzip arithmetic in the checklist is corrected** to compare `stored_bytes` with
  `octet_length(original_body)`, and to decompress separately for `original_bytes` /
  `original_sha256`.
- **The imaginary trigger repair counter is removed** from the checklist and replaced with the
  isolated-endpoint verification the SQL harness already does.

## 7. Analysis that did not need a handset

### D.6 — projections, now done: `docs/storage/RETENTION_PROJECTIONS_20261130.md`

You were right that "needs one night of counters" was not a reason to produce nothing. Every
figure is labelled measured or projected, with ranges.

From your 11:19 snapshot (3,054 rows / 59,461,595 packed bytes → 19,470 B/row, ≈24.6 rows/min),
a full 09:15–15:30 session projects to **≈170 MB** packed today and **≈100 MB** with v2
(85.54% × 48.12% = −41.2% of total volume), both with a wide band.

**The conclusion is not comfortable and I am not softening it: one session exceeds the 64 MiB raw
target in both representations** — roughly 2.7× today, roughly 1.6× with v2. The raw cache is
structurally dependent on the night pass, and during a session it is *expected* to sit above
target because the current session is never eligible. I have **not** raised 64 MiB, and the
document states that a trim stopping below target does **not** mean the cache drains near zero.
Weekend and two-missed-night scenarios are included (≈510 MB / ≈300 MB resident at the third
open), with the note that the 40-file/16-MiB-per-pass bound may not clear a three-session backlog
in one night.

On your lifecycle point: 45 days applies to `brain_snapshot_summaries_*`, `brain_snapshot_trim_*`
and `build3_ab_*` only. **Other files in `day_evaluation/` have no lifecycle at all** — they are
counted in `evalAuxBytes` and deleted by nothing. That is now stated as an open question rather
than folded in.

### D.8 — starvation, now analysed: `ColdHistoryStarvationTest`, fake clock, no network

1. An over-budget candidate makes **no progress**.
2. It **blocks every later file**: the catch does `errors++; break`, and candidates are sorted
   oldest-first, so the same file is retried first on every pass. Five passes → five attempts at
   the same file → zero evictions anywhere. **Head-of-line blocking**, reproduced.
3. The refusal diagnostic is weak: it surfaces only as `errors` plus a generic
   `COLD_HISTORY_RETAINED: reason=…`, with no distinction from any other exception.
4. Nothing is ever at risk: an over-budget refusal deletes nothing and writes no index entry, and
   a local/checkpoint hash disagreement refuses before any download. Both pinned.

**Not redesigned.** The final SHA-256 verification is untouched and no chunk-index substitute is
introduced. The smallest safe correction — continue to the next candidate instead of `break`, with
a named `OVER_BUDGET` reason — changes which files are attempted and is left for your review.

## 8. Authoritative SQL and real fixtures

**SQL.** The reconstruction is gone. `tools/storage_capture_bytea_boundary_test.sql` now contains
your extracted `mr_capture_normalize_legacy_hex_v1()` and its trigger verbatim. Because the
authoritative definition names `public.mr_market_source_captures`, the harness builds the table in
`public`; it still runs in one transaction ending in ROLLBACK and the script now says it needs a
throwaway cluster. **18/18 checks pass**, including two the reconstruction would have missed:
legacy bytes with `body_encoding = 'identity'` are **not** repaired, and the grantee has **no**
direct EXECUTE on the function while still being able to INSERT. Still PostgreSQL, still **not**
PostgREST: the HTTP layer, PostgREST's JSON handling and the real
`Prefer: return=minimal,resolution=ignore-duplicates` path remain untested.

**Fixtures.** Verified independently before use: 3 batches, 229 data frames, every gzip length,
original length and `original_sha256` matching. Committed under
`app/src/test/resources/ws_fixtures/`. No payload case failed and nothing was skipped or
substituted.

**Real replay** (`BnfFeedBatchContractTest`): all 229 frames decode **identically** through the v1
persisted copy and the on-demand v2 path, with every `raw_sha256` verified.

**Measured representation on your real data** — replacing my synthetic figure:

```
TOTAL frames=229
v1_json_bytes=783487   v2_json_bytes=320873   json_reduction_pct=59.05
v1_gzip_bytes=151362   v2_gzip_bytes=78530    gzip_reduction_pct=48.12
```

**48.12%**, against your 49.62%. The difference is explained, not hand-waved: my v1 gzip baseline
is the **stored** payload (151,362 B) rather than your re-encoded 150,932 B, and my v2 frames carry
the added `capture_generation` and `frame_ordinal` fields. The synthetic 18.39% is withdrawn.
Raw preservation, not the percentage, is the primary result.

## 9. Your answers, acted on

1. Branch — stayed local, nothing pushed. Incremental bundle from `b7a065f` returned.
2. Candidate subset — the full/subset distinction is preserved verbatim in the report; still not
   run to completion here, and I have run no workflow.
3. Compat trigger — replaced, as above.
4. 30-minute margin — withdrawn; the dated authority supplies the close.
5. Poll seams — implemented.
6. Real samples — used; synthetic figure withdrawn.

## 10. Validation on this final source

| Check | Result |
| --- | --- |
| Android debug unit suite | **PASS** — 190 classes, **1796** tests, 0 failures, 0 errors, 0 skipped (was 186 / 1752 at `b7a065f`) |
| Capture bytea boundary, authoritative trigger, real PostgreSQL 16.15 | **PASS** — 18/18 |
| Real-fixture replay, 229 frames | **PASS** — identical v1 / on-demand-v2 decode, every `raw_sha256` verified |
| Complete candidate unit suite | **NOT RUN to completion** — unchanged blocker (§11) |
| Every phone acceptance item | **NOT RUN** — no handset |
| PostgREST layer | **NOT RUN** — PostgreSQL only |

Tests owned by this patch: 105 across 10 classes, of which 39 in four classes are new in R1
(`StageTelemetryScopingTest` 9, `WakeLockAccountingTest` 11, `BnfFeedBatchContractTest` 14,
`ColdHistoryStarvationTest` 5), plus 5 added to `RawCaptureEligibilityTest` (12 → 17).

## 11. Remaining capability blockers, unchanged

- **No handset.** Every phone acceptance item is NOT RUN, and no battery, restart or memory claim
  is made from host tests.
- **Complete candidate suite** not run to completion in this sandbox (the 213 MB child-JVM probe
  against a container that suspends CPU between commands).
- **No PostgREST**, as above.
