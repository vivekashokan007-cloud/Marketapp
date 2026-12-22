"""Unit tests for Dec 22 review-branch fixes (observability, notification events, diagnostics, retired NF)."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_wait_diagnostics_v1 as wait_diag  # noqa: E402
import brain  # noqa: E402
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings  # noqa: E402


class TestWaitDiagnosticsNormalization(unittest.TestCase):
    def test_parameterized_refusal_prefixes_normalized_and_raw_preserved(self):
        sel = {
            "n_candidates": 4,
            "candidates": [
                {
                    "candidate_id": "c1",
                    "kind": "LONG_CE",
                    "horizon": "60m",
                    "eligible": False,
                    "policy_session_mean_rupees": None,
                    "lcb_rupees": None,
                    "n_independent_sessions": 10,
                    "refusals": ["FILL_EVIDENCE_MISSING:NSE_FO|1", "LCB_NOT_POSITIVE"],
                },
                {
                    "candidate_id": "c2",
                    "kind": "LONG_CE",
                    "horizon": "120m",
                    "eligible": False,
                    "policy_session_mean_rupees": None,
                    "lcb_rupees": None,
                    "n_independent_sessions": 10,
                    "refusals": ["FILL_EVIDENCE_MISSING:NSE_FO|2"],
                },
                {
                    "candidate_id": "c3",
                    "kind": "LONG_PE",
                    "horizon": "60m",
                    "eligible": False,
                    "policy_session_mean_rupees": 10.0,
                    "lcb_rupees": -5.0,
                    "n_independent_sessions": 10,
                    "refusals": ["UNCERTAINTY_UNAVAILABLE:LOW_SESSIONS"],
                },
                {
                    "candidate_id": "c4",
                    "kind": "LONG_PE",
                    "horizon": "120m",
                    "eligible": False,
                    "policy_session_mean_rupees": -2.0,
                    "lcb_rupees": -8.0,
                    "n_independent_sessions": 10,
                    "refusals": ["NOT_EVALUABLE:NO_QUOTES", "EXPIRY_NOT_ELIGIBLE:SAME_DAY"],
                },
            ],
        }
        out = wait_diag.summarize(sel)
        self.assertEqual(out["status"], "COMPLETE")
        self.assertEqual(out["refusal_counts_overlap"]["FILL_EVIDENCE_MISSING"], 2)
        self.assertEqual(out["refusal_counts_overlap"]["UNCERTAINTY_UNAVAILABLE"], 1)
        self.assertEqual(out["refusal_counts_overlap"]["NOT_EVALUABLE"], 1)
        self.assertEqual(out["refusal_counts_overlap"]["EXPIRY_NOT_ELIGIBLE"], 1)
        self.assertEqual(out["exclusive_refusal_counts"]["FILL_EVIDENCE_MISSING"], 1)
        self.assertEqual(out["exclusive_refusal_counts"]["UNCERTAINTY_UNAVAILABLE"], 1)
        self.assertEqual(out["raw_refusal_counts_overlap"]["FILL_EVIDENCE_MISSING:NSE_FO|1"], 1)
        self.assertEqual(out["raw_refusal_counts_overlap"]["FILL_EVIDENCE_MISSING:NSE_FO|2"], 1)
        # Example keeps raw refusal detail
        self.assertIn("UNCERTAINTY_UNAVAILABLE:LOW_SESSIONS", out["closest_lower_bound_examples"]["POSITIVE_RETURN_ABSORBED_BY_UNCERTAINTY"]["refusals"])


class TestReasonTextAndMarginCoverageStatus(unittest.TestCase):
    def test_reason_text_includes_stale_margin_and_clear_wait_wording(self):
        self.assertIn("MARGIN_EVIDENCE_STALE_OR_NONCAUSAL", entry.REASON_TEXT)
        self.assertIn("stale or not causal", entry._reason_text("MARGIN_EVIDENCE_STALE_OR_NONCAUSAL").lower())
        self.assertNotEqual(
            entry._reason_text("MARGIN_EVIDENCE_MISSING"),
            entry._reason_text("MARGIN_EVIDENCE_STALE_OR_NONCAUSAL"),
        )
        self.assertEqual(
            entry._reason_text("LCB_NOT_POSITIVE"),
            "The lower confidence bound after costs is not positive.",
        )
        self.assertEqual(
            entry._reason_text("TARGET_STOP_UNSUPPORTED"),
            "The forecast does not support this stop and target.",
        )

    def test_spread_margin_coverage_status_truthful(self):
        self.assertEqual(entry._spread_margin_coverage_status(True, 4, 2, 10), "NOT_EVALUATED")
        self.assertEqual(entry._spread_margin_coverage_status(False, 0, 0, 0), "NOT_EVALUATED")
        self.assertEqual(entry._spread_margin_coverage_status(False, 0, 4, 10), "EMPTY_CACHE")
        self.assertEqual(entry._spread_margin_coverage_status(False, 0, 0, 10), "EMPTY_CACHE")
        self.assertEqual(entry._spread_margin_coverage_status(False, 10, 0, 10), "COMPLETE_CACHE")
        self.assertEqual(entry._spread_margin_coverage_status(False, 4, 4, 10), "PARTIAL_CACHE")


class TestRefusalDetailAndEvents(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dec22_fix_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_refusal_detail_enriches_observational_fields_without_changing_verdict(self):
        dec = {
            "decision_id": "bnfd1_" + "a" * 24,
            "entry_provenance": {
                "crosses_close": False,
                "legs": [
                    {
                        "instrument_key": "NSE_FO|101",
                        "bid": 100.0,
                        "ask": 102.0,
                        "bid_qty": 30,
                        "ask_qty": 45,
                        "snapshot_ts": "2026-12-22T09:55:00+05:30",
                        "snapshot_receipt_ms": 1000,
                        "capture_id": "cap_orig_1",
                    }
                ],
                "economics_basis": {
                    "units": 30,
                    "entry_fee_rupees": 25.0,
                },
            },
            "exit_contract": {"units": 30},
        }
        fills = {
            "NSE_FO|101": {
                "bid": 105.0,
                "ask": 107.0,
                "bid_qty": 60,
                "ask_qty": 60,
                "snapshot_ts": "2026-12-22T09:55:21+05:30",
                "snapshot_receipt_ms": 21000,
                "capture_id": "cap_fresh_1",
            }
        }
        eco = {
            "legs": [
                {
                    "instrument_key": "NSE_FO|101",
                    "side": "LONG",
                    "decision_entry_px": 102.0,
                    "entry_px": 107.0,
                }
            ],
            "entry_fee_rupees": 26.5,
            "lcb_rupees": -42.0,
            "policy_session_mean_rupees": 12.0,
            "se_session_rupees": 18.0,
            "t_crit": 3.0,
            "policy_window": {"unconditioned_elapsed_ms": 736},
            "bootstrap": {"status": "OK", "lcb_rupees": -55.0},
        }
        detail = plans._refusal_detail(dec, fills, eco, ["LCB_NOT_POSITIVE"], 21100)
        # Must be cleanly JSON serializable
        encoded = json.loads(json.dumps(detail))
        self.assertEqual(encoded["refusal_codes"], ["LCB_NOT_POSITIVE"])
        self.assertEqual(encoded["recalculated_lcb_rupees"], -42.0)
        self.assertEqual(encoded["recheck_mean_rupees"], 12.0)
        self.assertEqual(encoded["recheck_se_session_rupees"], 18.0)
        self.assertEqual(encoded["original_entry_fee_rupees"], 25.0)
        self.assertEqual(encoded["fresh_entry_fee_rupees"], 26.5)
        self.assertEqual(encoded["delta_pts"], -5.0)
        self.assertEqual(encoded["extra_entry_cost_rupees"], 150.0)
        self.assertAlmostEqual(encoded["shift_rupees"], -151.5)
        self.assertEqual(encoded["t_crit"], 3.0)
        self.assertEqual(encoded["overnight_mult"], 1.0)
        self.assertEqual(encoded["policy_window"], {"unconditioned_elapsed_ms": 736})
        self.assertEqual(encoded["bootstrap"], {"status": "OK", "lcb_rupees": -55.0})
        self.assertIsNone(encoded["original_lcb_rupees"])
        leg = encoded["legs"][0]
        self.assertEqual(leg["original_ask"], 102.0)
        self.assertEqual(leg["original_capture_id"], "cap_orig_1")
        self.assertEqual(leg["fresh_ask"], 107.0)
        self.assertEqual(leg["fresh_capture_id"], "cap_fresh_1")

    def test_refusal_detail_handles_missing_optional_fields(self):
        detail = plans._refusal_detail({}, {}, {"legs": [{"instrument_key": "K", "side": "LONG", "decision_entry_px": 1.0, "entry_px": 2.0}]}, ["LCB_NOT_POSITIVE"], 123)
        self.assertIsNone(detail["legs"][0]["original_bid"])
        self.assertIsNone(detail["legs"][0]["fresh_bid"])
        self.assertIsNone(detail["bootstrap"])
        self.assertIsNone(detail["shift_rupees"])
        self.assertIsNone(detail["original_entry_fee_rupees"])

    def test_admit_process_and_request_emit_refused_event_without_replay_duplication(self):
        cfg = settings(auto_admit_paper_entries=False)
        cyc = json.loads(entry.cycle_json(self.root, json.dumps(cfg), T0))
        self.assertEqual(cyc["card"]["action"], "ENTER")
        did = cyc["decision_id"]
        sig = cyc["card"]["legs_signature"]

        # Register pending request first (no attempt), then process past deadline -> EXPIRED_STALE
        reg = json.loads(entry.admit_register_json(self.root, json.dumps({"decision_id": did, "legs_signature": sig}), T0 + 1000))
        self.assertEqual(reg["request"]["status"], "PENDING")
        proc = json.loads(entry.admit_process_json(self.root, json.dumps(cfg), did, T0 + 360_001))
        self.assertEqual(proc["request"]["status"], "EXPIRED_STALE")
        self.assertEqual(proc["events"], [f"admit_request:{did}:EXPIRED_STALE"])

        # Replaying admit_process_json must NOT duplicate the terminal event
        replay = json.loads(entry.admit_process_json(self.root, json.dumps(cfg), did, T0 + 361_000))
        self.assertEqual(replay["events"], [])
        self.assertEqual(replay["changed"], 0)

        # Fresh malformed/unknown decision tap via admit_request_json emits once and not on replay
        bad_id = "bnfd1_" + "f" * 24
        tap1 = json.loads(entry.admit_request_json(self.root, json.dumps(cfg), json.dumps({"decision_id": bad_id, "legs_signature": sig}), T0 + 2000))
        self.assertEqual(tap1["request"]["status"], "REJECTED_UNKNOWN_DECISION")
        self.assertEqual(tap1["events"], [f"admit_request:{bad_id}:REJECTED_UNKNOWN_DECISION"])
        tap2 = json.loads(entry.admit_request_json(self.root, json.dumps(cfg), json.dumps({"decision_id": bad_id, "legs_signature": sig}), T0 + 3000))
        self.assertEqual(tap2["events"], [])


class TestBrainRetiredNfNoise(unittest.TestCase):
    def test_market_update_omits_nf_na_when_retired(self):
        ctx = {
            "mins_since_open": 30,
            "now_ms": 10_000_000,
            "last_routine_dispatch_ms": 0,
            "live": {"bnfSpot": 62500, "nfSpot": None, "vix": 13.5},
            "nfChain": {"data": [], "retired": True},
        }
        alerts = brain.evaluate_alerts([], [], {}, ctx)
        routine = [a for a in alerts if a.get("category") == "ROUTINE"]
        self.assertEqual(len(routine), 1)
        self.assertEqual(routine[0]["body"], "BNF 62500 | VIX 13.5")
        self.assertNotIn("NF N/A", routine[0]["body"])

        # Non-retired context keeps NF
        ctx_active = {
            "mins_since_open": 30,
            "now_ms": 10_000_000,
            "last_routine_dispatch_ms": 0,
            "live": {"bnfSpot": 62500, "nfSpot": 24000, "vix": 13.5},
            "nfChain": {},
        }
        alerts2 = brain.evaluate_alerts([], [], {}, ctx_active)
        routine2 = [a for a in alerts2 if a.get("category") == "ROUTINE"]
        self.assertIn("NF 24000", routine2[0]["body"])

    def test_replay_capture_warn_skips_retired_nf_and_honors_by_stage(self):
        buf = io.StringIO()
        ctx = {
            "nfChain": {"retired": True, "strikes": {}},
            "bnfChain": {"atm": 62500, "atmIv": 13.5, "strikes": {"62500": {"CE": {"bid": 1, "ask": 2, "ltp": 1.5, "iv": 13, "oi": 100}, "PE": {"bid": 1, "ask": 2, "ltp": 1.5, "iv": 13, "oi": 100}}}},
        }
        snap = {
            "snapshot_latest_poll": {"t": "09:30"},
            "snapshot_generated_candidates": [],
            "snapshot_generation_skip_reasons": [],
            "snapshot_rejected_candidate_stats": {"by_stage": {"ev_below_floor": 511}},
            "snapshot_rejected_candidates_full": [],
        }
        with redirect_stdout(buf):
            brain._audit_snapshot_replayability(snap, ctx)
        self.assertEqual(buf.getvalue(), "")

        # When neither skip_reasons nor by_stage explains 0 candidates, warn still fires
        snap_missing = dict(snap, snapshot_rejected_candidate_stats={"by_stage": {}})
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            brain._audit_snapshot_replayability(snap_missing, ctx)
        self.assertIn("generated_candidates empty without skip_reason", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
