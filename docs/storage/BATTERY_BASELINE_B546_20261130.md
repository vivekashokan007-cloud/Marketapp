# Battery baseline — installed b546, 30 November 2026

Owner-supplied Android battery screens, read at **14:45 IST on Monday 30 November 2026**, device
at 27%. These are the reference observations for any later before/after comparison. **This patch
makes no battery claim**, and none may be derived from smaller files alone.

## 1. What the screens actually said

### Market Radar, "Battery usage for app", 30 Nov

| Field | Value |
| --- | --- |
| Total usage time | 5 h 49 m |
| Screen on | 9 m |
| Background | 5 h 40 m |
| Wake-ups | 39 times |
| Wake locks | 2 h 45 m |
| CPU | 4 h 48 m |
| Mobile data | 278,218 **packets** |
| Wi-Fi | 2,238,843 **packets** |
| GPS | 0 m |
| Bluetooth scanning | 0 times |

### Device, "Battery activity", 30 Nov

| Field | Value |
| --- | --- |
| Daily usage | 72% |
| Screen on time | 2 h 56 m |
| Screen off time | 5 h 39 m |
| Last week's average | 87% |
| Weekly average line | 95 |
| "App issue detected" (orange bar) | **Friday**, i.e. 27 Nov — not today |

### Usage by apps and features, 30 Nov

| App | Share | On screen |
| --- | --- | --- |
| Market Radar | 11.9% | 9 m |
| Battery use during calls | 5.7% | — |
| ChatGPT | 5.3% | 28 m |
| WhatsApp | 4.3% | 27 m |
| CRED | 3.8% | <1 m |
| One UI Home | 3.5% | 33 m |
| Facebook | 3.4% | 17 m |
| Truecaller | 2.5% | 14 m |
| Always On Display and Ambient | 2.5% | — |
| System UI | 1.9% | <1 m |

## 2. What these figures do and do not establish

Read as a **partial, contaminated day**. Every point below is a reason not to use today as either
a clean "before" or a target.

1. **Mid-session, not a day.** 14:45 IST is inside the 09:15–15:30 session. Today is a trading
   Monday, so the figures cover roughly five and a half hours of live market operation and stop
   before the close, the post-close evaluation and the night window.
2. **Today spans two builds and a migration.** b546 was installed today, and the preceding night
   (29→30 Nov) ran the b545 compression of 317 files plus the morning checkpoint passes that
   hashed about 5.3 GB in 71–100 second passes. Part of the 4 h 48 m CPU and of the 2.2 M Wi-Fi
   packets belongs to one-off migration and backlog drain, not to steady-state operation.
3. **The raw outbox was draining.** 7,717 acknowledged / 442 pending at 09:30, reported as
   11,736 / 4 by 11:56. That backlog is a one-time catch-up after the HTTP 400 incident; a clean
   day has no equivalent.
4. **The orange "App issue detected" bar is Friday 27 Nov, not today.** It must not be read as a
   flag on this build or this day.
5. **11.9% is Samsung's reported app percentage and nothing more.** Its denominator is not
   established by anything here. **Do not multiply it by the 72% day to manufacture ~8.6
   percentage points** — an earlier draft of this document did exactly that and the arithmetic
   was unfounded. Carry 11.9% as the reported figure, and compare like-for-like reported figures
   over matched intervals.
6. **The 72% cannot be compared with a prior week's average.** It is a PARTIAL Monday read at
   14:45; last week's 87% is a full-day average. Nothing follows from putting them side by side —
   not "today is an outlier" and not "today is healthy". An earlier draft drew the second
   conclusion; it is withdrawn.
7. **Packets are not bytes.** The OS reports packets; nothing here converts them to bytes, and
   nothing should. Bytes come from the app's own per-uid counters (below).
8. **The wake-lock total covers two different locks.** `MarketRadar::Session` is held for the whole
   market session **by design** (`maintainSessionWakeLock`), and `MarketRadar::Poll` is a 30-second
   per-poll lock. 09:15→14:45 is 5 h 30 m of session; the OS reported 2 h 45 m across both. A
   storage change cannot move the session lock, so an unchanged wake-lock total is the expected
   result, not a failure.
9. **Screen on 9 m against background 5 h 40 m** is the intended shape of this app: it is a
   background collector. "Total usage time" is wall time the app was alive, not work done.

## 3. The five quantities, and what can move them

| Quantity | Where it is attributable now | Can this patch move it? |
| --- | --- | --- |
| CPU time | `STAGE_MEMORY … cpuMs=` per stage (process CPU delta) | Partly — fewer full JSONL re-reads after a background poll (A), and no derived JSON built or written per frame (C). Not the brain, not the poll itself. |
| Wake-lock duration | `SESSION_WAKELOCK_RELEASED heldMs=`, `POLL_WAKELOCK_RELEASED heldMs=/totalMs=` | **Expected unchanged.** The session lock dominates and is deliberate. |
| Network bytes | `STAGE_MEMORY … rxBytes= txBytes=` per stage (per-uid deltas) | Two different things, and they must not be averaged together — see the ingress/egress note below. |
| Checkpoint duration | `stages_ms` in the existing recovery pass JSON, plus `STAGE_MEMORY` per stage | Possibly — smaller v2 WebSocket records mean fewer bytes to hash and upload. Measure, do not assume. |
| Memory | `STAGE_MEMORY … javaUsedStart/javaUsedEnd/peakObserved/basis/overlapPeak` | Hypothesis only. Instrumented precisely so it can be tested, not asserted. |

**Ingress versus egress — the imprecision corrected.** "Capture traffic must not fall" was too
blunt. Two quantities move in opposite directions and must be read separately:

- **Ingress (upstream vendor bytes and frames received).** Subscription universe, sampling
  frequency, depth, expiries, fields and raw frames are unchanged. **A fall here IS a defect.**
  Measure it as frames captured and raw vendor bytes received per session.
- **Egress (serialized outbound payload bytes).** Removing the redundant derived JSON is intended
  to reduce this. The real fixtures measure **48.12% less** stored gzip for the same 229 frames.
  **A fall here is the saving, not a defect.**

`rxBytes` and `txBytes` separate these at the uid level; frames captured per session separates
them at the semantic level. Neither alone is sufficient.

## 4. Comparison protocol

**Matched intervals only.** Compare like windows on **trading days of the same kind**, never a
whole day against a whole day:

- **W1 live session**: 09:15–15:30 IST on a normal trading day with no expiry and no backlog.
- **W2 post-close**: 15:30–17:00 IST.
- **W3 night window**: 21:00–07:00 IST, charging, with the eviction pass having actually run.
- **W4 idle screen-off**: a continuous 60 minutes, screen off, no interaction.

For each window record, from the app's own logs (the exported CSV), not from the OS screen:

1. `STAGE_MEMORY` lines: per stage, `ms`, `cpuMs`, `rxBytes`, `txBytes`, `javaUsedStart`,
   `javaUsedEnd`, `peakObserved`, `basis`, `overlapPeak`, and anything listed in `absent=`.
2. `POLL_WAKELOCK_RELEASED` totals and `SESSION_WAKELOCK_RELEASED heldMs`.
3. `COLD_HISTORY_TRIM` split counters and `kept=` reasons; `RAW_CACHE_TRIM` with its
   `eligibility=` contract.
4. Capture coverage for the window: polls dispatched, raw captures acknowledged, pending count,
   and the WebSocket frame count — **to prove coverage did not fall**, which is the precondition
   for any other figure meaning anything.

From the OS, record the same four screens as above at the same clock time on both builds.

**Validity conditions.** Discard a comparison if any of these differ between the two runs: the
day is not the same kind of trading day; a backlog was draining; an app update or migration ran;
the device was in power saving; the charging pattern differed; or capture coverage is not equal.

**What would count as evidence.** A reduction in `cpuMs` and `txBytes` on the checkpoint stages,
and in `ms` for the checkpoint pass, with capture coverage identical and wake-lock totals
unchanged, over at least three matched sessions. One day proves nothing either way.

**What would not count.** Smaller files on disk. A lower app share when the phone was used
differently. A single clean day. Any figure read from this 30 November screen, which is the
contaminated baseline described in §2.

## 5. Instrumentation added for this, and its limits

`StageTelemetry` now records per-stage **deltas** of process CPU time
(`android.os.Process.getElapsedCpuTime`) and per-uid traffic
(`TrafficStats.getUidRx/TxBytes`). Deltas, because the OS whole-day totals cannot be attributed to
a stage. A counter that is unavailable, or that went backwards across a boot or reset, is reported
in `absent=` rather than published as a guess or a negative.

Limits, stated so they are not forgotten when the numbers are read:

- `TrafficStats` per-uid accounting is not exact on every device and returns `-1` on some; those
  stages will read `rxBytes=absent`.
- Process CPU time and per-uid traffic both include work from any stage running concurrently, so
  a record with `overlapPeak > 1` does not own its `cpu_ms`, `rx_bytes` or `tx_bytes` alone. This
  attribution limit does not go away with more sampling; read overlapping records together.
- **`overlap_peak > 1` is not by itself evidence of cross-worker contention.** The poll opens an
  outer `poll` token with `poll_fetch`, `poll_brain` and `poll_persist` nested inside it, so a
  perfectly ordinary poll produces `overlap_peak = 2` with nothing else running. Contention has to
  be read from WHICH stages overlapped and when — the stage names and timings — not from the count.
- A sampled memory peak is a lower bound; a spike shorter than ~500 ms is invisible.
- None of this is a battery measurement. Battery is the OS's figure; these are the inputs that
  would have to move first for it to move at all.
