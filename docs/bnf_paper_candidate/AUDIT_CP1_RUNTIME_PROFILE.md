# AUD-CP1 — runtime profile and bounded work (reproducible)

**Environment (fixture execution, NOT a phone):** Linux container, 4 vCPU Intel Xeon @ 2.30 GHz, CPython 3.11.18, single thread.
**Workload:** the real Dec-4 14:05:31 captures (12 quoted contracts, one expiry 2026-12-29) × the real 8-horizon v2 artifact bundle
(`60m`, `120m`, `sessions_1..6`), 64 shared scenarios per horizon, 5-minute monitor ticks across up to 6 sessions.

| | before (6f139f56) | after (this checkpoint) |
|---|---|---|
| `strikes_each_side=4` (8 states, 224 structures×horizons) | 18.6 s, 131 MB peak RSS | **1.9 s, 62 MB** |
| `strikes_each_side=8` (12 states, 504 candidates, 432 projections) | 38.4 s, 264 MB | **4.0 s, 78 MB** |
| `strikes_each_side=16 / 30` (the capture only has 12 quoted contracts) | n/a | 3.8 s / 4.0 s, 78 MB |
| output of the poll (decision, projections, candidates, card) | reference | **byte-identical** (SHA-256 of the canonical JSON equal, real bundle and synthetic artifacts; also asserted by `test_optimised_poll_equals_the_reference_arithmetic_end_to_end`) |

Reproduce: `cd app/src/main/python/tests && python3 -I <scratch>/prof2.py 8` (script in the export manifest), or `PYTHONPATH=. python3 -m unittest test_bnf_runtime_bound_v1`.

## What changed (all exact; no coarsening)
1. **Legs are priced once per (scenario set, instrument, forward, entry IV, strike, type, rate) and shared by every structure** that contains them (cache keyed on every input; scoped to one poll via `pricing_cache()`, released afterwards, bypassed outside a poll). 72 leg grids replaced ~900 per-structure pricings (`grid_hits 720 / miss 72`).
2. **Validation hoisted out of the inner loop**: `black76_prevalidated` has character-identical arithmetic to `black76` (20,000 random inputs compared bit-for-bit); invalid forward/vol still refused per call; strike/tau/discount/type validated once per grid.
3. **Fee constants hoisted**: `one_side_fee.prepare()` returns a closure with the same operation order (bit-identical across both STT/exchange rate regimes); the generic `fee_fn` path remains for injected functions.
4. **Memory**: refused candidates drop the scenarios×ticks P&L matrix (summary, per-scenario terminal P&L and forecast exit prices stay); eligible finalists keep full tick resolution for the stop/target/bootstrap policy.
5. **Strike widths, horizons and tick resolution are unchanged.** No staging or coarsening was introduced (a coarser path grid can miss stop/target crossings; none is used).

## Bounded work and cancellation
* `poll()` runs under a **cooperative budget** (`work_budget_s`, default 60 s, below the 90 s `PyTimeout`). Hot loops (state build, candidate evaluation, each scenario of each structure, each leg grid) check it. On exhaustion the poll **stops itself** and returns a stated WAIT `WORK_BUDGET_EXCEEDED:<stage>`; nothing partial is selected, no computation survives the call, caches and the budget are released (tests: 0.2 s budget → WAIT in < 8 s, next poll unaffected).
* Position management runs **before** the poll in `cycle()`, so stop/target/manual-exit handling does not depend on the budget.
* `PyTimeout`'s pile-up guard still prevents a second Python call on the same key while an abandoned one runs; with the budget below the timeout this only matters for a pathological non-cooperative hang.

## Not measured / limits
* **Target-phone timing is unmeasured.** Phones are typically several times slower than this container; at 4 s here, 15× slower would still fit the 60 s budget; beyond that the poll fails closed to WAIT rather than overrunning.
* The available captures contain 12 quoted contracts, so the `MAX_STATES=120` / three-expiry worst case cannot be reproduced from fixtures; cost scales with legs × horizons (shared) and structures × scenarios × ticks (per structure), and the budget bounds it.
