# Bank Nifty entry window evidence

Read-only Supabase check over 7–11 December 2026. The normalized option chain in the sample covered the 29 December expiry. The query uses the exact contract identity and minute, plus a quoted ask and bid with at least 30 units on the relevant sides.

| Entry window IST | Exit horizon | Entry books | Paired books | Independent days with pairs |
|---|---|---:|---:|---:|
| 09:15–09:45 | 60 minutes | 14,881 | 14,881 | 5 |
| 09:15–09:45 | 120 minutes | 14,881 | 14,881 | 5 |
| 09:15–09:45 | Next session at the same time | 11,729 | 10,777 | 4 |
| 15:30–15:44 | 60 or 120 minutes, same session | 6,530 | 0 | 0 |
| 15:30–15:44 | Next session at the same time | 5,227 | 5,198 | 4 |

The counts measure coverage from a small number of independent days. Poll receipt timestamps and displayed depth do not establish exchange update time, a fill, or an exit at an intrapoll stop. Friday is outside the next-session denominator because the extract ends Friday.

Use short same-session and multi-session comparisons for the opening window. For the late window, evaluate separately a close before the exact contract's trading cessation and a hold across the session boundary. The variance model and fee assumptions must match the actual trading and overnight intervals. Preserve unavailable horizons and missing quotes in the evaluation. Compare out of sample with frozen policy, exact contract bids and asks, and dated fees before proposing changes to Paper recommendations.

## Additional late-entry exit windows

| Exit window | Paired books | Independent days | Observable entry slots IST |
|---|---:|---:|---|
| Five minutes later | 4,287 | 5 | 15:30 and 15:35 |
| Ten minutes later | 2,059 | 5 | 15:30 |
| Next session at 09:20 | 5,224 | 4 | 15:30, 15:35 and 15:40 |

The 15:45 sample is outside the exit-book screen. Rows without an eligible later mark remain in the denominator, so their absence does not appear as a zero-cost exit. The quoted times are test points for research and do not set an entry or holding rule.
