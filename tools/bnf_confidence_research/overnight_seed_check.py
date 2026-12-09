"""Probe paired bridge paths using the existing scenario engine, with synthetic terminal draws."""
import math
import statistics
import bnf_scenario_engine_v1 as engine

scenarios = [dict(sid=f'S{i:03}', r=.02 * math.sin(i), div=0, session=f'2026-01-{i%25+1:02}') for i in range(40)]
# A single overnight gap between two short intraday segments, timestamps in milliseconds.
ticks = [(300000, False), (600000, False), (1200000, True), (1500000, False), (1800000, False)]
identity = {'kind': 'MULTI_SESSION'}

def evaluate(ratio, scenario_id):
    weights = engine._variance_weights(0, ticks, identity, None, boundary_ratio=ratio)
    paths = engine.scenario_paths({'scenarios': scenarios, 'scenario_set_id': scenario_id}, ticks, weights)
    # Proxy payoff only; no option repricing, fees, or claim of an actual trade.
    payoff = {sid: [100000 * r for r, _ in path] for sid, path in paths.items()}
    exits = engine.policy_outcomes(payoff, target=1200, stop=-1000)
    mean = statistics.mean(v[0] for v in exits.values())
    assert all(paths[s['sid']][-1] == (s['r'], s['div']) for s in scenarios)
    assert math.isclose(sum(weights), 1, abs_tol=1e-12)
    return mean

def main():
    ratios = [.118, .364, 1.034]
    for ratio in ratios:
        fixed = evaluate(ratio, 'common-seed')
        changed = evaluate(ratio, f'ratio-specific-{ratio}')
        print(f'ratio={ratio:.3f} mean_common_seed={fixed:.2f} mean_ratio_seed={changed:.2f}')
    lo, hi = ratios[0], ratios[-1]
    dense = [(lo * (hi / lo) ** (i / 100), evaluate(lo * (hi / lo) ** (i / 100), 'common-seed'))
             for i in range(101)]
    worst = min(dense, key=lambda item: item[1])
    print(f'dense_grid_min_ratio={worst[0]:.6f} mean={worst[1]:.2f}; endpoint_min={min(dense[0][1], dense[-1][1]):.2f}')
    print('Synthetic forward proxy only, not option P&L. Scenario IDs affect the bridge RNG.')


if __name__ == '__main__':
    main()
