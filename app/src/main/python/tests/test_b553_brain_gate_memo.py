"""b553 W2: the per-analyze sigma gate memo and the bounded phase timing change no analysis output.

Inputs: the repository fixtures (a/b/c, with and without synthetic chains) and a RECONSTRUCTED input shaped like
phone poll 57 on 4 Dec 2026 (57 polls, 227 BNF strikes, BNF only, Paper only); contents are synthetic.
Time sources that legitimately vary between calls are pinned, as in test_paper_menu_evidence."""
import json
import math
import os
import sys
import threading
import unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
import brain  # noqa: E402

SESSION = '2026-12-04'


def _chain(atm, step, n, spot, iv=0.14, dte=4):
    strikes, allk = {}, []
    sd = spot * iv * math.sqrt(dte / 365)
    for i in range(-n, n + 1):
        k = atm + i * step; allk.append(k); row = {}
        for t in ('CE', 'PE'):
            intrinsic = max(0, (spot - k) if t == 'CE' else (k - spot))
            p = round(intrinsic + 0.4 * sd * math.exp(-abs(k - spot) / sd) + 1, 2)
            row[t] = {'bid': round(p * 0.995, 2), 'ask': round(p * 1.005, 2), 'ltp': p,
                      'oi': 100000 + (i * 997) % 50000, 'delta': 0.5, 'theta': -5, 'iv': iv * 100}
        strikes[str(k)] = row
    return {'atm': atm, 'strikes': strikes, 'allStrikes': allk, 'callWallStrike': atm + 5 * step,
            'putWallStrike': atm - 5 * step, 'atmIv': iv * 100, 'pcr': 1.0, 'nearAtmPCR': 1.0}


def _fx(name):
    with open(os.path.join(HERE, 'fixtures', name + '.json')) as f:
        return json.load(f)['inputs']


def cases():
    out = []
    for name in ('fixture_a_bull_credit_range', 'fixture_b_bear_debit_trend', 'fixture_c_neutral_conflict'):
        for chains in (False, True):
            inp = _fx(name); ctx = json.loads(inp['ctx_json']); polls = json.loads(inp['poll_json'])
            if chains:
                last = polls[-1]
                ctx['bnfChain'] = _chain(round(last['bnf'] / 100) * 100, 100, 20, last['bnf'])
            out.append((f'{name}:chains={chains}', (inp['poll_json'], inp['closed_trades_json'], inp['baseline_json'],
                                                    inp['open_trades_json'], '[]', '{}'), ctx))
    inp = _fx('fixture_c_neutral_conflict'); base = json.loads(inp['poll_json']); polls = []
    for i in range(57):
        p = dict(base[i % len(base)]); p['bnf'] = p['bnf'] + (i - 28.5) * 7; polls.append(p)
    ctx = json.loads(inp['ctx_json']); ctx['executionMode'] = 'paper'; ctx.pop('nfChain', None)
    ctx['bnfChain'] = _chain(round(polls[-1]['bnf'] / 100) * 100, 100, 113, polls[-1]['bnf'])
    out.append(('reconstructed_poll57_227_strikes', (json.dumps(polls), inp['closed_trades_json'], inp['baseline_json'],
                                                     inp['open_trades_json'], '[]', '{}'), ctx))
    return out


def run(args, ctx, memo):
    old = brain.ANALYZE_GATE_MEMO_ENABLED
    brain.ANALYZE_GATE_MEMO_ENABLED = memo
    try:
        with patch.object(brain, '_current_ist_poll_ts', return_value=SESSION + 'T13:55:00+0530'), \
             patch.object(brain.time, 'perf_counter', return_value=1.0), \
             patch.object(brain.time, 'time', return_value=1796377500.0):
            return brain.analyze(*args, json.dumps(ctx)), json.loads(brain.last_analyze_timing())
    finally:
        brain.ANALYZE_GATE_MEMO_ENABLED = old


class B553GateMemoParity(unittest.TestCase):
    def test_complete_analyze_output_is_byte_identical_with_and_without_the_memo(self):
        hits = 0
        for label, args, ctx in cases():
            off, t_off = run(args, ctx, memo=False)
            on, t_on = run(args, ctx, memo=True)
            self.assertEqual(off, on, label)
            self.assertFalse(t_off['gate_memo']['enabled']); self.assertEqual(t_off['gate_memo']['hits'], 0)
            hits += t_on['gate_memo']['hits']
            if label.startswith('reconstructed'):
                self.assertGreater(t_on['gate_memo']['hits'], 1000, t_on)
                self.assertGreater(len(on), 1_000_000)
        self.assertGreater(hits, 0)

    def test_the_memo_never_outlives_one_call_or_leaks_to_another_thread(self):
        label, args, ctx = cases()[-1]
        run(args, ctx, memo=True)
        self.assertIsNone(brain._analyze_scope_memo())
        seen = []
        t = threading.Thread(target=lambda: seen.append(brain._analyze_scope_memo())); t.start(); t.join()
        self.assertEqual([None], seen)
        # an exception inside analyze still closes the scope and reports ok=false
        with patch.object(brain, '_analyze_impl', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                brain.analyze(*args, json.dumps(ctx))
        self.assertIsNone(brain._analyze_scope_memo())
        self.assertFalse(json.loads(brain.last_analyze_timing())['ok'])

    def test_timing_is_bounded_and_carries_no_payload(self):
        label, args, ctx = cases()[-1]
        out, timing = run(args, ctx, memo=True)
        self.assertEqual(set(timing), {'version', 'wall_ms', 'thread_cpu_ms', 'wait_ms', 'gate_memo', 'phases_ms',
                                       'input_bytes', 'result_bytes', 'ok'})
        self.assertLessEqual(len(timing['phases_ms']), len(brain._ANALYZE_TIMED_PHASES))
        blob = json.dumps(timing)
        self.assertLess(len(blob), 1500)
        for token in ('bnfChain', 'strikes', 'CE', 'ltp', SESSION):
            self.assertNotIn(token, blob)
        self.assertEqual(timing['input_bytes']['polls'], len(args[0]))


if __name__ == '__main__':
    unittest.main()
