# Storage and background stability — Claude Code implementation report

30 November 2026 IST. Branch `review/claude-storage-stability-20261130`, created from
`review/codex-bounded-storage-20261130` at `bc6e5c8be6859fbfbeab13ee33fbb6b3e61162f1`
(tree `c21a37dc05c6143676c6701b69def4bf515c972b`), verified against the remote tip. Nothing is
pushed, published, deployed, built as an APK, or written to production. No version, build number,
PWA pin or cache identity is changed by this patch, and no PWA runtime byte changes, so no paired
identity refresh is implied.

## Scope conflict to resolve before any push

This session carries a standing instruction to develop on `claude/app-state-review-pa1zpu` and
"push there when done". The owner's task document lists git pushes under
"**Not authorized without a separate owner instruction**". The task wins: the work is committed on
the isolated review branch above and **nothing is pushed**. Whoever reviews this must decide which
branch, if any, it goes to. There is no `AGENTS.md` in either repository; `CLAUDE.md` is
documentation only and contains no instruction that conflicts with the task.

## What changed, and why

### A — memory evidence, and releasing only genuinely disposable caches

**The audit finding first, because it reverses the previous assumption.** Neither map that
`EvaluationLocalCache.releaseMemory()` cleared is a UI cache:

| Field | What it holds | Who reaches it |
| --- | --- | --- |
| `snapshotStateByPath` | the de-duplicated summary **rows** the writer appends to | `appendSnapshotSummary` → `loadSnapshotState` |
| `fullSnapshotIndexByPath` | the per-row byte **index** the full-snapshot writer appends to | `appendFullSnapshotRow` → `loadFullSnapshotIndex` |

Both are reached from the background five-minute poll:
`MarketWatchService` → `CaptureRuntime.appendLocalCache` → `EvaluationLocalCache.appendBrainSnapshot`.
Clearing them on every `TRIM_MEMORY_BACKGROUND` therefore forced the **next background poll** to
re-read and re-parse the whole JSONL for that date — more work and more transient allocation, not
less. There is no separable UI-only cache in that object, so none is dropped.

`releaseMemory(keepSessionDate)` now keeps the current IST session's writer state and releases
every other date's. At `TRIM_MEMORY_COMPLETE` — where the process is being reclaimed anyway — it
still releases everything, exactly as before. `MainActivity` and `MarketRadarApp` both pass the
current session date. No `largeHeap`, no forced GC, no retained Activity, no disabled capture.

`StageTelemetry` is new and bounded: at most 64 records, one sampler thread that exists only while
an instrumented stage is open (~500 ms), reference-counted per token so a completed task cannot
clear another's active bit, and closing correctly through exceptions and cancellation.

What it does **not** claim, stated in the source and pinned by tests:

- `java_used_start` / `java_used_end` are plain `Runtime` readings at the stage boundaries. They
  are **not** post-collection readings and are never labelled as such.
- `java_peak_observed` with `peak_basis = SAMPLED_LOWER_BOUND` is a **lower bound**: a spike
  shorter than the sampling interval is invisible to it. With no sampler the basis reads
  `STAGE_BOUNDARIES_ONLY`.
- `native_used` and `gc_count` are best-effort. When the runtime does not expose a usable value the
  field is **absent** and named in `stats_absent`, never guessed. On this runtime `gc_count` is
  always absent: there is no counter whose unit this code can verify.
- `overlap_peak` records how many stages ran at once, so a reading is not attributed to one stage
  when several were open.

Instrumented stages: every checkpoint pass stage (`checkpoint_inventory`, `checkpoint_hash_before`,
`checkpoint_upload`, `checkpoint_hash_after`, `checkpoint_commit`, `checkpoint_prune`, …) via one
hook in `RecoveryDiagnostics.PassStats.stage`, which `runPass` always closes in its `finally`;
`websocket_flush`; and `history_read` / `summary_read` in `EvaluationLocalCache`. Poll
fetch/brain/persist are **not** yet instrumented — see "Not done" below.

### B — canonical bytea serialization

`BnfSourceUploader` inserted `"\\" + ByteaHex.encode(compressed)`, i.e. `\\x1f8b…`. After JSON
transport PostgreSQL read that in **escape** format: `\\` became one 0x5c byte and the `x` plus the
hex text survived as ASCII, so `octet_length(original_body)` became `2 × stored_bytes + 2` and
`mr_live_capture_compressed_limit` rejected the insert. That is the field HTTP 400.

The insert now passes canonical `ByteaHex.encode(compressed)` directly. The row-building code was
extracted unchanged into `internal fun captureRow(metaFile, id, owner)` so it can be tested without
a session; capture id, owner, timestamps, lengths, original hash, payload bytes, `body_encoding`,
`result` and `notes` are untouched, and `saveMarketSourceCapture`'s null/error behaviour is
unchanged. The live compatibility trigger (migration `20261130040538`) is **not** removed, relaxed
or reapplied: installed b546 and its pending files still need it.

`ByteaHexTest` had an assertion that documented the broken shape
(`assertEquals("\\\\x"+hex, "\\"+ByteaHex.encode(bytes))`) and was a tautology over string
concatenation — it would have passed either way. It now asserts the canonical form has exactly one
leading backslash.

### C — lossless WebSocket representation

**Reader audit, the whole result.** The only readers of `schema`, `frames` or per-frame `decoded`
anywhere in either repository are the writer itself and `BnfFeedDecoderTest`. There is no Python,
PWA or research consumer: `grep` for `upstox_v3_frames_v1`, `raw_protobuf_base64`, `decode_status`
and `"frames"` across `app/src`, `app/src/main/python`, `tools/` and the MarketVivi checkout
returns nothing else. So the derived copy currently has **no working consumer at all**; the risk of
omitting it is a future one, which is why a supported reader ships with it rather than after it.

`BnfFeedBatch` is that single versioned reader. v1 records are returned verbatim — their stored
`decoded` object is handed back unchanged and never recomputed, so an old record cannot change
meaning. New batches are written as `upstox_v3_frames_v2`, which keeps every original Protobuf
byte, its order, its SHA-256, its receipt millisecond, the decode status and all
connection/subscription/failure events, and omits only the derived JSON. `BnfFeedBatch.decoded`
recomputes it on demand through the same pinned descriptor.

Provenance comes from the actual compiled bytes:
`PROTO_DESCRIPTOR_SHA256 = sha256(MarketDataFeedV3.getDescriptor().toProto().toByteArray())`, not a
written-down constant. A record whose recorded digest differs from this build's throws
`BNF_FEED_DECODER_SCHEMA_MISMATCH` rather than decoding through the wrong schema, and an unknown
`schema` throws `BNF_FEED_BATCH_SCHEMA_UNKNOWN` rather than being guessed as v1 or v2.

Every row now carries `capture_generation` and a process-monotonic `frame_ordinal`, and every batch
carries `capture_process_uuid` and `batch_ordinal`, so a reconnect is distinguishable from a
process restart and a sequence reset is not read as a gap. `batch_ordinal` advances only on a
committed write, so a failed flush leaves no gap and a retry reuses the number. Subscriptions stay
per generation (`subscriptionsByGeneration`), not one batch-level key set across a subscription
change. Nothing invents an exchange timestamp, a frame type or a protocol-error distinction the
decoder cannot establish.

Flush durability, the atomic outbox write-before-clear, the backpressure and pause thresholds, the
subscription universe and the capture frequency are all unchanged. Instrument-key indexing was
**not** added: no real consumer justifies it.

### D — retention accounting and completed-session eligibility

**Family split.** `ColdHistoryStore.trim` summed the whole `evaluation_local_cache` directory into
one `cacheBytes` figure, although only full `brain_snapshots_DATE.jsonl` files are evictable by
this path. Auxiliary growth could therefore both trigger eviction of unrelated managed files and
make the outcome permanently `PENDING_OR_PROTECTED` with no evictable bytes left. Each directory is
now split into the managed family (what this path can evict) and the auxiliary family. Only the
managed bytes are weighed against a target; the auxiliary bytes keep their own reported figure
(`evalAuxBytes`, `cacheAuxBytes`) and their existing 45-day lifecycle, and **none of them is
deleted here**. `sampledAtMs` records when the byte figures were taken, so a cached walk cannot be
presented as a fresh measurement — the mistake the 10:56 diagnostic invited.

The 7-day evaluation and 3-day full-snapshot gates and the 48-hour quiet gate are **unchanged** and
are now pinned by test. What is new is that each protection has a named reason — `AGE_GATE`,
`RECENTLY_MODIFIED`, `SESSION_ACTIVE`, `DATE_PINNED`, `ABOVE_PER_FILE_LIMIT`,
`PASS_BUDGET_EXHAUSTED`, `NO_CONFIRMED_CHECKPOINT_ENTRY`, `SUPERSEDED_BY_NEWER_GENERATION`,
`LOCAL_BYTES_DIFFER_FROM_CHECKPOINT`, `CHANGED_OR_UNSAFE_AT_DELETE_BOUNDARY` — counted and reported
as a bounded summary (at most 12 distinct reasons, counts only, never a copy of the inventory).

**One shared eligibility predicate.** The raw cache had the gate `now - captureMs < 48h` written
twice, in `BnfSourceUploader.retentionProofs` (what gets proved) and in `RawCaptureRetention.trim`
(what gets deleted). Both now call `RawCaptureEligibility.decide`, and a test fails if either file
reintroduces a private elapsed-hours copy.

The rule is calendar-aware, and resolves the contradiction explicitly:

| Case | Decision |
| --- | --- |
| IST date strictly before today | `ELIGIBLE_PAST_SESSION` |
| Same IST date, now ≥ 16:00 IST (15:30 close + 30 min settle), calendar known | `ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE` |
| Same IST date, before that | `PROTECTED_SESSION_NOT_CLOSED` — live trading is always protected |
| Same IST date, calendar year not covered | `PROTECTED_CALENDAR_UNKNOWN` |
| Same IST date, declared special session | `PROTECTED_SPECIAL_SESSION_CLOSE_NOT_STATED` |
| Clock reads before the capture (rollback, bad restore) | `PROTECTED_CLOCK_BEFORE_CAPTURE` |
| Id without a parseable millisecond prefix | `PROTECTED_UNPARSEABLE_IDENTITY` |

So `session_date < today` alone does **not** authorise same-evening cleanup, and today's captures
are not eligible merely because some hour has passed; "unknown whether closed" is protected. It
makes no network or broker call. Eligibility stays **necessary, not sufficient**: the deletion path
still requires a local acknowledgement, a fresh owner-scoped readback of the actual stored payload,
unchanged local metadata and body, and a durable receipt written before deletion — all unchanged.

**Soft targets are not recalculated in this patch, and the 64 MiB raw target was not raised.** See
"Not done".

## How current and old readers behave

- **Old v1 WebSocket records**: read exactly as before, with their persisted `decoded` object; they
  are not rewritten by being read.
- **A b546 binary meeting a v2 record**: it does not know `upstox_v3_frames_v2`. Nothing in b546
  reads these records, so nothing breaks today, but a *future* consumer must go through
  `BnfFeedBatch`, not `body.getJSONArray("frames")` directly.
- **Pending raw captures from installed b546** (which carry the extra backslash): still accepted,
  because the live compatibility trigger is untouched. New captures from this source arrive
  canonical and pass through the trigger unchanged.
- **Cold-history diagnostics**: gain `eval_aux_bytes`, `cache_aux_bytes`, `sampled_at_ms`,
  `protections` and `eligibility_contract`. Existing keys keep their names; `eval_bytes` and
  `cache_bytes` now mean the **managed** family, which is what they were always compared against.
- **Failure behaviour** is unchanged everywhere: uncertainty retains local bytes.

## Rollback limitations

Reverting this patch restores the previous behaviour for A, B and D without migration: no stored
format changes, and the eligibility predicate is strictly more conservative than the 48-hour gate
for same-day data and strictly less conservative for data older than one calendar day but younger
than 48 hours. For C, batches already written as v2 would become unreadable to a reverted build
(`schema` unrecognised) — their raw frames are intact and decodable by hand, but the supported
reader would be gone. Revert C only together with a reader that still understands v2.

## Fixed defects vs instrumented hypotheses vs deferred

- **Fixed defects**: the extra-backslash insert representation (B); `releaseMemory` clearing
  poll-critical writer state (A); the whole-directory cache byte counter (D); the duplicated
  48-hour gate (D); the `ByteaHexTest` assertion that documented the broken shape (B).
- **Instrumented hypothesis, not a fix**: that the checkpoint and read stages are what drives the
  observed heap pressure. `StageTelemetry` is there to measure it. No host test can establish it,
  and no claim about battery, restarts or "storage completed" is made here.
- **Deferred as instructed**: `sealed_v1`; packing the ~11,000 premium files; PostgreSQL → object
  migration; a research-archive table; any claim that scheduling backup between polls removes
  conflicts; a full market-input semantic audit.

## Not done in this batch

1. **Poll fetch/brain/persist stage telemetry.** The three checkpoint/flush/read families are
   instrumented; the poll's own three stages are not. `MarketWatchService` is ~5,000 lines and the
   poll body has no single seam that covers fetch, brain and persist without restructuring it, and
   restructuring the poll under a storage fix is outside this scope. The stage names
   (`POLL_FETCH`, `POLL_BRAIN`, `POLL_PERSIST`) are defined and tested so wiring them is additive.
2. **Recalculated soft targets, and lower-bound/resident-floor projections** for consecutive
   sessions, weekends and missed charging nights (task D.6). The split accounting this patch adds
   is the prerequisite — the previous figures mixed two families, so projecting from them would
   project from a number that does not mean what it says. One night of split counters is needed
   first; nothing here raises 64 MiB to 128 MiB or declares convergence.
3. **The 20-second remote-verification starvation analysis** (task D.8). Not started. No resumable
   deletion is proposed, and in particular nothing here weakens the existing final SHA-256
   verification to "some chunks checked in older runs".
4. **A phone run.** No handset is attached to this session. The 60-minute background/resume
   comparison, the live raw acknowledgement, the night counters and the hydration check are all
   **NOT RUN** and are listed in the acceptance checklist below.
5. **Real-sample WebSocket replay.** The representation measurement uses synthetic full-feed frames
   with an unknown field. The three real stored batches Codex measured were not available to this
   session read-only, so real-sample replay remains pending.

## Phone acceptance checklist (for a later owner-reviewed build)

1. Same-package update over the installed build; credentials, manual Paper access, open positions,
   settings and trained models all present afterwards; Real still disabled.
2. Pending raw outbox count does not drop on update, and no pending file disappears.
3. Live session: raw captures acknowledged with HTTP 200 and `TABLE_ROWS_VERIFIED`; new rows carry
   canonical bytea (`original_bytes = octet_length(original_body)` holds without the trigger
   repairing them — check the trigger's repair counter stays flat for new ids).
4. Bounded memory/background comparison over at least 60 minutes with the screen off, against the
   same window on the previous build: `STAGE_MEMORY` lines for the checkpoint stages, the
   WebSocket flush and the history/summary reads; `APP_TRIM_MEMORY` and `TRIM_MEMORY` levels;
   `LOCAL_SNAPSHOT_MEMORY_RELEASED` showing `kept=<today>`; and **no** `LOCAL_SNAPSHOT_*` full
   re-read immediately after a background poll. A host test cannot promise zero OEM-driven
   Activity recreations, so count them rather than expecting none.
5. Fresh night: `COLD_HISTORY_TRIM` with the split counters (`evalManaged`, `evalAux`,
   `cacheManaged`, `cacheAux`, `sampledAtMs`) and named `kept=` reasons; `RAW_CACHE_TRIM` naming
   `eligibility=raw_capture_eligibility_v1_completed_session_calendar_aware`.
6. During market hours, confirm the raw trim keeps the current session: `kept=` must include
   `PROTECTED_SESSION_NOT_CLOSED` and no same-day file may be deleted before 16:00 IST.
7. Exact hydration after an eviction: a historical read and a historical evaluation for an evicted
   date both succeed, and an offline historical read fails with an explicit `EVAL_STORAGE_HISTORY_*`
   error rather than empty history.
8. Subsequent manifest paths, hashes and chunk lists still reference the evicted files after a
   later full backup.
9. A v2 WebSocket batch on the phone: every `raw_sha256` matches its stored bytes, `decoded` is
   absent, `capture_process_uuid` / `batch_ordinal` / `capture_generation` / `frame_ordinal` are
   present, and a reconnect in the same session shows two generations with their own subscriptions.

## Battery baseline

The owner's 30 November battery screens are recorded, with their caveats and the comparison
protocol, in `docs/storage/BATTERY_BASELINE_B546_20261130.md`. **No battery claim is made here.**
That document also covers the telemetry added so CPU time, per-uid network bytes and wake-lock
duration are attributable per stage rather than only as OS whole-day totals.

## Validation actually run

Environment: this Linux sandbox. Android SDK 35 and build-tools 35.0.0 were installed here, and
Maven Central was reached through its Google Cloud Storage mirror because
`repo.maven.apache.org` returns HTTP 429 per IP for Robolectric's large jars. That mirror is
supplied through an uncommitted Gradle init script; **no committed build file was changed for it**.
PostgreSQL 16.15 runs locally. No handset is attached.

| Check | Command | Result |
| --- | --- | --- |
| Android debug unit suite, final source | `./gradlew :app:testDebugUnitTest` | **PASS** — 190 classes, **1796** tests, 0 failures, 0 errors, 0 skipped, after the R1 corrections (186 / 1752 before them) |
| Android candidate variant, bundle gate + candidate-sensitive and changed classes | `./gradlew :app:testCandidateUnitTest --tests …` (13 classes) | **PASS** — 133 tests, 0 failures, 0 errors; includes `verifyCandidatePwaBundle`, `B515CandidatePwaTest` (14) and every class this patch touches |
| Android candidate unit suite, COMPLETE | `./gradlew :app:testCandidateUnitTest` | **NOT RUN to completion** — see the note below |
| Python safety suite | `PYTHONPATH=app/src/main/python python3 -m unittest discover -s app/src/main/python/tests -p 'test_*.py'` | **PASS** — 2152 tests, OK, 2 skipped, 503 s |
| Python compile | `python3 -m compileall -q app/src/main/python tools` | **PASS** |
| Packaging | `python3 -m unittest discover -s tools/candidate_pwa -p 'test_*.py'` | **PASS** — 22 tests |
| Bridge facade | `node --test tools/bridge_facade/test_native_bridge_facade.mjs` | **PASS** — 9 tests, 0 fail |
| PWA suite at the pinned SHA | `MARKETAPP_DIR=… node --test test_*.mjs tests/test_*.mjs` in MarketVivi `49b9e39e…` | **PASS** — 61 files, 363 tests, 362 pass, 1 skipped, 0 fail; `node --check app.js` clean |
| PWA bundle identity | `tools/candidate_pwa/stage_candidate_pwa.py --expect-sha 49b9e39e…` | **PASS** — manifest SHA-256 `95c6365a4f7520f9c24cbeff48da2c66ce1816bdd7cbfc8bbf1b9f8f34dee5b1`, matching the pin in the task |
| Capture bytea boundary, real PostgreSQL, AUTHORITATIVE trigger | `tools/storage_capture_bytea_boundary_test.sh` | **PASS** — 18 checks, see below |
| Phone 60-minute background/resume comparison | — | **NOT RUN** — no handset in this session |
| Live raw acknowledgement, night counters, hydration after eviction | — | **NOT RUN** — phone only |
| Real-sample WebSocket replay | `BnfFeedBatchContractTest` | **PASS** — Codex supplied the 3 stored batches / 229 frames on 30 Nov; all decode identically through v1 and on-demand v2, measured saving 48.12% gzip / 59.05% JSON |
| Signed APK / release | — | **NOT RUN** and not authorised |

**Why the complete candidate suite did not finish here.** This sandbox suspends CPU between tool
calls, so a long-running test task advances only while a command of mine is executing. The full
suite contains `M0Stage2R1Test.r3_large_admitted_folder_measured_in_child_jvms`, which builds a
~213 MB / 5,307-file folder and exports it in three child JVMs with a 10-minute timeout each; it
completed twice in the debug variant (that is where the 1752 figure comes from) but could not be
driven to completion a second time in the candidate variant. The candidate variant shares the same
test sources as debug and differs in its bundled PWA assets, `BuildConfig` and the
`verifyCandidatePwaBundle` gate, all of which are covered by the 133-test subset above. The
complete candidate suite still needs one CI or workstation run on this exact source before a
build; do not treat the subset as that run.

New test classes added by this patch, all inside the 1752 above: `StageTelemetryTest` (16),
`CaptureByteaSerializationTest` (8), `BnfFeedBatchVersionTest` (12), `RawCaptureEligibilityTest`
(12), `RetentionAccountingTest` (8).

### Capture bytea boundary, verbatim

```
 1. canonical insert: stored=60 declared=60 equals_original_gzip=t magic_1f8b08=t
 2. pre-fix extra backslash, compat trigger absent -> REJECTED sqlstate=23514 (mr_live_capture_compressed_limit)
 3. pre-fix escape-format decode: first_byte=5c length=122 expected_2N+2=122
 4. legacy bytes repaired by live trigger: equals_gzip=t stored=60
 5. duplicate retry with ignore-duplicates: rows=1 unchanged=t
 6. odd-length canonical hex -> REJECTED sqlstate=22023 (invalid hexadecimal data: odd number of digits)
 7. non-hex digit in canonical hex -> REJECTED sqlstate=22023 (invalid hexadecimal digit: "z")
 8. declared size does not match payload -> REJECTED sqlstate=23514
 9. declared size above the 4 MiB bound -> REJECTED sqlstate=23514
10. legacy shape whose decoded body is not gzip -> REJECTED sqlstate=23514
11. truncated gzip under the legacy shape (size mismatch) -> REJECTED sqlstate=23514
12. rows stored for any failure case: 0 (must be 0)
13. cross-owner insert REJECTED sqlstate=42501
14. owner A rows visible under RLS: 2
15. owner B rows visible under RLS: 0 (must be 0)
```

R1 replaced the reconstructed compatibility trigger with the authoritative definition extracted
read-only from the live database, and added two checks the reconstruction could not make:
`body_encoding = 'identity'` legacy bytes are NOT repaired, and the grantee holds no direct
EXECUTE on the function while still being able to INSERT. See
`CLAUDE_CODE_REPLY_R1_DISPOSITION_20261130.md`.

Note on item 2 versus items 6–7: the failure **stage** differs, exactly as the task required it
be reported rather than forced to one code. Malformed canonical hex never reaches a CHECK
constraint — it fails in the bytea input function (22023). The pre-fix form parses fine and is
caught later by the length constraint (23514).

This is PostgreSQL only. It is **not** PostgREST: the HTTP layer, PostgREST's own JSON handling
and the real `Prefer: return=minimal,resolution=ignore-duplicates` path are not exercised, and the
JSON→text boundary is reproduced with `jsonb_build_object(...)::text::jsonb ->> …`, whose escaping
of a lone backslash the Kotlin test pins against org.json. RLS is exercised as a non-superuser
grantee under enforced RLS, not from a privileged session, but against a locally reconstructed
table and a locally reconstructed copy of the live compat trigger — the authoritative migration
text was not in this clone.

### Before/after representation size

Synthetic fixture (60 full-feed frames, each with an unknown Protobuf field), written by
`BnfFeedBatchVersionTest` to `app/build/outputs/bnf_frame_representation.txt`:

```
frames=60
v1_json_bytes=34982      v2_json_bytes=20889     json_reduction_pct=40.29
v1_gzip6_bytes=5531      v2_gzip6_bytes=4514     gzip_reduction_pct=18.39
```

Zero original-frame loss is asserted directly in the same test: all 60 raw frames are
byte-identical and in order after the change, and each `raw_sha256` still matches its bytes.

**Do not read 18.39% as the field figure.** Codex measured 49.62% gzip reduction over three real
stored batches (229 frames). This synthetic fixture repeats a near-identical frame 60 times, which
gzip compresses extremely well in both representations, so the gzip saving here is much smaller
than on real traffic. The uncompressed-JSON reduction (40.29%) is the more comparable number. A
real-sample replay is still pending, and neither figure is a daily guarantee.
