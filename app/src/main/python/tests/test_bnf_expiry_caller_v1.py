"""Handoff 2026-12-07 checkpoint 1/2: the expiry decision through the ACTUAL deadline caller (bnf_paper_entry_v1.cycle_json ->
_manage_plan -> _settlement_context -> bnf_settlement_inputs_v1.build -> bnf_expiry_v1.decide), not an isolated unit.

LABELLED SYNTHETIC: the settlement-window artifact (`settlement_15m`), the constituent window captures, the monthly weights, the
option moves and the all-verified TEST rules. REAL: the Dec-4 broker captures re-timed to expiry day, the spot/constituent readers, the
plan store, the monitor, booking and outbox. Test rules are reachable only with BNF_ALLOW_TEST_RULES=1 in the process AND the settings
flag; the production-gating tests prove neither alone enables a hold."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bnf_cp2_testlib import T0, synthetic_artifact  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import bnf_settlement_fixture as sf  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from test_bnf_paper_cycle_v1 import EXPIRY, SESSION, artifacts, settings  # noqa: E402

PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def at(h, m, s=0):
    return ms.ist_to_ms(datetime(2026, 12, 29, h, m, s, tzinfo=ms.IST))


NOW, CLOSE, LATE = at(15, 15, 0), at(15, 30), at(16, 10)
TIGHT = [(0.0003 * ((i % 7) - 3) / 3.0, 0.0) for i in range(64)]                      # ~ +/-20 index points of terminal dispersion
STRADDLE = [(0.0008 * ((i % 7) - 3) / 3.0, 0.0) for i in range(64)]                   # wider: +/-50 points


class Caller(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.get("BNF_ALLOW_TEST_RULES")
        os.environ["BNF_ALLOW_TEST_RULES"] = "1"
        self.root = tempfile.mkdtemp(prefix="expcaller_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        r = json.loads(entry.cycle_json(self.root, json.dumps(settings()), T0))
        self.did = r["decision_id"]
        self.key = plans._read(entry.store_dir(self.root))["plans"][0]["admission"]["fills"][0]["instrument_key"]
        self.ec = plans._ec(plans.get_plan(entry.store_dir(self.root), self.did))
        self.strike = self.ec["legs"][0]["strike"]

    def tearDown(self):
        if self._env is None:
            os.environ.pop("BNF_ALLOW_TEST_RULES", None)
        else:
            os.environ["BNF_ALLOW_TEST_RULES"] = self._env
        shutil.rmtree(self.root, ignore_errors=True)

    # ------------------------------------------------------------------------------------------------------------- inputs
    def prep(self, spot, shift, now=NOW, *, index="ok", constituents=True, artifact=True, draws=TIGHT, weights=True):
        recs = shifted_quote_records(fixture_records(), T0, now, points_by_key={self.key: shift})
        for rec in recs:
            for sym, row in list(rec["body"]["data"].items()):
                if row.get("instrument_token") == ms.INDEX_KEY:
                    if index == "missing":
                        del rec["body"]["data"][sym]
                        continue
                    row["last_price"] = spot
                    if index == "stale":
                        row["timestamp"] = entry.market.ms_to_ist(now - 200_000).isoformat()
        write_device_files(self.root, recs)
        if constituents:
            write_device_files(self.root, sf.window_pair(at(15, 0), now))
        if weights:
            sf.write_weights(self.root)
        if artifact:
            art = synthetic_artifact(se, draws, horizon="settlement_15m", cutoff=at(14, 0), expiry=EXPIRY)
            entry.write_artifacts(self.root, "2026-12-29", {EXPIRY: {"settlement_15m": art}}, provenance="SYNTHETIC_TEST_ARTIFACTS")

    def cycle(self, now, **over):
        s = settings(test_rules_all_verified=True, **over)
        return json.loads(entry.cycle_json(self.root, json.dumps(s), now))

    def decision(self, out):
        return out["actions"][0].get("expiry_decision") or {}

    def status(self):
        return plans.plan_overview(entry.store_dir(self.root))[0]["status"]

    def ingest(self, value, published_ms, now):
        return json.loads(entry.ingest_settlement_value_json(self.root, json.dumps(
            {"expiry": EXPIRY, "value": value, "published_ms": published_ms, "source": "OWNER_ENTERED_FROM_NSE_PUBLICATION",
             "source_ref": "LABELLED_TEST_NSE_PUBLICATION"}), now))

    def closes(self):
        return [x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + self.did)

    # ------------------------------------------------------------------------------------------------------------ the hold
    def test_hold_to_settlement_through_the_deadline_caller_then_restart_and_exactly_once_booking(self):
        self.prep(66000.0, 320.0)                                         # deep ITM; the bid sits below intrinsic
        out = self.cycle(NOW)
        d = self.decision(out)
        self.assertEqual(d["action"], "HOLD_TO_SETTLEMENT", d)
        self.assertEqual(d["settlement_method_grade"], "APPROX_QUANTIFIED")             # never labelled exact
        self.assertGreater(d["hold_advantage_lcb_rupees"], 0)
        prov = d["settlement_provenance"]
        self.assertEqual(prov["spot"]["source"], "V3_INDEX_LAST_PRICE")
        self.assertLessEqual(prov["spot"]["age_ms"], 90_000)
        self.assertEqual(prov["window_source"], "POLL_CAPTURES_CONSTITUENT_AVERAGE_PRICE_X_VOLUME")
        self.assertGreaterEqual(prov["window"]["weight_coverage"], 0.95)
        self.assertEqual(prov["horizon"], "settlement_15m")
        self.assertLessEqual(abs(prov["alignment_error_ms"]), 20_000)
        self.assertEqual(sorted(prov["assumptions"]["volume_rate_multiples"]), [0.5, 1.0, 2.0])
        self.assertEqual(self.status(), "SETTLEMENT_PENDING")
        self.assertIn("settlement_hold:" + self.did, out["events"])
        # exit_intent says HOLD, never an "exit triggered" market exit
        self.assertEqual([x for x in outbox.pending(self.root)["rows"] if x["key"].startswith("exit_intent")][0]["body"]["resolution"], "HOLD_TO_SETTLEMENT")
        # delayed publication books nothing; then the official value books once
        self.assertEqual(self.cycle(CLOSE + 60_000)["actions"][0]["action"], "SETTLEMENT_PENDING")
        self.assertEqual(self.closes(), 0)
        self.assertTrue(self.ingest(66010.0, CLOSE + 300_000, LATE)["stored"])
        a = self.cycle(LATE + 1000)["actions"][0]
        self.assertEqual(a["action"], "SETTLED")
        self.assertEqual(a["close"]["costs_basis"], "COMPLETE")                       # decided and booked under the SAME (test) rules
        want = self.ec["units"] * (66010.0 - self.strike - self.ec["legs"][0]["entry_px"]) - self.ec["entry_fee_rupees"]
        self.assertAlmostEqual(a["close"]["net_rupees"], want - -(-0.0015 * (66010.0 - self.strike) * self.ec["units"] // 1), places=6)
        self.assertEqual(self.closes(), 1)
        # restart (fresh process, same files) and a later DIFFERENT value change nothing
        code = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; print(e.cycle_json(%r,%r,%d))"
                % (PY, self.root, json.dumps(settings(test_rules_all_verified=True)), LATE + 600_000))
        env = dict(os.environ, BNF_ALLOW_TEST_RULES="1")
        out2 = json.loads(subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True, env=env).stdout)
        self.assertEqual(out2["actions"], [])
        self.assertEqual(self.ingest(66500.0, CLOSE + 900_000, LATE + 700_000)["status"], "DISCREPANCY_RECORDED_ORIGINAL_KEPT")
        self.cycle(LATE + 800_000)
        self.assertEqual(self.closes(), 1)

    # ---------------------------------------------------------------------------------------------------- market exit cases
    def test_market_exit_when_closing_is_better(self):
        self.prep(65500.0, 100.0)                                         # intrinsic ~1200 (= entry); the bid is 1300
        d = self.decision(self.cycle(NOW))
        self.assertEqual(d["action"], "MARKET_EXIT", d)
        self.assertIn("CLOSE_BEATS_OR_EQUALS_HOLD_NET_OF_COSTS@k=1.0", d["reasons"])
        self.assertEqual(self.status(), "CLOSED")

    def test_otm_leg_loses_the_premium_so_the_market_exit_wins(self):
        self.prep(64000.0, -50.0)                                         # strike above spot: zero intrinsic at settlement
        d = self.decision(self.cycle(NOW))
        self.assertEqual(d["action"], "MARKET_EXIT", d)
        self.assertAlmostEqual(d["hold_net_rupees"], -self.ec["units"] * self.ec["legs"][0]["entry_px"] - self.ec["entry_fee_rupees"], places=6)
        self.assertEqual(d["settlement_costs"]["per_scenario_mean"], 0.0)

    def test_near_strike_settlement_distribution_does_not_clear_the_downside_policy(self):
        self.prep(self.strike + 5.0, -50.0, draws=STRADDLE)               # settlement scenarios straddle the long strike
        d = self.decision(self.cycle(NOW))
        self.assertEqual(d["action"], "MARKET_EXIT", d)
        self.assertTrue(any(r.startswith("HOLD_DOWNSIDE_EXCEEDS_STOP") for r in d["reasons"]), d["reasons"])

    # -------------------------------------------------------------------------------------- missing / stale / unsupported inputs
    def blocked(self, reason_prefix, **prep):
        self.prep(66000.0, 320.0, **prep)
        now = prep.pop("now", NOW)
        out = self.cycle(prep.get("now_override", NOW))
        d = self.decision(out)
        self.assertEqual(d["action"], "MARKET_EXIT", d)
        self.assertTrue(any(reason_prefix in r for r in d["reasons"]), d["reasons"])
        self.assertIsNone(d["hold_net_rupees"])                            # nothing valued, nothing invented
        return d

    def test_missing_spot_refuses_a_hold(self):
        self.blocked("SPOT_UNAVAILABLE", index="missing")

    def test_stale_spot_refuses_a_hold(self):
        self.blocked("STALE_SPOT", index="stale")

    def test_no_settlement_window_artifact_is_a_named_unsupported_horizon(self):
        self.blocked("NO_FORECAST_HORIZON_COVERS_SETTLEMENT_WINDOW:ARTIFACT_settlement_15m_UNAVAILABLE", artifact=False)

    def test_a_poll_not_aligned_to_a_fitted_duration_is_refused(self):
        self.prep(66000.0, 320.0, now=NOW + 30_000)                       # 15:15:30 -> 14m30s left: 30 s from any whole fitted duration
        d = self.decision(self.cycle(NOW + 30_000))
        self.assertTrue(any("NO_SETTLEMENT_WINDOW_HORIZON" in r for r in d["reasons"]), d["reasons"])

    def test_missing_constituent_window_information_refuses_a_hold(self):
        self.blocked("CONSTITUENT_COVERAGE_BELOW_95_PCT", constituents=False)

    def test_missing_weights_refuse_a_hold(self):
        self.blocked("WEIGHTS_UNAVAILABLE", weights=False)

    # ----------------------------------------------------------------------------------------- test overrides cannot enable prod
    def test_a_settings_flag_alone_cannot_enable_the_test_rules(self):
        del os.environ["BNF_ALLOW_TEST_RULES"]
        self.prep(66000.0, 320.0)
        d = self.decision(self.cycle(NOW))
        self.assertEqual(d["action"], "MARKET_EXIT")
        self.assertEqual(d["rules"], "PRODUCTION")
        self.assertTrue(d["reasons"][0].startswith("SETTLEMENT_HOLD_UNAVAILABLE:"))
        self.assertIn("official_final_settlement_value_source", d["unverified_items"])

    def test_the_process_opt_in_alone_cannot_enable_them_either(self):
        self.prep(66000.0, 320.0)
        out = json.loads(entry.cycle_json(self.root, json.dumps(settings()), NOW))      # no settings flag
        d = self.decision(out)
        self.assertEqual((d["action"], d["rules"]), ("MARKET_EXIT", "PRODUCTION"))

    def test_even_with_all_inputs_production_rules_never_book_costs_as_complete(self):
        self.assertEqual(entry.expiry.rules_for_label("LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY").label, "LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY")
        del os.environ["BNF_ALLOW_TEST_RULES"]
        self.assertEqual(entry.expiry.rules_for_label("LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY").label, "PRODUCTION")
        self.assertEqual(entry.expiry.rules_for_label("anything else").label, "PRODUCTION")


if __name__ == "__main__":
    unittest.main()
