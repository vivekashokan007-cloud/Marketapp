"""Research prototype. Cycle bootstrap for the existing path-policy stage; not a calibrated confidence interval."""
from collections import Counter
from itertools import combinations_with_replacement
import math
import random

import bnf_action_selector_v1 as selector
import bnf_scenario_engine_v1 as engine


def cycle_bootstrap(tick_pnl_by_sid, source_sessions, source_cycles, *, replicates=200, seed=0):
    """Refit stop/target on each expiry-cycle resample. Every draw must have one unambiguous source cycle.

    Keeps all draws from a session together and all sessions from a cycle together. Does not refit the
    forecast, reprice paths, model serially correlated cycles or correct candidate selection. Inputs must
    have already passed the artifact and source-identity checks. Result is research only.
    """
    if not tick_pnl_by_sid or len(tick_pnl_by_sid) != len(source_sessions) or len(source_sessions) != len(source_cycles):
        raise ValueError('SOURCE_IDENTITY_COUNT_MISMATCH')
    if not isinstance(replicates, int) or isinstance(replicates, bool) or replicates < 1:
        raise ValueError('REPLICATES_INVALID')
    grouped = {}
    session_cycle = {}
    for (sid, path), session, cycle in zip(tick_pnl_by_sid.items(), source_sessions, source_cycles):
        if not isinstance(session, str) or not session or not isinstance(cycle, str) or not cycle:
            raise ValueError('SOURCE_IDENTITY_MISSING')
        if session in session_cycle and session_cycle[session] != cycle:
            raise ValueError('MIXED_CYCLES_PER_SESSION')
        session_cycle[session] = cycle
        grouped.setdefault(cycle, []).append((sid, session, path))
    cycles = sorted(grouped)
    count = len(cycles)
    if count < 2:
        return {'status': 'UNAVAILABLE_FEWER_THAN_TWO_CYCLES', 'lcb_rupees': None}
    if count <= 6:
        draws = ((draw, math.factorial(count) // math.prod(math.factorial(n) for n in Counter(draw).values()))
                 for draw in combinations_with_replacement(cycles, count))
        method = 'EXACT_MULTINOMIAL_CYCLE_BOOTSTRAP'
    else:
        rng = random.Random(seed)
        draws = (([rng.choice(cycles) for _ in cycles], 1) for _ in range(replicates))
        method = 'MONTE_CARLO_CYCLE_BOOTSTRAP'
    values = []
    for draw, weight in draws:
        paths, sessions = {}, []
        for i, cycle in enumerate(draw):
            for sid, session, path in grouped[cycle]:
                paths[f'{sid}#{i}'] = path
                sessions.append(f'{session}#{i}')
        terminal = engine.stats([path[-1] for path in paths.values()], sessions=sessions)
        result = selector.path_policy(paths, sessions, terminal)['stats']
        values.append((result['session_mean'], weight))
    values.sort(key=lambda item: item[0])
    total = sum(w for _, w in values)
    # Inverse empirical CDF; endpoint behavior is specified explicitly.
    rank = max(1, math.ceil(.05 * total))
    running = 0
    for value, weight in values:
        running += weight
        if running >= rank:
            return {'status': 'OK_RESEARCH_ONLY', 'method': method, 'n_cycles': count,
                    'weighted_replicates': total, 'lcb_rupees': value}
    raise AssertionError('EMPTY_BOOTSTRAP')
