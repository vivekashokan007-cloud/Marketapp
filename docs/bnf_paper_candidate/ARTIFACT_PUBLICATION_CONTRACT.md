# BNF forecast artifact — publication contract (no owner upload)

**Producer → backend → phone, nightly.** Deployment target chosen from what already exists in this repository: a GitHub Actions
workflow (the repo already ships inert, owner-enabled workflows with Supabase secrets: `ev-calibration-builder.yml`). No new service.

| Step | Component | State |
|---|---|---|
| 1 read | `tools/bnf_artifact_job.py` SELECTs `public.ml_brain_snapshots` (the table the phone already fills on every poll): ids + poll times per 44-day window, then the `bnfChain` body of only the picked slot rows (six hourly slots per session, nearest poll within 240 s, same rule as `research/.../extract_legacy_panel_v2.sql`) | implemented; tested against a local PostgREST stand-in rebuilt from the real panel (byte-identical bundle) |
| 2 fit | `tools/bnf_artifact_producer.produce`: per expiry, per horizon (`60m`, `120m`, `sessions_1..N`), DTE-conditioned M2X fit on evidence labelled before 09:15 IST of the target session; every artifact sealed with the transport-stable **v2** seal; per-boundary overnight ratio recorded | tested |
| 3 self-check | the phone's own installer `bnf_paper_entry_v1.install_artifact_bundle_json` in a scratch dir | tested |
| 4 publish | upsert `app_config` row: `key = bnf_artifacts_<session>` (`YYYY-MM-DD`), `value = bundle` (service role; `Prefer: resolution=merge-duplicates`), then read back and run the installer again | implemented; **not run against production** |
| 5 deliver | phone `BnfDecisionCoordinator.prepareInputs()` → `ArtifactSource` → `SupabaseClient.getAppConfigString` → `BnfAppConfigCodec.extractValue` → installer | JVM-tested with the real bundle; the OkHttp call itself is uncompiled/unrun |
| 6 reuse | if today's key is absent, the newest installed older artifact is used **only** inside its fitted DTE window (`reuse_policy`); the card shows its original fit session, training cutoff, age in sessions and DTE | tested |

## Bundle format `bnf_artifact_bundle_v2`
`{format, session_date, expiries[], produced_ms, producer, evidence_clock, canonical, training_cutoff_ms{min,max}, overnight{daily_share,
boundary_ratio, accounting}, fit_report{expiry→horizon→status…}, payload_sha256, payload}` where **`payload` is a raw JSON string**
(`{"artifacts": {expiry: {horizon: sealed artifact}}}`). `payload_sha256 = sha256(payload bytes)`. Parsers of the outer object cannot alter
it; each artifact additionally carries `seal_version: 2` (numeric-normalised seal, integral floats hash as integers). Legacy
`bnf_artifact_bundle_v1` bundles remain installable if their bytes arrive intact; they cannot be reused (no `fit_context`).

## Validity policy (reuse)
`REUSE_WITHIN_FITTED_DTE_WINDOW`: an artifact fitted for an earlier session may inform a later one only while today's DTE for its expiry is
within ± `dte_half` days of the DTE of the session it was fitted for (the band its pairs were conditioned on), and the engine's per-leg
surface-support check still passes. Age is bounded by the fit's own construction, not by a day count. Identity is never rewritten.
Missing support → the card names the reason (`ARTIFACT_FILE_MISSING:<session>(REUSE_REFUSED:…)`), new entries WAIT, and **open positions keep
stop/target/manual-exit management** (test: `test_card_names_the_reused_artifact_and_the_open_position_does_not_depend_on_it` and the lifecycle suites).

## Exact deployment action (needs the owner)
1. Add repository secrets `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (same as the existing builder workflows) and variable `BNF_ARTIFACT_PUBLISHER_ENABLED=true`.
2. Merge the workflow to `main` (review branches never run it). First run: `workflow_dispatch` with `publish=false`, inspect the report, then `publish=true`.
3. Uncomment the cron line. 4. Confirm the phone log shows `BNF_ARTIFACT_INSTALL` the next morning.

## Known gaps
* The per-boundary overnight ratio is read from `research/.../out_v2/overnight_f1.json` (a research estimate from the 27-session panel); the job does not re-estimate it nightly.
* Extraction equivalence with production rows is proven against a stand-in rebuilt from the panel, not against live rows.
* The bnfChain history covers the expiries the phone polled; `--expiry auto` uses those seen in recent snapshots.
