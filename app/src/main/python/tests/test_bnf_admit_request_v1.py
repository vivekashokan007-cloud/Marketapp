"""Checkpoint N1: the Trade-card tap admits EXACTLY the decision and legs the owner was shown, once, durably.

Real Dec-4 broker captures through the app's own reader; forecast artifacts and risk settings are labelled SYNTHETIC
test inputs (see bnf_cp2_testlib / test_bnf_paper_cycle_v1). Each scenario drives the same public entry points the
phone uses: cycle_json (poll) and admit_request_json (tap)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from bnf_cp2_testlib import T0, synthetic_artifact  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_admit_request_v1 as admit_req  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_device_captures_v1 as device  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from test_bnf_paper_cycle_v1 import EXPIRY, OVERNIGHT_SHARE, SESSION, artifacts, settings  # noqa: E402

PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BEAR = [(-0.010, 0.004)] * 52 + [(0.002, -0.002)] * 12                 # SYNTHETIC bearish draws
OFF = dict(auto_admit_paper_entries=False)


def bear_artifacts():
    return {EXPIRY: {"60m": synthetic_artifact(se, BEAR, horizon="60m"),
                     **{h: synthetic_artifact(se, BEAR, horizon=h, overnight_variance_share=OVERNIGHT_SHARE)
                        for h in ("sessions_1", "sessions_2")}}}


class Tap(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="admit_req_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cycle(self, now, **over):
        return json.loads(entry.cycle_json(self.root, json.dumps(settings(**dict(OFF, **over))), now))

    def tap(self, decision_id, sig, now, **over):
        out = json.loads(entry.admit_request_json(
            self.root, json.dumps(settings(**dict(OFF, **over))),
            json.dumps({"decision_id": decision_id, "legs_signature": sig}), now))
        return out["request"], out

    def overview(self):
        return plans.plan_overview(entry.store_dir(self.root))

    def card(self):
        with open(entry.card_path(self.root)) as fh:
            return json.load(fh)

    def drop_quotes(self):
        shutil.rmtree(os.path.join(self.root, device.DIRECTORY))

    # ---------------------------------------------------------------------------------------------------------
    def test_card_is_actionable_and_names_the_exact_trade(self):
        r = self.cycle(T0)
        c = r["card"]
        self.assertEqual(c["action"], "ENTER")
        self.assertRegex(c["legs_signature"], r"^bnfls1_[0-9a-f]{16}$")
        leg = c["legs_detail"][0]
        self.assertEqual((leg["side"], leg["entry_basis"]), ("LONG", "ASK"))
        self.assertGreater(leg["executable_entry_px"], 0)
        self.assertLess(leg["exit_p10_px"], leg["exit_p90_px"] + 1e-9)
        p = c["projection"]
        for k in ("mean", "p10", "p50", "p90", "prob_positive"):                 # terminal values, labelled held-to-horizon
            self.assertIsNotNone(p["held_to_horizon"][k], k)
        for k in ("mean_rupees", "p10_rupees", "lcb_rupees", "prob_target_first"):   # the managed policy, with its own bound
            self.assertIsNotNone(p["managed_policy"][k], k)
        self.assertEqual(p["supported_until_ist"], c["initial_outlook_ist"])
        self.assertGreater(p["entry_fee_rupees"], 0)
        self.assertLess(p["stop_rupees"], 0)
        self.assertGreater(p["target_rupees"], 0)
        self.assertGreater(c["admit_valid_until_ms"], T0)
        self.assertEqual(c["inputs"]["forecast_artifacts"]["status"], "OK")

    def test_wait_names_its_binding_reason(self):
        shutil.rmtree(os.path.join(self.root, entry.ARTIFACT_DIR))
        c = self.cycle(T0)["card"]
        self.assertEqual(c["action"], "WAIT")
        self.assertTrue(c["binding_reason"]["code"].startswith("ARTIFACT_FILE_MISSING"))
        self.assertEqual(c["inputs"]["forecast_artifacts"]["status"], "MISSING")

    def test_tap_admits_exactly_the_shown_decision_and_is_consumed_once(self):
        r = self.cycle(T0)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        req, out = self.tap(did, sig, T0 + 1000)
        self.assertEqual(req["status"], "ADMITTED")
        self.assertEqual([p["plan_id"] for p in self.overview()], [did])
        self.assertEqual(out["events"], ["admission_requested:" + did, "admission:" + did])      # requested, then (server stand-in) opened
        again, out2 = self.tap(did, sig, T0 + 2000)                                # double tap / retry
        self.assertTrue(again["replayed"])
        self.assertEqual(out2["events"], [])
        self.assertEqual(len(self.overview()), 1)
        rows = [x["key"] for x in outbox.pending(self.root)["rows"]]
        self.assertEqual(rows.count("admission__" + did), 1)
        self.assertEqual(self.card()["state"], "HOLD")

    def test_tap_for_other_legs_or_unknown_decision_is_rejected_and_opens_nothing(self):
        r = self.cycle(T0)
        bad, _ = self.tap(r["decision_id"], "bnfls1_" + "0" * 16, T0 + 1000)
        self.assertEqual(bad["status"], "REJECTED_LEGS_MISMATCH")
        unk, _ = self.tap("bnfd1_" + "a" * 24, r["card"]["legs_signature"], T0 + 1000)
        self.assertEqual(unk["status"], "REJECTED_UNKNOWN_DECISION")
        mal, _ = self.tap("../../etc/passwd", "x", T0 + 1000)
        self.assertEqual(mal["status"], "REJECTED_MALFORMED_REQUEST")
        self.assertEqual(self.overview(), [])
        ok, _ = self.tap(r["decision_id"], r["card"]["legs_signature"], T0 + 1000)  # a rejected tap does not poison the id
        self.assertEqual(ok["status"], "REJECTED_LEGS_MISMATCH")                     # ...it is consumed: one request per decision

    def test_tap_survives_restart_in_a_fresh_process(self):
        r = self.cycle(T0)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        code = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; "
                "print(e.admit_request_json(%r, %r, %r, %d))")
        req = json.dumps({"decision_id": did, "legs_signature": sig})
        for now in (T0 + 1000, T0 + 2000):                                           # two separate processes
            out = subprocess.run([sys.executable, "-I", "-c", code % (PY, self.root, json.dumps(settings(**OFF)), req, now)],
                                 capture_output=True, text=True, check=True).stdout
            last = json.loads(out)
        self.assertTrue(last["request"]["replayed"])
        # no server answered in these processes: the tap is a durable PENDING REQUEST, not an admission, and nothing is a managed position yet
        self.assertEqual((last["request"]["status"], last["request"]["reason"]), ("PENDING", "AWAITING_SERVER_ADMISSION"))
        self.assertEqual([p["status"] for p in self.overview()], ["ADMISSION_PENDING"])
        # the server accepts that operation (a third process): ONE transition to OPEN; the tap's ledger entry follows on the next tick
        code2 = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; "
                 "print(e.apply_admission_result_json(%r, %r, %r, %d))")
        out2 = json.loads(subprocess.run([sys.executable, "-I", "-c", code2 % (PY, self.root, did, json.dumps({"status": "ADMITTED"}), T0 + 3000)],
                                         capture_output=True, text=True, check=True).stdout)
        self.assertEqual((out2["action"], out2["state"], out2["events"]), ("ACK", "CONFIRMED", ["admission:" + did]))
        self.assertEqual([p["status"] for p in self.overview()], ["OPEN"])
        code3 = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; print(e.admit_process_json(%r, %r, %r, %d))")
        out3 = json.loads(subprocess.run([sys.executable, "-I", "-c", code3 % (PY, self.root, json.dumps(settings(**OFF)), did, T0 + 4000)],
                                         capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out3["request"]["status"], "ADMITTED")
        self.assertEqual(len(self.overview()), 1)

    # ------------------------------------------------------------ call, then a poll recommending a spread
    def _spread_result(self, original):
        """A poll whose authority genuinely recommends a hedged vertical: the real selector output under a bearish
        forecast, margin evidence supplied, chosen = the best eligible BEAR_PUT row."""
        def project(*a, **kw):
            res = original(*a, **kw)
            sel = res["selection"]
            spread = next(c for c in sel["candidates"] if c["eligible"] and c["kind"] == "BEAR_PUT")
            sel2 = dict(sel, action="ENTER", chosen=spread)
            res["decision"] = plans.build_decision(sel2, cutoff_ms=kw["cutoff_ms"], session_date=SESSION,
                                                   input_provenance={"test": "SPREAD_RECOMMENDATION"})
            return res
        return project

    def test_call_pending_then_spread_poll_opens_neither(self):
        r = self.cycle(T0)                                                           # card recommends a LONG CE
        self.assertEqual(r["card"]["structure"], "LONG_CE")
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        self.drop_quotes()                                                           # broker quotes unavailable at the tap
        req, _ = self.tap(did, sig, T0 + 30_000)
        self.assertEqual(req["status"], "PENDING")
        self.assertIn("ADMISSION_EVIDENCE_INVALID", req["reason"])
        self.assertEqual(self.overview(), [])
        # the next poll: quotes are back, the forecast turned bearish and the authority now picks a spread
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        original = entry.projection.project
        entry.projection.project = self._spread_result(original)
        try:
            r2 = self.cycle(T0 + 60_000, margin_evidence={
                "BEAR_PUT_2026-12-29_64500_W400": {"required_margin_rupees": 20000.0, "includes_debit": False,
                                                   "as_of_ms": T0 + 60_000}})
        finally:
            entry.projection.project = original
        self.assertEqual(r2["card"]["structure"], "BEAR_PUT")
        led = admit_req.get(self.root, did)
        self.assertEqual(led["status"], "EXPIRED_TRADE_CHANGED")
        self.assertEqual(self.overview(), [])                                        # neither the call nor the spread
        self.assertEqual(r2["card"]["last_request"]["status"], "EXPIRED_TRADE_CHANGED")
        self.assertNotEqual(r2["card"]["legs_signature"], sig)

    def test_call_admitted_then_spread_poll_adds_nothing(self):
        r = self.cycle(T0)
        req, _ = self.tap(r["decision_id"], r["card"]["legs_signature"], T0 + 1000)
        self.assertEqual(req["status"], "ADMITTED")
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        original = entry.projection.project
        entry.projection.project = self._spread_result(original)
        ev = {"BEAR_PUT_2026-12-29_64500_W400": {"required_margin_rupees": 20000.0, "includes_debit": False,
                                                "as_of_ms": T0 + 60_000}}
        try:
            # even with the owner's auto-admit ON, the one-position limit keeps the spread out
            r2 = self.cycle(T0 + 60_000, auto_admit_paper_entries=True, margin_evidence=ev)
        finally:
            entry.projection.project = original
        self.assertEqual(r2["card"]["structure"], "BEAR_PUT")
        self.assertEqual(r2["card"]["admission"]["reason"], "MAX_OPEN_POSITIONS:1")
        self.assertEqual([p["plan_id"] for p in self.overview()], [r["decision_id"]])   # only the tapped call

    def test_pending_tap_retried_on_same_legs_admits_exactly_once(self):
        r = self.cycle(T0)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        self.drop_quotes()
        self.assertEqual(self.tap(did, sig, T0 + 30_000)[0]["status"], "PENDING")
        write_device_files(self.root)                                                # quotes return
        r2 = self.cycle(T0 + 60_000)                                                 # same legs still recommended
        self.assertEqual(r2["card"]["legs_signature"], sig)
        self.assertEqual(admit_req.get(self.root, did)["status"], "ADMITTED")
        self.assertEqual([p["plan_id"] for p in self.overview()], [did])             # the TAPPED decision, not the new one
        self.assertIn("admission:" + did, r2["events"])
        r3 = self.cycle(T0 + 120_000)                                                # more polls: no second admission
        self.assertEqual(len(self.overview()), 1)
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("admission__" + did), 1)

    def test_pending_tap_expires_when_decision_no_longer_admissible(self):
        r = self.cycle(T0)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        self.drop_quotes()
        self.assertEqual(self.tap(did, sig, T0 + 30_000)[0]["status"], "PENDING")
        late = T0 + 400_000                                                          # past the decision's first tick
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, late))
        changed = admit_req.process_pending(                                         # what each poll does when the legs match
            self.root, late, load_decision=lambda d: entry.load_decision(self.root, d), current_signature=sig,
            admit_fn=lambda dec, now: entry._admit_decision(
                self.root, settings(**OFF), dec, entry._quotes_source(device.read_records(self.root, now)), now,
                entry.ev_v12_calendar.DEFAULT_CALENDAR, []))
        self.assertEqual(changed[0]["status"], "EXPIRED_STALE")
        self.assertIn("DECISION", changed[0]["reason"])
        self.assertEqual(self.overview(), [])

    def test_tap_cannot_be_used_after_the_card_moved_to_other_legs(self):
        r = self.cycle(T0)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        self.cycle(T0 + 60_000)                                                      # card now shows another trade
        self.assertNotEqual(self.card()["legs_signature"], sig)
        req, _ = self.tap(did, sig, T0 + 90_000)                                     # stale button press on the old card
        self.assertEqual(req["status"], "EXPIRED_TRADE_CHANGED")
        self.assertEqual(self.overview(), [])

    # ------------------------------------------------------------------------ hedged structure: margin refresh
    def test_hedged_admission_requires_and_uses_a_fresh_margin(self):
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        original = entry.projection.project
        entry.projection.project = self._spread_result(original)
        cid = "BEAR_PUT_2026-12-29_64500_W400"
        try:
            old = {cid: {"required_margin_rupees": 20000.0, "includes_debit": False, "as_of_ms": T0}}
            r = self.cycle(T0, margin_evidence=old)
            self.assertEqual(r["card"]["structure"], "BEAR_PUT")
            did, sig = r["decision_id"], r["card"]["legs_signature"]
            target = json.loads(entry.margin_target_for_decision_json(self.root, did))
            self.assertEqual((target["candidate_id"], len(target["legs"])), (cid, 2))
            write_device_files(self.root, shifted_quote_records(fixture_records(), T0, T0 + 200_000))
            req, _ = self.tap(did, sig, T0 + 200_000, margin_evidence=old)           # 200 s: decision fresh, margin 200 s old
            self.assertEqual(req["status"], "ADMITTED")
        finally:
            entry.projection.project = original
        self.assertEqual(len(self.overview()), 1)

    def test_hedged_admission_with_stale_margin_stays_pending_until_refreshed(self):
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        original = entry.projection.project
        entry.projection.project = self._spread_result(original)
        cid = "BEAR_PUT_2026-12-29_64500_W400"
        try:
            old = {cid: {"required_margin_rupees": 20000.0, "includes_debit": False, "as_of_ms": T0 - 200_000}}
            r = self.cycle(T0, margin_evidence=old)                                   # margin 200 s old at decision time
            self.assertEqual(r["card"]["structure"], "BEAR_PUT")
            did, sig = r["decision_id"], r["card"]["legs_signature"]
            tap_at = T0 + 120_000                                                     # decision 120 s old; margin now 320 s old
            write_device_files(self.root, shifted_quote_records(fixture_records(), T0, tap_at))
            req, _ = self.tap(did, sig, tap_at, margin_evidence=old)
            self.assertEqual(req["status"], "PENDING")
            self.assertIn("MARGIN_REFRESH_REQUIRED", req["reason"])
            self.assertEqual(self.overview(), [])
            fresh = {cid: {"required_margin_rupees": 21000.0, "includes_debit": False, "as_of_ms": tap_at + 5_000}}
            self.assertEqual(json.loads(entry.ingest_margin_evidence_json(self.root, json.dumps(fresh), tap_at + 6_000))["stored"], 1)
            changed = admit_req.process_pending(
                self.root, tap_at + 10_000, load_decision=lambda d: entry.load_decision(self.root, d),
                current_signature=sig,
                admit_fn=lambda dec, now: entry._admit_decision(
                    self.root, settings(**OFF), dec, entry._quotes_source(device.read_records(self.root, now)), now,
                    entry.ev_v12_calendar.DEFAULT_CALENDAR, []))
        finally:
            entry.projection.project = original
        self.assertEqual(changed[0]["status"], "ADMITTED")
        plan = plans._read(entry.store_dir(self.root))["plans"][0]
        self.assertEqual(plan["admission"]["economics"]["required_margin_rupees"], 21000.0)   # the REFRESHED figure
        self.assertEqual(len(self.overview()), 1)

    def test_margin_evidence_ingest_drops_non_causal_and_malformed_rows(self):
        bad = {"A": {"required_margin_rupees": 1.0, "includes_debit": False, "as_of_ms": T0 + 99},     # from the future
               "B": {"required_margin_rupees": float("nan"), "includes_debit": False, "as_of_ms": T0},
               "C": {"required_margin_rupees": 5.0, "as_of_ms": T0},                                    # basis undeclared
               "D": {"required_margin_rupees": 5.0, "includes_debit": True, "as_of_ms": T0}}
        out = json.loads(entry.ingest_margin_evidence_json(self.root, json.dumps(bad), T0))
        self.assertEqual((out["stored"], out["dropped"]), (1, 3))


if __name__ == "__main__":
    unittest.main()
