# Retention projections — conditional, from current code and supplied figures (D.6)

30 November 2026. **No phone measurement is used here and none is claimed.** Every figure is
either (M) measured from a stated source or (P) projected from one, with the basis named. Ranges
are used where the input is a single timed snapshot. `64 MiB` is **unchanged**; nothing below
proposes raising it.

## 1. Inputs, and the basis of each

| # | Figure | Basis |
| --- | --- | --- |
| M1 | 3,054 capture rows today, 59,461,595 packed payload bytes today | Codex read-only Supabase check, 11:19 IST — one timed snapshot |
| M2 | WebSocket payloads = 85.54% of the sampled morning packed volume | Codex measurement |
| M3 | v2 reduces stored WebSocket gzip by **48.12%** over 3 real batches / 229 frames | measured here, `bnf_frame_representation_real.txt` |
| M4 | Raw cache target 64 MiB; evaluation+metrics 256 MiB; full-snapshot cache 128 MiB | `ColdHistoryStore`, `RawCaptureRetention` |
| M5 | Per-session full-snapshot caps: 60 rows / 64 MiB, trimmed to 36 rows / 48 MiB | `EvaluationLocalCache` |
| M6 | Auxiliary 45-day prune covers `brain_snapshot_summaries_*`, `brain_snapshot_trim_*`, `build3_ab_*` | `pruneExpiredCacheFiles`, `RETENTION_DAYS = 45` |

Derived from M1: mean **19,470 packed bytes per capture row**, and 3,054 rows over the 124 minutes
from 09:15 to 11:19 → **≈24.6 rows/min**.

## 2. Which files have which lifecycle — the correction Codex asked for

45 days is **not** the lifecycle of all auxiliary files. Precisely:

| Family | Evictable by cold history? | Lifecycle |
| --- | --- | --- |
| `evaluation_local_cache/brain_snapshots_DATE.jsonl` (full snapshots) | **Yes** — managed | ≥3 days old, unchanged ≥48 h, verified remote copy; also capped in-session at 60 rows / 64 MiB, trimmed to 36 / 48 MiB |
| `evaluation_local_cache/brain_snapshot_summaries_*`, `brain_snapshot_trim_*`, `build3_ab_*` | No — auxiliary | existing **45-day** age prune, `CloudArchive.preserveBeforeDiscard` first |
| `day_evaluation/{snapshots,outcomes,chain_filtered_v3}_DATE.json.gz` | **Yes** — managed | ≥7 days old, unchanged ≥48 h, verified |
| `day_evaluation/teacher_research_DATE.json` | **Yes** — managed | as above; stays plain JSON when resident |
| `evaluation_metrics_ledger/DATE.json` | **Yes** — managed | as above |
| Plain dated `day_evaluation/` files of a migratable family (`snapshots`, `chain_filtered_v3`, `outcomes`) | Not directly — they become managed once compressed | **compression lifecycle**: `EvaluationStore` / `EvaluationStorageMigrator` compress them to `.json.gz` in the night window, after which the managed ≥7-day rule applies |
| Any other dated or undated file in `day_evaluation/` | No — auxiliary | No cold eviction and no compression path covers them. They are counted in `evalAuxBytes`. Whether they need a lifecycle is an open audit item |
| `bnf_raw_capture_v1/*` | separate raw path | acknowledged + fresh owner-scoped readback + `RawCaptureEligibility` + night window |
| `research_m0` | outside this set entirely | unchanged |

**Correction.** An earlier draft said these files have "no lifecycle at all". That was wrong for
the migratable families: plain `snapshots_*`, `chain_filtered_v3_*` and `outcomes_*` are compressed
into managed archives by the night migration, after which the ≥7-day managed rule governs them.
What genuinely has no lifecycle is the remainder — files whose names no family recognises. Those
are reported, counted and deleted by nothing, and they need a later lifecycle audit. That audit is
an open item, not a defect being fixed here.

## 3. Raw cache: the scenarios

The projection below assumes the observed morning rate holds for the whole session. It almost
certainly does not hold exactly — WebSocket batch arrival is bursty and the morning includes
backlog drain — so treat the central figure as the middle of a wide band, and the direction of the
conclusion rather than the number as the result.

**One full session (P), from M1's rate over 09:15–15:30 (375 min):**

| | rows | packed bytes |
| --- | --- | --- |
| Today's representation | ≈9,200 | **≈170 MB** (band ≈120–220 MB) |
| With v2 (M2 × M3 → −41.2% of total volume) | ≈9,200 | **≈100 MB** (band ≈70–130 MB) |

Local raw cache holds metadata plus the gzip body per capture, so the on-device figure is the
packed total plus a small per-file metadata JSON.

**The conclusion that matters, and it is not a comfortable one:** a single session's raw captures
exceed the 64 MiB raw target **in both representations**. v2 reduces the overshoot from roughly
2.7× to roughly 1.6× the target; it does not remove it. The raw cache is therefore structurally
dependent on the night cleanup, and during a session it is expected to sit **above** target. That
is correct behaviour under the existing design — pending and in-session data is protected and the
target is soft — but it means:

- **A trim that stops below 64 MiB does not imply the cache drains to near zero.** It implies only
  that the evictable, proven, past-session portion was removed. A bounded successful pass can and
  does leave pending, protected and below-target remainders.
- **The ONGOING session is protected; a completed same-day session can become eligible.** Under
  R1-E today's captures become eligible once the dated close has passed, and the night guard then
  still has to admit them. An earlier draft said "the current session is never eligible", which
  was wrong in the same-evening case.

**Consecutive sessions (P).** With a successful night pass each night, the start-of-session
residue is the unevicted remainder — unacknowledged, unproven, pending or otherwise protected —
and the session then fills again at the rate above. A successful night does **not** imply the
residue is zero; it implies only that the proven, eligible, affordable portion was removed within
the pass budgets.

**Weekend (P).** Friday's completed session becomes eligible **on Friday evening**, once that
date's supported close has passed — not only when the IST date rolls into Saturday — and the night
guard then still has to admit it. Saturday and Sunday produce no *session* volume, but they are
**not** zero: reference, status and error captures and upload retries still occur, so the weekend
adds a small non-session tail. A weekend night that meets the charging/battery/thermal conditions
**may reduce** the backlog within its bounded pass budgets; it does not guarantee the backlog
clears, and pending, protected and unaffordable files remain whatever happens.

**Two missed charging nights (P).** Labelled carefully, because an earlier draft put the figure at
the wrong point in the day. Two completed sessions are carried into the **third session's open**
(≈340 MB today / ≈200 MB with v2, plus any pre-existing remainder). The three-session figure —
**≈510 MB today, ≈300 MB with v2** — is the third session's **end-of-day peak**, not its opening
value. Nothing is deleted to meet a number: the night pass is bounded at 40 files / 16 MiB per
minute-separated pass, so clearing a three-session backlog needs many passes and may not finish in
one night window. Projected from a single morning's rate; replace with measured split counters.

## 4. Evaluation and full-snapshot families

Per-session full snapshots are already bounded by M5 at 60 rows / 64 MiB, trimmed to 36 / 48 MiB,
so the 128 MiB cache target covers roughly two to three retained session files plus whatever is
inside the 3-day gate. With the family split (this patch) the target is now weighed against
**only** those files, so auxiliary growth can no longer trigger their eviction or pin the outcome
at `PENDING_OR_PROTECTED`.

The 256 MiB evaluation+metrics target covers the ≥7-day managed families. Codex's figure of
~225 MB of metrics mirrors sits close to that target on its own, so the evaluation budget is the
one most likely to stay in `PENDING_OR_PROTECTED` legitimately. That is visible rather than
hidden now, because `evalBytes` and `evalAuxBytes` are reported separately with a sample time.

## 5. What would replace these projections

One night of the new split counters: `COLD_HISTORY_TRIM` with `evalManaged`, `evalAux`,
`cacheManaged`, `cacheAux`, `sampledAtMs` and the named `kept=` reasons, plus `RAW_CACHE_TRIM`
with its eligibility contract, over a normal trading day with no backlog. Section 3's band should
then be replaced by measured values, not narrowed by argument.

## 6. The 20-second verification budget (D.8) — diagnosed, not redesigned

`ColdHistoryStarvationTest` drives `ColdHistoryStore.trim` with a fake clock that advances only
when the remote is read, so "slow" is exact and no wall-clock timing is involved. Findings:

1. **An over-budget candidate makes no progress.** The digest-only restore sink fails its
   `allowed() && now() - started < 20_000` requirement mid-restore, the exception is caught, and
   the file is left local.
2. **It blocks every later file in the same pass.** The catch does `errors++; break`, so one
   over-budget candidate ends the whole pass. Candidates are sorted oldest-date-first, so the same
   file is attempted first on every subsequent pass: later, affordable files are never reached.
   The test shows five consecutive passes producing five attempts at the same file and zero
   evictions anywhere. This is **head-of-line blocking** and it is a real limitation.
3. **The refusal diagnostic is weak.** The failure surfaces only as `errors` in the result and
   `COLD_HISTORY_RETAINED: reason=…` at the `ColdHistory` level; the pass does not distinguish
   "over budget" from any other exception. A named reason would make the condition visible in the
   night counters.
4. **Nothing is ever at risk.** An over-budget refusal deletes nothing and writes no index entry,
   so no later pass can believe the file is remote-only; and a local/checkpoint hash disagreement
   refuses before any download. Both are pinned by test.

**Not fixed in R1.** No resumable deletion is introduced, and the existing final SHA-256
verification is untouched — a set of chunk indices is not a substitute for it, and nothing here
weakens it. The smallest safe correction, for separate review, is to continue to the next
candidate on a budget refusal instead of `break`, with a named `OVER_BUDGET` protection reason, so
a single large file cannot starve the rest. That changes which files are attempted and therefore
needs its own review; it is not done here.
