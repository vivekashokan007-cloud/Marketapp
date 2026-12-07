"""Checkpoint B1: the app's poll entry point (device captures -> ONE decision), eligible case and explicit WAITs.

Inputs are the REAL Dec-4 14:05 broker captures re-wrapped in the on-device format, plus a labelled SYNTHETIC
forecast artifact, rate and owner budgets (none of which exist in the repo). Nothing here is a profitability claim:
it proves the wiring, the V3-only quote path and that every absent input is a named WAIT reason."""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import SYNTHETIC_BUDGETS, T0, synthetic_artifact  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_device_captures_v1 as device  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402

BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC skewed draws (as in the lifecycle suites)
SESSION = "2026-12-04"
EXPIRY = "2026-12-29"


def good_settings(**over):
    s = {"rate": 0.0, "rate_provenance": "SYNTHETIC_ZERO_RATE", "budgets": dict(SYNTHETIC_BUDGETS),
         "external_open_risk_rupees": 0.0, "allow_research_clock_forecast_artifacts": True}
    s.update(over)
    return s


class PollEntry(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="paper_entry_")
        write_device_files(self.root)
        import bnf_paper_restore_v1 as _restore
        _restore.apply_rows(self.root, [], 1)       # a phone that has completed its owner-scoped readback (the gate has its own tests)
        entry.write_artifacts(self.root, SESSION, {EXPIRY: {"60m": synthetic_artifact(se, BULL)}},
                              provenance="SYNTHETIC_TEST_ARTIFACT_NOT_A_FITTED_MODEL")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_poll(self, settings=None):
        return json.loads(entry.poll_json(self.root, json.dumps(settings if settings is not None else good_settings()), T0))

    def names(self, res):
        return {m["reason"] for m in res["missing_inputs"]}

    # ---- the controlled eligible decision --------------------------------------------------------------------
    def test_controlled_eligible_decision_from_device_captures(self):
        res = self.run_poll()
        self.assertEqual(res["decision"]["action"], "ENTER", res["card"].get("binding_refusal_counts"))
        card = res["card"]
        self.assertEqual(res["missing_inputs"], [])
        self.assertEqual(card["decision_id"], res["decision"]["decision_id"])        # one identity, card == decision
        self.assertEqual(card["authority"], "RESEARCH_ONLY")
        self.assertEqual(card["activation"], "NOT_ACTIVATED_OWNER_APPROVAL_REQUIRED")
        for k in ("legs", "target_rupees", "stop_rupees", "stop_px", "target_px", "initial_outlook_ist", "exit_by_ist"):
            self.assertIn(k, card)
        self.assertEqual(card["forecast_clock_authorization"],
                         "RESEARCH_CLOCK_FORECAST_PERMITTED_EXECUTION_STILL_REQUIRES_BROKER_SNAPSHOT_V3")
        self.assertGreater(res["counts"]["states_built"], 5)
        self.assertEqual(res["counts"]["captures_read"], 10)                       # 5 post-cutoff captures excluded

    def test_card_file_written_atomically_and_matches(self):
        res = self.run_poll()
        with open(entry.card_path(self.root)) as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["decision_id"], res["card"]["decision_id"])
        self.assertFalse(os.path.exists(entry.card_path(self.root) + ".tmp"))

    # ---- WAIT with the actual missing input ----------------------------------------------------------------
    def test_wait_when_forecast_artifact_absent(self):
        os.remove(entry.artifact_path(self.root, SESSION))
        res = self.run_poll()
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("ARTIFACT_FILE_MISSING:" + SESSION, self.names(res))
        # the card itself must say why (a WAIT with an empty reason list would be silent)
        self.assertIn("ARTIFACT_FILE_MISSING:" + SESSION, res["card"]["why"])
        self.assertTrue(any("FORECAST_ARTIFACT_UNAVAILABLE" in r for r in res["card"]["why"] +
                            [v for hs in res["card"]["horizon_refusals"].values() for v in hs.values()]))

    def test_wait_when_rate_absent(self):
        s = good_settings()
        del s["rate"]
        res = self.run_poll(s)
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("RATE_INPUT_MISSING", self.names(res))
        self.assertEqual(res["counts"]["states_built"], 0)
        self.assertGreater(res["counts"]["states_refused"].get("RATE_INPUT_MISSING", 0), 0)

    def test_wait_when_owner_budgets_unset(self):
        res = self.run_poll(good_settings(budgets=None))
        self.assertEqual(res["decision"]["action"], "WAIT")
        reasons = self.names(res)
        # The owner's per-trade rupee cap was removed (2026-12-07); only the loss budgets remain required.
        for key in ("max_loss_budget_rupees", "max_worst_case_loss_rupees", "portfolio_max_loss_rupees"):
            self.assertIn("LOSS_BUDGET_UNSET:" + key, reasons)
        self.assertNotIn("LOSS_BUDGET_UNSET:max_per_trade_capital_rupees", reasons)

    def test_wait_when_external_open_risk_not_stated(self):
        s = good_settings()
        del s["external_open_risk_rupees"]
        res = self.run_poll(s)
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("OPEN_RISK_INVALID", self.names(res))

    def test_wait_when_no_captures_at_all(self):
        shutil.rmtree(os.path.join(self.root, device.DIRECTORY))
        res = self.run_poll()
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("NO_USABLE_DEVICE_CAPTURES", self.names(res))
        self.assertEqual(res["counts"]["captures_skipped"], {"CAPTURE_DIRECTORY_MISSING": 1})

    def test_wait_when_no_fresh_v3_quotes(self):
        shutil.rmtree(os.path.join(self.root, device.DIRECTORY))
        write_device_files(self.root, only={"/instrument-master", "/v2/option/contract", "/v2/option/chain"})
        res = self.run_poll()
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("NO_FRESH_V3_QUOTES_IN_WINDOW", self.names(res))

    # ---- integrity: a tampered capture is skipped and counted, never used ---------------------------------
    def test_tampered_quote_body_is_skipped_not_used(self):
        d = os.path.join(self.root, device.DIRECTORY)
        victims = []
        for name in os.listdir(d):
            if name.endswith(".json"):
                with open(os.path.join(d, name)) as fh:
                    meta = json.load(fh)
                if meta["url"].find("/v3/market-quote/quotes") >= 0:
                    victims.append(meta["body_file"])
        import gzip
        for body_file in victims:
            with open(os.path.join(d, body_file), "wb") as fh:
                fh.write(gzip.compress(b'{"status":"success","data":{}}'))      # valid gzip, wrong hash
        res = self.run_poll()
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertGreaterEqual(res["counts"]["captures_skipped"].get("BODY_HASH_MISMATCH", 0), len(victims) - 5)
        self.assertEqual(res["counts"]["states_built"], 0)

    def test_malformed_settings_do_not_crash(self):
        res = json.loads(entry.poll_json(self.root, "{not json", T0))
        self.assertEqual(res["decision"]["action"], "WAIT")
        self.assertIn("RATE_INPUT_MISSING", self.names(res))


if __name__ == "__main__":
    unittest.main()
