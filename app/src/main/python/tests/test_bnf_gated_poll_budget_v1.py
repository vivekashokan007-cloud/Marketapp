"""A restore-GATED poll builds contract states to report the real inputs. That is real work, so it must obey the same cooperative budget as a normal
poll (Codex review 8 Dec 2026): bounded, an honest WAIT that keeps the restore reason first, no abandoned computation, and no effect on normal polling
or the phone's ability to manage and exit existing positions offline."""
import copy
import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import SYNTHETIC_BUDGETS, synthetic_artifact  # noqa: E402,F401
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_device_captures_v1 as device  # noqa: E402
import bnf_market_state_v1 as market  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402

SESSION = "2026-12-04"
NOW = None


def settings(**over):
    s = {"rate": 0.0, "rate_provenance": "SYNTHETIC_ZERO_RATE", "budgets": dict(SYNTHETIC_BUDGETS), "external_open_risk_rupees": 0.0,
         "allow_research_clock_forecast_artifacts": True}
    s.update(over)
    return s


class GatedPollBudget(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="gated_budget_")
        write_device_files(self.root)
        restore.record_failure(self.root, "NO_SESSION:APP_SIGN_IN_REQUIRED", 1)      # gated: an empty cache, the readback has not completed
        import bnf_cp2_testlib as t
        self.now = t.T0

    def test_a_gated_poll_with_slow_state_construction_stops_itself_and_stays_honest(self):
        real = market.build_state
        calls = []

        def slow(*a, **k):
            calls.append(1)
            time.sleep(0.25)                                    # each contract state is deliberately slow
            return real(*a, **k)
        market.build_state = slow
        try:
            threads_before = threading.active_count()
            t0 = time.monotonic()
            r = entry.poll(self.root, settings(work_budget_s=0.6), self.now)
            wall = time.monotonic() - t0
        finally:
            market.build_state = real
        self.assertLess(wall, 0.6 + 0.25 + 0.5, "bounded: stopped at the first check after the budget, not after every state")
        self.assertLess(len(calls), 6, "it did not build every state")
        card = r["card"]
        self.assertEqual(card["action"], "WAIT")
        self.assertEqual(card["binding_reason"]["code"], "REMOTE_RESTORE_NOT_COMPLETED:FAILED")     # the restore reason stays the BINDING one
        self.assertTrue(any(w.startswith("WORK_BUDGET_EXCEEDED") for w in card["why"]), card["why"])
        self.assertEqual(card["evaluation"]["status"], "SKIPPED_PENDING_RESTORE")
        self.assertEqual(card["evaluation"]["candidates_evaluated"], 0)
        self.assertIn("budget_exceeded", r["counts"])
        self.assertEqual(card["inputs"]["broker_captures"]["status"], "NOT_EVALUATED")          # captures exist; they were just not evaluated in time
        self.assertEqual(threading.active_count(), threads_before, "no abandoned background computation")
        self.assertEqual(r["counts"]["states_built"], 0, "nothing partial is reported as built")

    def test_a_very_large_capture_set_cannot_outrun_the_budget(self):
        cap = device.read_records(self.root, self.now)
        big = {"records": [], "skipped": dict(cap["skipped"]), "considered": cap["considered"]}
        for i in range(400):                                  # 400 copies of every capture, each with its own identity
            for rec in cap["records"]:
                c = copy.deepcopy(rec)
                c["meta"]["capture_id"] = "%s_%d" % (c["meta"]["capture_id"], i)
                big["records"].append(c)
        t0 = time.monotonic()
        r = entry.poll(self.root, settings(work_budget_s=0.5), self.now, cap=big)
        wall = time.monotonic() - t0
        self.assertEqual(r["card"]["action"], "WAIT")
        self.assertEqual(r["card"]["binding_reason"]["code"], "REMOTE_RESTORE_NOT_COMPLETED:FAILED")
        self.assertLess(wall, 0.5 + 3.0, "responsive: %.2fs for %d captures under a 0.5 s budget" % (wall, len(big["records"])))

    def test_the_gated_poll_without_pressure_still_reports_the_real_inputs(self):
        r = entry.poll(self.root, settings(), self.now)
        self.assertEqual(r["card"]["inputs"]["broker_captures"]["status"], "OK")
        self.assertNotIn("budget_exceeded", r["counts"])

    def test_normal_polling_is_unchanged_once_the_restore_completed(self):
        restore.apply_rows(self.root, [], 2)
        real = market.build_state
        market.build_state = lambda *a, **k: (time.sleep(0.2), real(*a, **k))[1]
        try:
            r = entry.poll(self.root, settings(work_budget_s=0.5), self.now)
        finally:
            market.build_state = real
        self.assertIn("budget_exceeded", r["counts"])                                   # the ordinary path obeys the same budget
        self.assertTrue(any(w.startswith("WORK_BUDGET_EXCEEDED") for w in r["card"]["why"]))
        self.assertNotIn("remote_restore", [m["input"] for m in r["card"]["missing_inputs"]])        # and is no longer gated


if __name__ == "__main__":
    unittest.main()
