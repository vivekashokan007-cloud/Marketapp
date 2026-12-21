"""Handoff 2026-12-07 checkpoint 2: ONE Bank Nifty authority.

bnf_paper_entry_v1 recommends, admits, announces and manages its own positions. The index_direction_v1 authority still computes and its
records are kept (evidence, including its recorded managed selection), but it can no longer raise an entry alert, open a single-leg Paper position or
announce a setup, and the notification agent can no longer emit a new-entry notification. Existing single-leg positions keep their own
monitor (not touched here: unit-tested in test_single_leg_store_*). Mechanics-level tests of the legacy entry path open the gate
explicitly (legacy_entry_gate); nothing here does."""
import ast
import glob
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
os.environ.pop("BNF_ALLOW_LEGACY_ENTRY_MECHANICS", None)
from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import brain  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings  # noqa: E402

PYDIR = os.path.join(HERE, "..")


def imports_of(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module.split(".")[0])
    return out


class OneDecisionId(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="oneauth_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_card_event_admission_position_and_close_carry_the_same_decision_id(self):
        s = json.dumps(settings(auto_admit_paper_entries=False))
        out = json.loads(entry.cycle_json(self.root, s, T0))
        did = out["decision_id"]
        self.assertEqual(out["card"]["decision_id"], did)
        self.assertEqual([e for e in out["events"] if e.startswith("decision:")], ["decision:" + did])        # exactly ONE announcement
        reg = json.loads(entry.admit_register_json(self.root, json.dumps({"decision_id": did, "legs_signature": out["card"]["legs_signature"]}), T0 + 5000))
        self.assertEqual(reg["request"]["decision_id"], did)
        proc = json.loads(entry.admit_process_json(self.root, s, did, T0 + 5000))
        self.assertEqual(proc["request"]["status"], "ADMITTED")
        ov = plans.plan_overview(entry.store_dir(self.root))
        self.assertEqual([p["plan_id"] for p in ov], [did])                                                    # position id == decision id
        keys = [r["key"] for r in outbox.pending(self.root)["rows"]]
        self.assertEqual(sorted(k.split("__")[1] for k in keys), [did] * len(keys))                           # every upload names the one id
        # the open position is managed by this authority, and the cycle after admission neither re-announces the admitted decision
        # nor admits a second position
        again = json.loads(entry.cycle_json(self.root, s, T0 + 5000))
        self.assertNotIn("decision:" + did, again["events"])
        self.assertEqual(len(plans.plan_overview(entry.store_dir(self.root))), 1)


class LegacyPathsAreClosed(unittest.TestCase):
    def test_entry_gate_is_closed_and_a_settings_flag_or_context_flag_cannot_open_it(self):
        self.assertFalse(brain.SINGLE_LEG_PAPER_ENTRY_ENABLED)
        self.assertFalse(brain._single_leg_entry_enabled({"singleLegPaperEnabled": True}))
        self.assertFalse(brain._single_leg_entry_enabled({"singleLegPaperEnabled": True, "test_rules_all_verified": True}))

    def test_the_commit_step_also_refuses_even_when_the_caller_says_enabled(self):
        d = tempfile.mkdtemp()
        try:
            out = json.loads(brain.single_leg_admit(d, "{}", "BNF", "[]", enabled=True, paper_mode=True))
            self.assertNotEqual(out.get("status"), "ADMITTED", out)                                           # nothing is opened
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_index_authority_emits_no_entry_alert_and_selects_nothing(self):
        result = {"alerts": [{"key": "ROUTINE_1", "category": "ROUTINE", "body": "b"}], "index_selector": "BNF",
                  "by_index": {"BNF": {"decision_id": "d1", "display": "x", "action": {"value": "CANDIDATES"},
                                       "structure_policy": {"allowed": ["BULL_CALL"]}, "direction": {"value": "BULL"}}},
                  "managed_policy": {"BNF": {"selected": {"candidate_id": "c1"}, "reason": None}},
                  "single_leg_by_index": {"BNF": {"decision_id": "d1", "paper_enabled": True, "instrument_key": "K",
                                                  "permitted_proposal": {"readiness_allowed": True, "action": "BUY_CALL"}}},
                  "direction_authority": {"state": {}}}
        alerts = brain._ia_index_alerts(result, {})
        self.assertEqual([a for a in alerts if a.get("category") == "INDEX"], [])
        self.assertEqual([a["key"] for a in alerts], ["ROUTINE_1"])                                            # operational alerts are untouched

    def test_the_notification_agent_cannot_announce_a_new_entry(self):
        agent = brain.NotificationAgent()
        verdict = {"action": "ENTER", "strategy": "BULL_CALL", "confidence": 90, "entry_confidence": 90}
        best = {"id": "c1", "type": "BULL_CALL", "index": "BNF", "entryEligible": True}
        result = {"verdict": verdict, "alerts": [], "generated_candidates": [best], "watchlist": [best]}
        ctx = {"now_ms": 1_000_000, "entry_window_active": True}
        for i in range(4):                                                                                    # repeated "stable" polls
            ctx["now_ms"] += 300_000
            out = agent.process_contract(result, ctx)["brain_notification"]
            self.assertFalse(out["notify_user"], out)
            self.assertEqual(out["reason_code"], "ENTRY_OWNED_BY_BNF_PAPER_V1")
        self.assertNotIn("New Setup Ready", json.dumps(out))

    def test_position_alerts_are_still_routed_by_the_notification_agent(self):
        agent = brain.NotificationAgent()
        alert = {"key": "POS_BOOK_1", "category": "POSITION", "priority": "urgent", "title": "Position", "body": "Book alert",
                 "position_id": "p1", "type": "POS_BOOK"}
        out = agent.process_contract({"verdict": {"action": "WAIT"}, "alerts": [alert]}, {"now_ms": 5_000_000})
        self.assertIn("brain_notification", out)                                                              # the position path still runs


class LegacyAndNewPositionsCoexist(unittest.TestCase):
    """A position opened BEFORE the cutover (single-leg store, its own monitor) and a new BNF plan are managed side by side; each
    closes exactly once under its own owner and neither store is touched by the other's manager."""

    def test_each_closes_once_under_its_own_owner(self):
        from datetime import timedelta
        import legacy_entry_gate as gate
        import single_leg_store_v1 as sls
        import test_single_leg_store_e2e_x1_identity as L
        import test_index_single_leg_v1_delivery_b as TB
        from bnf_device_fixture import fixture_records, shifted_quote_records
        root = tempfile.mkdtemp(prefix="coexist_")
        try:
            write_device_files(root)
            entry.write_artifacts(root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
            # the pre-cutover position: admitted through the legacy store (gate opened here for the test's setup ONLY, as it was in the past)
            legacy_dir = os.path.join(root, "single_leg_v1")
            gate.open_for_mechanics()
            try:
                adm = sls.admit(legacy_dir, L.admissible_result(), "NF", clock=L.at(5), **L.OK)
            finally:
                gate.restore()
            self.assertEqual(adm["status"], "ADMITTED")
            self.assertFalse(brain._single_leg_entry_enabled({"singleLegPaperEnabled": True}))       # and no new one can follow
            # the new BNF plan
            out = json.loads(entry.cycle_json(root, json.dumps(settings()), T0))
            did = out["decision_id"]
            self.assertEqual([p["plan_id"] for p in plans.plan_overview(entry.store_dir(root))], [did])
            # legacy owner closes ITS position (pending without a snapshot, then exit), twice-called monitor closes once
            pos = sls.read(legacy_dir)["positions"][0]
            t = L.ia.parse_ts("2026-11-02T15:05:20+05:30")
            sls.monitor(legacy_dir, {}, {}, clock=lambda: t)
            snap = TB.q(pos, 120.0, 121.0, t + timedelta(seconds=50))
            exit1 = sls.monitor(legacy_dir, {pos["instrument_key"]: snap}, {}, clock=lambda: t + timedelta(minutes=1))
            exit2 = sls.monitor(legacy_dir, {pos["instrument_key"]: snap}, {}, clock=lambda: t + timedelta(minutes=2))
            self.assertEqual([e["event"] for e in exit1["events"]], ["EXIT"])
            self.assertEqual(exit2["events"], [])
            self.assertEqual(len(sls.outcomes(legacy_dir, L.F.SESSION)), 1)
            self.assertEqual(plans.plan_overview(entry.store_dir(root))[0]["status"], "OPEN")        # the legacy monitor did not touch the BNF plan
            # the BNF owner closes ITS plan on its target, exactly once, however often the cycle repeats
            fill = plans._read(entry.store_dir(root))["plans"][0]["admission"]["fills"][0]
            now = T0 + 300_000
            write_device_files(root, shifted_quote_records(fixture_records(), T0, now, points_by_key={fill["instrument_key"]: 600.0}))
            entry.cycle_json(root, json.dumps(settings()), now)
            entry.cycle_json(root, json.dumps(settings()), now + 1000)
            self.assertEqual(plans.plan_overview(entry.store_dir(root))[0]["status"], "CLOSED")
            self.assertEqual([r["key"] for r in outbox.pending(root)["rows"]].count("close__" + did), 1)
            self.assertEqual(len(sls.outcomes(legacy_dir, L.F.SESSION)), 1)                          # and vice versa
        finally:
            shutil.rmtree(root, ignore_errors=True)


class Isolation(unittest.TestCase):
    def test_no_import_edges_between_the_bnf_authority_and_the_legacy_brain(self):
        bnf = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(PYDIR, "bnf_*.py"))}
        for name in ("brain", "index_authority_v1", "index_single_leg_v1", "single_leg_store_v1", "expiry_fallback_v1"):
            self.assertEqual(sorted(imports_of(os.path.join(PYDIR, name + ".py")) & bnf), [], name)
        legacy = {"brain", "index_authority_v1", "index_single_leg_v1", "single_leg_store_v1", "expiry_fallback_v1", "index_construction_v1"}
        for p in glob.glob(os.path.join(PYDIR, "bnf_*.py")):
            self.assertEqual(sorted(imports_of(p) & legacy), [], os.path.basename(p))

    def test_the_authority_is_declared_in_the_brain_result_stamp(self):
        src = open(os.path.join(PYDIR, "brain.py"), encoding="utf-8").read()
        self.assertIn("'entry_recommendation_admission_notification_management': BNF_ENTRY_AUTHORITY", src)
        self.assertEqual(brain.BNF_ENTRY_AUTHORITY, "bnf_paper_entry_v1")
        self.assertNotIn("IDX_MANAGED_", src.replace("# No IDX_MANAGED", ""))


if __name__ == "__main__":
    unittest.main()
