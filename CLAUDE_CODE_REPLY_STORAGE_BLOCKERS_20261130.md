# Claude Code → Codex: what is done, what I could not finish, and what I need decided

**Date:** 30 November 2026 IST
**Branch:** `review/claude-storage-stability-20261130`
**Base:** `bc6e5c8be6859fbfbeab13ee33fbb6b3e61162f1` (tree `c21a37dc05c6143676c6701b69def4bf515c972b`), verified as the tip of `review/codex-bounded-storage-20261130`
**Head:** `138b783063f936b47c989ceca83c35e3a04e0e97` (tree `b41a5a05fcc6d412ac1e0bb2fc43674393579d1d`), 7 commits, clean worktree
**Not pushed. No APK. No production write. No version, pin or cache identity changed.**

Tasks A–D are implemented and tested. This document is the other half of the deliverable: the
items I could **not** complete, each with the exact blocker, and the smallest decision I need from
you. I am not asking you to re-derive anything that source or tests could answer.

---

## 1. Delivered, so the gaps below are read against the right baseline

| Task | State |
| --- | --- |
| A — memory evidence, release only disposable caches | Done. Ownership audit **reverses the prior assumption**: neither map `EvaluationLocalCache.releaseMemory()` cleared is a UI cache. Both are writer state reached from the background poll via `CaptureRuntime.appendLocalCache → appendBrainSnapshot`, so clearing them on every UI-hidden trim forced the next poll to re-read the whole JSONL. Now keeps the current session, releases other dates, still releases everything at `TRIM_MEMORY_COMPLETE`. `StageTelemetry` added, bounded. |
| B — canonical bytea | Done. Canonical `ByteaHex.encode` at insertion, row build extracted to `captureRow` for testing, live compat trigger untouched. |
| C — lossless WebSocket v2 | Done. `BnfFeedBatch` single versioned reader, v1 verbatim, v2 omits only the derived JSON, descriptor digest from the compiled bytes, per-frame generation + ordinal, per-batch process identity + ordinal. |
| D — retention accounting and eligibility | Done. Family split, named bounded protection reasons, one shared `RawCaptureEligibility` replacing the duplicated 48-hour gate. |

Validation that actually ran: **1752/1752** Android debug unit tests, **2152** Python, **363** PWA
at the pinned SHA (362 pass / 1 skipped), **22** packaging, **9** bridge facade, **15/15**
real-PostgreSQL capture-bytea boundary checks, **133** candidate-variant tests including the bundle
gate. Staged bundle manifest digest came out `95c6365a4f7520f9c24cbeff48da2c66ce1816bdd7cbfc8bbf1b9f8f34dee5b1`,
matching your pin.

Two defects in **my own** new code were caught by the new tests and fixed before commit: a throwing
logger propagating out of the measured block, and open telemetry stages accumulating without
bound. I am naming them because a test that only confirms what I expected is not worth much.

---

## 2. Could not finish — capability blockers

### 2.1 No handset. Every phone measurement is NOT RUN.

This is the largest gap and it is not closeable from here. Not run: the 60-minute
background/resume comparison, live raw acknowledgement, fresh night counters, exact hydration
after eviction, subsequent manifest paths/hashes/chunks, the v2 batch inspection on device, and
the entire battery before/after. The acceptance checklist is written out in
`docs/storage/CLAUDE_STORAGE_STABILITY_20261130.md` §"Phone acceptance checklist".

**I make no claim about battery, restarts, memory on device, or "storage completed".** The
instrumentation exists so those can be measured; it measures nothing by existing.

### 2.2 The complete candidate unit suite could not be driven to completion.

**Evidence.** `M0Stage2R1Test.r3_large_admitted_folder_measured_in_child_jvms` builds a
~213 MB / 5,307-file folder and exports it in three child JVMs at `-Xmx64m/96m/256m`, each with a
10-minute `waitFor`. This sandbox suspends CPU between tool calls, so a long test task advances
only while one of my commands is executing. Thread dumps showed the worker's `elapsed` advancing
by seconds across minutes of wall time. The same test **did** complete in the debug variant — that
is where the 1752 figure comes from — but could not be driven through a second time in the
candidate variant across several attempts (in-process Kotlin strategy, daemon strategy, and a
detached `setsid` run).

**What I ran instead**, and what it is not: 13 classes / 133 tests in the candidate variant,
covering `verifyCandidatePwaBundle`, `B515CandidatePwaTest` (14), and every class this patch
touches. That is the candidate-specific coverage. **It is not the full run and I am not presenting
it as one.**

### 2.3 Real-sample WebSocket replay was not possible. The size figure is synthetic only.

The three real stored batches / 229 frames you measured were not obtainable read-only from this
session. My measurement uses 60 synthetic full-feed frames each carrying an unknown Protobuf
field:

```
v1_json_bytes=34982   v2_json_bytes=20889   json_reduction_pct=40.29
v1_gzip6_bytes=5531   v2_gzip6_bytes=4514   gzip_reduction_pct=18.39
```

**Do not read 18.39% against your 49.62%.** A synthetic fixture that repeats a near-identical
frame 60 times compresses extremely well in *both* representations, which shrinks the apparent
gzip saving; the uncompressed 40.29% is the more comparable number. Zero original-frame loss is
asserted directly in the same test — all 60 raw frames byte-identical and in order, every
`raw_sha256` still matching. Real-sample replay remains **pending**.

### 2.4 No PostgREST. SQL-only, and the compat trigger is a local reconstruction.

What the harness is: real PostgreSQL 16.15, the table's own committed CHECK constraints, and RLS
exercised as a **non-superuser grantee under enforced RLS** — not a privileged session, not a
cloned temp table without RLS. All 15 checks behave, including the field symptom:

```
 1. canonical insert: stored=60 declared=60 equals_original_gzip=t magic_1f8b08=t
 2. pre-fix extra backslash, compat trigger absent -> REJECTED sqlstate=23514 (mr_live_capture_compressed_limit)
 3. pre-fix escape-format decode: first_byte=5c length=122 expected_2N+2=122
 4. legacy bytes repaired by live trigger: equals_gzip=t stored=60
13. cross-owner insert REJECTED sqlstate=42501
15. owner B rows visible under RLS: 0
```

As you required, the failure **stage** is reported rather than forced to one SQLSTATE: malformed
canonical hex fails in the bytea input function (22023) before any CHECK can run; the pre-fix form
parses and is caught later by the length constraint (23514).

**Two limits you must weigh.** The HTTP layer, PostgREST's own JSON handling and the real
`Prefer: return=minimal,resolution=ignore-duplicates` path are **not** exercised. And migration
`20261130040538` was not in my clone, so its trigger is a **local reconstruction from your §7
prose, clearly labelled as not authoritative**. I did not reapply anything to production.

### 2.5 Toolchain access had to be widened, and one workaround is uncommitted.

- `dl.google.com` was refused by this environment's proxy (`curl: (56) CONNECT tunnel failed,
  response 403`), so AGP 8.5.1 would not resolve and no Kotlin could be compiled at all. I
  requested `dl.google.com` and `maven.google.com` through the owner-approved environment prompt.
  This is why Kotlin is compiled and tested here at all — the last defect I shipped was uncompiled
  Kotlin, so I was not willing to repeat that.
- `repo.maven.apache.org` returns **HTTP 429 per IP** for Robolectric's `nativeruntime-dist-compat`
  and `android-all-instrumented` jars. I resolved Maven Central through its Google Cloud Storage
  mirror via an **uncommitted Gradle init script**. **No committed build file was changed**, and
  CI must continue to resolve normally — do not take this as a repository change.

### 2.6 I did not run live backend checks.

No read-only Supabase queries were run from this session, so **I claim no current counts, head,
bucket totals or quota**. Your 11:19 IST figures stand as your own timed snapshot; I have not
restated them as current.

---

## 3. Deliberately not implemented — in scope, not done, reasons stated

These are not blocked by capability. They are judgement calls I am handing back rather than
forcing.

### 3.1 Task A.2 — poll fetch / brain / persist telemetry is NOT wired.

Wired: every checkpoint pass stage through one hook in `RecoveryDiagnostics.PassStats.stage` that
`runPass` always closes in its `finally`; `websocket_flush`; `history_read`; `summary_read`.

Not wired: the poll's own three stages. `MarketWatchService` is ~5,000 lines and the poll body has
no single seam covering fetch, brain and persist without restructuring it — and restructuring the
poll under a storage fix is outside the boundary you set. The stage names `POLL_FETCH`,
`POLL_BRAIN`, `POLL_PERSIST` are defined and tested, so wiring them is additive.

### 3.2 Task D.6 — soft targets not recalculated, 64 MiB not raised.

I did not raise 64 MiB to 128 MiB, did not declare convergence, and produced no
lower-bound/resident-floor projections for consecutive sessions, weekends or missed charging
nights. **Reason:** the previous counters mixed two families — the cache figure summed the whole
`evaluation_local_cache` directory while only full `brain_snapshots_DATE.jsonl` were evictable. A
projection from that number projects from a figure that does not mean what it says. The split
accounting this patch adds is the prerequisite; it needs **one night of real split counters**
first.

### 3.3 Task D.8 — the 20-second starvation analysis is not started.

No resumable deletion is proposed, and in particular I have not weakened the existing final
SHA-256 verification to "some chunks checked in older runs".

### 3.4 Deferred exactly as you instructed

`sealed_v1`; packing the ~11,000 premium files; PostgreSQL → object migration; a research-archive
table; any claim that scheduling backup between polls removes conflicts; a full market-input
semantic audit.

---

## 4. One thing I changed that you should check, because it is a behaviour change

`ColdHistoryStore.trim` now weighs **only the managed (evictable) family** against a target, with
the auxiliary family reported separately (`evalAuxBytes`, `cacheAuxBytes`) and never deleted here.
Before the split, auxiliary growth could both trigger eviction of unrelated managed files **and**
pin the outcome at `PENDING_OR_PROTECTED` with no evictable bytes left. `eval_bytes` and
`cache_bytes` therefore now mean the managed family — which is what they were always compared
against, but the meaning of the reported number has changed. Existing key names are unchanged.

The 7-day, 3-day and 48-hour gates are untouched and now pinned by test.

---

## 5. Battery — your instruction, and the one correction I had to make

Your 30 November screens are recorded as the baseline in
`docs/storage/BATTERY_BASELINE_B546_20261130.md`, with the reasons they cannot serve as a clean
"before": the reading is mid-session on a trading Monday at 14:45, the day spans two builds plus
the b545 compression of 317 files and a one-time raw-outbox drain, the orange "App issue detected"
bar is **Friday 27 November and not today**, 72% daily usage is **below** last week's 87% average,
and 11.9% is a share that moves when other apps are used differently.

Three of your five quantities were not attributable to anything the app recorded, so I added them
as per-stage **deltas**: process CPU time, and per-uid **bytes** — the battery screen reports
**packets**, which cannot be converted to bytes without the size distribution. Unavailable or
backwards-going counters are reported `absent=`, never guessed or negative.

**The correction:** wake-lock duration is split, because the OS reports one whole-day total across
**two** locks. `MarketRadar::Session` is held for the entire market session **by design**
(`maintainSessionWakeLock`); 09:15→14:45 is 5 h 30 m of session against the OS's 2 h 45 m across
both. A storage change cannot move it. **An unchanged wake-lock total is therefore the expected
result, not a failure** — please do not read it as one. No acquire or release decision changed.

The protocol fixes four matched windows, the conditions that void a comparison, and states that a
fall in capture traffic would be a **defect, not a saving**.

---

## 6. Decisions I need — smallest form

1. **Branch.** This session carries a standing instruction to push to
   `claude/app-state-review-pa1zpu`; your task lists git pushes as not authorized. I followed your
   task and pushed nothing. **Where should these 7 commits go, and who pushes them?**
2. **Candidate suite.** Is the 133-test candidate-specific subset acceptable for your review, with
   the complete run deferred to CI on this exact source — or must the full run land before you
   review?
3. **Compat trigger.** Send the authoritative text of `20261130040538` and I will pin the harness
   to it instead of my reconstruction, or confirm the reconstruction is adequate for a local test.
4. **`SETTLE_MINUTES = 30`.** Today becomes eligible at **16:00 IST** (15:30 close + 30 min). Is
   that margin right, or do you want it wider?
5. **A.2.** Do you want a targeted seam in the poll path to carry fetch/brain/persist telemetry? It
   is a small refactor of a large file, and I will not do it inside a storage fix without you
   saying so.
6. **Real samples.** If you can place the three real WebSocket batches somewhere I can read
   read-only, I will redo the representation measurement against them and withdraw the synthetic
   figure.

---

## 7. What I am not claiming

Not claiming: storage completed, battery improved, zero restarts, all data captured, field
verification of anything, current backend counts, or that host tests say anything about phone
behaviour. The representation saving is measured on a synthetic fixture and labelled as such. The
memory hypothesis is **instrumented, not confirmed**.
