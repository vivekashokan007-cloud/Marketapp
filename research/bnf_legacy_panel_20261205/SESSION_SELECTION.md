# bnf_legacy_panel_20261205 — session selection rule

Stated before extraction so the panel is reproducible and cannot be read as cherry-picked.

## Availability (established by SELECT, not assumed)

`ml_brain_snapshots.context_json.bnfChain.strikes` (the legacy nested chain, the producer that
pre-dates the raw-capture path) exists for **2026-05-29 → 2026-08-14**. 2026-05-25/26/27 carry rows
but no nested chain. The handoff's wording implied the series ran to 2026-08-31; direct inspection
puts the last nested-chain session at 2026-08-14. The later boundary is not load-bearing here.

Three monthly expiry series are present, with the DTE ranges actually observed:

| chain expiry | observed DTE range | regime under `expiry_regime_of` |
| --- | --- | --- |
| 2026-06-30 | 0 – 32 | MONTHLY |
| 2026-07-28 | 0 – 27 | MONTHLY |
| 2026-08-25 | 11 – 27 | MONTHLY |

## Why this matters for the DTE question

The live target is DTE 25 (4 Dec) and DTE 22 (7 Dec). That interval lies **inside all three**
observed ranges, so the older expiry cycles answer the structural DTE restriction on their own —
no bound is widened and no check is removed. This is the fact that decides deliverable 3.

## Selection rule

For each of the three monthly cycles, take the **first six legacy-available session dates whose
entry DTE falls in 18–32**. "First six" is a fixed, mechanical rule chosen in advance; it is not a
function of any outcome, forecast or fit result.

| cycle (expiry) | sessions | entry DTE span |
| --- | --- | --- |
| 2026-06-30 | 05-29, 06-01, 06-02, 06-03, 06-04, 06-05 | 32 → 25 |
| 2026-07-28 | 07-01, 07-02, 07-03, 07-06, 07-07, 07-08 | 27 → 20 |
| 2026-08-25 | 07-29, 07-30, 07-31, 08-03, 08-04, 08-05 | 27 → 20 |

18 sessions, 6 per cycle. `M2_MIN_SESSIONS = 5` is met **within each cycle separately**, so the
per-expiry support that `fit_m2_cross_expiry` requires (`by_expiry`) is satisfied without pooling
across cycles to manufacture it.

Extracted in 6 batches of 3 session dates each — the batch size is a bound on query cost
(`context_json` averages ~300 KB per row and the MCP SQL tool times out at 60 s), not a
methodological unit. Nothing downstream is grouped by batch.

## Entry-slot grid and strike band

- 12 slots: 09:45, 10:15, 10:45, 11:15, 11:45, 12:15, 12:45, 13:15, 13:45, 14:15, 14:45, 15:15 IST.
  09:45 is both an entry slot and the `next_session` **exit** time, so it must be present.
- Slot cap 240 000 ms, deliberately *wider* than the engine's `M2_PAIR_TOLERANCE_MS = 150 000`, so
  near-misses are extracted and counted rather than silently absent. The engine, not the
  extraction, decides which pairs are admissible; `slot_offset_ms` records the realised distance.
- Strike band ±400 points around the chain's own `atm` — 9 strikes at BNF's 100-pt spacing,
  comfortably above `PARITY_MIN_STRIKES = 3` for the parity forward.

## Known `next_session` gap, stated up front

`next_session` pairs need a usable observation within 150 s of 09:45 IST on the **following** session.

Two different measurements must not be confused, and an earlier draft of this file did confuse them:

1. **All `ml_brain_snapshots` rows.** Nearest-poll distance to 09:45 IST is within 6–21 s on 24 of the 27
   candidate sessions (2026-05-29 110 s, 2026-06-01 169 s, 2026-06-02 1 326 s).
2. **Nested-chain rows only** — the ones this adapter can actually read. These are *narrower*, because the
   `bnfChain` writer did not cover every poll. Measured on the extracted panel:

| session | nested-chain rows | first → last IST | degraded (`expiry ""`) |
| --- | --- | --- | --- |
| 2026-05-29 | 3 | 14:13 → 15:16 | 0 |
| 2026-06-01 | 12 | 09:42 → 15:17 | 0 |
| 2026-06-02 | 11 | 10:15 → 15:17 | 0 |
| 2026-07-02 | 10 | 10:15 → 15:15 | 0 |
| 2026-07-01 / 07-03 / 07-29 | 12 / 11 / 12 | 09:45 → 15:15 | 3 / 1 / 1 |
| the remaining 11 sessions | 11–12 each | 09:45 → 15:15–15:17 | 0 |

Only **(2)** governs pairing. The consequences, each verified against the extracted panel:

- **2026-05-29** contributes nothing to any horizon: its chain begins at 14:13, giving 3 snapshots ~30 min
  apart, and its only 60m candidate exit is 162 s from target — outside the 150 s tolerance.
- `next_session` has no pairs for **05-29** (exit 06-01 is 169 s off), **06-01** (06-02's chain starts 10:15),
  **07-01** (07-02's chain starts 10:15), **07-02** (07-03's 09:45 row is one of the degraded captures), and
  **06-05 / 07-08 / 08-05** (whose next trading session is outside the selected set).

These are properties of the recorded data, not of the adapter or the engine, and are reported as coverage
holes rather than patched by loosening the tolerance.
