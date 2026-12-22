# BANKNIFTY fixed-holding-period test (22 Dec 2026)

Research only. Rules: `protocol.json`, committed before any price for this test was downloaded. Full numbers: `result.json`, `trades.csv`.
543 planned entry days, 26 expiry months with trades, 1 lot, no stop or target. No cell is SUPPORTED.

| Mean net Rs per trade | Same day | 1 day | 3 days | 5 days | Missing entries/exits |
|---|---|---|---|---|---|
| Credit spread (with trend) | -284 | -235 | -127 | -116 | 8.8% |
| Debit spread (with trend) | -415 | -446 | -404 | -404 | 11.6% |
| Iron condor | -471 | -437 | -370 | -222 | 18.6% |

- Credit: same-day REJECTED; 1, 3 and 5 days NOT_PROVEN (negative mean, interval includes zero).
- Condor and debit exceed the protocol's 10% missing limit: INSUFFICIENT_COVERAGE.
- The 20-day trend rule called direction correctly 46-49% of the time, so it added nothing.

**Correction made after seeing results:** the committed `hold.py` did not enforce `max_unresolved_share`. It now does; this only
downgraded verdicts (`bounds_only_verdict` keeps the interval-only label). No trade or number changed.

**Post-hoc checks, not part of the protocol:** missing days had larger 5-day index moves than traded days (condor 218 v 155 bps), so the
missing data probably flatters the condor and credit rows. Allowing legs to be priced at different minutes gave the same signs everywhere.

**Limits:** entries overlap (bounds cluster by expiry month); 2026 half-spreads applied to 2024-25; one strike distance, one width,
one trend rule.

Reproduce: `hold.py fetch`, `hold.py analyze` (needs the index and contract files from the sibling folder). Tests: `python3 -m unittest test_hold`.
