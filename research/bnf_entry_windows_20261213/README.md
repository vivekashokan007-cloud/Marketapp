# Bank Nifty quote coverage

The SQL deduplicates by minute and exact contract, choosing the latest poll in each minute. Entry requires an unlocked two-sided book, sufficient ask depth, a maximum 3% relative spread and positive vendor IV. Exit requires bid depth, positive IV and an uncrossed two-sided book. Locked exits remain eligible under the existing exit validator. These screens do not establish executable fills or independent trading outcomes.

Read-only production recheck on 13 December over 7–11 December, with no duplicate minute-contract records in that sample

| Window | Original pairs | Entry spread and exit book checks | Also positive IV at both ends | Days |
|---|---:|---:|---:|---:|
| Opening 60m | 14881 | 6230 | 4900 | 5 |
| Opening 120m | 14881 | 6230 | 4910 | 5 |
| Late 5m | 4287 | 1972 | 1772 | 5 |
| Late 10m | 2059 | 1010 | 898 | 5 |
| Late next session 09:20 | 5224 | 2331 | 2016 | 4 |

The data contains only the December expiry and no expiry-day boundary. Device poll timestamps remain research proxies. Opening and late-session model promotion requires independent validation with source clocks, freshness, exact contracts and after-cost outcomes.
