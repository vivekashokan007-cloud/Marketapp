# Audit checkpoint 3 — expiry valuation, calendars, authorization, card; disposition of Gemini #1–#15 (2026-12-07)

Evidence classes: **Fixture** (Python/JVM on synthetic or re-timed real captures), **Browser-substitute** (real PWA in headless Chromium → real Python,
not an Android WebView), **Stub type-check** (kotlinc against stubs), **Not run** (needs device / live broker / hosted services).
The Gemini audit document itself was **not supplied**; numbering below follows this assignment's own grouping (CP1: #5 #6 #13 #4-delivery;
CP2: #7 #8 #10 #11 #12 #15; CP3: #2 #3 #4 #9 #14; #1 ACCEPT). Wording of each Gemini item is therefore not quoted.

## 3A — scenario-wise settlement valuation (`bnf_expiry_v1.decide`, `hold_valuation`, `settlement_scenarios_from_horizon`)
* The midpoint hold estimate is gone. HOLD value = per-scenario **intrinsic payoff of the exact legs** at that scenario's settlement value, minus entry
  premium and fee, minus VERIFIED settlement costs (STT 0.15% of intrinsic on exercised long legs, rounded up per leg); compared with the executable close from the
  same decision time. Policy (same family as entry/continuation): strictly positive session-LCB (t, one-sided 95%) of (hold − close) **and** hold p10 no worse than the plan's stop.
* **Methodology guard.** SEBI sets settlement from constituent VWAPs over 15:00–15:30; a 50/50 average of two intervals is not that. The builder therefore needs
  (a) a forecast scenario set covering the whole window (`t1 ≥ 15:30`) and (b) the already-observed constituent-VWAP index value and its volume share from a labelled source.
  Neither exists in production (fitted horizons end at the 15:15 deadline; the app captures no constituent volumes), so production returns the named reasons
  `NO_FORECAST_HORIZON_COVERS_SETTLEMENT_WINDOW` / `CONSTITUENT_VWAP_WINDOW_INPUTS_UNAVAILABLE` and market-exits. **Full expiry settlement is not claimed.**
* Registry (`bnf_settlement_rules_v1`, one source for `bnf_expiry_v1` and `ev_v12_fees`): STT now cites NSE's own page (primary). Still UNVERIFIED (no primary source found): exercise brokerage,
  exercise exchange charges/stamp/GST, assigned-short-leg charges, Upstox expiry RMS treatment, and the official final settlement value feed — for which a **conflict** is recorded: NSE Clearing's
  Settlement Price page (updated 07/05/2024) still says index final settlement = *close* price while the SEBI circular says constituent VWAP from 2026-12-07; NSE's implementing notice was not found.
* Official value booking once (delay / restart / replay / later different value): unchanged, Fixture-tested (`test_bnf_expiry_path_v1`).

Four demonstrations (`tests/test_bnf_expiry_scenario_hold_v1.py`, SYNTHETIC settlement distributions over 4 labelled sessions, all-verified TEST rules, 30 units, entry fee 50, exit fee 20):

| Case | Close now (net) | Hold mean (net) | Advantage / LCB | Decision |
|---|---|---|---|---|
| Hold superior: long 64000 CE @300, bid 560, S≈64600 | 7 730.00 | 8 982.50 | +1 252.50 / +1 177.62 | HOLD_TO_SETTLEMENT |
| Close superior: same, bid 640 | 10 130.00 | 8 982.50 | −1 147.50 / −1 222.38 | MARKET_EXIT |
| OTM zero intrinsic: long 64000 CE @40, S≈63 4xx, bid 5 | −1 120.00 | −1 250.00 (= −30·40 − 50, no STT) | −130.00 | MARKET_EXIT |
| Near-strike hedged: long 64000 CE @300 / short 64300 CE @150, stop −2 000 | −1 570.00 | 2 909.94 | +4 479.94 / +3 014.84 but hold p10 = −4 550 | MARKET_EXIT `HOLD_DOWNSIDE_EXCEEDS_STOP` |

## 3B — calendars, expiry endpoints, authorization
* **Primary-source check (read 2026-12-07).** NSE "Market Timings" page (updated 11/11/2026): equity derivatives 09:15–15:40. SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026 (15 Oct 2026, effective 7 Dec 2026, read in the earlier review): expiring index options cease 15:30, other index derivatives 15:45.
  The audit's "7 December calendar change" is therefore **confirmed by the SEBI circular**, but NSE's timing page had not yet been updated, and the native service still polls to 15:40 (G4 schedule) — so 15:40–15:45 is **not observed by the app** (limitation, not assumed).
* `ev_v12_calendar.SESSION_RULES`/`derivative_close_s(day, contract_expiry)`/`expiring_contract_close`: date- and contract-aware (examples in `test_bnf_cp3_calendar_authorization_v1`: 2026-12-04 → 15:40; 2026-12-07 → 15:45; the expiring contract on 2026-12-29 → 15:30; a later contract the same day → 15:45).
  `bnf_market_state_v1.expiry_close`, `bnf_expiry_v1.expiry_close_ms`, the forecaster's horizon check all use it. **Variance clock deliberately unchanged** (index cash session 09:15–15:30 on every date) so trading-time IV, scenario ticks, fitting and every existing artifact keep one definition; `Calendar.version` is unchanged and a 15:44 timestamp adds no variance (tested).
  For dates before 2026-12-07 the expiring-contract 15:30 is a retained legacy value (expiry-day exception not read from a primary source) and is labelled so in the rule's `status`.
* **Authorization enforced** (`bnf_projection_v1.is_research_clock`, refusal `FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED:<h>`): with `allow_research_clock_forecast_artifacts=False` a device-poll-clock artifact cannot drive a recommendation (card WAIT, no plan created) or continuation; with True the owner-authorised Paper use is preserved and labelled `RESEARCH_CLOCK_FORECAST_PERMITTED_…`. Stop/target/manual exits keep working when authorization is withdrawn mid-position (tested at 14:50: `EXIT_TARGET`, continuation reason named). The cycle default stays True (owner authorisation of 2026-12-06).
* **Expiry-day endpoints** (`bnf_expiry_v1.evaluate_market_exit` / `evaluate_settlement`, bridge-free JSON `bnf_paper_entry_v1.expiry_evaluation_json`, and `expiry_evaluation` on every final-hour position row): market exit needs only executable quotes and stays available until the contract ceases; settlement lists `unsupported_reasons`. Final-hour reassessment and a manual close after 15:30 for a non-expiring contract are Fixture-tested.

## 3C — card (`bnf_paper_entry_v1._enrich_enter_card`, PWA `bnfPaperEnterBody`)
Defect reproduced first: the card printed the **terminal held-to-horizon mean** next to the **managed LCB**. Now `projection.managed_policy` (mean, session mean, LCB, p10, P(target first), exit counts, target/stop) sits with its own bound; `projection.held_to_horizon` is labelled "if held, no stop/target"; per-leg exit premiums are labelled `SELL_TO_CLOSE`/`BUY_BACK` and "if held to horizon";
`stop_close`/`target_close` state CREDIT (receive) or DEBIT (pay / buy back) with a positive magnitude **re-derived from leg sides and entry prices** and refused (`UNVERIFIED_SIGN_CONVENTION`) if the entry cashflow does not match; `margin` (capital, broker margin, worst case) and a readable `thesis_text`. Legacy/manual Trade-tab material is kept inside a collapsed, labelled `<details id="legacy-trade-records">` below the single BNF card.

## Disposition of Gemini #1–#15
| # | Disposition | Where / evidence | Nature |
|---|---|---|---|
| 1 | ACCEPT (exact-leg Black-76 under shared scenarios) — preserved; poll result bit-identical after optimisation | `bnf_scenario_engine_v1.evaluate_structure`; `/tmp` equivalence run in CP1 | accepted core |
| 2 | Expiry hold valued by midpoint → replaced by scenario-wise intrinsic payoff + policy | `bnf_expiry_v1.decide`; 4-case table above | **independently reproduced** (Codex source inspection) → fixed |
| 3 | Settlement rules incomplete → one registry; STT primary-sourced; 5 items still UNVERIFIED with the NSE/SEBI conflict stated; hold stays unavailable in production | `bnf_settlement_rules_v1`, `test_bnf_expiry_rules_v1` | partly resolvable from public sources; the rest **unverified external** |
| 4 | Runtime/transport: bounded poll, cooperative budget, one Python task, pricing cache; delivery of the artifact | CP1 `4f60b0e0` (`bnf_budget`, `pricing_cache`, nightly job) | desktop benchmark reported by Gemini; **our** container measurements (CP1 doc); **target phone unmeasured** |
| 5 | Hash/transport sensitivity (64500.0 vs 64500) → seal v2 + raw-payload bundle | CP1: `canon_hash_v2`, `BnfAppConfigCodec`, real-bundle Kotlin test | **independently reproduced (Codex C)** → fixed; Android JSON path via JVM org.json, not a device |
| 6 | No operational artifact publication / reuse policy | CP1: `tools/bnf_artifact_job.py`, workflow (inert), `reuse_policy` | fixed at code level; deployment is an owner action |
| 7 | Funds clamp without affordability guarantee | CP2: `capital_state`, atomic reservation | **independently reproduced (Codex A)** → fixed |
| 8 | Tap used stale poll quotes, did work on the bridge thread | CP2: async worker, fresh V3 quotes, decision-bound request | fixed; Kotlin/browser-substitute, not device |
| 9 | Authorization / clock provenance not enforced | CP3-B `is_research_clock`; tests | fixed |
| 10 | Manual close swallowed by HOLD | CP2: `bnf_close_request_v1`, `_process_manual_close` | **independently reproduced (Codex B)** → fixed |
| 11 | Monitoring gates / thesis jitter / expiry ordering / rules provenance | CP2 + CP3-A | fixed; 296 s jitter and duplicate callback tested |
| 12 | Settings validation / unsent rows / owner-scoped sync | CP2: field-level saves, outbox status, PostgREST+JWT suite | JWT/RLS verified on real PostgREST 12.2.3; hosted project and Android HTTP not exercised; migration **not applied** |
| 13 | Unbounded repeated repricing | CP1 profile (4.0 s/78 MB vs 38.4 s/264 MB at 8 strikes each side) | container measurement, phone unmeasured |
| 14 | Card mixed terminal and managed values; buy-back labels; competing legacy cards | CP3-C | **independently reproduced** (card dump) → fixed |
| 15 | WebView bridge doing network/Python on the calling thread; `refreshFunds` in construction | CP2 | fixed; stub type-check + JVM tests |

## Commands (2026-12-07, this container: 4 vCPU, CPython 3.11.18, PostgreSQL 16.15, PostgREST 12.2.3)
`python -m unittest discover -s tests -p 'test_bnf*.py'` → 371 OK · `…'test_ev_v12*.py'` → 106 OK · `tools/bnf_db_suite/run.sh` (with `POSTGREST_BIN`) → 25 + 15 checks · Kotlin (kotlinc 1.9.22/JUnit on JVM) coordinator 12/12, broker 5/5 · stub type-check of `BnfPaperAndroidWiring` clean · `node tests/browser/bnf_paper_trace.mjs` → ALL PASSED (incl. managed/held labels and collapsed legacy area).
**Not run:** Gradle/Chaquopy build (chaquo.com unreachable), device/emulator, live Upstox responses (no credential), hosted Supabase, target-phone timing. `NativeBridge.kt` is reviewed by diff only.
