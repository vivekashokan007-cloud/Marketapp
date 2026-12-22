# Research protocol for any change to a BNF recommendation gate (22 Dec 2026)

Written for Codex finding 4. Nothing in the app may change on the strength of a result that did not
follow this. It applies to thresholds, drift, seeds, horizons, entry windows and selection rules alike;
a round number is still a threshold.

## 1. Declared before the run, committed to git before the data is touched

1. **Hypothesis**, in one sentence, with the economic reason it might hold.
2. **Inputs**, each with the exact time its value is known on the phone, and the time it was published
   by the source. An input may never use information from after the entry time.
3. **Entry**: session, slot, the poll actually used, and what happens when that poll is late or missing.
4. **Contract selection**: expiry, strike rule, option type, exact instrument key, lot and tick, and
   their source (contract metadata, never an assumption).
5. **Prices**: buy at ask, sell at bid, the quantity assumed available, and the maximum quote age. A
   quote that is missing, stale, zero or crossed makes the row UNSCORABLE; it is counted, never dropped
   and never replaced by a traded price or a mid.
6. **Fees**: the dated fee contract and its version.
7. **Exit**: horizon, stop, target, deadline, expiry settlement, and which quote closes the row.
8. **Missing data**: how gaps are filled or excluded, decided in advance.
9. **Baselines** it must beat: doing nothing, always one side, the current engine, and the base-rate
   forecast where probabilities are produced.
10. **Pass mark**: the exact numbers, including minimum trades, in every period.
11. **Hypotheses already tried** on this data, counted honestly, because each one raises the chance of a
    flattering result.

## 2. Data discipline

- **Learning and final periods are split by date before fitting.** The final period is run once.
- Data already examined is not a final period. As of 22 December 2026 the months from June to November
  2026 have been examined and can no longer serve as one.
- Overlapping rows (several slots a day, multi-day horizons) are dependent. Summaries are by day or by
  expiry, never by row.
- Walk-forward only: a model may use only sessions whose outcome was known before the test session began.

## 3. The shuffled-run test

Block-shuffle outcomes in blocks of consecutive rows, keeping the inputs in place, and repeat the whole
procedure, fitting included. Report the share of shuffled runs the real result beats, and how many of
them pass the pass mark. Assumption: shuffling within blocks is only valid if rows are exchangeable once
the day structure is preserved. It bounds luck, not model error, and says nothing about regime change.

## 4. Reporting

State the result, the pass mark, whether it passed, and the limits, including anything not pre-declared.
A failure is reported as fully as a pass. A pass authorises a Paper trial only: at least 40 market days
and 2 expiries, scored by the same rules, labelled unproven on the card. Passing a Paper trial never
enables Real.

## 5. Open hypotheses, untested on untouched data

These were withdrawn as rules from the design document. Each needs its own run under this protocol.

| # | Hypothesis | Current status |
|---|---|---|
| H1 | Buying is worse when IV divided by 10-day realised volatility is above about 1.4 | Exploratory only. The 1.4 was a round number chosen by eye, not fitted, and the months that suggested it are now used up |
| H2 | New entries on expiry day are worse | Not tested |
| H3 | The fitted sample's drift should not be carried into the forecast | Mechanism verified; effect size not measured |
| H4 | Direction, size of move and premium price must all agree before buying | Not tested, and depends on a direction signal that has not been found |
| H5 | Order flow or book depth carries an edge the tested inputs lack | Untested; the server captures may support it |
