# Joint direction test: protocol and pass mark (written before the run)

**Question:** do all the clues *together* pick CALL, PUT or WAIT well enough to make money after costs?
Each clue alone did not (tests of 22 Dec 2026).

## Data
Upstox, October 2024 to December 2026. One decision per session at 10:15, on the at-the-money option of the
front monthly expiry. Costs: buy/sell slippage 0.15%, brokerage and taxes as in the earlier tests, one lot of 30.

- **Learning period:** expiries before 1 June 2026.
- **Final check:** expiries from 1 June 2026. Run **once**, with nothing changed afterwards.

**Honest limit:** the final months were already looked at in the single-clue tests. The combined model has not
been fitted or scored on them, but only future data is truly unseen.

## Inputs (all known at 10:15)
Overnight gap; move since the open; 1, 5 and 20 day returns; place inside the 20 day range; VIX and its 5 day
change; at-the-money IV; IV divided by 10 day actual movement; days to expiry; previous close's PCR, OI change,
max-pain distance and call/put wall room; futures premium, futures versus its average price, futures OI change
since the open; previous day's futures move and OI change; four big banks versus the index since the open, and
how many are up. FII/DII and order book are left out: there is no history covering the learning period.

## Models (fixed, no tuning)
- A: logistic regression, L2, C = 0.1, standardised inputs.
- B: random forest, 300 trees, depth 3, at least 20 samples per leaf.

Both are scored walk-forward in the learning period: refit at every expiry on finished outcomes only, starting
after 8 expiries. **Only the one with the lower Brier score goes to the final check.**

## Target and rule
- Target: does the index rise from 10:15 today to 10:15 next session? (3 sessions is reported, but does not decide.)
- CALL if probability of a rise is 0.55 or more, PUT if 0.45 or less, else WAIT.
- WAIT anyway if IV is more than 1.4 times 10 day actual movement.

## Pass mark: every line, in BOTH periods
1. Brier score better than a forecast that only knows how often the market rose in its training data.
2. At least 30 trades (learning) and 20 trades (final).
3. Average result per trade above zero after costs.
4. Total still above zero without its best trade.

And one luck check: the whole procedure is repeated 200 times with outcomes shuffled in blocks. The real
result must beat at least 90% of those shuffled runs.

**Fail on any line = no direction view.** The model is then built to say WAIT and record ideas silently.
A pass earns only a longer Paper test, never Real money.
