# Range-signal option P&L (22 Dec 2026)

Research only. Rules: `protocol.json`, committed before any option price was downloaded. Full numbers: `result.json`, `trades.csv`.

**Question:** does a same-day iron condor sold after a quiet first hour make money after costs, and beat wide first hours?

**Verdict: REJECTED for both NIFTY and BANKNIFTY.** Mean net result per unit of maximum risk (R), 97.5% intervals:

| | Quiet days | Quiet minus wide | All days |
|---|---|---|---|
| BNF | -0.086 [-0.103, -0.070], n 160 | +0.010 [-0.014, +0.036] | -0.093, n 496 |
| NF | -0.028 [-0.045, -0.013], n 158 | +0.008 [-0.016, +0.033] | -0.034, n 543 |

- Before costs BNF earned a small positive amount (+0.013 R, all days); costs are several times larger.
- For NF, options were already cheaper relative to VIX on quiet mornings (-0.074), so the signal was priced in.
- Entries missing because all four legs never traded in one minute: BNF 9.5% (limit 10%), NF 0.9%.

**Limits:** half-spreads measured in 2026 and applied to 2024-25; 2024-25 uses the Jan 2026 fee rates; one strike distance and one
width; no stop or target. The index-only signal was known beforehand on overlapping dates.

Reproduce: set `RANGE_SIGNAL_DATA`, run `fetch.py index`, `fetch.py contracts`, `fetch.py options`, then `analyze.py`. Tests: `python3 -m unittest test_range_signal`.
