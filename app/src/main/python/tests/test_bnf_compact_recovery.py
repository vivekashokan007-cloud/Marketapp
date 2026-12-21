import copy
import json
import os
import random
from unittest import mock

from test_bnf_capital_close_v1 import Base, T0, settings
from test_bnf_restore_v1 import remote_rows
import test_bnf_cp2_corrections_v1 as admission_fixture
import bnf_decision_paths_v2 as codec
import bnf_decision_plan_v1 as plans
import bnf_paper_entry_v1 as entry
import bnf_paper_restore_v1 as restore
import bnf_scenario_engine_v1 as scenarios
import bnf_sync_outbox_v1 as outbox
import session_evidence_v1 as evidence


class CompactLifecycle(Base):
    def test_v2_cycle_admission_restore_and_close(self):
        with mock.patch.object(entry, 'COMPACT_DECISION_WRITER_ENABLED', True), \
                mock.patch.object(outbox, 'MAX_BODY_BYTES', 18_000):
            result = self.cycle(T0, s=settings())
        did = result['decision_id']
        stored = entry.load_decision(self.root, did)
        self.assertEqual(stored['representation']['version'], 'bnf_decision_compact_v2')
        rows = remote_rows(self.root)
        self.assertEqual({r['kind'] for r in rows if r['decision_id'] == did}, {'decision', 'admission'})
        fresh = os.path.join(self.root, 'restored')
        os.mkdir(fresh)
        other = entry.store_dir(fresh)
        for i in range(2):
            restored = restore.restore(other, rows, T0 + i + 1)
            self.assertEqual(restored['refused'], {})
            self.assertEqual(plans.get_plan(other, did)['status'], 'OPEN')
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(settings()), did, close_ms))
        restored = restore.restore(other, remote_rows(self.root), close_ms + 1)
        self.assertEqual(restored['refused'], {})
        self.assertEqual(plans.get_plan(other, did)['close'],
                         plans.get_plan(entry.store_dir(self.root), did)['close'])

    def test_alternatives_are_exportable_through_the_normal_cycle(self):
        result = self.cycle(T0, s=settings())
        session = "2026-12-04"
        with open(os.path.join(self.root, "bnf_poll_evidence_v1", session + ".json")) as stream:
            snapshot = json.load(stream)
        merged = evidence.merge_poll_archives(session, [snapshot, snapshot])
        self.assertEqual(merged, snapshot)
        row = merged['records'][0]
        self.assertEqual(row['decision_id'], result['decision_id'])
        self.assertEqual(set(row['alternatives']), {'LONG_CE', 'LONG_PE', 'VERTICAL'})
        for group in row['alternatives'].values():
            self.assertTrue(group['legs'])
            self.assertTrue(all(0 < leg['receipt_ms'] <= T0 for leg in group['legs']))
            self.assertTrue(group['scenario_set_id'])


class CompactParity(Base):
    def test_first_crossing_and_terminal_are_identical_after_shift(self):
        rng = random.Random(44)
        paths = {str(i): [rng.uniform(-5, 5) for _ in range(120)] for i in range(29)}
        sparse = codec.unpack(codec.pack(paths, list(paths), 120), list(paths), 120)
        for shift in [0.0, -143.278419, .004, 1.e18]:
            raw = {k: [v+shift for v in p] for k, p in paths.items()}
            rebuilt = {k: [v+shift for v in p] for k, p in sparse.items()}
            self.assertEqual([v[-1] for v in raw.values()], [v[-1] for v in rebuilt.values()])
            for target, stop in [(2, -1), (0, 0), (7, -7), (2, 2)]:
                self.assertEqual(scenarios.policy_outcomes(raw, target+shift, stop+shift),
                                 scenarios.policy_outcomes(rebuilt, target+shift, stop+shift))
        with self.assertRaises(ValueError):
            codec.unpack(codec.pack(paths, list(paths), 120) + "invalid", list(paths), 120)

    def test_reject_nonfinite_path_values_and_malformed_seed(self):
        with self.assertRaisesRegex(ValueError, "nonfinite"):
            codec.pack({"s": [0.0, float("nan"), 2.0]}, ["s"], 3)
        admission_fixture.C2ActualAdmissionFills.setUpClass()
        compact = plans.compact_for_outbox(admission_fixture.C2ActualAdmissionFills.dec, 18_000)
        for seed in (None, 5, ""):
            malformed = copy.deepcopy(compact)
            basis = malformed["entry_provenance"]["economics_basis"]
            if seed is None:
                del basis["admission_seed_decision_id"]
            else:
                basis["admission_seed_decision_id"] = seed
            ticks = len(basis["path_model"]["tick_ms"])
            with self.assertRaisesRegex(plans.PlanError, "DECISION_COMPACT_PATHS_INVALID"):
                plans._decision_paths(malformed, basis, ticks)

    def test_rebased_admission_preserves_fee_gate_and_bootstrap(self):
        admission_fixture.C2ActualAdmissionFills.setUpClass()
        raw = admission_fixture.C2ActualAdmissionFills.dec
        compact = plans.compact_for_outbox(raw, 18_000)
        self.assertNotEqual(raw['decision_id'], compact['decision_id'])
        self.assertNotIn('scenario_tick_pnl_by_sid', compact['entry_provenance']['economics_basis'])
        plans.verify_decision(compact)
        for delta in [-20., 0., 500.]:
            quotes = admission_fixture.shifted(admission_fixture.quotes_at(raw, T0), delta)
            fills = {key: {"fill_px": q["ask"], "ask": q["ask"], "bid": q["bid"]}
                     for key, q in quotes.items()}
            budgets = dict(max_loss_budget_rupees=11_000.)
            kwargs = dict(now_ms=T0 + 1000, fee_fn=admission_fixture.FEE, open_worst_case_rupees=0.,
                          current_budgets=budgets)
            expected = plans.admission_economics(raw, fills, **kwargs)
            self.assertEqual(plans.admission_economics(compact, fills, **kwargs), expected)
            with self.assertRaisesRegex(plans.PlanError, "DECISION_PATH_ELAPSED"):
                plans.admission_economics(compact, fills, **dict(kwargs, now_ms=plans._policy_ticks(raw)[0]))
