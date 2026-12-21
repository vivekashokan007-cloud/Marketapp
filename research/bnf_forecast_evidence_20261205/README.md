# BNF forecast evidence reproduction package (5 Dec 2026)

Research only. Nothing here is wired into the app. Supabase access is **SELECT-only**. Counts below are **Grok-reported, pending Codex reproduction**.
Base code: branch `review/gemini-bnf-forecast-cp2-20261205` at 421c866c (F1/F2 accepted by Codex); this package is added on top with no change under `app/`.

## Contents
- `tools/pull_raw.py` decoder (base64 -> gunzip -> verifies `original_sha256` and `original_bytes`, writes `raw/<capture_id>.json` and `raw/MANIFEST.jsonl`).
- `tools/chain_m2x_run.py` adapter + `m2_pairs_from_observations` + `fit_m2_cross_expiry` (usage: `chain_m2x_run.py <raw_dir> <out_json>`; `DUMP_OBS=obs.pkl` also writes the observations).
- `tools/selector_exercise.py` causal selector exercise (usage: `selector_exercise.py obs.pkl out.json`; needs env `BNF_STEP1_FIXTURE=app/src/main/python/tests/fixtures/bnf_forecast_step1` (in this branch; contains `captures_20261204.json`).
- `tools/verify_sample.py` checks the bundled sample.
- `sql/` the exact SELECT queries (6 per-session chain exports, captures inventory, ml_option_chain_snapshots Dec inventory). `inventory_captures.sql` is reconstructed from the query text recorded in `outputs/inventory_20261205.json`.
- `outputs/` pinned results: `MANIFEST.jsonl` (897 verified captures: id, sha256, bytes, request/response times), `EXPORTS_SHA256SUMS` (sha256 of the six raw SELECT export files, not included: ~5 MB each), `run_all6.json` (counts, region, fits, source ids -> sha256), `run_1204.json` (single-session run), `selector_20261204.json`, `ml_option_chain_snapshots_dec_inventory.json`, `inventory_20261205.json`, `dte_region_from_inventory.txt`.
- `COUNTS_AND_REJECTIONS.md` counts and rejection ledger.
- `sample/` four decoded Dec captures from two sessions (2 Dec, 4 Dec), gzip, with `SAMPLE_MANIFEST.jsonl` source hashes.

## Declared adapter choices (need provenance review, not tuned)
t_ms = `response_received_at` (availability clock); session = IST date; regular session 09:15-15:30 IST only; IV = chain `option_greeks.iv`/100 (DECIMAL_ANNUALIZED), rejected if <= 0; forward = median of K + C_mid - P_mid over the 3 strikes with smallest |C_mid - P_mid| (**undiscounted** parity, three-strike median, two-sided bid/ask both legs); expiry_regime MONTHLY.

## Dependencies / versions
Python standard library only plus the repo's `app/src/main/python` modules. Run under CPython 3.11 (CI 3.11.18; local 3.11.17) or 3.13.5. `BNF_PY` env var overrides the module path (default: repo `app/src/main/python`).

## Reproducible retrieval (SELECT-only)
1. Credentials come from your own environment only (e.g. `SUPABASE_ACCESS_TOKEN` for the Supabase MCP/CLI, or a read-only DB role); do not put them in files or commits.
2. For each `sql/export_chain_dec_<date>.sql` run it with a read-only client; save the JSON result to `exports/dec_<date>.txt` (format: `{"result": "...[{...}]..."}` as the Supabase MCP `execute_sql` returns, or any file containing a JSON array of those rows under that wrapper).
3. `sha256sum exports/*.txt` must equal `outputs/EXPORTS_SHA256SUMS` (otherwise rows changed/expanded; compare per-capture sha256 against `outputs/MANIFEST.jsonl`).
4. `mkdir raw && python3 tools/pull_raw.py exports/dec_*.txt` -> `raw/MANIFEST.jsonl` should have 897 lines and match `outputs/MANIFEST.jsonl` (ids and sha256).
5. `DUMP_OBS=obs.pkl python3 tools/chain_m2x_run.py raw run_all6.json` and compare with `outputs/run_all6.json` (obs 275,765; pairs 60m 216,847 / 120m 166,472 / next_session 219,856).
6. `python3 tools/selector_exercise.py obs.pkl selector.json` and compare (WAIT; 30 candidates refused DTE_25 outside evidence DTE 26-32).
Without database access, only `tools/verify_sample.py` and a smoke run on the sample can be done.

## Limits
Only the Dec-2026 expiry was exported. DTE 22 (7 Dec target) and DTE <= 24 are unsupported; waiting for new sessions does not close the gap (prior-session evidence has higher DTE for the same expiry), so a justified DTE/moneyness transfer or historical expiry coverage is needed.
