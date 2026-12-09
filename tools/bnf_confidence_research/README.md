# Synthetic candidate-selection checkpoint — 9 December 2026

This research is not connected to the decision engine. Run with Python 3.12, SciPy 1.17.1:
`python tools/bnf_confidence_research/selection_check.py 5000`.
The script compares 20 null-mean synthetic candidates with shared Gaussian daily increments and 7 independent cycles, then a persistent cycle-shock case (AR coefficient 0.6; initial state zero). These are synthetic assumptions, not empirical market rates. It uses the estimator supplied in Gemini's report, not the app's decision gates, stop/target simulation, or recovered production panel. It independently reconstructs an experiment motivated by the report; it is not a reproduction of Gemini's undisclosed DGP8.

| scenario | naive | proposed envelope | Bonferroni envelope |
|---|---:|---:|---:|
| 1 candidate | 19.22% | 3.64% | 3.64% |
| 20 candidates, correlation 0.7 | 57.82% | 22.04% | 1.00% |
| 20 candidates, correlation 1.0 | 19.60% | 4.26% | 0.04% |
| 20 candidates, correlation 0.0 | 98.68% | 55.12% | 1.22% |
| 1 candidate, persistent cycle shock | 27.08% | 10.78% | 10.78% |
| 20 candidates, correlation 0.7 and persistent cycle shock | 51.34% | 27.40% | 3.68% |

These are observed frequencies of at least one positive lower bound when every synthetic candidate has zero mean. Across 5000 replicates the Monte Carlo standard error for 22.04% is approximately 0.59 percentage points. Bonferroni is a comparison, not a recommendation or established guarantee. Its family-wise guarantee requires valid marginal bounds; the persistent single-candidate result demonstrates this assumption can fail. Candidate sizes, within-cycle structure, correlations, threshold and selection are fixed by this experiment. Sequential polling and repeated decisions are not represented.

The bootstrap-weight check enumerates all 256 ordered four-cycle draws and 35 corresponding multisets. Multiset probabilities require multinomial multiplicities, which range from 1 to 24 in this example.

Separate local reproduction of Gemini's managed-payoff DGP used an independently estimated true payoff mean of 0.03866 (100,000 paths, SE about 0.00283). Against this approximate target, the proposed envelope produced 96.88% coverage in 5,000 draws. The target has its own simulation uncertainty. Further work must quantify that uncertainty and test data-driven selection, dependence across cycles, overlapping horizons, path and overnight parameter uncertainty, reproducibility across Python versions, and real market calibration before any runtime change.


## Overnight sensitivity and data contract

Run `PYTHONPATH=app/src/main/python python tools/bnf_confidence_research/overnight_seed_check.py`. This uses the repository's existing engine and synthetic forward-return payoffs with a single gap. It is not option valuation. In this fixture a 101-point sweep with a fixed bridge seed gave an interior mean minimum at ratio 0.221435, 40.68, while endpoint minimum was 45.03. It illustrates non-monotonic stop/target effects and does not bound real option risk. Changing scenario-set ID changes the bridge random numbers because the existing engine seeds from scenario_set_id plus sid; comparisons must explicitly maintain the same terminal draws and random variates to isolate ratio effects.

The M2X artifact stores per-draw expiry and interval fields in draw_identity, but scenario_set currently emits scenario sid, r, div, and session only. A cycle-aware runtime therefore cannot assume the source expiry and original entry/exit times survive into scenarios. Different draws from the same entry session can originate in different expiries. A future implementation must define whether session aggregation and cycle identity are compatible, preserve or map the actual per-draw identity and ex-ante interval through sealed data, and reject ambiguity. Do not simply attach one expiry to a session or claim cycle-aware inference is wired.


## Source-identity audit

`python3 -m unittest discover -s tools/bnf_confidence_research -p 'test_draw_identity_audit.py' -v` checks missing identities, count mismatch, invalid timestamps and mixed source-expiry identities within one entry date. The diagnostic operates only on the already selected draws and does not validate artifact seals, prove provenance, check all source pairs or imply independent samples. A separate manual run on the historical v1 research fixture `app/src/main/python/tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json` showed no mixed-expiry entry sessions among selected draws in its eight horizons (8–20 distinct sessions and 3 source expiries). This fixture predates the later overnight provenance availability and is not evidence of today's production data or forecast validity. Check the actual new bundle separately before choosing any session-to-cycle assignment.


## Sealed draw-to-scenario research join

`scenario_identity_join.py` validates the existing artifact and scenario-set hashes using the engine and then verifies every positional draw against its scenario ID, session, return and IV change before joining source expiry, instrument and timestamps. It is a research tool, not wired to the Paper selector or monitor. Matching hashes establish consistency with the sealed data, not the truth of market provenance or correctness of a statistical model. Run `PYTHONPATH=app/src/main/python:tools/bnf_confidence_research python3 -m unittest discover -s tools/bnf_confidence_research -p 'test_scenario_identity_join.py' -v`. The three checks exercise actual historical sealed fixture alignment, hash tampering, and a resealed draw mismatch. Six identity/join tests passed locally under Python 3.12.

A local 9 December-target research artifact generated from the old saved raw_v2 panel contained 4,144 normalized observations and six supported horizons. For 60m, 120m and sessions_1 through sessions_4, its selected draws had 18,18,15,12,9,6 distinct entry sessions respectively, three source expiries each, and no selected same-date mixed expiry. The 60m sealed artifact joined all 72 scenario IDs to source identities. This is a research run with older saved data and locally selected production-time input; it is not the recent recovered-identity production-data dry run or a causally validated artifact for publication. No new claims about today's live database follow from it. The local tested engine matched the PR branch engine blob ecdedfc92ad289c2774716ffe1b1479317ce88ca.

Entry `path_policy` and continuation `continuation_forecast` both call `se.stats` and use session labels. Entry additionally performs an IID session-block policy bootstrap; continuation evaluates the incremental payoff against closing now. Any future replacement must preserve this distinction and feed the same validated dependence method into both paths, without changing stop/target handling or the manual Paper path.


## Cycle policy-bootstrap prototype

`cycle_bootstrap_research.py` keeps all selected paths of a session and all sessions of an expiry cycle together, refits the current policy stop and target in each resample and resamples cycles with multinomial weights. It fails on mixed expiry identities within a session. For 2–6 cycles it uses exact weighted multisets and for more cycles it uses seeded Monte Carlo. It does not refit the forecasting model, handle cross-cycle persistence, produce a multiplicity-adjusted candidate bound, establish empirical coverage, or change runtime decisions. Four targeted tests cover the actual weighted count, an enumerated two-cycle example, reproducibility and missing/mixed identities. Only small-sample toy cases are tested.

An illustrative 60m run on the local saved legacy panel used 72 historical paired forward returns scaled by 100,000 as synthetic one-tick payoffs. It is not options pricing, an executable P&L or a recommendation. The existing session-resampling bootstrap produced a lower empirical quantile of -82.22 while the 3-cycle bootstrap produced -60.00 using only 27 ordered cycle resamples. This example shows that cycle resampling does not necessarily produce a lower or more conservative bound than session resampling. Three cycles are very few and this value has no established coverage; do not use this result as a live decision gate.


## Priced-path integration check

Run `PYTHONPATH=app/src/main/python:tools/bnf_confidence_research python3 -m unittest discover -s tools/bnf_confidence_research -p 'test_*.py' -v`. The saved 4 December real-fit fixture is fed through the actual scenario engine, fee function, and existing candidate and path-policy code. One synthetic fixture LONG_CE produced 80 priced paths in 20 sessions across three expiry cycles; the exact 27 weighted resamples produced -418.3858 rupees in this fixture. This demonstrates integration only, not a forecast, observed trade or estimate of real-world coverage. Three source cycles do not establish dependable uncertainty. Full forecasting refit, candidate selection, sequential decisions, persistence and current production provenance remain unvalidated.

For the same priced fixture and candidate, the existing 200-replicate session bootstrap with seed `priced-fixture-check` returned -476.5347 rupees, while the cycle result was -418.3858. These numbers have different resampling schemes; this single comparison does not establish which is better or valid. Both are conditional on the already constructed fixture and exclude model refitting and out-of-sample calibration.


## Recheck: source identity and timestamp limits

The initial join checked seals and positional agreement, but the app's `validate_artifact` does not itself validate `draw_identity` timestamp or instrument fields. The research join now rejects empty instrument keys, malformed expiry dates, invalid or reversed timestamps, exit timestamps after the artifact's model cutoff, entry timestamps inconsistent with the labeled IST entry date, and inconsistent labeled exit dates. Tests also reseal the artifact and rebuild the scenario set after mutating identity fields, showing that matching hashes alone do not establish these properties. These checks apply to this research tool only; they are not wired into the app or publisher, do not prove the source clock is accurate, and do not verify exchange provenance, option type/strike identity, holiday calendars, horizon interval lengths or dataset coverage. The dated NSE identity-recovery dry run remains research-only and its bundle was not retained for this check.

The 8 December production-data dry-run report records 131 sessions with usable legs, 21,195 observations and 14 horizons marked OK by its installer for one target expiry; that is evidence of the reported dry-run coverage, not 131 independent observations per horizon, verified model skill, real trading readiness or a published forecast. It also explicitly says available timestamps include a device-poll-clock proxy and that table rows lack an independent receipt or exchange timestamp.


## Sparse-window count correction

Rechecking the PR56 descriptive `dependence_report` exposed a bug for fewer than three entry sessions: it reported the number of entry sessions as the number of non-overlapping windows without calculating spacing. For example, two consecutive entries at a 10-session horizon returned 2 instead of 1. The branch moves the spacing calculation before the early return, preserving the unavailable HAC result. Regression tests cover zero, one, two overlapping and two sufficiently spaced entry sessions. No previously cited 8 December report horizon had fewer than three entry sessions, so this specific edge case does not change those reported counts. The count is a trading-session-index spacing proxy, not proof that exact intraday intervals do not overlap or that observations are independent. Existing HAC clipping, short samples, data gaps and zero empirical variance require caution; this report does not establish coverage.


## Fresh recovered-bundle audit (in progress)

The aggregate audit checks the v2 payload hash, scenario seals and ordered draw identities and reports only counts by expiry/horizon; it does not retain source rows, determine real-world clock accuracy, demonstrate forecast skill, or publish. A 09:45 scenario clock is used as a hypothetical validation clock, not a claim of availability at 09:45. `test_production_bundle_audit.py` checks the saved fixture and a corrupted payload hash. The user-authorized production-data identity-recovery dry run is [GitHub Actions run 48226814439](https://github.com/vivekashokan007-cloud/Marketapp/actions/runs/48226814439), candidate commit `6fb2e0cea9963db5c5ee6d91c22c2696469f1060`, target session 2026-12-09, publish false; inspect its final logs before drawing conclusions. Prior run 48226629978 was manually cancelled due to a Python isolated-import defect in its audit wrapper; the corrected wrapper was tested for isolated import and refuses publish mode. The job's existing report includes aggregate database coverage; the audit does not upload the generated bundle.


## Production-data identity result and interval overlap follow-up

Run [48226814439](https://github.com/vivekashokan007-cloud/Marketapp/actions/runs/48226814439) completed successfully with `published=false` and no reported HTTP errors. For expiry 2026-12-29, all 14 generated horizons passed the sealed join and the source field and timestamp checks, with 17–43 distinct entry sessions, 4–7 distinct source expiry labels and zero entry sessions mixing source expiry labels. Its hypothetical scenario clock is not evidence that an artifact was installed at that time; its per-draw identities and entire bundle were not retained. Reported device-poll times are not independent exchange or receipt timestamps. The cycle and session counts do not establish independence.

A new separate selected-draw interval check counts pairs whose half-open actual holding intervals overlap, within and across expiry labels. Same-entry-day purity alone cannot rule out overlaps across different entry days and expiry labels. The old historical fixture showed zero cross-expiry overlapping pairs for its eight horizons, but those results cannot be transferred to the production-data run. A further read-only run [48235429985](https://github.com/vivekashokan007-cloud/Marketapp/actions/runs/48235429985) is in progress using candidate SHA `68dbef8c601f8eb18c9776a4508932909bc1d923`. Zero overlap would not prove independence; serial correlation, candidate selection, data clock, model refit, and out-of-sample calibration remain unresolved. No bundle is published by this research run.


## Causality recheck of the legacy out-of-sample replay

`research/bnf_legacy_panel_20261205/tools/legacy_oos_score.py` identifies the target expiry from held-out outcome pairs, not from independently known information at the decision time. Its IV-stratification helper chooses the snapshot nearest 09:45 without requiring it to be before that time, and forms regime terciles using all scored-session IVs despite the source claiming training-only thresholds. On saved `raw_v2`, the nearest valid IV snapshot falls after 09:45 in 26 of 27 sessions. This is a flaw in the historical research assessment, not proof of leakage in the live forecast. The `standardized_error` width verdict additionally compares the variance of individual predictive draws with a session-averaged outcome, whose variance depends on within-session dependence and weighting. Its wide/narrow interpretation is not established and is withheld in the corrected scorer. The existing session-based standard errors also do not correct multi-session overlap.

`legacy_oos_score_corrected.py` is research only: it admits held-out entries only at/after its 09:45 evaluation cutoff, takes expiry only from an unambiguous target-session snapshot available by then, labels IV from the latest pre-cutoff snapshot and forms each fold's tercile thresholds from prior sessions, and withholds the invalid standardized-error width verdict. On the saved 27-session raw_v2 panel, only one session had any recorded snapshot by 09:45; the corrected 60m, 120m and next-session runs scored zero folds (25, 25, and 20 expiry-unavailable refusals respectively, among other refusals). The lack of qualifying evidence is not proof that the forecast is poor or that no contract expiry could have been known from an independent dated NSE calendar. Reconstruct and verify any such as-of source or select a causally observable historical decision time, and verify the available post-entry outcome and execution quotes before claiming predictive or trading performance. The current saved panel uses a device-poll-clock proxy and the recovery-enabled production dataset was not retained in the audit run. The 09:45 cutoff is only this legacy research experiment, not an app entry restriction. No real decision logic is changed.

Reproduce: `PYTHONPATH=app/src/main/python:tools/bnf_confidence_research python3 tools/bnf_confidence_research/legacy_oos_score_corrected.py research/bnf_legacy_panel_20261205/raw_v2 /tmp/bnf_oos_causal.json`. The underlying raw_v2 panel may require local authorized evidence access. `test_oos_causal_strata.py` exercises pre-cutoff expiry identity, future-IV exclusion, and withholding the invalid width verdict. The absence of scored folds means this does not validate long horizons or a profitable strategy.
