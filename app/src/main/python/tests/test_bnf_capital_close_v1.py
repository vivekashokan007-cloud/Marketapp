"""AUD-CP2 (2A, 2C, 2D): authoritative capital + reservation, durable manual close, monitoring that does not depend on the
new-entry gates, and jitter-tolerant thesis confirmation. Real Dec-4 captures; forecast, limits and moves are labelled
SYNTHETIC. Everything goes through the lifecycle's own entry points (cycle_json, admit_*_json, request_close_json)."""

from test_bnf_decision_plan_v1 import synthetic_monitor
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from bnf_cp2_testlib import SYNTHETIC_BUDGETS, T0  # noqa: E402
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files  # noqa: E402
import bnf_admit_request_v1 as admit_req  # noqa: E402
import bnf_close_request_v1 as close_req  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from test_bnf_admit_request_v1 import bear_artifacts  # noqa: E402
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings  # noqa: E402

PY = os.path.join(HERE, "..")
STEP = 300_000
OFF = dict(auto_admit_paper_entries=False)


def no_account(**over):
    s = settings(**dict(OFF, **over))
    s.pop("paper_account", None)
    return s


class Base(unittest.TestCase):
    """`online` models the app WITH a reachable server: a close is delivered and confirmed within the same tick, so it is final at once.
    A test of the offline/provisional behaviour sets self.online = False (closes then stay provisional until confirmed explicitly)."""
    online = True
    server_admits = True        # False models an unreachable / not-yet-answering server for ENTRIES (the admission stays a pending request)

    def confirm_closes(self, root=None):
        import bnf_decision_plan_v1 as _pl
        root = root or self.root
        store = entry.store_dir(root)
        if not os.path.isdir(store):
            return
        for p in _pl.plan_overview(store):
            if p["status"] == "CLOSED" and (p.get("close_confirmation") or {}).get("state") == "PENDING":
                _pl.record_close_confirmation(store, p["plan_id"], "CONFIRMED", "TEST_SERVER_ONLINE", (p.get("close") or {}).get("closed_ms") or 1)

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="capclose_")
        write_device_files(self.root)
        entry.write_artifacts(self.root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        base = self
        orig_close, orig_cycle = entry.request_close_json, entry.cycle_json

        def closing(files_dir, *a, **k):
            out = orig_close(files_dir, *a, **k)
            if base.online:
                base.confirm_closes(files_dir)
            return out

        def cycling(files_dir, *a, **k):
            out = orig_cycle(files_dir, *a, **k)
            if base.online:
                base.confirm_closes(files_dir)
            return out
        entry.request_close_json, entry.cycle_json = closing, cycling
        orig_server = entry.ADMISSION_SERVER
        entry.ADMISSION_SERVER = (lambda files_dir, did, event: {"status": "ADMITTED"}) if self.server_admits else None
        self.addCleanup(lambda: setattr(entry, "ADMISSION_SERVER", orig_server))
        self.addCleanup(lambda: (setattr(entry, "request_close_json", orig_close), setattr(entry, "cycle_json", orig_cycle)))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def cycle(self, now, s=None, **over):
        return json.loads(entry.cycle_json(self.root, json.dumps(s if s is not None else settings(**over)), now))

    def overview(self):
        return plans.plan_overview(entry.store_dir(self.root))

    def admit(self, did, sig, s, now):
        entry.admit_register_json(self.root, json.dumps({"decision_id": did, "legs_signature": sig}), now)
        return json.loads(entry.admit_process_json(self.root, json.dumps(s), did, now))["request"]

    def synth(self, base, new, **kw):
        write_device_files(self.root, shifted_quote_records(fixture_records(), base, new, **kw))


class Capital(Base):
    def test_missing_funds_refuse_admission_with_a_named_reason(self):
        r = self.cycle(T0, s=no_account())
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        self.assertEqual(r["card"]["capital"]["status"], "AVAILABLE_FUNDS_UNAVAILABLE")
        ent = self.admit(did, sig, no_account(), T0 + 1000)
        self.assertEqual((ent["status"], ent["reason"]), ("PENDING", "AVAILABLE_FUNDS_UNAVAILABLE"))   # transient: funds may arrive
        self.assertEqual(self.overview(), [])
        auto = self.cycle(T0 + 2000, s=no_account(auto_admit_paper_entries=True))
        self.assertEqual(auto["card"]["admission"]["reason"], "AVAILABLE_FUNDS_UNAVAILABLE")
        self.assertEqual(self.overview(), [])

    def test_stale_broker_funds_are_reported_and_never_treated_as_current(self):
        s = no_account(funds={"available_rupees": 1e9, "as_of_ms": T0 - 3_600_000, "source": "SYNTHETIC_BROKER_FUNDS"})
        r = self.cycle(T0, s=s)
        self.assertEqual(r["card"]["capital"]["status"], "AVAILABLE_FUNDS_STALE")
        ent = self.admit(r["decision_id"], r["card"]["legs_signature"], s, T0 + 1000)
        self.assertEqual(ent["reason"], "AVAILABLE_FUNDS_STALE")
        self.assertEqual(self.overview(), [])

    def test_insufficient_free_capital_is_a_terminal_precise_refusal(self):
        s = no_account(funds={"available_rupees": 100.0, "as_of_ms": T0, "source": "SYNTHETIC_BROKER_FUNDS"})
        r = self.cycle(T0, s=s)
        self.assertEqual(r["card"]["capital"]["status"], "OK")
        ent = self.admit(r["decision_id"], r["card"]["legs_signature"], s, T0 + 1000) if r["card"]["action"] == "ENTER" else None
        # at Rs100 the recommendation itself is tightened to nothing affordable; if a decision exists admission must refuse it
        if ent is not None:
            self.assertEqual(ent["status"], "REFUSED")
            self.assertTrue(ent["reason"].startswith("INSUFFICIENT_AVAILABLE_CAPITAL") or "ADMISSION_ECONOMICS_REFUSED" in ent["reason"])
        self.assertEqual(self.overview(), [])

    def test_reservation_is_separate_from_loss_and_released_exactly_once(self):
        s = settings(**dict(OFF, paper_account={"balance_rupees": 100_000.0, "source": "SYNTHETIC_TEST_PAPER_ACCOUNT"}))
        r = self.cycle(T0, s=s)
        ent = self.admit(r["decision_id"], r["card"]["legs_signature"], s, T0 + 1000)
        self.assertEqual(ent["status"], "ADMITTED")
        plan = plans.get_plan(entry.store_dir(self.root), r["decision_id"])
        cap = plan["admission"]["capital"]
        self.assertEqual(cap["basis"], "PAPER_ACCOUNT_BALANCE")
        self.assertAlmostEqual(cap["reservation_rupees"], plan["admission"]["economics"]["affordability_capital_rupees"])
        self.assertNotAlmostEqual(cap["reservation_rupees"], -plan["admission"]["exit_contract"]["planned_stop_rupees"])   # not the loss
        st = entry.capital_state(s, self.overview(), T0 + 2000)
        self.assertAlmostEqual(st["reserved_rupees"], cap["reservation_rupees"])
        self.assertAlmostEqual(st["free_rupees"], 100_000.0 - cap["reservation_rupees"])
        # close it twice (duplicate callbacks): the plan closes once and the reservation is released once
        json.loads(entry.request_close_json(self.root, json.dumps(s), r["decision_id"], T0 + 3000))
        json.loads(entry.request_close_json(self.root, json.dumps(s), r["decision_id"], T0 + 4000))
        st2 = entry.capital_state(s, self.overview(), T0 + 5000)
        self.assertEqual(st2["reserved_rupees"], 0.0)
        self.assertAlmostEqual(st2["free_rupees"], 100_000.0)                       # no negative reservation, no double release
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + r["decision_id"]), 1)

    def test_paper_account_balance_includes_realized_pnl_after_its_as_of(self):
        s = settings(**dict(OFF, paper_account={"balance_rupees": 100_000.0, "source": "SYNTHETIC", "as_of_ms": T0 - 1}))
        r = self.cycle(T0, s=s)
        self.admit(r["decision_id"], r["card"]["legs_signature"], s, T0 + 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), r["decision_id"], T0 + 2000))
        closed = plans.get_plan(entry.store_dir(self.root), r["decision_id"])["close"]
        st = entry.capital_state(s, self.overview(), T0 + 3000)
        self.assertAlmostEqual(st["available_rupees"], 100_000.0 + closed["net_rupees"], places=6)

    def _two_decisions(self, s):
        """D1 = the call the bullish artifact recommends; D2 = a put (bearish artifact re-installed, same session)."""
        r1 = self.cycle(T0, s=s)
        d1 = (r1["decision_id"], r1["card"]["legs_signature"])
        entry.write_artifacts(self.root, SESSION, bear_artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        r2 = self.cycle(T0 + 1000, s=s)
        d2 = (r2["decision_id"], r2["card"]["legs_signature"])
        self.assertNotEqual(d1[1], d2[1])
        return d1, d2

    def test_concurrent_admissions_cannot_spend_the_same_free_capital(self):
        base = dict(OFF, max_open_positions=2)
        s0 = settings(**dict(base, paper_account={"balance_rupees": 1e9, "source": "SYNTHETIC"}))
        (id1, sig1), (id2, sig2) = self._two_decisions(s0)
        d1, d2 = entry.load_decision(self.root, id1), entry.load_decision(self.root, id2)
        c1, c2 = d1["exit_contract"]["affordability_capital_rupees"], d2["exit_contract"]["affordability_capital_rupees"]
        balance = max(c1, c2) + 0.5 * min(c1, c2)                                   # room for one of them, not both
        s = settings(**dict(base, paper_account={"balance_rupees": balance, "source": "SYNTHETIC"}))
        cap = entry._quotes_source(entry.device.read_records(self.root, T0 + 2000))
        results, barrier = {}, threading.Barrier(2)

        def go(label, dec):
            barrier.wait()
            results[label] = entry._admit_decision(self.root, s, dec, cap, T0 + 2000, entry.ev_v12_calendar.DEFAULT_CALENDAR, [])
        ts = [threading.Thread(target=go, args=("a", d1)), threading.Thread(target=go, args=("b", d2))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        statuses = sorted(r["status"] for r in results.values())
        self.assertEqual(statuses, ["ADMITTED", "REFUSED"], results)
        self.assertEqual(len(self.overview()), 1)
        refused = next(r for r in results.values() if r["status"] == "REFUSED")
        self.assertTrue(refused["reason"].startswith("ADMISSION_ECONOMICS_REFUSED") or refused["reason"].startswith("INSUFFICIENT_AVAILABLE_CAPITAL"), refused)
        self.assertTrue("INSUFFICIENT_AVAILABLE_CAPITAL" in refused["reason"], refused)
        st = entry.capital_state(s, self.overview(), T0 + 3000)
        self.assertGreaterEqual(st["free_rupees"], -1e-6)                           # never over-committed

    def test_concurrent_card_writers_never_collide(self):
        s = settings(**OFF)
        r = self.cycle(T0, s=s)
        errs = []

        def hammer(i):
            try:
                for k in range(30):
                    entry.admit_register_json(self.root, json.dumps({"decision_id": r["decision_id"], "legs_signature": r["card"]["legs_signature"]}), T0 + i * 100 + k)
            except Exception as e:                                                   # noqa: BLE001
                errs.append(repr(e))
        ts = [threading.Thread(target=hammer, args=(i,)) for i in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])


class ManualClose(Base):
    def open_position(self, **over):
        s = settings(**over)
        r = self.cycle(T0, s=s)
        self.assertEqual(self.overview()[0]["plan_id"], r["decision_id"])
        return s, r["decision_id"]

    def test_close_now_is_handled_before_the_hold_verdict_and_once(self):
        s, did = self.open_position()
        self.synth(T0, T0 + STEP)                                                     # plain HOLD tick (no stop/target/deadline)
        held = self.cycle(T0 + STEP, s=s)
        self.assertEqual(held["actions"][0]["action"], "HOLD")
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP + 1000))
        self.assertEqual(res["request"]["status"], "CLOSED")
        self.assertEqual(res["action"]["trigger"], "EXIT_MANUAL")
        self.assertEqual(self.overview()[0]["status"], "CLOSED")
        for k in range(3):                                                            # repeated callbacks + later polls
            again = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP + 2000 + k))
            self.assertTrue(again["request"]["replayed"])
        self.cycle(T0 + 2 * STEP, s=s)
        keys = [x["key"] for x in outbox.pending(self.root)["rows"]]
        self.assertEqual(keys.count("close__" + did), 1)
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close"]["trigger"], "EXIT_MANUAL")

    def test_request_registered_between_polls_is_consumed_by_the_next_poll_before_monitor(self):
        s, did = self.open_position()
        self.synth(T0, T0 + STEP)
        ent = close_req.request(self.root, did, T0 + STEP - 1000, plan_status="OPEN")          # registered, quotes not yet tried
        self.assertEqual(ent["status"], "PENDING")
        r = self.cycle(T0 + STEP, s=s)
        self.assertEqual(r["actions"][0]["trigger"], "EXIT_MANUAL")
        self.assertEqual(self.overview()[0]["status"], "CLOSED")
        self.assertEqual(close_req.get(self.root, did)["status"], "CLOSED")

    def test_manual_close_works_even_when_unattended_exits_are_disabled(self):
        s, did = self.open_position(unattended_exits_enabled=False)
        self.synth(T0, T0 + STEP)
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        self.assertEqual(res["request"]["status"], "CLOSED")

    def test_unknown_or_closed_plans_are_rejected_not_executed(self):
        s, did = self.open_position()
        self.assertEqual(json.loads(entry.request_close_json(self.root, json.dumps(s), "bnfd1_" + "b" * 24, T0 + 1))["request"]["status"],
                         "REJECTED_UNKNOWN_PLAN")
        self.assertEqual(json.loads(entry.request_close_json(self.root, json.dumps(s), "nope", T0 + 1))["request"]["status"],
                         "REJECTED_MALFORMED_REQUEST")
        self.synth(T0, T0 + STEP)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        # a NEW request on a closed plan is the replay of the original, never a second close
        again = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 2 * STEP))
        self.assertTrue(again["request"]["replayed"])

    def test_hedged_close_stays_pending_without_both_quotes_then_closes_once(self):
        cands = entry.poll(self.root, settings(), T0)["candidates"]
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0, "includes_debit": False}
                  for c in cands if c["kind"] in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL")}
        s = settings(margin_evidence=margin, budgets=dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.0,
                                                          settings_source="SYNTHETIC_TEST_SETTINGS"))
        r = self.cycle(T0, s=s)
        plan = self.overview()[0]
        self.assertEqual(len(plan["instrument_keys"]), 2, plan["structure"])
        did, legs = plan["plan_id"], plan["instrument_keys"]
        reserved = entry.capital_state(s, self.overview(), T0)["reserved_rupees"]
        self.assertGreater(reserved, 0)
        self.synth(T0, T0 + STEP, drop_keys=(legs[1],))                               # one leg has no executable quote
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        self.assertEqual(res["request"]["status"], "CONSUMED")                        # intent durable, nothing closed
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")
        self.assertEqual(self.overview()[0]["exit_intent"]["trigger"], "EXIT_MANUAL")
        self.assertIsNone(self.overview()[0]["close"])
        self.assertEqual(entry.capital_state(s, self.overview(), T0 + STEP)["reserved_rupees"], reserved)   # still reserved
        again = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP + 500))
        self.assertTrue(again["request"]["replayed"])
        r2 = self.cycle(T0 + 2 * STEP, s=s)                                          # leg still missing: still pending, still ONE intent
        self.assertEqual(self.overview()[0]["status"], "EXIT_PENDING")
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("exit_intent__" + did), 1)
        self.synth(T0, T0 + 3 * STEP)                                                 # both quotes back
        r3 = self.cycle(T0 + 3 * STEP, s=s)
        c = self.overview()[0]
        self.assertEqual(c["status"], "CLOSED")
        self.assertEqual(set(c["close"]["exit_prices"]), set(legs))                   # both legs, one close
        self.assertEqual(close_req.get(self.root, did)["status"], "CLOSED")
        self.assertEqual(entry.capital_state(s, self.overview(), T0 + 3 * STEP)["reserved_rupees"], 0.0)
        self.cycle(T0 + 4 * STEP, s=s)
        self.assertEqual([x["key"] for x in outbox.pending(self.root)["rows"]].count("close__" + did), 1)


class Monitoring(Base):
    def test_stop_and_target_work_without_a_rate_artifacts_or_a_tight_market(self):
        s = settings()
        r = self.cycle(T0, s=s)
        did = r["decision_id"]
        fill = plans._read(entry.store_dir(self.root))["plans"][0]["admission"]["fills"][0]
        move = {fill["instrument_key"]: 600.0}
        # the NEW-ENTRY state fails three ways at once: no discount rate, no forecast artifact, and a very wide market
        shutil.rmtree(os.path.join(self.root, entry.ARTIFACT_DIR))
        broken = dict(s)
        broken.pop("rate"), broken.pop("rate_provenance")
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, T0 + STEP, points_by_key=move, widen=25.0))
        out = self.cycle(T0 + STEP, s=broken)
        self.assertEqual(out["card"]["action"], "WAIT")                               # nothing new is recommended...
        a = out["actions"][0]
        self.assertEqual(a["trigger"], "EXIT_TARGET", a)                              # ...but the position still exits on its target
        self.assertEqual(self.overview()[0]["status"], "CLOSED")

    def test_wide_market_blocks_an_entry_but_not_an_exit(self):
        s = settings(auto_admit_paper_entries=False)
        r = self.cycle(T0, s=s)
        self.assertEqual(r["card"]["action"], "ENTER")
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, T0 + 1000, widen=60.0))
        ent = self.admit(r["decision_id"], r["card"]["legs_signature"], s, T0 + 1000)
        self.assertEqual(ent["status"], "PENDING")                                    # entry book check refuses honestly
        self.assertIn("ADMISSION_EVIDENCE_INVALID", ent["reason"])
        self.assertEqual(self.overview(), [])


class ThesisJitter(Base):
    def _plan_and_quotes(self, now):
        write_device_files(self.root, shifted_quote_records(fixture_records(), T0, now))
        keys = self.overview()[0]["instrument_keys"]
        cap = entry.device.read_records(self.root, now)
        return plans._exec_quotes_from_captures(entry._quotes_source(cap), keys, now, entry.ev_v12_calendar.DEFAULT_CALENDAR)

    RS = {"basis": plans.CONTINUATION_BASIS, "mean": -50_000.0, "p10_var10": -60_000.0, "lcb_rupees": -1.0, "var10_rupees": -1.0}

    def monitor(self, now):
        q = self._plan_and_quotes(now)
        return synthetic_monitor(entry.store_dir(self.root), self.did, now_ms=now, leg_quotes=q,
                             fee_fn=entry.ev_v12_fees.one_side_fee, remaining_stats=dict(self.RS))

    def setUp(self):
        super().setUp()
        self.cycle(T0)
        self.did = self.overview()[0]["plan_id"]

    def test_296_second_successive_observations_confirm_a_thesis_break(self):
        a = self.monitor(T0 + 60_000)
        self.assertEqual(a["action"], "HOLD")                                         # first observation: not yet confirmed
        b = self.monitor(T0 + 60_000 + 296_000)                                       # a normal, jittered successor
        self.assertEqual((b["action"], b["trigger"]), ("EXIT", "EXIT_THESIS_INVALIDATED"))

    def test_duplicate_callback_is_not_a_second_observation(self):
        self.monitor(T0 + 60_000)
        dup = self.monitor(T0 + 60_000)                                               # same timestamp delivered twice
        self.assertEqual(dup["action"], "HOLD")

    def test_a_long_gap_is_not_successive(self):
        self.monitor(T0 + 60_000)
        late = self.monitor(T0 + 60_000 + 700_000)                                    # > 2 cadences
        self.assertEqual(late["action"], "HOLD")

    def test_a_too_quick_second_callback_is_not_successive(self):
        self.monitor(T0 + 60_000)
        quick = self.monitor(T0 + 60_000 + 100_000)                                   # < half a cadence
        self.assertEqual(quick["action"], "HOLD")


if __name__ == "__main__":
    unittest.main()
