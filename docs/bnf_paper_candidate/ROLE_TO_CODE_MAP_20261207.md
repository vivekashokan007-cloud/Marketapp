# Context-input role-to-code map (review item 5) — 2026-12-07

Scope: map each context input to the role the **existing** agreed definitions and active blueprint already give it, and
say what the code does with it today. No role is redesigned, no new decision rule is introduced, no input is given a
weight, and nothing here is a profitability claim. Sources are the agreed forecasting path
(`MARKET_RADAR_AGREED_PREMIUM_FORECASTING_PATH_20261107.md`, sections dated 25–27 Nov and "Sequence for a better
premium decision") and the 5 Dec blueprint. Quoted wording is from those documents.

## Result in one paragraph

The BNF Paper authority (`bnf_paper_entry_v1` → `bnf_market_state_v1` → `bnf_premium_forecaster_v1` →
`bnf_scenario_engine_v1` → `bnf_action_selector_v1`) decides on **core price/IV evidence only**: exact-contract
executable bid/ask, same-contract IV solved from the executable mid, the matching forward (futures if available,
else put-call parity), dated lot/fees/tick, and the dated session calendar. Every optional context input is carried as
an explicit `optional_context` record with `weights = 0.0` and a status; none can write or alter a decision. That is
what the spec requires today ("no new indicator has decision authority without matched chronological improvement").
What is *not* done is the preservation/qualification half for several inputs; those are listed per row as
**outstanding data qualification**, not as code to add to the decision path.

## Per input

| Input | Role the agreed spec assigns | Where it is implemented | Implemented use | Missing integration / outstanding qualification |
|---|---|---|---|---|
| **Contract IV / Greeks** | Core. "preserve and qualify each exact BNF option contract's IV (same instrument key, strike, call/put, expiry and timestamp)"; "Missing or invalid BNF IV remains missing, not filled by India VIX." | `bnf_market_state_v1.exec_quote` / `research_quote`; `bnf_premium_forecaster_v1.solve_iv` | IV is solved per contract from the executable mid, forward, tau and discount; broker `iv` is carried only as `v2_iv_percent` research evidence. Refusals are explicit (`MID_OUTSIDE_BLACK_BOUNDS`, `WIDE_SPREAD`, `QUOTE_NOT_TWO_SIDED`). | Per-expiry coverage measured below. Broker IV unit qualification (percent vs decimal, zero/null) remains an open data item; the authority does not consume broker IV, so it cannot be contaminated by it. |
| **BNF futures / basis** | Core forward anchor: "futures quotes and basis with exact contract/expiry"; "Never substitute another futures expiry or a synthetic parity proxy without labeling it." | `futures_identity`, `futures_master_rows`, `futures_quote`, `parity_forward` | Matching-expiry future (numeric NSE_FO key + exact expiry from the instrument master) is the forward when present and fresh; otherwise parity forward, labelled `fallback_reasons`; both cross-checked (`parity_crosscheck.futures_minus_parity_points`). | Far expiries have no matching future in the master (blueprint: "A matching future is not assumed for each far expiry"); the 14:45 measurement had no instrument-master capture in scope, so every expiry used parity. Instrument-master capture exists on the phone (`BnfReferenceCapture`). |
| **PCR** (near-ATM and total OI) | "Give PCR no new decision authority until a fresh same-expiry, same-strike-set and same-snapshot capture reconciles." Historic BNF PCR reconciled 0/695. | `OPTIONAL_CONTEXT` + `optional_context()` in `bnf_market_state_v1`; capture of `/market/pcr`, `/market/oi` in `BnfRawCapture.kt` | **None in decisions.** Status `UNRECONCILED_ZERO_WEIGHT` (test: `test_bnf_market_state_v1.py:177`). Raw responses are captured per expiry. | Outstanding: same-clock, same-expiry, same-strike-set reconciliation capture, and recording which source won each value. Until that reconciles the weight stays 0. Legacy `brain.py` (`get_pcr_slope`, `pcr_velocity`, `compute_control_index`) still uses PCR for the **legacy** position-control path; the blueprint says that "needs separate review" and it is outside the BNF authority (the isolation test forbids an import edge). |
| **Max pain** | Capture both the chain-recomputed value and the Upstox `/market/max-pain` response, reconcile, evaluate incremental value "beyond price and volatility inputs". | `OPTIONAL_CONTEXT` (`max_pain`); raw capture in `BnfRawCapture.kt` | **Updated 2026-12-08:** the captured Upstox `/v2/market/max-pain` value is now used DIRECTLY (`max_pain_direct`) when underlying, the contract's expiry and the observation bucket match, recorded with provenance in `optional_context.details.max_pain` (`MATCHED_ZERO_WEIGHT`); otherwise a named refusal. Still zero decision weight. | Outstanding: the chain-recomputed max pain with formula version and exact strike/OI population; discrepancy reconciliation; the incremental-value test (blueprint test 5). No code computes it yet. |
| **OI / change-in-OI** | Preserved per expiry with request windows and durable null/missing status ("February change-OI returned HTTP 200 / success with data: null"). Research input until chronological after-cost test. | Raw capture `/market/oi`, `/market/change-oi` in `BnfRawCapture.kt` | Preserved only. Not read by the BNF authority. | Outstanding: null/window-parameter classification, same-clock reconciliation with PCR above. |
| **FII / DII flows** | "dated context … Daily or monthly published figures must not be labeled live, and a backtest cannot use a figure before it was available." Aggregate segments, not BNF-specific; DII = NSE cash only. | `OPTIONAL_CONTEXT` (`fii_dii`); raw capture `/market/fii`, `/market/dii` | None in decisions (zero weight). Source-date vs receipt-date are separate fields in the raw capture. | Outstanding: causal availability labelling (previous-session eligibility by publication clock) and the legacy "previous-session FII short" consumer trace (`brain.py` `_verified_previous_fii_short`, legacy path). Not wired to the BNF authority and must not be until the incremental-value test passes. |
| **India VIX** | "labeled Nifty-derived external market context … Never substitute it into BNF option repricing, BNF IV percentile, volatility regime, or an automatic buy/sell rule." | `OPTIONAL_CONTEXT` (`india_vix`); index key captured by `BnfReferenceCapture` | None in decisions. Cannot enter pricing: `solve_iv` takes no VIX argument; missing contract IV is a refusal. | Outstanding: its own optional incremental-value test (blueprint test 3, after contract IV). |
| **Nifty 50 context** | "live Nifty 50 index quote as broad-market context. … does not restore Nifty option-chain collection, new NF positions or NF recommendations." | `BnfReferenceCapture` (instrument key `NSE_INDEX|Nifty 50`), `CloseOpenCapture`, `PremiumCaptureCohort` | Captured as context only. No NF candidate, selector or admission path exists in the BNF authority. | Outstanding: continuity/source-clock check; no decision use is specified. |
| **Breadth / constituent weights** | "test its incremental value against BNF spot alone" before any entry use; monthly official weights attached to each poll by version; never silently carry old weights. | `OPTIONAL_CONTEXT` (`bank_breadth_14`); `BnfReferenceCapture` (members CSV, monthly weight publication, `BnfWeightPublication.parse`, `BnfBreadthUniverse.saveLatest`) | Weights capture and validation exist; the authority treats breadth as zero-weight context. | Outstanding: version attachment per poll is on the capture side; the incremental-value test against BNF spot alone has not been run and no result exists. The legacy breadth formula remains only in the legacy monitoring path. |

No additive score, composite, or second decision writer exists for any row above. The single decision writer remains
`bnf_action_selector_v1` consuming core evidence only; `optional_context` is attached to the state record and is not
read by the selector (verified by the authority-isolation and market-state tests listed under "Tests").

## Measured: usable IV and forecast-artifact coverage per expiry

Evidence: the 14:45 IST poll of 2026-12-07 as stored in `mr_market_source_captures` (read-only SELECT; 7 V3 quote
bodies, receipts 14:45:15–14:45:24 IST, plus the raw `/v2/option/contract` body, 536,159 bytes, 1,295 BNF option
contracts in the master, 1,315 V3 instruments). Cutoff 14:45:30 IST. Each quoted contract went through the production
`bnf_market_state_v1.build_state` and `bnf_premium_forecaster_v1.solve_iv`. No instrument-master capture was supplied,
so every forward is the labelled parity forward. The discount rate is a **measurement-only illustrative value
(`MEASUREMENT_ONLY_ILLUSTRATIVE_RATE_NOT_A_DECISION_INPUT`, 6.5 %)**: it affects the Black solve slightly, never a
refusal count. The numbers below are *coverage*, not edge. Full output: `evidence/R5_IV_COVERAGE_14_45_IST_20261207.json`;
script: `tools/bnf_r5_iv_coverage_measure.py`.

| Expiry | Quoted contracts | Executable state OK | IV solved | Main refusals | `supported_horizons` at 14:45 |
|---|---:|---:|---:|---|---|
| 2026-12-29 | 457 | 222 | **207** | `QUOTE:WIDE_SPREAD` 234, `QUOTE_NOT_TWO_SIDED` 1; 15 mid outside Black bounds | 60m/120m: `HORIZON_AFTER_CLOSE_GUARD` (time of day); next_session: **OK** |
| 2027-01-25 | 450 | 0 | 0 | `CALENDAR_UNAVAILABLE:CALENDAR_YEAR_NOT_COVERED` (all 450) | all three refused (calendar year not covered) |
| 2027-02-23 | 280 | 0 | 0 | `CALENDAR_YEAR_NOT_COVERED` (280) | refused: `SESSION_RULE_NOT_STATED:R2B_FROM_2027_02_08_NOT_STATED` |
| 2027-03-30 | 36 | 0 | 0 | `CALENDAR_YEAR_NOT_COVERED` (36) | same R2b refusal |
| 2027-06-29 | 36 | 0 | 0 | `CALENDAR_YEAR_NOT_COVERED` (36) | same R2b refusal |
| 2027-09-28 | 36 | 0 | 0 | `CALENDAR_YEAR_NOT_COVERED` (36) | same R2b refusal |

Reading:

- Only the December expiry can currently produce usable IV and a forecast horizon. Its refusals are quote-quality
  (wide far-wing spreads), which is the intended fail-closed behaviour, not a defect.
- January and later are quoted in the raw feed but are **constrained by calendar coverage**, exactly as stated: the
  calendar has no 2027 trading-day table, and sessions from 2027-02-08 have no stated close rule (R2b). This is a
  data-qualification gap the owner/exchange calendar must close; the code must not guess it.
- The 60m/120m refusals at 14:45 are time-of-day (the close guard), not coverage; at an earlier cutoff the December
  expiry supports them. The same measurement at 11:00 was not run.
- Forecast **artifacts** are phone-local files (`bnf_artifacts_v1/<session_date>.json`, `bnf_paper_entry_v1.ARTIFACT_DIR`),
  not a Supabase table, so production Postgres cannot show artifact coverage and none was verified here. Per-expiry
  artifact coverage is therefore **not measured**; the coverage above is the state/IV/supported-horizon coverage computed
  from raw captures. When no eligible artifact exists the authority refuses and the card is a reasoned WAIT
  (`ARTIFACT_FILE_MISSING:<date>`, `FORECAST_ARTIFACT_UNAVAILABLE`); nothing is substituted. Artifact availability per
  expiry on a real phone remains an item to read from the device after install.

## Tests that pin the zero-authority behaviour

- `tests/test_bnf_market_state_v1.py` — `optional_context` status/weights (`UNRECONCILED_ZERO_WEIGHT`, baseline `core_price_iv_only`).
- `tests/test_bnf_single_authority_v1.py` (`Isolation`) — no import edge between the BNF authority and legacy `brain.py` (where legacy PCR/FII/breadth live).
- `tests/test_es10_proposal_display_only.py` — ES10 stays display-only.

## What this does not claim

No context input has been shown to add value; nothing here changes entry, ranking, sizing or exits. Whether any of
PCR, max pain, OI, flows, India VIX, Nifty context or breadth ever earns decision authority is governed by the
spec's own test sequence (matched chronological, after-cost, fresh Paper sessions) and has not been run.
