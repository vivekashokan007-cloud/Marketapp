"""Approved offline exit behaviour (owner, 2026-12-07). While the server is unreachable a managed position with fresh executable quotes for EVERY leg
is exited provisionally -- observed trigger, quote evidence, timestamp, durable id -- capital stays reserved and P&L unrealized until the server
confirms THAT close. Without executable quotes the observed trigger / manual request is recorded durably and waits. Nothing is fabricated or
back-dated. On reconnect the original operation is confirmed, a pre-cessation fill stays valid after expiry, a request with no pre-cessation fill
follows settlement, another device's close is resolved visibly, and capital is released / one outcome is realized exactly once."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings, STEP  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402


def ist(h, m, s=0, day=(2026, 12, 29)):
    return ms.ist_to_ms(datetime(*day, h, m, s, tzinfo=IST))


class Offline(Base):
    online = False

    def open_plan(self, s=None):
        s = s or settings()
        s["paper_account"] = dict(s["paper_account"], as_of_ms=T0 - 1)          # the balance is as-of BEFORE this trade: its confirmed P&L counts
        self.cycle(T0, s=s)
        return s, self.overview()[0]["plan_id"]

    def close_at(self, s, did, t, **synth):
        self.synth(T0, t - 1000, **synth)
        return json.loads(entry.request_close_json(self.root, json.dumps(s), did, t))

    def test_outage_with_fresh_quotes_closes_provisionally_keeps_capital_reserved_and_pnl_unrealized(self):
        s, did = self.open_plan()
        reserved = entry.capital_state(s, self.overview(), T0)["reserved_rupees"]
        res = self.close_at(s, did, T0 + STEP)
        self.assertEqual(res["request"]["status"], "CLOSED")
        plan = plans.get_plan(entry.store_dir(self.root), did)
        c = plan["close"]
        self.assertEqual(plan["close_confirmation"]["state"], "PENDING")
        self.assertEqual(c["closed_ms"], T0 + STEP)                                                    # the OBSERVED time, never back/forward-dated
        self.assertEqual(sorted(c["exit_fills"]), sorted(plans._ec(plan)["legs"][i]["instrument_key"] for i in range(len(plans._ec(plan)["legs"]))))
        self.assertTrue(all(f.get("bid") and f.get("ask") for f in c["exit_fills"].values()))          # quote evidence is on the close
        cs = entry.capital_state(s, self.overview(), T0 + STEP)
        self.assertEqual(cs["reserved_rupees"], reserved)                                               # still reserved
        self.assertEqual(cs["realized_since_rupees"], 0.0)                                              # provisional: not in the balance
        rows, _ = entry.review_outcomes(self.root, "2026-12-04")
        self.assertEqual([(r["status"], r["net_pnl"]) for r in rows], [("CLOSE_PENDING_CONFIRMATION", None)])
        self.assertEqual(rows[0]["provisional_net_pnl"], c["net_rupees"])
        # the owner's durable close operation exists and is the sealed one
        self.assertEqual([r["kind"] for r in outbox.pending(self.root)["rows"]].count("close"), 1)

    def test_process_death_keeps_the_provisional_state_and_no_second_close_or_admission_appears(self):
        s, did = self.open_plan()
        self.close_at(s, did, T0 + STEP)
        before = plans.get_plan(entry.store_dir(self.root), did)
        again = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP + 5000))   # restart: the same request replays
        self.assertTrue(again["request"]["replayed"])
        after = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((after["close"], after["close_confirmation"]), (before["close"], before["close_confirmation"]))
        r = self.cycle(T0 + 2 * STEP, s=s)                                                              # the next poll must not re-admit the same legs
        self.assertEqual(len([p for p in self.overview() if p["plan_id"] == did]), 1)
        self.assertEqual(entry.capital_state(s, self.overview(), T0 + 2 * STEP)["realized_since_rupees"], 0.0)

    def test_without_executable_quotes_the_request_is_recorded_and_waits_with_no_fill(self):
        from test_bnf_capital_close_v1 import SYNTHETIC_BUDGETS
        cands = entry.poll(self.root, settings(), T0)["candidates"]
        margin = {c["candidate_id"]: {"required_margin_rupees": 40000.0, "as_of_ms": T0, "includes_debit": False}
                  for c in cands if c["kind"] in ("BULL_CALL", "BEAR_PUT", "BULL_PUT", "BEAR_CALL")}
        s = settings(margin_evidence=margin, budgets=dict(SYNTHETIC_BUDGETS, max_worst_case_loss_rupees=12000.0, settings_source="SYNTHETIC_TEST_SETTINGS"))
        self.cycle(T0, s=s)
        plan = self.overview()[0]
        did, legs = plan["plan_id"], plan["instrument_keys"]
        self.synth(T0, T0 + STEP, drop_keys=(legs[1],))
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["status"], p["exit_intent"]["trigger"], p["exit_intent"]["first_ms"], p["close"]), ("EXIT_PENDING", "EXIT_MANUAL", T0 + STEP, None))
        self.assertIsNone(p.get("close_confirmation"))                                                   # nothing was filled, nothing is provisional
        self.synth(T0, T0 + 2 * STEP)                                                                    # quotes return: it closes at the NEW time with new fills
        self.cycle(T0 + 2 * STEP, s=s)
        c = plans.get_plan(entry.store_dir(self.root), did)["close"]
        self.assertEqual(c["closed_ms"], T0 + 2 * STEP)

    def test_reconnect_confirms_the_original_operation_once_releases_capital_once_and_realizes_one_outcome_in_its_fill_session(self):
        s, did = self.open_plan()
        self.close_at(s, did, T0 + STEP)
        store = entry.store_dir(self.root)
        net = plans.get_plan(store, did)["close"]["net_rupees"]
        a = json.loads(entry.record_close_confirmation_json(self.root, did, "CONFIRMED", "SERVER_STORED", T0 + STEP + 60_000))
        b = json.loads(entry.record_close_confirmation_json(self.root, did, "CONFIRMED", "SERVER_STORED", T0 + STEP + 90_000))     # duplicate retry
        self.assertEqual((a["status"], b["status"]), ("RECORDED", "UNCHANGED"))
        cs = entry.capital_state(s, self.overview(), T0 + 2 * STEP)
        self.assertEqual((cs["reserved_rupees"], round(cs["realized_since_rupees"], 6)), (0.0, round(net, 6)))
        rows, _ = entry.review_outcomes(self.root, "2026-12-04")
        self.assertEqual([(r["status"], r["net_pnl"], r["exit_date"]) for r in rows], [("CLOSED", net, "2026-12-04")])      # the ORIGINAL fill session
        self.assertEqual(sum(1 for d in ("2026-12-04", "2026-12-05", "2026-12-07") for r in entry.review_outcomes(self.root, d)[0] if r["status"] == "CLOSED"), 1)

    def test_a_pre_cessation_fill_is_confirmed_after_expiry_without_becoming_a_settlement(self):
        s, did = self.open_plan()
        t_fill = ist(15, 29, 58)                                                                         # 2s before the 15:30 expiry cessation
        res = self.close_at(s, did, t_fill)
        self.assertEqual(res["request"]["status"], "CLOSED")
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "PENDING")
        out = json.loads(entry.record_close_confirmation_json(self.root, did, "CONFIRMED", "SERVER_STORED", ist(16, 30)))   # server reachable only after expiry
        self.assertEqual(out["status"], "RECORDED")
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["status"], p["close"]["mode"] if p["close"].get("mode") else "MARKET_EXIT", p["close"]["closed_ms"]), ("CLOSED", "MARKET_EXIT", t_fill))
        self.assertNotIn("SETTLEMENT_PENDING", [u["kind"] for u in p["updates"]])
        rows, _ = entry.review_outcomes(self.root, "2026-12-29")
        self.assertEqual([(r["status"], r["close_mode"]) for r in rows], [("CLOSED", "MARKET_EXIT")])

    def test_a_request_with_no_valid_pre_cessation_fill_follows_settlement(self):
        s, did = self.open_plan()
        res = self.close_at(s, did, ist(15, 30, 0))
        self.assertEqual(res["action"]["action"], "SETTLEMENT_PENDING")
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["status"], p["close"]), ("SETTLEMENT_PENDING", None))                       # no fill invented after cessation
        self.assertIsNone(p.get("close_confirmation"))

    def test_another_devices_close_wins_visibly_and_this_phones_provisional_close_is_kept_as_superseded(self):
        s, did = self.open_plan()
        self.close_at(s, did, T0 + STEP)                                                                 # this phone: provisional close at T0+STEP
        # a second device (same account, same decision) closed LATER and reached the server first
        other = tempfile.mkdtemp(prefix="other_dev_")
        self.addCleanup(shutil.rmtree, other, True)
        shutil.copytree(self.root, os.path.join(other, "d"))
        o = os.path.join(other, "d")
        shutil.rmtree(os.path.join(o, "bnf_decision_v1"), ignore_errors=True)
        shutil.rmtree(os.path.join(o, "bnf_sync_outbox_v1"), ignore_errors=True)
        self.synth(T0, T0 + 3 * STEP)
        shutil.copytree(self.root, os.path.join(other, "src"), dirs_exist_ok=True)
        dev = type("D", (Base,), {"runTest": lambda self: None})()
        dev.setUp()
        self.addCleanup(dev.tearDown)
        dev.online = True
        dev.cycle(T0, s=s)
        dev.synth(T0, T0 + 3 * STEP - 1000)
        json.loads(entry.request_close_json(dev.root, json.dumps(s), did, T0 + 3 * STEP))
        server = [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(dev.root)["rows"]]
        mine = plans.get_plan(entry.store_dir(self.root), did)["close"]
        theirs = plans.get_plan(entry.store_dir(dev.root), did)["close"]
        self.assertNotEqual((mine["closed_ms"], mine["net_rupees"]), (theirs["closed_ms"], theirs["net_rupees"]))        # same plan, different fills
        # this phone's upload is refused as a conflict -> visible state, capital STILL reserved, no realized outcome
        entry.record_close_confirmation_json(self.root, did, "CONFLICT", "HTTP_400:BNF_EVENT_PAYLOAD_IMMUTABLE", T0 + 4 * STEP)
        self.assertEqual(restore.status(self.root, T0 + 4 * STEP)["needed"], True)                       # a re-read of the server record was requested
        cs = entry.capital_state(s, self.overview(), T0 + 4 * STEP)
        self.assertGreater(cs["reserved_rupees"], 0)
        self.assertEqual([r["status"] for r in entry.review_outcomes(self.root, "2026-12-04")[0]], ["CLOSE_CONFLICT"])
        # the restore adopts the SERVER's close; the local one stays on the plan as superseded
        res = restore.restore(entry.store_dir(self.root), server, T0 + 5 * STEP)
        self.assertEqual([a["to"] for a in res["advanced"]], ["CLOSED_SERVER_CLOSE_ADOPTED"])
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["close"]["closed_ms"], p["close_confirmation"]["state"], p["close_confirmation"]["source"]), (theirs["closed_ms"], "CONFIRMED", "SERVER_CLOSE_ADOPTED"))
        self.assertEqual([x["closed_ms"] for x in p["superseded_closes"]], [mine["closed_ms"]])
        cs2 = entry.capital_state(s, self.overview(), T0 + 5 * STEP)
        self.assertEqual((cs2["reserved_rupees"], round(cs2["realized_since_rupees"], 6)), (0.0, round(theirs["net_rupees"], 6)))      # ONE realized outcome
        rows = entry.review_outcomes(self.root, "2026-12-04")[0]
        self.assertEqual([(r["status"], r["net_pnl"]) for r in rows], [("CLOSED", theirs["net_rupees"])])
        again = restore.restore(entry.store_dir(self.root), server, T0 + 6 * STEP)                       # repeating changes nothing
        self.assertEqual(again["advanced"], [])

    def test_a_confirmed_close_is_never_turned_into_a_conflict(self):
        s, did = self.open_plan()
        self.close_at(s, did, T0 + STEP)
        entry.record_close_confirmation_json(self.root, did, "CONFIRMED", "SERVER_STORED", T0 + STEP + 1)
        r = json.loads(entry.record_close_confirmation_json(self.root, did, "CONFLICT", "LATE_DUPLICATE_REFUSAL", T0 + STEP + 2))
        self.assertEqual(r["status"], "UNCHANGED")
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "CONFIRMED")


class CloseRowVerdicts(Base):
    online = False

    def provisional(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        self.synth(T0, T0 + STEP - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        return s, did

    def sealed(self, did):
        p = plans.get_plan(entry.store_dir(self.root), did)
        return restore.seal_close(did, p["admission"], p["close"])

    def test_stored_close_is_confirmed_before_the_row_may_be_removed_and_the_call_is_idempotent(self):
        s, did = self.provisional()
        a = json.loads(entry.close_row_outcome_json(self.root, did, "STORED", "", T0 + STEP + 1))
        b = json.loads(entry.close_row_outcome_json(self.root, did, "STORED", "", T0 + STEP + 2))
        self.assertEqual((a["action"], a["status"], b["action"], b["status"]), ("ACK", "RECORDED", "ACK", "UNCHANGED"))
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "CONFIRMED")

    def test_an_unreadable_local_state_is_a_retry_never_an_ack(self):
        r = json.loads(entry.close_row_outcome_json(self.root, "bnfd1_" + "9" * 24, "STORED", "", T0))
        self.assertEqual(r["action"], "RETRY")

    def test_other_permanent_errors_keep_the_close_pending_and_record_the_actual_cause(self):
        s, did = self.provisional()
        r = json.loads(entry.close_row_outcome_json(self.root, did, "REFUSED", "HTTP_400:BNF_EVENT_ORDER:ADMISSION_REQUIRED_BEFORE_CLOSE", T0 + STEP + 1))
        self.assertEqual(r["action"], "QUARANTINE")
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual(p["close_confirmation"]["state"], "PENDING")                                  # NOT a conflict, NOT confirmed
        self.assertIn("ADMISSION_REQUIRED_BEFORE_CLOSE", p["close_confirmation"]["last_error"])
        note = entry._state_note(dict(plans.plan_overview(entry.store_dir(self.root))[0], status="CLOSED"))
        self.assertIn("the server refused it", note)

    def test_immutable_refusal_with_an_identical_stored_close_is_a_lost_response_and_confirms(self):
        s, did = self.provisional()
        self.assertEqual(json.loads(entry.close_row_outcome_json(self.root, did, "REFUSED", "HTTP_400:BNF_EVENT_PAYLOAD_IMMUTABLE", T0 + STEP + 1))["action"], "RECONCILE")
        page = json.dumps([{"payload": self.sealed(did)}])
        r = json.loads(entry.reconcile_close_conflict_json(self.root, did, page, T0 + STEP + 2))
        self.assertEqual((r["action"], r["state"]), ("ACK", "CONFIRMED"))
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["reason"], "SERVER_STORED_IDENTICAL")

    def test_immutable_refusal_with_a_different_stored_close_is_a_conflict_and_requests_a_reread(self):
        s, did = self.provisional()
        other = dict(self.sealed(did)); other["close"] = dict(other["close"], closed_ms=other["close"]["closed_ms"] + 90_000, net_rupees=1.5)
        r = json.loads(entry.reconcile_close_conflict_json(self.root, did, json.dumps([{"payload": other}]), T0 + STEP + 2))
        self.assertEqual((r["action"], r["state"]), ("QUARANTINE", "CONFLICT"))
        self.assertTrue(restore.status(self.root, T0 + STEP + 3)["needed"])

    def test_an_unreadable_stored_event_decides_nothing(self):
        s, did = self.provisional()
        for page in ("", "not json", "[]", "[{}]"):
            self.assertEqual(json.loads(entry.reconcile_close_conflict_json(self.root, did, page, T0 + STEP + 2))["action"], "RETRY")
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "PENDING")


class RestoreConfirmsAnIdenticalServerClose(Base):
    """Reported defect: a locally PENDING close whose retry row is gone and whose IDENTICAL close the server holds stayed PENDING (reservation held)
    forever through repeated restores (the two CLOSED records fell through to already_present)."""
    online = False

    def offline_close_with_server_copy(self):
        s = settings()
        s["paper_account"] = dict(s["paper_account"], as_of_ms=T0 - 1)
        self.cycle(T0, s=s)                                                          # server-confirmed entry (stand-in server)
        did = self.overview()[0]["plan_id"]
        self.synth(T0, T0 + STEP - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))       # offline close on fresh quotes -> PENDING
        server = [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(self.root)["rows"]]
        close_row = next(r for r in outbox.pending(self.root)["rows"] if r["kind"] == "close")
        outbox.ack(self.root, close_row["key"])                                              # the retry row is gone
        return s, did, server

    def test_pending_close_with_the_identical_server_event_is_confirmed_once_and_releases_the_reservation_once(self):
        s, did, server = self.offline_close_with_server_copy()
        store = entry.store_dir(self.root)
        before = plans.get_plan(store, did)
        net = before["close"]["net_rupees"]
        self.assertEqual(before["close_confirmation"]["state"], "PENDING")
        self.assertGreater(entry.capital_state(s, self.overview(), T0 + 2 * STEP)["reserved_rupees"], 0)       # the reported symptom
        r1 = restore.apply_rows(self.root, server, T0 + 2 * STEP)
        self.assertEqual([(a["from"], a["to"]) for a in r1["advanced"]], [("CLOSED_PROVISIONAL", "CLOSED_CONFIRMED")])
        self.assertEqual((r1["conflicts"], r1["refused"]), ([], {}))
        after = plans.get_plan(store, did)
        self.assertEqual(after["close_confirmation"]["state"], "CONFIRMED")
        self.assertEqual(after["close"], before["close"])                                    # fill evidence, fees, net, time: untouched
        self.assertEqual(after["admission"], before["admission"])
        cs = entry.capital_state(s, self.overview(), T0 + 3 * STEP)
        self.assertEqual((cs["reserved_rupees"], round(cs["realized_since_rupees"], 6)), (0.0, round(net, 6)))   # released once, realized once
        rows = entry.review_outcomes(self.root, "2026-12-04")[0]
        self.assertEqual([(x["status"], x["net_pnl"], x["exit_date"]) for x in rows], [("CLOSED", net, "2026-12-04")])  # original fill session
        # a second (and third) restore changes nothing: still released once, one outcome, same chain
        chain = [u["hash"] for u in after["updates"]]
        r2 = restore.apply_rows(self.root, server, T0 + 4 * STEP)
        restore.apply_rows(self.root, server, T0 + 5 * STEP)
        self.assertEqual((r2["advanced"], r2["conflicts"], r2["refused"]), ([], [], {}))
        again = plans.get_plan(store, did)
        self.assertEqual([u["hash"] for u in again["updates"]], chain)
        cs2 = entry.capital_state(s, self.overview(), T0 + 6 * STEP)
        self.assertEqual((cs2["reserved_rupees"], round(cs2["realized_since_rupees"], 6)), (0.0, round(net, 6)))
        self.assertEqual(len(entry.review_outcomes(self.root, "2026-12-04")[0]), 1)

    def test_an_already_confirmed_close_is_left_exactly_as_it_is(self):
        s, did, server = self.offline_close_with_server_copy()
        entry.record_close_confirmation_json(self.root, did, "CONFIRMED", "SERVER_STORED", T0 + STEP + 10)
        store = entry.store_dir(self.root)
        before = plans.get_plan(store, did)
        r = restore.apply_rows(self.root, server, T0 + 2 * STEP)
        self.assertEqual((r["advanced"], r["conflicts"], r["refused"], r["already_present"]), ([], [], {}, [did]))
        self.assertEqual(plans.get_plan(store, did), before)

    def test_a_conflict_state_close_with_the_identical_server_event_is_confirmed(self):
        s, did, server = self.offline_close_with_server_copy()
        entry.record_close_confirmation_json(self.root, did, "CONFLICT", "HTTP_400:BNF_EVENT_PAYLOAD_IMMUTABLE", T0 + STEP + 10)
        r = restore.apply_rows(self.root, server, T0 + 2 * STEP)
        self.assertEqual([(a["from"], a["to"]) for a in r["advanced"]], [("CLOSED_PROVISIONAL", "CLOSED_CONFIRMED")])
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "CONFIRMED")

    def test_a_different_server_close_still_follows_the_conflict_adoption_path(self):
        s, did, server = self.offline_close_with_server_copy()
        other = []
        for row in server:
            if row["kind"] == "close":
                p = json.loads(json.dumps(row["payload"]))
                p["close"]["closed_ms"] += 90_000
                other.append(dict(row, payload=p))
            else:
                other.append(row)
        r = restore.apply_rows(self.root, other, T0 + 2 * STEP)
        # a tampered/different close is verified against the sealed admission: it is REFUSED (never adopted unproven) and the local close is untouched
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["close_confirmation"]["state"], "PENDING")
        self.assertTrue(r["refused"] or r["conflicts"] or r["advanced"] == [])


class Disclosure(unittest.TestCase):
    def test_post_1530_limitation_is_disclosed_only_in_its_window_and_states_what_still_works(self):
        import ev_v12_calendar
        d = entry._session_disclosures(ist(15, 35, day=(2026, 12, 7)), ev_v12_calendar.DEFAULT_CALENDAR)
        self.assertEqual([x["code"] for x in d], ["POST_1530_NO_NEW_FORECAST"])
        self.assertIn("manual Paper stays available", d[0]["text"])
        self.assertEqual(entry._session_disclosures(ist(14, 0, day=(2026, 12, 7)), ev_v12_calendar.DEFAULT_CALENDAR), [])
        self.assertEqual(entry._session_disclosures(ist(15, 50, day=(2026, 12, 7)), ev_v12_calendar.DEFAULT_CALENDAR), [])
        self.assertEqual(entry._session_disclosures(ist(15, 35, day=(2026, 12, 6)), ev_v12_calendar.DEFAULT_CALENDAR), [])       # Sunday

    def test_state_notes_are_accurate_about_what_is_not_final(self):
        base = {"status": "CLOSED", "close_confirmation": {"state": "PENDING"}}
        self.assertIn("awaiting server confirmation", entry._state_note(base))
        self.assertIn("CONFLICT", entry._state_note(dict(base, close_confirmation={"state": "CONFLICT"})))
        self.assertIsNone(entry._state_note({"status": "CLOSED", "close_confirmation": {"state": "CONFIRMED"}}))
        self.assertIn("NOT A POSITION", entry._state_note({"status": plans.ADMISSION_REJECTED, "server_admission": {"reason": "X"}}))


if __name__ == "__main__":
    unittest.main()
