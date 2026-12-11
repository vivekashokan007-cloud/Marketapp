"""Audit the actual native poll against a frozen scalar replay; never sends a trade.

Supply a disposable copy of the phone capture directory, scalar verification summary
and the scalar structure trace. The loader must resolve the compiled pricing library.
Run in a fresh process for each architecture. A SHA mismatch or unused native path
fails the run, even if the final action is the same.
"""
from __future__ import annotations

import argparse
from array import array
from collections import Counter
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import bnf_replay_pricing as replay
import bnf_pricing_kernel as kernel


def verify(directory, settings, cutoff, reference, trace, output):
    price_hash = hashlib.sha256()
    fee_hash = hashlib.sha256()
    counts = Counter()
    scalar_audit = reference['arithmetic_audit']
    original_grid, original_net = kernel.grid, kernel.net

    def append_hex(hasher, row):
        hasher.update(''.join(value.hex() + '\n' for value in row).encode('ascii'))

    def observe_grid(*args, **kwargs):
        result = original_grid(*args, **kwargs)
        if result is None:
            raise AssertionError('native grid did not return a row')
        values, _ = result
        append_hex(price_hash, values)
        counts['prices_checked'] += len(values)
        return result

    def observe_net(rows, units, entry_fee, rates):
        observed = array('d', [0.0]) * len(rows[0][0])
        result = original_net(rows, units, entry_fee, rates, exit_fees=observed)
        if result is None:
            raise AssertionError('native net computation did not return a row')
        # b558 records fees only when positive exit turnover triggers a fee calculation.
        # The current dated fee convention includes positive brokerage on every fill.
        charged = [value for value in observed if value != 0.0]
        append_hex(fee_hash, charged)
        counts['fees_checked'] += len(charged)
        counts['native_net_ticks'] += len(observed)
        return result

    with ExitStack() as stack:
        stack.enter_context(patch.object(kernel, 'grid', observe_grid))
        stack.enter_context(patch.object(kernel, 'net', observe_net))
        actual = replay.replay(directory, settings, cutoff, output)
    comparisons = {
        'price_sha256': (price_hash.hexdigest(), scalar_audit['price_sha256']),
        'fee_sha256': (fee_hash.hexdigest(), scalar_audit['fee_sha256']),
        'prices_checked': (counts['prices_checked'], scalar_audit['prices_checked']),
        'fees_checked': (counts['fees_checked'], scalar_audit['fees_checked']),
        'result_sha256': (actual['result_sha256'], reference['result_sha256']),
        'structure_trace_sha256': (actual['structure_trace_sha256'], reference['structure_trace_sha256']),
    }
    mismatches = {k: pair for k, pair in comparisons.items() if pair[0] != pair[1]}
    actual_trace = json.loads((output / 'structure_trace.json').read_text())
    if actual_trace != trace:
        raise AssertionError('per-structure identities or full economics differ')
    if mismatches or not counts['prices_checked'] or not counts['fees_checked']:
        raise AssertionError(f'native replay verification failed: {mismatches}')
    result = {'native_verified': True, **counts, 'completed_structures': len(actual_trace),
              'by_horizon': dict(Counter(row['horizon'] for row in actual_trace)),
              'checks': {key: values[0] for key, values in comparisons.items()}}
    (output / 'native_verification.json').write_text(json.dumps(result, indent=2, sort_keys=True))
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files-dir', type=Path, required=True)
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--now-ms', type=int, required=True)
    parser.add_argument('--reference-summary', type=Path, required=True)
    parser.add_argument('--reference-trace', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.files_dir, json.loads(args.settings.read_text()), args.now_ms,
                            json.loads(args.reference_summary.read_text()),
                            json.loads(args.reference_trace.read_text()), args.output)))
