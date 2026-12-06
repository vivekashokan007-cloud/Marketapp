# N1 — what the installed app needs, where each input comes from, and what is verified

## Artifact: producer → phone (traced end to end)
| Step | Component | Status |
|---|---|---|
| 1 produce | `tools/bnf_artifact_producer.py RAW_DIR OUT.json --session D --expiry E --overnight-json … --produced-ms N` — fits `se.fit_m2_cross_expiry` per horizon on evidence labelled before 09:15 IST of D, DTE-conditioned, seals + hashes a bundle (`bnf_artifact_bundle_v1`) | **Run** on the real legacy panel; real bundle for 2026-12-04 is the test fixture; regenerating it reproduces the same sha256 |
| 2 publish | Owner uploads the bundle JSON as `app_config` key `bnf_artifacts_<session>` | **Owner step, not performed** (no production writes) |
| 3 deliver | `BnfDecisionCoordinator.prepareInputs()` → `ArtifactSource` → `SupabaseClient.getAppConfigString` (retry ≤ every 15 min until installed) | Coordinator logic JVM-tested with a fake source; the Supabase read is **uncompiled/unrun** |
| 4 install | `bnf_paper_entry_v1.install_artifact_bundle_json` re-verifies format, content hash, session, production time ≤ now, every artifact's seal and causality (`model_cutoff < 09:15`) → `filesDir/bnf_artifacts_v1/<session>.json` | **Tested** (tamper, re-sealed edit, future-dated, past session) |
| 5 use | `poll()` loads it; every poll of the session uses it | **Tested** |

Honest limit: no daily producer job exists. Someone must run step 1 each evening for the next session and publish step 2. With the REAL 2026-12-04 artifacts the 14:05:31 decision is **WAIT** (binding: `LCB_NOT_POSITIVE`; also `M2_SURFACE_UNSUPPORTED_BUCKET:DTE_25_OUTSIDE_EVERY_EXPIRY_RANGE` and `MARGIN_EVIDENCE_MISSING`), so the app is correct to show WAIT on that data.

## Other inputs
| Input | Actual source on the phone | Behaviour when absent |
|---|---|---|
| Executable bid/ask, chain, contract master | on-device `BnfRawCapture` (V3 quotes, option chain, contract, instrument master) | WAIT `NO_USABLE_DEVICE_CAPTURES` / `NO_FRESH_V3_QUOTES_IN_WINDOW` |
| Discount rate + provenance | Owner enters on the Trade card form (`setBnfPaperSettings`) | WAIT `RATE_INPUT_MISSING` |
| Loss limits (4) | Owner form | WAIT `LOSS_BUDGET_UNSET:<name>` |
| Available funds | Upstox `GET /v2/user/get-funds-and-margin?segment=SEC` → `equity.available_margin` (`BnfBrokerInputs.fetchFunds`, ≤ every 5 min). Can only **tighten** the per-trade cap; stale > 15 min is ignored | Card shows `available_funds: MISSING/STALE`; owner limit alone applies |
| Existing Paper exposure | Sum of \|max_loss\| of the app's open manual-Paper trades (`open_trades` pref); any trade without a finite max loss makes it unknown | WAIT `OPEN_RISK_INVALID` |
| Hedged margin | Upstox `POST /v2/charges/margin` with **all legs** (BUY+SELL), product `D`, exact quantity; fetched for the candidates the previous poll lacked (≤4), and **re-fetched at the tap**; ≤ 300 s old | Hedged candidates refused `MARGIN_EVIDENCE_MISSING`; tap stays PENDING `MARGIN_REFRESH_REQUIRED` |

**Unverified against the live broker** (no credential/network in the authoring sandbox): the Upstox response semantics (`final_margin` vs `required_margin`, product code `D`, funds field). Parsers refuse missing/non-finite values and stamp source + as-of.

## ENTER example on the ordinary Trade card
`ENTER_EXAMPLE_CARD_LABELLED_INPUTS.json` is the exact card file the screen renders, produced through `cycle_json` from: **real** Dec-4 14:05:31 broker captures; **SYNTHETIC** forecast artifact, zero rate and budgets (labelled `SYNTHETIC_*`); example funds/exposure labelled `LABELLED_EXAMPLE_*`. It shows executable entry (ASK), forecast exit p10–p90, supported time, expected net ₹ after costs, stop/target, exact legs, the legs signature a tap is bound to, and the inputs table.
