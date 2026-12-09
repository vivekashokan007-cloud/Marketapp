"""Synthetic selection-bias experiment; independent reconstruction, not Gemini's missing DGP8."""
import math
import random
import sys
import gemini_supplied as model
from scipy.stats import t


def experiment(reps, candidates, correlation, seed, persistent=False):
    rng = random.Random(seed)
    sizes = [4, 4, 4, 4, 4, 3, 3]
    horizon = 9
    obs, kernel, s, cycles, windows, ns, ce = model.build_structure(sizes, horizon)
    counts = {'naive': 0, 'env_nstruct': 0, 'bonferroni_envelope': 0}
    df = max(1, int(math.floor(min(ns, ce))) - 1)
    simultaneous_t = t.ppf(1 - 0.05 / candidates, df)
    for _ in range(reps):
        cycle_shock = 0.0
        samples = [[] for _ in range(candidates)]
        for size in sizes:
            if persistent:
                cycle_shock = .6 * cycle_shock + math.sqrt(1 - .6**2) * rng.gauss(0, 2.5)
            common = [rng.gauss(0, 1) for _ in range(size + horizon - 1)]
            for sample in samples:
                private = [rng.gauss(0, 1) for _ in common]
                daily = [math.sqrt(correlation) * c + math.sqrt(1 - correlation) * p for c, p in zip(common, private)]
                sample.extend(sum(daily[start:start+horizon]) + cycle_shock for start in range(size))
        evaluations = [model.eval_estimators(x, obs, kernel, s, cycles, windows, ns, ce) for x in samples]
        for method in ('naive', 'env_nstruct'):
            counts[method] += any(e[method][1] is not None and e[method][1] > 0 for e in evaluations)
        counts['bonferroni_envelope'] += any(
            e['env_nstruct'][0] is not None
            and sum(sample) / len(sample) - simultaneous_t * e['env_nstruct'][0] > 0
            for sample, e in zip(samples, evaluations)
        )
    for method, count in counts.items():
        p = count / reps
        print(f'persistent={persistent} candidates={candidates} rho={correlation} method={method} false_selection={p:.4f} mc_se={math.sqrt(p*(1-p)/reps):.4f} n={reps}')


if __name__ == '__main__':
    reps = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    for candidates, correlation in [(1, .7), (20, .7), (20, 1.0), (20, 0.0)]:
        experiment(reps, candidates, correlation, 3001)

    experiment(reps, 1, .7, 3001, persistent=True)
    experiment(reps, 20, .7, 3001, persistent=True)
