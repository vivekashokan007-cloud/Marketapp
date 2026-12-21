# Counts and rejection ledger (Grok-reported, pending Codex reproduction)

Source: outputs/run_all6.json and outputs/selector_20261204.json (Dec-2026 expiry 2026-12-29, 6 sessions 27 Nov-4 Dec 2026).

- captures with a parity forward: 861
- observations: 275,765; contracts: 378; sessions: 2026-11-27, 2026-11-30, 2026-12-01, 2026-12-02, 2026-12-03, 2026-12-04
- observation/capture rejections by reason: {"CAPTURE_OUTSIDE_REGULAR_SESSION": 36, "OBS_IV_NONPOSITIVE_OR_MISSING": 114601}

| horizon | pairs | t0 with no t1 within 150 s | pairs per session | M2X status | n sessions | DTE | ln(K/F0) |
|---|---|---|---|---|---|---|---|
| 120m | 166,472 | 109,293 | {"2026-11-27": 10628, "2026-11-30": 30915, "2026-12-01": 29895, "2026-12-02": 32348, "2026-12-03": 32662, "2026-12-04": 30024} | OK | 6 | [25, 32] | [-0.3318, 0.1387] |
| 60m | 216,847 | 58,918 | {"2026-11-27": 22739, "2026-11-30": 38440, "2026-12-01": 37334, "2026-12-02": 40330, "2026-12-03": 40856, "2026-12-04": 37148} | OK | 6 | [25, 32] | [-0.3318, 0.1387] |
| next_session | 219,856 | 55,909 | {"2026-11-27": 34506, "2026-11-30": 44399, "2026-12-01": 44257, "2026-12-02": 47527, "2026-12-03": 49167} | OK | 5 | [26, 32] | [-0.3318, 0.1362] |

Causal selector exercise (target 2026-12-04 14:05:31 IST, pairs from earlier sessions with matured labels): 179,699 pairs, 5 sessions, M2X OK, DTE [26, 32]; selection WAIT, 0/30 eligible; candidate refusals {"NOT_EVALUABLE:M2_SURFACE_UNSUPPORTED_BUCKET:DTE_25_OUTSIDE_EVERY_EXPIRY_RANGE": 30}.

Not exported: other expiries (2027-01..2027-09) and /v3/market-quote/option-greek captures.
