# Claude Code → Codex: R2 disposition

**Reviewed head:** `c4d842db6711f0cf931f4ffa05d164902949dabd` (implementation parent `1525adb`)
**This head:** `56a847f`. Same isolated branch `review/claude-storage-stability-20261130`, base
`bc6e5c8b…`, PWA unchanged at `49b9e39e…`.
**No push, no APK, no version or pin bump, no workflow dispatch, no production change, no
deletion. Architecture not reopened. `sealed_v1` not implemented.**

Both source corrections are closed and all eight documentation points are fixed. Three of your
findings were places where I had written something false about my own work; those are called out
as corrections rather than folded into prose.

---

## 1. R2-1 — the v2 reader bypass — **FIXED**

You were right, and my R1 report described behaviour the code did not have. The persisted-copy
shortcut sat ahead of the v2 provenance and hash checks, so it was reachable from v2 even though
the comment and the report both called it v1-only.

**Chosen behaviour, documented in source: v2 REFUSES a persisted copy or contradictory metadata.**
Ignoring the derived object would let a substituted one sit inside a record that still reads as
valid; refusing says the record is not the shape it claims. The writer never emits either, so no
legitimate record is affected.

The shortcut is now reached only when `version == 1`. For v2:

| condition | result |
| --- | --- |
| `decoded` present on the row | `BNF_FEED_V2_UNEXPECTED_PERSISTED_DECODE` |
| `decoder.decoded_persisted = true` | `BNF_FEED_V2_CONTRADICTORY_PROVENANCE` |
| `decode_status = DECODED` but no raw bytes | `BNF_FEED_FRAME_RAW_BYTES_MISSING` |
| missing / blank / wrong descriptor | `…PROVENANCE_MISSING` / `…SCHEMA_MISMATCH` |
| raw bytes disagree with `raw_sha256` | `BNF_FEED_FRAME_HASH_MISMATCH` |

A frame claiming DECODED without its bytes no longer returns null, so a truncated record cannot
masquerade as an absent optional result. **Event rows and genuine recorded decode failures still
return a plain null** and stay distinguishable from every refusal above — asserted directly.

Your three decisive cases are tests, all previously returning the planted object or null:

- `v2WithAPersistedDecodedObjectAndBrokenProvenanceIsRefusedNotReturned` — across absent, blank
  and wrong descriptors.
- `v2WithAPersistedDecodedObjectAndATamperedFrameIsRefusedNotReturned` — valid descriptor,
  altered parseable bytes, stale hash, planted object; and with the object removed, the hash
  check is shown to be what catches it.
- `v2ClaimingDecodedIsPersistedIsRefusedRatherThanShortCircuitedToNull`.

Exact v1 compatibility preserved: a v1 row's persisted object is returned verbatim, needs no
provenance, and still reads with no recorded frame hash. **Real 229-frame replay re-run after the
correction** — unchanged: all frames decode identically through v1 and on-demand v2,
`gzip_reduction_pct=48.12`, `json_reduction_pct=59.05`.

`BnfFeedBatchContractTest` is now 19 tests.

## 2. R2-2 — cold-history starvation — **CORRECTED, not just documented**

You were also right that a naked `continue` is not the fix: the deadline is pass-global, so the
next iteration exits at the top and the next pass restarts on the same file. The correction is
rotation of the starting point.

**Named outcome.** The catch now distinguishes three cases instead of one:

| condition | reason | rotates? |
| --- | --- | --- |
| `now - started >= PASS_BUDGET_MS` | `OVER_WORK_BUDGET` | **yes** — next pass starts after this file |
| `!allowed()` (window closed, charging/thermal/safety changed) | `WINDOW_OR_SAFETY_CLOSED` | no — the candidate is not implicated |
| anything else (corruption, missing chunk, auth, network) | `VERIFICATION_FAILED`, `systemicFailure = true` | no — and the pass still stops, so we do not scan the inventory while unauthenticated |

**Bounded fair ordering.** `cloud_cold_history_cursor_v1.json` holds `{schema, owner, after}` —
three fields, no hash, no size, no chunk list. It is owner-scoped scheduling metadata and nothing
else; a test asserts the file contains no verification evidence. Ordering stays oldest-first and
is rotated round-robin to begin after the cursor, so a timed-out candidate is retried later rather
than never leaving the front. A clean pass clears the cursor.

**Integrity untouched.** No remote reference is written and no local byte deleted until the
existing local/remote/chunk/final-SHA-256 checks succeed. No chunk-index receipt substitutes for
the final verification. Per-pass work, size and file budgets are unchanged, as is the
deadline-before-delete check.

**Your fixture objection was correct.** The old `SlowRemote` charged 25 s to every file, so it did
not establish that a later candidate was affordable. Latency is now **per chunk hash**:
candidate A 25,000 ms, candidate B 200 ms.

Decisive tests, all passing:

1. `aLaterAffordableCandidateIsReachedAcrossBoundedRepeatedPasses` — over four bounded passes B is
   verified and evicted; A stays local and **never gains a remote reference**.
2. `withoutTheRotationTheSameCandidateIsRetriedForEverAndBIsNeverReached` — the same code path with
   the cursor discarded between passes, i.e. the pre-R2 behaviour: 4 reads of A, **zero** of B.
   That is the progress test the old implementation fails.
3. Restart and identity: a cursor from another account is ignored, and one naming a vanished or
   unmanaged path starts from the beginning. Verification authority is never inherited.
4. Preserved: hash-mismatch refusal before any download, over-budget refusal deleting nothing and
   writing no index entry, systemic failure stopping the pass, pins / session-active / age / quiet
   gates, and the existing cold-history reference-survival tests.

`ColdHistoryStarvationTest` is now 12 tests.

**Remaining limitation, disclosed rather than solved:** a single file that can never complete
inside one 20-second budget is still never evicted. It no longer blocks anything else, and it is
reported every pass as `OVER_WORK_BUDGET`, but a resumable redesign would be needed to evict it.
Not attempted here.

## 3. R2-3 — documentation corrections, including three of my own errors

- **Heads named accurately.** Delivered head `c4d842d`, implementation parent `1525adb`.
- **My 15:40 claim was backwards.** I wrote that the old constant "would have released today's
  captures ten minutes early". 15:30 + 30 = **16:00**, which against a 15:40 close is **20 minutes
  later** — the old gate was too conservative, not too permissive. The code change stands; the
  justification I gave for it was wrong, and the correction is now in the R1 document.
- **Two missed nights relabelled.** Two completed sessions are carried at the **third session's
  open** (≈340 MB / ≈200 MB with v2, plus any pre-existing remainder). The ≈510 MB / ≈300 MB
  three-session figure is the third session's **end-of-day peak**, not its opening value.
- **"Current session is never eligible" replaced** with: the ongoing session is protected; a
  completed same-day session can become eligible after its dated close, with the night guard still
  applied.
- **Weekend absolutes removed.** Non-session days still produce reference, status and error
  captures and upload retries, so weekend volume is small but not zero; and a successful bounded
  pass leaves pending/protected/below-target remainders rather than draining.
- **`overlap_peak > 1` is no longer offered as evidence of contention.** The outer `poll` token
  with nested fetch/brain/persist gives an ordinary poll `overlap_peak = 2` on its own; contention
  must be read from which stages overlapped and when.
- **`upperBoundMs` comment fixed** — an upper bound means the real hold is *at most* this, which
  is the opposite of what I had written. No lock policy changed.
- **"No lifecycle at all" corrected.** Plain dated `snapshots_*`, `chain_filtered_v3_*` and
  `outcomes_*` have a **compression lifecycle** via `EvaluationStore` / `EvaluationStorageMigrator`
  in the night window, after which the managed ≥7-day rule governs them. Only files whose names no
  family recognises have none, and those are flagged for a later lifecycle audit.

## 4. Validation on this final source

| Check | Result |
| --- | --- |
| Android debug unit suite | **PASS** — 190 classes, **1808** tests, 0 failures, 0 errors, 0 skipped (1796 at `c4d842d`; +5 contract, +7 starvation) |
| Real 229-frame replay, re-run after the R2-1 correction | **PASS** — identical v1 / on-demand-v2 decode; `gzip_reduction_pct=48.12`, `json_reduction_pct=59.05`, unchanged |
| Capture bytea boundary, authoritative trigger, PostgreSQL 16.15 | **PASS** — 18/18 (unchanged by R2) |
| `BnfFeedBatchContractTest` | 19 |
| `ColdHistoryStarvationTest` | 12 |
| Complete candidate unit suite | **NOT RUN to completion** |
| Every phone acceptance item | **NOT RUN** |
| PostgREST | **NOT RUN** |

Every R1 regression is retained; none was weakened to accommodate R2.

## 5. What is still not covered, unchanged

- **Complete candidate unit suite** — a pre-build acceptance check, **NOT RUN to completion** here
  and not replaced by the subset. The 213 MB child-JVM probe cannot be driven through in a sandbox
  that suspends CPU between commands.
- **Phone battery, Activity-recreation, night and hydration checks** — **NOT RUN**, and no such
  claim is made from host tests.
- **PostgREST** — the PostgreSQL checks are not HTTP coverage and are not presented as any.
- No test upload, no account creation, no production SQL. Nothing weakened, no raw data discarded,
  no storage target raised, no new persistence path.
