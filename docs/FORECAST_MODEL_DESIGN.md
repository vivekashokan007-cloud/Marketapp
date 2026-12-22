# BNF forecast model V1: design for review (22 Dec 2026)

Status: **design only. No code yet.** Paper only. Real stays disabled. No new capital caps.
No gate is relaxed to create trades.

## 1. The decision in one paragraph

The owner buys BNF options. No tested input predicts BNF direction well enough to pay costs and time
decay. So V1 has **no direction view**: it says WAIT, records ideas silently, and scores them.
**V1 shows no BUY card at all**, neither from a new rule nor from the current experimental authority.
A BUY card can return only after a source passes the test in section 6.

## 2. Evidence

| Question | Data | Answer |
|---|---|---|
| Does any causal input beat costs at 1h? | 113 sessions | No. WAIT was best. |
| Which holding time works on a coin toss? | 26 expiries | None. Break-even hit rate: 56.6% at 1h, about 51-52% at 1-3 days. |
| Do trend signals beat "always up"? | 2005-2024 daily | None of 8. A 20-day breakout that looked good in 2024-26 failed here. |
| Do PCR, OI change, max pain, OI walls, FII/DII (160 days), futures build-up, futures premium, big banks give direction? | Upstox | No edge found. |
| All clues together? | 26 expiries, pass mark fixed first | FAIL (`research/joint_direction_20261222/`). |
| Is expensive premium worse? | IV / 10-day realised vol | Yes. Buying either side for 1 day: -203 average overall, -692 when the ratio is above 1.4, +19 at or below it. |
| Is selling with protection the answer? | hedged straddle | No. It loses or about breaks even after costs. |
| What does VIX tell us? | 2005 on | Size of move (correlation about 0.4-0.5), little about direction. |

## 3. What is wrong in the current engine (build 568)

- **Clock decides trades.** `scenario_set_id = canon_hash(body)` includes `cutoff_ms` and seeds the
  path generator (`bnf_scenario_engine_v1.py`). A 1 ms change can flip ENTER and WAIT.
- **Built-in CALL lean.** No direction input is connected. The lean is the fitted sample's futures drift
  (about +14 points per hour over 18 sessions). All 5 live ENTERs were CALLs.
- **Fast exits.** The 2 admitted positions exited as `EXIT_THESIS_INVALIDATED` within about 10 minutes
  (net -749.91 and +500.13).

## 4. V1 behaviour

1. **No new entries.** The entry path returns WAIT with reason `NO_DIRECTION_VIEW`. This is enforced in
   Python at the decision and again at admission, so an older card cannot be admitted.
2. **Existing positions are untouched.** Monitoring, stop, target, deadline, expiry, manual close,
   restore and evening close keep working under each position's sealed exit contract.
3. **Card:** "WAIT: no proven direction. Recording ideas. Paper only." Plus the count of ideas scored.
4. **Silent recorder** (section 5).
5. **Legacy engine** runs silently for comparison: its would-be pick is recorded, never shown and never
   admissible. If it exceeds the poll work budget, it is skipped and recorded as skipped. It never
   delays position monitoring.

## 5. Silent recorder

**When (proposed):** first complete poll at or after 10:15, 12:15 and 14:15 IST, within 6 minutes.
Otherwise the slot is recorded as MISSED. Never back-filled.

**Ideas per slot:** front monthly ATM CE, ATM PE, and the legacy pick if there is one.

**Facts per slot (record only, no effect on decisions):** forward, spot, ATM IV, IV/RV10, move in the
last hour and since open, VIX, PCR, OI change, futures premium, previous day FII/DII. A missing value
stays null.

**Horizons:** 1h, 2h, day end, 1, 3, 5, 8 trading days, expiry.

**Scoring:** buy at ask, sell at bid, minus the dated fee schedule. No LTP, no zero fill. A missing
quote gives UNSCORABLE. Expiry uses the official settlement value and rules.

**Contracts stay quoted:** recorded instrument keys are added to the capture list until their last
horizon, even after they leave the near-ATM band.

**Phone off:** that horizon is left open. An offline job may later score it from Upstox history, stored
with basis `HISTORY_TRADE_PRICE` and never averaged with executable-quote scores.

**Storage:** bounded, append-only, idempotent by (session, slot, instrument, horizon). No new database
table and no migration in V1.

**Not evidence:** slots on the same day overlap. Count results by day, not by row.

## 6. How a BUY can ever come back

1. Write the hypothesis and pass mark, and commit them before running.
2. Use data not already looked at (the Jun-Nov 2026 months have been seen).
3. Pass the historical test: beat the base-rate forecast, positive after costs, positive without the
   best trade, beat 90% of shuffled runs.
4. Then a Paper trial of at least 40 market days and 2 expiries: forecast test and money test without
   the best day.
5. Card wording: "TEST BUY: unproven, Paper only", with the running score. Passing never enables Real.

Inputs are tested one at a time. Build-up labels and max pain are not used in decisions.

## 7. Rules any future BUY must follow (not active in V1)

- Direction, size of move and premium price must all agree after costs; otherwise WAIT.
- No buy when IV/RV10 is above 1.4. This is a round starting value, **not** an optimised one; record the
  ratio on every signal and review it later.
- No new entry on expiry day (score silently only).
- Seed randomness from economic content, not the clock, and average enough draws that a 1 ms shift
  cannot flip the decision.
- No drift carried in from the fit sample.
- Judge a position by the forecast that bought it, over its original horizon. Extend only with fresh
  support. Stop, target and expiry are always active.

## 8. Build plan

- **Base:** build 568 (native `f74e04ce`, PWA `a959bded`). The development branch does not contain the
  forecast code. Codex's 22 Dec head `177029f5` does **not** contain build 568, so reconcile first.
  Any new build needs `versionCode` above 568 and the paired PWA pin.
- **Build A (urgent, before 30 Dec):** 2027 rollover
  (`codex/six-batch-integration-claude-rollover-2027-20261222`). Waits for the official NSE 2027 F&O
  holiday list. The forecast publisher pin has to move after that, with owner approval.
- **Build B:** this design.
- **Process:** this design review, then one code review, one build.

## 9. Acceptance tests for Build B

1. No input produces an admissible ENTER, including a stored pre-update decision.
2. An open position from before the update is monitored, closed and restored exactly as before.
3. A forced legacy ENTER appears only in the recorder.
4. Repeating a poll or restarting writes no duplicate record.
5. Missing or zero quotes give UNSCORABLE, never a number.
6. The recorder's time budget cannot delay monitoring.
7. Storage stays under its bound across a full expiry cycle.

## 10. Questions for the reviewer

1. Is there any path (restore, sync, retry, PWA button) that could still admit a BUY under section 4?
2. Should the legacy shadow run on the phone at all, or be replayed offline from captures?
3. Which existing owner-scoped store can hold the records without a migration, and survive reinstall?
4. Is the recorder worth building, or is offline scoring from Upstox history enough for V1?
5. Do the three slots and eight horizons fit the current capture and storage limits?

Open item, separate from this design: why the 22 Dec 09:55 ENTER was not admitted with auto-admit on.
It needs the phone log.
