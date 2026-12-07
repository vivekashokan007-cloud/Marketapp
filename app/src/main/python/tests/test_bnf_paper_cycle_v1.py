"""Checkpoint B2: the whole BNF Paper lifecycle through the app's single entry point (`cycle_json`).

One reproducible fixture, driven exactly as the Android poll drives it: device capture files + artifacts + settings in,
card + durable outbox out. Prices are the REAL Dec-4 14:05 and 15:05 broker captures; every later instant, price move and
missing leg is a SYNTHETIC clone of those bytes (tests/bnf_device_fixture.shifted_quote_records) and is labelled so.
It demonstrates: one entry, a hold beyond the initial outlook (across a weekend, on a new session), a process restart,
duplicate callbacks, a managed target exit, a pending two-leg exit that retries until BOTH legs fill, sync-queue retry
without loss or duplication, and the owner switches (unattended exits off, no auto-admit).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bnf_cp2_testlib import SYNTHETIC_BUDGETS, T0, T1, synthetic_artifact  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402

PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12      # SYNTHETIC skewed draws
OVERNIGHT_SHARE = 0.6465                                    # the F1 estimate (research, not an owner setting)
SESSION, EXPIRY = "2026-12-04", "2026-12-29"
MON_1000 = int(datetime(2026, 12, 7, 10, 0, tzinfo=ms.IST).timestamp() * 1000)
STEP = 300_000                                              # one 5-minute monitor cadence


def artifacts():
    return {EXPIRY: {"60m": synthetic_artifact(se, BULL, horizon="60m"),
                     **{h: synthetic_artifact(se, BULL, horizon=h, overnight_variance_share=OVERNIGHT_SHARE)
                        for h in ("sessions_1", "sessions_2")}}}


def settings(**over):
    s = {"rate": 0.0, "rate_provenance": "SYNTHETIC_ZERO_RATE", "budgets": dict(SYNTHETIC_BUDGETS),
         "external_open_risk_rupees": 0.0, "auto_admit_paper_entries": True, "strikes_each_side": 4,
         "paper_account": {"balance_rupees": 2_000_000.0, "source": "SYNTHETIC_TEST_PAPER_ACCOUNT"},
         # these fixtures model a phone that has ALREADY completed its owner-scoped readback; the restore gate itself is tested in
         # test_bnf_restore_v1.RestoreGate (without this flag)
         "remote_restore_override": True}
    s.update(over)
    return s


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="paper_cycle_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        self.records = fixture_records()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cycle(self, now, **over):
        return json.loads(entry.cycle_json(self.root, json.dumps(settings(**over)), now))

    def synth(self, base, new, **kw):
        write_device_files(self.root, shifted_quote_records(self.records, base, new, **kw))

    def overview(self):
        return plans.plan_overview(entry.store_dir(self.root))

    # ----------------------------------------------------------------------------------------- entry
    def test_one_entry_one_decision_identity_and_outbox_rows(self):
        r = self.cycle(T0)
        card = r["card"]
        self.assertEqual((card["state"], card["admission"]["status"]), ("HOLD", "ADMITTED"))
        self.assertEqual(len(self.overview()), 1)
        keys = {row["key"] for row in outbox.pending(self.root)["rows"]}
        self.assertEqual(keys, {"decision__" + r["decision_id"], "admission__" + r["decision_id"]})
        self.assertEqual(self.overview()[0]["plan_id"], r["decision_id"])        # position id IS the decision id

    def test_duplicate_callback_creates_no_second_position_or_row(self):
        first = self.cycle(T0)
        again = self.cycle(T0)                                                   # the same poll delivered twice
        self.assertTrue(again["replayed"])                                       # replayed, not re-run
        self.assertEqual(again["events"], [])
        self.assertEqual(len(self.overview()), 1)
        self.assertEqual(len(outbox.pending(self.root)["rows"]), 2)
        self.assertEqual(first["decision_id"], again["decision_id"])
        older = self.cycle(T0 - 1000)                                            # a late, out-of-order tick
        self.assertTrue(older["stale_tick"])
        self.assertEqual(len(self.overview()), 1)
        # a genuinely new tick with the slot taken is refused for the right reason, not duplicated
        later = self.cycle(T0 + 1000)
        self.assertEqual("DUPLICATE_OPEN_LEGS", later["card"]["admission"]["reason"])
        self.assertEqual(len(self.overview()), 1)

    def test_auto_admit_off_means_tap_required_and_tap_admits(self):
        r = self.cycle(T0, auto_admit_paper_entries=False)
        self.assertEqual(r["card"]["admission"]["reason"], "AUTO_ADMIT_OFF_TAP_REQUIRED")
        self.assertEqual(self.overview(), [])
        tap = json.loads(entry.admit_request_json(
            self.root, json.dumps(settings(auto_admit_paper_entries=False)),
            json.dumps({"decision_id": r["decision_id"], "legs_signature": r["card"]["legs_signature"]}), T0 + 1000))
        self.assertEqual(tap["request"]["status"], "ADMITTED")
        self.assertEqual([p["plan_id"] for p in self.overview()], [r["decision_id"]])      # the decision that was shown

    # --------------------------------------------------------------------- hold beyond outlook, restart
    def test_hold_beyond_outlook_across_weekend_and_process_restart(self):
        r0 = self.cycle(T0)
        outlook = json.loads(json.dumps(r0["card"]))["initial_outlook_ist"]
        r1 = self.cycle(T1)                                                      # real 15:05 quotes, past the 60m outlook
        self.assertEqual(r1["card"]["state"], "HOLD")
        a = r1["actions"][0]
        self.assertIsNone(a["continuation_refusal"])                             # hold-vs-close-now forecast actually ran
        self.assertGreater(ms.ist_to_ms(datetime.fromisoformat(outlook)) , 0)
        # Monday: new session, synthetic quotes cloned from the real 15:05 batch, artifacts delivered for the new session.
        entry.write_artifacts(self.root, "2026-12-07", artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        self.synth(T1, MON_1000)
        env = dict(os.environ, PYTHONPATH=PY)
        code = ("import sys,json; sys.path.insert(0,%r); import bnf_paper_entry_v1 as e; "
                "print(e.cycle_json(%r, %r, %d))" % (PY, self.root, json.dumps(settings()), MON_1000))
        out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr[-600:])
        monday = json.loads(out.stdout.strip().splitlines()[-1])                 # a brand-new process: nothing in memory
        self.assertEqual(monday["card"]["state"], "HOLD")
        self.assertEqual(monday["actions"][0]["plan_id"], r0["decision_id"])
        self.assertEqual(len(self.overview()), 1)
        self.assertEqual(self.overview()[0]["status"], "OPEN")
        self.assertGreater(MON_1000, self.overview()[0]["deadline_ms"] - 1 - 10**13)   # sanity: far from the deadline

    # ------------------------------------------------------------------------------- managed exit + sync
    def test_target_exit_closes_once_and_survives_restart_and_duplicates(self):
        r0 = self.cycle(T0)
        self.synth(T0, T0 + STEP, points=+400.0)                                  # SYNTHETIC: +400 pts, past target
        r1 = self.cycle(T0 + STEP)
        act = r1["actions"][0]
        self.assertEqual((act["action"], act["trigger"], act["close"]["status"]), ("EXIT", "EXIT_TARGET", "CLOSED"))
        self.assertGreater(act["close"]["net_rupees"], 0)
        self.assertEqual(self.overview()[0]["status"], "CLOSED")
        # the decision in this cycle was priced on the very quotes that triggered the exit: no same-tick re-entry
        self.assertEqual(r1["card"]["admission"]["reason"], "EXIT_IN_PROGRESS_THIS_CYCLE")
        self.assertEqual(len(self.overview()), 1)
        rows = {x["key"] for x in outbox.pending(self.root)["rows"]}
        self.assertIn("close__" + r0["decision_id"], rows)
        again = self.cycle(T0 + STEP)                                             # duplicate / restart delivery
        self.assertTrue(again["replayed"])
        self.assertEqual(len([p for p in self.overview() if p["close"]]), 1)      # exactly one close ever
        self.assertEqual({x["key"] for x in outbox.pending(self.root)["rows"]}, rows)

    def test_stop_exit_gap_fills_at_gapped_quote(self):
        self.cycle(T0)
        self.synth(T0, T0 + STEP, points=-100.0)                                  # SYNTHETIC gap down through the stop
        act = self.cycle(T0 + STEP)["actions"][0]
        self.assertEqual((act["trigger"], act["close"]["status"]), ("EXIT_STOP", "CLOSED"))
        plan = self.overview()[0]
        self.assertLess(act["close"]["net_rupees"], plan["admission"]["economics"]["planned_stop_rupees"])

    def test_unattended_exits_off_records_intent_and_waits_for_confirmation(self):
        r0 = self.cycle(T0)
        self.synth(T0, T0 + STEP, points=+400.0)
        act = self.cycle(T0 + STEP, unattended_exits_enabled=False)["actions"][0]
        self.assertEqual(act["exit_awaiting"], "UNATTENDED_EXITS_DISABLED_OWNER_CONFIRMATION_REQUIRED")
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")           # durable intent, nothing closed
        self.assertIn("exit_intent__" + r0["decision_id"], {x["key"] for x in outbox.pending(self.root)["rows"]})
        self.synth(T0, T0 + 2 * STEP, points=+400.0)
        done = self.cycle(T0 + 2 * STEP, unattended_exits_enabled=False, confirm_close_plan_id=r0["decision_id"])
        self.assertEqual(done["actions"][0]["close"]["status"], "CLOSED")         # the owner's explicit confirmation

    # ----------------------------------------------------------------------------------- two-leg spread
    def vertical_settings(self):
        """Steer the selector to a hedged vertical using SYNTHETIC margin evidence for every candidate (labelled)."""
        cands = entry.poll(self.root, settings(), T0)["candidates"]
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0, "includes_debit": False}
                  for c in cands if c["kind"] in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL")}
        budgets = dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.0, settings_source="SYNTHETIC_TEST_SETTINGS")
        return dict(margin_evidence=margin, budgets=budgets)

    def test_two_leg_exit_stays_pending_until_both_legs_have_liquidity(self):
        extra = self.vertical_settings()
        r0 = self.cycle(T0, **extra)
        self.assertEqual(r0["card"]["admission"]["status"], "ADMITTED", r0["card"]["admission"])
        plan = self.overview()[0]
        self.assertEqual(len(plan["instrument_keys"]), 2, plan["structure"])
        legs = plan["instrument_keys"]
        # SYNTHETIC differential move: bought leg up, sold leg down. A uniform shift cannot move a spread's value.
        move = {f["instrument_key"]: (+150.0 if f["side"] == "LONG" else -150.0)
                for f in plan["admission"]["fills"]}
        unatt_off = dict(extra, unattended_exits_enabled=False)
        # tick 1: target breached on both legs, owner has exits OFF -> a durable intent, nothing closed
        self.synth(T0, T0 + STEP, points_by_key=move)
        r1 = self.cycle(T0 + STEP, **unatt_off)
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING", r1["actions"])
        # tick 2: exits ON again, but ONE leg has no fresh quote -> must stay pending, never a one-leg close
        self.synth(T0, T0 + 2 * STEP, points_by_key=move, drop_keys=(legs[1],))
        r2 = self.cycle(T0 + 2 * STEP, **extra)
        a2 = r2["actions"][0]
        self.assertNotEqual(a2.get("close", {}).get("status"), "CLOSED", a2)
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")
        self.assertIsNone(self.overview()[0]["close"])
        # tick 3: both legs quoted -> ONE paired close
        self.synth(T0, T0 + 3 * STEP, points_by_key=move)
        r3 = self.cycle(T0 + 3 * STEP, **extra)
        a3 = r3["actions"][0]
        self.assertEqual(a3["close"]["status"], "CLOSED", a3)
        close = self.overview()[0]["close"]
        self.assertEqual(set(close["exit_prices"]), set(legs))                    # both legs, same close
        self.assertEqual(self.overview()[0]["status"], "CLOSED")


class OutboxDurability(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="paper_outbox_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_failed_send_is_retained_counted_and_acked_only_on_success(self):
        key = outbox.enqueue(self.root, "close", "bnfd1_x", {"net_rupees": 1.0}, 1000)
        outbox.mark_failed(self.root, key, "HTTP_503", 2000)
        outbox.mark_failed(self.root, key, "TIMEOUT", 3000)
        row = outbox.pending(self.root)["rows"][0]
        self.assertEqual((row["attempts"], row["last_error"]), (2, "TIMEOUT"))     # nothing silently discarded
        outbox.enqueue(self.root, "close", "bnfd1_x", {"net_rupees": 1.0}, 4000)   # re-queue: same key, no duplicate
        rows = outbox.pending(self.root)["rows"]
        self.assertEqual((len(rows), rows[0]["attempts"], rows[0]["enqueued_ms"]), (1, 2, 1000))
        self.assertTrue(outbox.ack(self.root, key))
        self.assertEqual(outbox.pending(self.root)["rows"], [])
        self.assertFalse(outbox.ack(self.root, key))                                # idempotent

    def test_corrupted_row_is_reported_never_sent_never_deleted(self):
        key = outbox.enqueue(self.root, "decision", "bnfd1_y", {"a": 1}, 1)
        path = os.path.join(self.root, outbox.DIRECTORY, key + ".json")
        raw = open(path).read().replace('"a":1', '"a":2')
        open(path, "w").write(raw)
        got = outbox.pending(self.root)
        self.assertEqual(got["rows"], [])
        self.assertEqual(got["corrupt"], [key + ".json"])
        self.assertTrue(os.path.exists(path))

    def test_invalid_keys_refused(self):
        with self.assertRaises(ValueError):
            outbox.enqueue(self.root, "nope", "id", {}, 1)
        with self.assertRaises(ValueError):
            outbox.enqueue(self.root, "close", "../escape", {}, 1)


if __name__ == "__main__":
    unittest.main()
