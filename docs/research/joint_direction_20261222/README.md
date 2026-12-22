# Joint direction test: result FAIL (run 22 Dec 2026)

Protocol: `../JOINT_DIRECTION_TEST_PROTOCOL_20261222.md`, committed in `3592ff6a` before the run.
Raw output: `result.log`. Chosen model: B (random forest). 22 inputs, 481 rows, 26 expiries.

| Period | Sessions | Brier (base rate) | Trades | Right | Avg net | Total without best |
|---|---|---|---|---|---|---|
| Learning (before Jun 2026) | 224 | 0.2501 (0.2508) | 72 | 45.8% | -870 | -93,070 |
| Final (Jun 2026 on) | 123 | 0.2550 (0.2511) | 42 | 50.0% | -1,253 | -69,594 |

Luck check: the real result beats only 20% of 200 block-shuffled runs. **Overall: FAIL.**

Read with care:
- The 3-day variant was +6,748 per trade in the final period and -3,627 (34.5% right) in learning.
  It was not a deciding line, and the rule is not being changed after seeing it.
- Entry was the close of the 10:15 candle, so effectively 10:30.
- The final months had already been looked at in earlier single-input tests.
- This shows these inputs did not predict direction. It does not show that nothing can.

Re-running needs: an Upstox read token, `numpy` and `scikit-learn`, the cache built by `dl.py`, and an
India VIX daily file at `../trend_data/v1.json`. The futures and bank-stock cache files (`c/fu_*.json`,
`c/st_*.json`) were fetched by one-off commands that were not saved, so this is a record, not a
one-command reproduction.
