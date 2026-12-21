# Section 8 result — legacy BNF evidence adapter, historical inventory, fit, uncertainty, decision path

**For Codex review. Not for merge, not for release, not for Paper/Real activation.**

| | |
| --- | --- |
| Base SHA | `0a617a111b44c5cbd22cc89aa1abdf70e3f43239` (tip of `origin/review/gemini-bnf-forecast-cp2-20261205`) |
| Work branch | `review/claude-bnf-legacy-adapter-20261205` |
| Date | 2026-12-05 |
| Authority | RESEARCH_ONLY. No production writes, no migrations, no backfill, no version bump, no APK, no push to `main`. |
| DB access | SELECT only, via the authorized Supabase connection. No credentials appear in any file, command, log or commit. |

Section 8 asked for five parts returned together. All five are done. The headline is in **Finding 2**: the
older expiry cycles *do* supply the DTE support, but the fitted forecast's forward-return leg is **not calibrated**
— it is 3–6× too wide — so this evidence does not yet justify loosening anything.

---

## 1. Legacy adapter on one normalized evidence schema

`app/src/main/python/bnf_legacy_evidence_v1.py` (365 lines) is a **second producer** of the schema that
`bnf_scenario_engine_v1.m2_pairs_from_observations` / `fit_m2_cross_expiry` already consume. The first producer is
the raw-capture route. Engine-consumed keys are identical:
`{instrument_key, expiry, session_date, t_ms, forward, iv, strike, option_type, expiry_regime, iv_unit}`.
Provenance keys are **additive** (`source`, `clock_basis`, `execution_evidence`, `snapshot_id`, `iv_raw`, `bid`,
`ask`, `dte_days`) and a test proves they do not perturb pairing.

Source read: `ml_brain_snapshots.context_json.bnfChain` only.

### Provenance and clock/quality status, explicitly

The legacy row carries **strictly less timing evidence** than a raw capture. Four clocks are *absent* and are named
rather than substituted:

| clock | legacy source | handling |
| --- | --- | --- |
| EXCHANGE_QUOTE_TIME | absent | `EXCHANGE_QUOTE_TIME_NOT_IN_SOURCE` |
| FEED_SERVER_TIME | absent | `LEGACY_NESTED_CHAIN_HAS_NO_BROKER_TIMESTAMP` |
| LAST_TRADE_TIME | absent | `LEGACY_NESTED_CHAIN_HAS_NO_LAST_TRADE_TIME` |
| HTTP_RECEIPT | absent | `LEGACY_NESTED_CHAIN_HAS_NO_HTTP_RECEIPT` |
| DEVICE_POLL_CLOCK | `poll_ts` (= `context_json.now_ms`) | the availability time |
| DB_ARRIVAL | `created_at` | **lag diagnostic only**, never availability |

Hence `CLOCK_BASIS = DEVICE_POLL_CLOCK_RESEARCH_PROXY` and `EXECUTION_EVIDENCE = False` on every observation. The
device's two copies of its own clock must agree: a delta > 60 s is reported (`DEVICE_CLOCK_DISAGREEMENT:<ms>`) and
refuses under `strict`, never averaged. Observed DB-arrival lag on the panel: median 5 270 ms, max 74 437 ms.

Old source/version distinctions are preserved: `SOURCE_ID = ML_BRAIN_SNAPSHOTS_CONTEXT_JSON_BNFCHAIN_V1`, and the
forward convention is the same one the raw adapter declares and uses
(`UNDISCOUNTED_SAME_STRIKE_PARITY_MEDIAN_OF_3_NEAREST`, `DISCOUNT_DF = 1.0`), so the two producers are directly
comparable. The one deliberate divergence is the IV unit: `chain_m2x_run.py` may divide by 100 unconditionally
because the raw Upstox chain is verifiably percent, whereas this older producer's unit is determined below.

### IV units are DETERMINED, not assumed

`iv_unit_verdict` independently re-solves Black-76 IV from **each leg's own stored mid** under the same
forward/tau/df, then compares the stored `iv` against the solved decimal IV. The panel verdict:

```
status VERIFIED   unit PERCENT   scale_to_decimal 0.01
median_ratio 101.117   p05 97.47   p95 104.68   n_samples 3546
agreement {PERCENT: 1.00, DECIMAL: 0.00}   skipped {solver_refused: 0, tau_refused: 0}
```

If no candidate scale reaches the agreement floor the verdict is `UNVERIFIED` and the caller gets **no
observations** (`LegacyEvidenceError: IV_UNIT_UNVERIFIED`). The newer raw Upstox chain being percent is explicitly
*not* treated as evidence about this older producer; a test drives the DECIMAL branch and a third drives the
ambiguous branch.

### Missing / conflicting fields: diagnosed and counted

Per-leg counters (`legs_in`, `leg_missing_quote`, `leg_crossed_or_locked`, `leg_nonpositive_iv`,
`leg_missing_key`, `leg_key_conflict`, `leg_bad_strike`, `legs_out`) and snapshot refusal reasons
(`POLL_CLOCK_INVALID`, `DEVICE_CLOCK_DISAGREEMENT`, `SAVED_NOW_MS_MISSING`, `SESSION_DATE_MISSING`,
`POLL_CLOCK_NOT_IN_SESSION_DATE`, `CHAIN_EXPIRY_MISSING`, `EXPIRY_NOT_MONTHLY_SERIES`, `SESSION_AFTER_EXPIRY`,
`STRIKES_EMPTY`, `NO_USABLE_LEGS`, `NO_PARITY_FORWARD`). Nothing is repaired or inferred; the affected leg is
dropped and counted.

**On the extracted panel:** 202 snapshots → 197 OK, **5 refused** (`CHAIN_EXPIRY_MISSING` — genuinely degraded
captures whose `bnfChain.strikes` is an empty object), 3 546 / 3 546 admitted legs usable, and **zero**
`leg_missing_quote`, `leg_crossed_or_locked`, `leg_nonpositive_iv`, `leg_missing_key`, `leg_key_conflict`,
`leg_bad_strike`. SQL-side identity counters across every extracted snapshot: `bad_prefix 0`,
`key_alias_conflict 0`, `symbol_nonempty 0` — in this era `instrument_key` always equals `instrumentKey`, always
`NSE_FO|<digits>`, and `symbol`/`trading_symbol` are always empty, so identity must come from the key, not the
symbol.

**Repeated marks: 0 of 3 066 consecutive same-contract pairs.** Policy is
`REPORTED_NOT_DROPPED_INDISTINGUISHABLE_ON_DEVICE_POLL_CLOCK`: on this clock a repeated mark and a fresh identical
mark cannot be told apart, and dropping them would bias the IV-change distribution toward movement.

### Tests

`app/src/main/python/tests/test_bnf_legacy_evidence_v1.py`, **50 tests**, all synthetic and Black-76-consistent so
the IV re-solve has a known answer. Groups: IV units (both directions, ambiguous, below-min-samples, no verdict);
contract identity (alias conflict, repeated identical identity, missing/non-numeric keys, prefixed vs bare,
cross-expiry key conflict refused by the engine); quote quality (missing, zero-filled, crossed, locked,
non-positive IV, repeated marks, degraded capture, empty strike map, refusal tallying); clocks (absent clocks,
device disagreement, sub-minute delta, DB-arrival lag, poll outside session date, missing poll clock,
`execution_evidence` False, Paper admission still refuses); parity forward (recovery and `< 3` two-sided refusal);
expiry regime and DTE; schema parity with the raw producer (including a mixed one-call pairing test); pairing,
label availability and causal cutoff; declared DTE conditioning; coverage.

---

## 2. Reproducible SELECT-only historical extraction and inventory

Directory `research/bnf_legacy_panel_20261205/`.

- `sql/extract_legacy_panel.sql` — the exact extraction, SELECT-only, **bounded** by one session-date batch per
  call, a 12-slot entry grid and an ATM strike band. `context_json` averages ~300 KB per row (~1.2 GB over 4 141
  nested-chain rows) and the SQL tool times out at 60 s, so batching is a cost bound, not a methodological unit.
  Two earlier unbounded aggregate attempts did time out; that is why the query filters to the picked snapshot ids
  **before** expanding JSON.
- `sql/verify_legacy_panel_checksum.sql` + `tools/verify_batch_checksum.py` — the extraction returns rows through
  a tool result, so the saved file is a *copy*. Eight order-independent, float-format-independent aggregates are
  computed server-side and recomputed locally. **All six batches: CHECKSUM OK on all eight fields.** A byte-level
  md5 is deliberately not used — it would compare jsonb key ordering and numeric rendering, not content.
- `SESSION_SELECTION.md` — availability, the three expiry series, the selection rule, and the known coverage holes,
  all stated **before** extraction.
- `raw/batch_01..06.json` (184 KB, 202 snapshots), `checksums/batch_0N.server.json`, `out/*.json`.

### What the source actually contains (established by SELECT, not assumed)

The nested chain exists **2026-05-29 → 2026-08-14**. The handoff implied it ran to 2026-08-31; it does not.
2026-05-25/26/27 carry rows but no nested chain. Three monthly series, with observed DTE spans:

| chain expiry | observed DTE | regime |
| --- | --- | --- |
| 2026-06-30 | 0–32 | MONTHLY |
| 2026-07-28 | 0–27 | MONTHLY |
| 2026-08-25 | 11–27 | MONTHLY |

### Selection rule, fixed in advance

First **six** legacy-available sessions of each monthly cycle with entry DTE in 18–32 — mechanical, not a function
of any outcome. 18 sessions, 6 per cycle, so `M2_MIN_SESSIONS = 5` is met **within each cycle separately** and
per-expiry support is never manufactured by pooling.

Grid: 09:45, 10:15, …, 15:15 IST. Slot cap 240 000 ms, deliberately **wider** than the engine's
`M2_PAIR_TOLERANCE_MS = 150 000`, so near-misses are extracted and counted rather than silently absent;
`slot_offset_ms` records the realised distance and the **engine**, not the extraction, decides admissibility.
Band ±400 points (9 strikes at BNF's 100-pt spacing, comfortably above `PARITY_MIN_STRIKES = 3`).

### Inventory

Row ids: 202 `snapshot_id`s, range 173 … 3767 (full list in `raw/`). Schema/version: `bnf_legacy_evidence_v1`,
source `ML_BRAIN_SNAPSHOTS_CONTEXT_JSON_BNFCHAIN_V1`. Coverage per expiry:

| expiry | DTE | sessions | contracts | ln(K/F) |
| --- | --- | --- | --- | --- |
| 2026-06-30 | 25–32 | 6 | 50 | −0.0174 … +0.0038 |
| 2026-07-28 | 20–27 | 6 | 54 | −0.0142 … +0.0048 |
| 2026-08-25 | 20–27 | 6 | 40 | −0.0119 … +0.0056 |

Eligible pair counts and the explanation for every omitted horizon:

| horizon | pairs | sessions with pairs | sessions with none |
| --- | --- | --- | --- |
| 60m | 2 386 | 17 of 18 | 05-29 |
| 120m | 1 780 | 17 of 18 | 05-29 |
| next_session | 1 476 | 11 of 18 | 05-29, 06-01, 06-05, 07-01, 07-02, 07-08, 08-05 |

Every one of those is explained, and each explanation was verified against the extracted panel:

- **2026-05-29** contributes to no horizon. Its `bnfChain` writer only starts at **14:13 IST**, giving 3
  snapshots ~30 min apart; its single 60m candidate exit is **162 s** from target, just outside the engine's
  150 s tolerance.
- `next_session` needs a *usable* observation within 150 s of **09:45 IST on the following session**:
  **05-29** (06-01's chain starts 09:42:11 = 169 s off), **06-01** (06-02's chain starts 10:15),
  **07-01** (07-02's chain starts 10:15), **07-02** (07-03's 09:45 row is one of the 5 degraded captures), and
  **06-05 / 07-08 / 08-05** (next trading session outside the selected set).

A caution for the reviewer, because an earlier draft of `SESSION_SELECTION.md` got this wrong: the
nearest-poll-to-09:45 figures measured over **all** `ml_brain_snapshots` rows (24 of 27 sessions within
6–21 s) are *not* the figures that govern pairing. The `bnfChain` writer did not cover every poll, so
nested-chain coverage is narrower, and only that narrower set is readable by this adapter. The corrected
per-session nested-chain spans are tabulated in `SESSION_SELECTION.md`.

These are properties of the recorded data, reported as coverage holes rather than patched by loosening tolerance.

---

## 3. Fit on qualified older evidence, and the DTE question

`tools/legacy_fit_eval.py`, output `out/fit_eval.json`.

Walk-forward: for each horizon and each target session D in chronological order, fit `fit_m2_cross_expiry` using
only pairs whose entry session is strictly **before** D and whose single `label_available_ms` is strictly before
the decision cutoff on D (09:45 IST). Causality is re-asserted on every sealed artifact rather than trusted
(`model_cutoff_ms < cutoff`, `all(sessions_used < target)`, plus `validate_artifact`).

DTE conditioning is applied at the **pair** level on the entry (t0) DTE against the target session's own DTE,
half-width 5. It is applied at the pair level and not to observations because a `next_session` **exit** observation
legitimately sits outside the window. This **narrows** support; it widens no bound and removes no check.

### Finding 1 — the older expiry cycles do supply the DTE support, with two measured exceptions

Target DTE 25 (4 Dec) and 22 (7 Dec) lie inside all three observed spans, so no transformation is needed. Judged
by **support, not assertion** — for each fold, does at least one evidence expiry's *own* contiguous DTE span cover
the target DTE? The engine's own gate was then called directly (`surface_refusal`, a support-gate probe only):

| horizon | scored folds | folds with own-expiry DTE support | verdict |
| --- | --- | --- | --- |
| 60m | 11 | 9 | SOME_FOLDS_LACK_OWN_EXPIRY_SUPPORT |
| 120m | 11 | 9 | SOME_FOLDS_LACK_OWN_EXPIRY_SUPPORT |
| next_session | 5 | 5 | EARLIER_CYCLES_SUPPLY_THE_DTE_SUPPORT_DIRECTLY |

The two exceptions are 2026-07-06 and 2026-07-07 (target DTE 22, 21): at that point the only evidence expiries were
2026-06-30 (span 25–32) and 2026-07-28 (prior sessions only reaching 25–27), so DTE 21–22 fell in the **gap
between** two series. The engine refuses exactly there:

```
M2_SURFACE_UNSUPPORTED_BUCKET:DTE_22_OUTSIDE_EVERY_EXPIRY_RANGE
M2_SURFACE_UNSUPPORTED_BUCKET:DTE_21_OUTSIDE_EVERY_EXPIRY_RANGE
```

`surface_refusal` consults `by_expiry` when present and requires a hit on some expiry's own span, so pooling
cannot create support inside a gap. **This confirms the existing gate is correct; no change was needed.** Executed
probe counts across all 27 scored folds: ATM `SUPPORTED` 23, `M2_SURFACE_UNSUPPORTED_BUCKET` 4; every one of the 27
beyond-pooled-edge probes refuses. From 2026-07-30 the pooled *hi* moneyness edge is itself refused
(`MONEYNESS_…_OUTSIDE_RANGE`) because it comes from a different expiry than the one covering the target DTE — the
per-expiry intersection working as designed.

**Conclusion:** no DTE/IV conditioning or transfer route is implemented, because the evidence shows one is not
needed where support exists, and where it does not exist the correct answer is refusal, not transfer. Implementing
a transfer model here would have manufactured eligibility across exactly the gap the design refuses.

### Supported/unsupported surface table

Full per-fold table with genuine engine verdicts and missingness: `out/fit_eval.json` → `surface_table`
(27 scored rows × 4 executed probes, plus every refused fold with its reasons).

---

## 4. Uncertainty / evaluation interface

### What this is NOT

`bnf_action_selector_v1.policy_bootstrap` already exists with
`BOOTSTRAP_METHOD = SESSION_BLOCK_BOOTSTRAP_OF_THRESHOLD_FIT_AND_PATH_POLICY_v1` and scope
`RESAMPLES_PRICED_PATHS_REFITS_STOP_TARGET_ONLY_NO_MODEL_REFIT_NO_OOS_CALIBRATION`. That is a **priced-path
threshold bootstrap**: it resolves one percentile of an already-fitted object and refits stop/target only. It is
correctly labelled in the existing code and is **not** called whole-model calibration here, and **not** used as the
held-out evidence. The new layer is separate and additive.

### What was built

Whole-pipeline **chronological held-out** evaluation: evidence → pairs → M2X fit → predictive distribution → scored
on sessions the fit never saw. Nothing is refitted on the held-out session and no threshold is tuned.

**Dependence is not counted as sample size.** Within one session the 60m/120m windows overlap heavily and the same
contracts recur, so each held-out session is collapsed to **one** score first; the independent sample is the number
of held-out **sessions**, with Student-t at df = S − 1 via `se.stats(..., sessions=...)`
(`UNCERTAINTY_METHOD = SESSION_MEANS_SD_OVER_SQRT_S_STUDENT_T_ONE_SIDED_95`). Availability is respected by the
`label_available_ms < cutoff` filter; overlapping horizons by the collapse; independence by the session blocking.

**M1 stays unavailable.** `M1_UNCERTAINTY_STATUS = UNAVAILABLE_UNCALIBRATED_M1_PROXY`, so M1 is reported unavailable
and is never offered to the selector — not scored, not substituted.

### Finding 2 — the forward-return leg is NOT calibrated; the IV-change leg roughly is

Coverage saturates at 1.0 and then stops discriminating, so the dispersion ratio (predicted sd ÷ realised
within-session sd) is reported as a first-class metric. Session means over S held-out sessions:

| horizon | S | cov(div, 90%) | sd_ratio r | sd_ratio div | verdict r | verdict div |
| --- | --- | --- | --- | --- | --- | --- |
| 60m | 11 | 0.899 ± 0.047 | **2.97 ± 0.29** | 1.31 ± 0.10 | OVER_WIDE_UNDER_CONFIDENT | APPROXIMATELY_CALIBRATED |
| 120m | 11 | 0.823 ± 0.068 | **3.60 ± 0.56** | 1.20 ± 0.14 | OVER_WIDE_UNDER_CONFIDENT | MISCOVERING |
| next_session | 5 | 0.819 ± 0.107 | **6.36 ± 1.39** | 2.45 ± 0.54 | OVER_WIDE_UNDER_CONFIDENT | OVER_WIDE_UNDER_CONFIDENT |

`coverage_r_90` is 1.000 in every 60m and 120m fold with **zero** between-session spread, so its Student-t bound
collapses onto the point estimate. That is reported as
`uncertainty_status = DEGENERATE_ZERO_BETWEEN_SESSION_SPREAD_METRIC_SATURATED` rather than printed as a
confidence bound, which would have overstated what was measured.

**Why:** M2X's draws are an *unconditional cross-session* distribution (`drift_convention =
EMPIRICAL_PAIRS_AS_OBSERVED`, limitation `MU_FROM_EMPIRICAL_PAIRS`, no volatility conditioning), while each
held-out score is *conditional on one day*. A 60m return drawn from "any 60m window in any prior session" is far
more dispersed than the realised 60m returns of one specific day. The evaluation has therefore **measured the cost
of a documented design choice**, not discovered a coding error.

**Second-order finding:** `div` coverage *collapses* precisely in the regime shift at the end of the panel —
60m: 0.79 (08-04), 0.47 (08-05); 120m: 0.40, 0.38 — with realised sd *exceeding* predicted. These are the sessions
where BNF moved sharply and ATM IV jumped. An unconditional distribution under-covers exactly when it matters.

**Consequence for the owner's question:** this evidence does **not** support loosening anything. A forecast whose
forward-return law is 3–6× too wide will systematically understate risk-to-reward discrimination between
candidates, and its own interval cannot be read as a 90% interval.

---

## 5. Callable state → forecast → selector → decision path

`tools/legacy_decision_probe.py`, output `out/decision_probe.json`. Everything below is executed; every refusal is
the engine's own code.

### Part A — where legacy evidence stops (executed)

| probe | result |
| --- | --- |
| Paper admission on a legacy-derived quote | `admitted: false`, `RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE` |
| `_require_evaluable` on a state carrying the legacy clock basis | `EvidenceError: STATE_NOT_EVALUABLE:QUOTE_BASIS_MISMATCH` |
| legacy module exposes a state builder? | `has_build_state: false` — it emits observations only |

So legacy evidence is usable as **forecast evidence** and is structurally incapable of opening anything.

### Part B — the accepted path on genuine raw-capture inputs (executed)

Real states from the repository's raw-capture fixture, real horizons, and **only the forecast evidence those
genuine inputs support** — no synthetic pairs substituted, M1 withheld.

```
B1 build_state            10 states, status OK, quote_basis BROKER_SNAPSHOT_V3, expiry 2026-12-29,
                          forward 64470.1, lot 30; admission_would_pass false (BROKER_SNAPSHOT_UNAVAILABLE)
B2 supported_horizons     60m OK | 120m REFUSED HORIZON_AFTER_CLOSE_GUARD | next_session OK
B3 forecast evidence      same-expiry 60m pairs available: 0
                          M2 INSUFFICIENT_SUPPORT [M2_PAIRS_BELOW_MIN:0<40, M2_SESSIONS_BELOW_MIN:0<5]
                          M1 not offered — UNAVAILABLE_UNCALIBRATED_M1_PROXY
B4 scenario_sets          60m INSUFFICIENT_SUPPORT | 120m REFUSED | next_session INSUFFICIENT_SUPPORT
B5 select                 action WAIT, authority RESEARCH_ONLY, n_candidates 0, n_eligible 0
B6 build_decision         schema mr.bnf_decision_exit_plan.v1, action WAIT, authority RESEARCH_ONLY
```

**The path is callable end-to-end and returns a supported economic WAIT**, which section 8 states is a valid
result. No trade quota was imposed.

**Stated plainly:** because no horizon had a scenario set, `n_candidates` is 0 and the **candidate-economics branch
was never reached**. This run demonstrates the chain is callable and that it refuses correctly on insufficient
evidence; it does **not** demonstrate candidate pricing, sizing or the 1:2 planned-risk gate on genuine inputs.
Doing that needs a multi-cutoff raw-capture fixture for one expiry, which this panel does not contain. That is the
next integration boundary (§7).

Synthetic ENTER/HOLD/EXIT/restart coverage is **kept separate** and untouched in
`tests/test_bnf_cp2_replay_v1.py` and `tests/test_bnf_decision_plan_v1.py`. Simulated mechanics are not mixed into
any observed-performance number above.

---

## 6. One engine change, and why

`bnf_scenario_engine_v1.fit_m2_cross_expiry` hard-stamped `evidence_time_basis = "HTTP_RECEIPT_EXACT_CONTRACT"`.
The legacy producer has **no** HTTP receipt, no broker timestamp and no exchange quote time, so stamping that
constant would relabel a weaker clock as a stronger one — the exact discipline the rest of the module maintains.

Change (16 insertions, 3 deletions, one file): `evidence_time_basis` becomes a caller-declared keyword
**defaulting to the existing constant**, with `M2X_EVIDENCE_TIME_BASIS_DEFAULT` exported and an empty/non-string
value refused as `M2X_EVIDENCE_TIME_BASIS_UNSET`.

- No accepted behaviour changes: the raw-capture route omits the argument and gets the same string and the same
  `artifact_id` as before. Verified by the pre-existing suite.
- It is a provenance field (no gate reads it) but it **is** part of the sealed body, so a different basis correctly
  yields a different `artifact_id` — tested.
- `fit_m2` (line ~360, the accepted raw-capture-only M2 path) is deliberately **left unchanged** as out of scope.

Nothing else in the engine, selector, decision plan, gates, sizing, exits, v7 ranking or teacher fee was touched.

---

## 7. Open items and the next integration boundary

Not done, deliberately, and each needs a decision rather than more code:

1. **Calibrating the forward-return leg** (Finding 2). The fix is conditioning the draw distribution on the target
   session's own volatility state. That is a model change to M2X and needs its own review; nothing here should be
   integrated into ranking or sizing until it is resolved.
2. **Candidate economics on genuine inputs** (§5). Needs a multi-cutoff raw-capture fixture for a single expiry so
   same-expiry M2 pairs exist at a decision time.
3. **Remaining 9 legacy sessions.** 18 of 27 DTE-18–32 sessions were extracted (6 per cycle). The rest would
   tighten the held-out S, especially for `next_session` (S = 5).
4. **Whether legacy-fitted artifacts may ever reach a Paper decision.** Currently they cannot (§5 Part A) and I did
   not change that. If research-only forecast evidence should be admissible for *forecasting* while remaining
   inadmissible for *execution*, that is an owner/reviewer policy call.
5. **M1 remains unavailable** and should stay so until it has its own uncertainty estimate.

Owner decisions preserved throughout: Paper only, Real disabled, one BNF recommendation authority, bought CE/PE and
fully hedged two-leg verticals only (no naked selling, no four-leg), minimum 1:2 planned risk to after-cost reward,
no blanket capital cap reintroduced, ₹2,50,000 treated as a declared reference only, dynamic entry/strike/width/
expiry/holding with no blanket 15:10 cutoff, multi-session holding in scope with no holding to expiry, Supabase as
the durable destination, and Grok's and Gemini's work untouched.

---

## 8. Changed files

| file | lines | status |
| --- | --- | --- |
| `app/src/main/python/bnf_legacy_evidence_v1.py` | 365 | new |
| `app/src/main/python/tests/test_bnf_legacy_evidence_v1.py` | 572 | new (50 tests) |
| `app/src/main/python/bnf_scenario_engine_v1.py` | +16 / −3 | modified (§6) |
| `research/bnf_legacy_panel_20261205/sql/extract_legacy_panel.sql` | 66 | new |
| `research/bnf_legacy_panel_20261205/sql/verify_legacy_panel_checksum.sql` | 46 | new |
| `research/bnf_legacy_panel_20261205/tools/verify_batch_checksum.py` | 115 | new |
| `research/bnf_legacy_panel_20261205/tools/legacy_panel_run.py` | 75 | new |
| `research/bnf_legacy_panel_20261205/tools/legacy_fit_eval.py` | 441 | new |
| `research/bnf_legacy_panel_20261205/tools/legacy_decision_probe.py` | 217 | new |
| `research/bnf_legacy_panel_20261205/SESSION_SELECTION.md` | 68 | new |
| `research/bnf_legacy_panel_20261205/REVIEW_CLAUDE_SECTION8_20261205.md` | this file | new |
| `research/bnf_legacy_panel_20261205/raw/batch_01..06.json` | 184 KB | new (202 snapshots) |
| `research/bnf_legacy_panel_20261205/checksums/batch_0N.server.json` | 6 files | new |
| `research/bnf_legacy_panel_20261205/out/{panel,fit_eval,decision_probe}.json` | — | new (regenerable from §9) |
| `research/bnf_legacy_panel_20261205/.gitignore` | 1 | new — keeps the harness's `.obs.pkl` scratch out of the tree |

No Kotlin, Gradle, manifest, migration, asset or version file was touched.

## 9. Reproducible commands

```bash
cd app/src/main/python
python3 -m compileall -q .                                        # OK
python3 -m unittest discover -s tests -p 'test_bnf_*.py'          # 201 tests OK
python3 -m unittest discover -s tests -p 'test_*.py'              # 2347 tests OK, 2 skipped (~7 min)
cd ../../../..
python3 -I research/bnf_forecast_evidence_20261205/tools/verify_sample.py   # verified 4 sample captures
python3 -m unittest discover -s tools/direction_replay_v1 -p 'test_*.py'    # 4 tests OK
git diff --check                                                  # clean

cd research/bnf_legacy_panel_20261205
# batch integrity (server checksum vs saved copy)
for b in 01 02 03 04 05 06; do
  python3 -I tools/verify_batch_checksum.py raw/batch_$b.json --expect checksums/batch_$b.server.json
done
python3 -I tools/legacy_panel_run.py    raw out/panel.json  --target-dte 25 --dte-half 7
python3 -I tools/legacy_fit_eval.py     raw out/fit_eval.json
python3 -I tools/legacy_decision_probe.py raw out/decision_probe.json
```

Re-extraction requires the authorized SELECT connection and the two files in `sql/`; parameters used for this panel
are recorded in the query headers and `SESSION_SELECTION.md`.

## 10. Validation status

| gate | result |
| --- | --- |
| `compileall` over `app/src/main/python` | OK |
| `test_bnf_*` suite | **201 tests OK** (151 baseline + 50 new) |
| B1–B11 / F1 / F2 accepted behaviour | no regressions — the pre-existing suite passes unchanged |
| `verify_sample.py` (raw-capture fixture) | verified 4 sample captures |
| `tools/direction_replay_v1` | 4 tests OK |
| `git diff --check` | clean |
| batch checksums (6 batches × 8 fields) | all OK |
| **full repository Python suite** (`test_*.py`, 156 files) | **2347 tests OK**, 2 skipped, 435 s |

The 2 skips are pre-existing and unrelated (a brain test that logs
`analyze: bnfChain missing from ctx — skipping BNF candidates`).

Not run, and not claimable from here: Android/Kotlin compilation and the signed-release workflow. This change set
touches no Kotlin, so the JVM test suite and Gradle build are unaffected by construction, but neither was executed
in this environment.

No credentials, tokens, account fields or user-account JSON appear in any file, command, output or commit. No
complete `context_json` objects were downloaded: every extraction projects only the chain fields listed in §1.
