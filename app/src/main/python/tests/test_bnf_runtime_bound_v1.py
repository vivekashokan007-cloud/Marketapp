"""AUD-CP1 (1C): the optimised pricing path is bit-identical to the reference arithmetic, caches are poll-scoped and
keyed completely, memory is bounded, and the poll bounds its OWN work (no computation outlives the poll)."""
import json
import math
import os
import random
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_budget as budget  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import ev_v12_fees as fees  # noqa: E402
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings  # noqa: E402

BUNDLE = os.path.join(HERE, "fixtures", "bnf_artifact_bundle", "bundle_20261204_real_fit.json")


def _read(path):
    with open(path) as fh:
        return fh.read()


class Exactness(unittest.TestCase):
    def test_prevalidated_black76_is_bit_identical(self):
        rng = random.Random(7)
        for _ in range(20000):
            f, k = rng.uniform(1000, 90000), rng.uniform(1000, 90000)
            t, vol, df = rng.uniform(1e-5, 2.0), rng.uniform(0.01, 3.0), rng.uniform(0.9, 1.0)
            cp = rng.choice(("CE", "PE"))
            self.assertEqual(fc.black76(f, k, t, vol, cp, df), fc.black76_prevalidated(f, k, t, vol, cp, df))

    def test_invalid_inputs_still_refused_in_the_fast_path(self):
        for f, vol in ((0.0, 0.2), (-1.0, 0.2), (math.inf, 0.2), (math.nan, 0.2), (100.0, 0.0), (100.0, math.nan)):
            with self.assertRaises(fc.EvidenceError):
                fc.black76_prevalidated(f, 100.0, 0.1, vol, "CE", 0.99)
        with self.assertRaises(fc.EvidenceError):
            fc.validate_black76_grid(100.0, [0.1, 0.0], [0.99], "CE")           # a non-positive tau anywhere in the grid
        with self.assertRaises(fc.EvidenceError):
            fc.validate_black76_grid(100.0, [0.1], [1.2], "CE")                 # discount factor above 1

    def test_prepared_fee_is_bit_identical_across_rate_regimes(self):
        rng = random.Random(11)
        for date in ("2026-02-10", "2026-03-15", "2026-04-02", "2026-12-04"):
            for orders in (1, 2):
                f = fees.one_side_fee.prepare(orders, 30, date)
                for _ in range(3000):
                    sell, buy = rng.uniform(0, 3000) * rng.choice((0, 1)), rng.uniform(0, 3000) * rng.choice((0, 1))
                    self.assertEqual(f(sell, buy), fees.one_side_fee(sell, buy, orders, 30, date))
        f = fees.one_side_fee.prepare(1, 30, "2026-12-04")
        with self.assertRaises(fees.FeeUnavailable):
            f(-1.0, 0.0)                                                         # invalid input refused as before
        with self.assertRaises(fees.FeeUnavailable):
            fees.one_side_fee.prepare(1, 30, "2027-01-05")                       # outside the reviewed rate table


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="runtime_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    @staticmethod
    def digest(res):
        return json.dumps({"d": res["decision"], "p": res["premium_projections"], "c": res["candidates"]},
                          sort_keys=True, default=str)

    def test_optimised_poll_equals_the_reference_arithmetic_end_to_end(self):
        s = settings(strikes_each_side=4)
        fast = self.digest(entry.poll(self.root, s, T0))
        orig_prevalidated, orig_prepare = fc.black76_prevalidated, fees.one_side_fee.prepare
        orig_cache = se.pricing_cache
        try:
            fc.black76_prevalidated = lambda f, k, t, vol, cp, df: fc.black76(f, k, t, vol, cp, df)   # validated every call
            del fees.one_side_fee.prepare                                                              # per-call fee function
            from contextlib import nullcontext
            se.pricing_cache = lambda: nullcontext({"stats": {}})                                      # no caching at all
            entry.scenarios.pricing_cache = se.pricing_cache
            ref = self.digest(entry.poll(self.root, s, T0))
        finally:
            fc.black76_prevalidated, fees.one_side_fee.prepare = orig_prevalidated, orig_prepare
            se.pricing_cache = entry.scenarios.pricing_cache = orig_cache
        self.assertEqual(fast, ref)

    def test_cache_is_poll_scoped_and_shares_legs_across_structures(self):
        self.assertIsNone(se._cache())                                                                # nothing outside a poll
        r = entry.poll(self.root, settings(strikes_each_side=4), T0)
        self.assertIsNone(se._cache())                                                                # released after the poll
        st = r["counts"]["pricing_cache"]
        self.assertGreater(st["grid_hits"], st["grid_miss"])                                          # legs reused across structures
        self.assertGreater(st["paths_hits"], 0)

    def test_refused_candidates_do_not_retain_tick_matrices(self):
        import bnf_projection_v1 as projection
        seen = []
        orig = projection.selector.select

        def spy(*a, **k):
            out = orig(*a, **k)
            seen.extend(out["candidates"])
            return out
        projection.selector.select = spy
        try:
            entry.poll(self.root, settings(strikes_each_side=4), T0)
        finally:
            projection.selector.select = orig
        refused = [c for c in seen if c.get("economics") and not c["eligible"]]
        eligible = [c for c in seen if c.get("eligible")]
        self.assertTrue(refused and eligible)
        self.assertTrue(all("tick_pnl_by_sid" not in c["economics"] for c in refused))
        self.assertTrue(all("tick_pnl_by_sid" in c["economics"] for c in eligible))                   # finalists keep full resolution


class Bounded(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="budget_")
        write_device_files(self.root)
        entry.install_artifact_bundle_json(self.root, _read(BUNDLE), T0)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_exhausted_budget_returns_a_stated_wait_quickly_and_leaves_nothing_running(self):
        t = time.monotonic()
        r = entry.poll(self.root, settings(strikes_each_side=8, work_budget_s=0.2), T0)
        elapsed = time.monotonic() - t
        self.assertLess(elapsed, 8.0)                                                                 # stopped itself, did not run to completion
        self.assertEqual(r["card"]["action"], "WAIT")
        self.assertTrue(r["card"]["binding_reason"]["code"].startswith("WORK_BUDGET_EXCEEDED"))
        self.assertIn("budget_exceeded", r["counts"])
        self.assertIsNone(se._cache())
        self.assertIsNone(getattr(budget._LOCAL, "state", None))                                     # budget released
        again = entry.poll(self.root, settings(strikes_each_side=4), T0)                             # the next poll is unaffected
        self.assertNotIn("budget_exceeded", again["counts"])

    def test_largest_supported_workload_fits_the_budget(self):
        t = time.monotonic()
        r = entry.poll(self.root, settings(strikes_each_side=entry.STRIKES_MAX), T0)
        self.assertLess(time.monotonic() - t, entry.DEFAULT_WORK_BUDGET_S)
        self.assertNotIn("budget_exceeded", r["counts"])


if __name__ == "__main__":
    unittest.main()
