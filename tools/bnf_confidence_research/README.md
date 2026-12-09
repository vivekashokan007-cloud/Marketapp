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
