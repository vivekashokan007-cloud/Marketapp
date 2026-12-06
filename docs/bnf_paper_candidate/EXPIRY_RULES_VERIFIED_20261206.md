# BNF Paper — expiry path: what is verified, what is not (reviewed 2026-12-06)

Code: `app/src/main/python/bnf_expiry_v1.py` (registry `RULES`, `decide`, `settlement_costs`, official-value ingestion),
`bnf_decision_plan_v1.py` (`to_settlement`, `settle`, `SETTLEMENT_PENDING`), `bnf_paper_entry_v1.py` (deadline decision, reconciliation).
Tests: `tests/test_bnf_expiry_path_v1.py`, `tests/test_bnf_expiry_rules_v1.py`, `tests/test_bnf_expiry_settlement_gate_v1.py`.

## Verified (dated source, reflected in code)
| Item | Value | Source |
|---|---|---|
| Expiring index options stop trading | **15:30 IST** on expiry day (other index contracts 15:45), effective 2026-12-07 | SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026, 15 Oct 2026, paras 4.2.4, 6.1 |
| Settlement value | index value from **constituent VWAPs over the last 30 minutes of the cash continuous session (15:00–15:30)**, not the closing-auction price | same circular, para 4.9.1 (new para 1.1.9) |
| Index options settle in cash; ITM at expiry is deemed exercised and assigned, T+1 | | Upstox Learning Centre "How are options settled?" (2022; general) |
| STT on exercised long options | **0.15% of intrinsic value** from 1 Apr 2026 (sale of option 0.15% of premium) | Upstox "Brokerage Charges" page (STT/CTT from 1 April 2026); Budget 2026-27 as summarised by EY; Finance Act text **not read** |
| Other Upstox option charges (apply to a MARKET EXIT) | brokerage flat ₹20/executed order; NSE option transaction charge 0.03553% of premium (from 1 Mar 2026); stamp 0.003% buy side; SEBI ₹10/crore; GST 18% on brokerage+transaction | Upstox "Brokerage Charges"; already in `ev_v12_fees` |

## NOT verified — named exactly (registry status `UNVERIFIED`)
1. `official_final_settlement_value_source` — NSE's own published final settlement price (page/feed) and its publication time. Press confirms the method, not the feed.
2. `exercise_brokerage` — Upstox is silent on a charge for exercise (no order is executed).
3. `exercise_exchange_transaction_charges_stamp_gst` — basis (premium vs intrinsic) for exchange charges, stamp duty and GST on an exercised index option.
4. `assigned_short_leg_charges` — charges on an assigned short ITM leg.
5. `upstox_expiry_rms_treatment` — Upstox RMS handling of index-option positions open at expiry.

## Resulting app behaviour (tested through `cycle_json`)
* **At the 15:15 deadline** the app compares closing at the executable book against holding to official settlement net of costs, from decision-time information only (executable mid as the settlement-payoff estimate, labelled non-executable; nothing after 15:30 is read). With items 1–5 unverified, **a voluntary hold is unavailable**: the decision is `MARKET_EXIT`, reason `SETTLEMENT_HOLD_UNAVAILABLE:<items>`, the position closes at the executable price, and the card/outbox carry the numbers and the item list. Hold is chosen only if every item is VERIFIED **and** it beats closing after costs (exercised with a LABELLED SYNTHETIC all-verified registry, test only).
* **No executable quote at the deadline** → the exit stays pending and is retried (no made-up price). **After 15:30** a still-open position can no longer trade; it becomes `SETTLEMENT_PENDING` (the exchange settles it regardless) and the card says it is awaiting the official value.
* **Official value**: the owner enters it from NSE's publication on the Trade card (`setBnfPaperSettlementValue`; accepted only if published ≥ 15:30 on the expiry date and not in the future; known source label; finite > 0). The next poll books it **once** (deterministic `settle_<plan_id>`); delayed publication, restart, replay and a later *different* value change nothing (a differing value is stored as a discrepancy).
* **Booked P&L** = exact intrinsic payoff per leg (CE max(S−K,0), PE max(K−S,0)) − entry fills − entry fee − verified settlement costs (STT 0.15% × intrinsic × units, rounded up to the rupee per long ITM leg). Unverified cost items are **named on the close record** (`costs_basis: INCOMPLETE_UNVERIFIED:...`); never silently zero.
* The position keeps counting against open-position and worst-case limits until booked.
