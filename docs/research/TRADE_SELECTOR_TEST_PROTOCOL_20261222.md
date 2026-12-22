# Trade selector test: pick winners instead of predicting direction (fixed before running)

Question: can the inputs of the joint test pick the trades that make money, even if most days are skipped?

- Data, inputs (22), entry, exit (next session, 10:15), costs, strikes, walk-forward and the split at
  expiry 2026-06-01: same as `JOINT_DIRECTION_TEST_PROTOCOL_20261222.md`.
- Target: for CALL and PUT separately, "net result after costs > 0".
- Model: random forest (300 trees, depth 3, leaf 20), one per side. No other model decides.
- Rule: expected rupees = p x average training win - (1-p) x average training loss. Take the side with the
  higher value, only if it is above 0. No trade when IV/RV10 > 1.4.
- PASS needs, in BOTH periods: at least 30 (learning) / 20 (final) trades, average net > 0, total without
  the best trade > 0. And the pooled average must beat 90% of 200 block-shuffled runs.
- For information only, never deciding: the same rule at 1 hour and 3 days.
- Limit: this data has been looked at before. A pass would justify a longer Paper trial only.
