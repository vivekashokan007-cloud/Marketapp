"""Read-only replay/profiling of a frozen device input directory; no network or publication.

The directory must be a disposable copy, since the normal poll can read lifecycle state.
Reference mode preserves caching but uses fully validated Black76 and canonical dated
fees at every tick. It changes no scenarios, horizon order, grid, strategy or policy.
"""
import argparse
import cProfile
import hashlib
import json
import pathlib
import pstats
import resource
import sys
import time
from unittest.mock import patch
from contextlib import ExitStack

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
import bnf_paper_entry_v1 as entry
import bnf_premium_forecaster_v1 as forecast
import bnf_scenario_engine_v1 as scenarios
import ev_v12_fees as fees


def digest(value):
    # Python JSON's finite floats round-trip exactly; no numeric tolerance/rounding.
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def replay(files_dir, settings, now_ms, output, *, reference=False, profile=False, profile_horizon=None,
           audit_arithmetic=False):
    output = pathlib.Path(output)
    output.mkdir(parents=True, exist_ok=True)
    traces = []
    actual = scenarios.evaluate_structure
    audit = {'prices_checked': 0, 'fees_checked': 0, 'price_mismatches': 0, 'fee_mismatches': 0}
    price_fast = forecast.black76_prevalidated
    canonical_fee = fees.one_side_fee
    original_prepare = fees.prepare_one_side_fee
    price_hash, fee_hash = hashlib.sha256(), hashlib.sha256()

    def audit_price(f, k, t, vol, cp, df):
        fast = price_fast(f, k, t, vol, cp, df)
        ref = forecast.black76(f, k, t, vol, cp, df)
        audit['prices_checked'] += 1
        if fast.hex() != ref.hex():
            audit['price_mismatches'] += 1
            raise AssertionError('Black76 price mismatch')
        price_hash.update(fast.hex().encode() + b'\n')
        return fast

    def audit_prepare(orders, units, date):
        fast_fee = original_prepare(orders, units, date)
        def checked(sell, buy):
            fast, ref = fast_fee(sell, buy), canonical_fee(sell, buy, orders, units, date)
            audit['fees_checked'] += 1
            if fast.hex() != ref.hex():
                audit['fee_mismatches'] += 1
                raise AssertionError('Dated fee mismatch')
            fee_hash.update(fast.hex().encode() + b'\n')
            return fast
        return checked

    def trace(legs, sset, **kwargs):
        began = time.perf_counter()
        selected_profile = profile_horizon == sset['horizon_identity']['name']
        if selected_profile:
            profiler.enable()
        try:
            value = actual(legs, sset, **kwargs)
        finally:
            if selected_profile:
                profiler.disable()
        # Includes all tick P&L, dated fee-adjusted economics, entry/exit prices and
        # per-scenario outcomes BEFORE refused candidates discard their tick matrix.
        traces.append({'horizon': sset['horizon_identity']['name'],
                       'legs': [(leg['state']['instrument_key'], leg['side']) for leg in legs],
                       'economics_sha256': digest(value), 'seconds': time.perf_counter() - began,
                       'n_scenarios': len(value['pnl_by_sid']), 'n_ticks': value['path_model']['n_ticks']})
        return value

    def canonical_prepare(orders, units, date):
        return lambda sell, buy: fees.one_side_fee(sell, buy, orders, units, date)

    profiler = cProfile.Profile()
    start_wall, start_cpu = time.perf_counter(), time.process_time()
    with ExitStack() as stack:
        stack.enter_context(patch.object(scenarios, 'evaluate_structure', trace))
        if reference:
            stack.enter_context(patch.object(forecast, 'black76_prevalidated', forecast.black76))
            stack.enter_context(patch.object(fees.one_side_fee, 'prepare', canonical_prepare))
        elif audit_arithmetic:
            stack.enter_context(patch.object(forecast, 'black76_prevalidated', audit_price))
            stack.enter_context(patch.object(fees.one_side_fee, 'prepare', audit_prepare))
        if profile:
            profiler.enable()
        result = entry.poll(str(pathlib.Path(files_dir).resolve()), settings, now_ms)
        if profile:
            profiler.disable()
    wall, cpu = time.perf_counter() - start_wall, time.process_time() - start_cpu
    (output / 'result.json').write_text(json.dumps(result, sort_keys=True, separators=(',', ':'), allow_nan=False))
    stable = {key: result[key] for key in ('decision', 'card', 'premium_projections', 'candidates', 'missing_inputs', 'margin_targets')}
    identity_trace = [{k: v for k, v in row.items() if k != 'seconds'} for row in traces]
    summary = {'reference_arithmetic': reference, 'profiled': profile or bool(profile_horizon),
               'profile_horizon': profile_horizon, 'audit_arithmetic': audit_arithmetic,
               'arithmetic_audit': dict(audit, price_sha256=price_hash.hexdigest(), fee_sha256=fee_hash.hexdigest()),
               'wall_s': wall, 'cpu_s': cpu,
               'peak_rss_mib': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
               'result_sha256': digest(stable), 'structure_trace_sha256': digest(identity_trace),
               'counts': result['counts'], 'action': result['card']['action'],
               'binding_reason': result['card'].get('binding_reason'), 'by_horizon': {}}
    for row in traces:
        group = summary['by_horizon'].setdefault(row['horizon'], {'completed': 0, 'pricing_s': 0.0, 'n_scenarios': row['n_scenarios'], 'n_ticks': row['n_ticks']})
        group['completed'] += 1
        group['pricing_s'] += row['seconds']
    (output / 'structure_trace.json').write_text(json.dumps(identity_trace, sort_keys=True, indent=2))
    (output / 'summary.json').write_text(json.dumps(summary, sort_keys=True, indent=2))
    if profile or profile_horizon:
        profiler.dump_stats(str(output / 'pricing.prof'))
        with (output / 'profile.txt').open('w') as stream:
            pstats.Stats(profiler, stream=stream).strip_dirs().sort_stats('tottime').print_stats(50)
    print(json.dumps(summary, sort_keys=True), flush=True)
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files-dir', required=True)
    parser.add_argument('--settings', required=True)
    parser.add_argument('--now-ms', required=True, type=int)
    parser.add_argument('--output', required=True)
    parser.add_argument('--reference', action='store_true')
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--profile-horizon')
    parser.add_argument('--audit-arithmetic', action='store_true')
    args = parser.parse_args()
    replay(args.files_dir, json.loads(pathlib.Path(args.settings).read_text()), args.now_ms,
           args.output, reference=args.reference, profile=args.profile,
           profile_horizon=args.profile_horizon, audit_arithmetic=args.audit_arithmetic)
