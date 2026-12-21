"""A managed position opens ONLY after the server accepted its admission (owner, 2026-12-07). Until then an entry is a durable REQUEST with
sealed evidence: it reserves capital (no overspend by a second tap) but is never monitored, never exited, never announced as a position, never an
evening outcome. One local transition to OPEN follows the server's acceptance -- including recovery after a lost response -- and an unsent or
expired request is void, separately from an admission the server already committed."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings, STEP, OFF  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402

PY = os.path.abspath(os.path.join(HERE, ".."))


class Pending(Base):
    server_admits = False                      # the server does not answer: every entry stays a request

    def request(self, s=None):
        s = s or settings()
        r = self.cycle(T0, s=s)
        return s, r["decision_id"], r

    def status(self, did):
        return next(p["status"] for p in self.overview() if p["plan_id"] == did)

    def reserved(self, s, now=T0):
        return entry.capital_state(s, self.overview(), now)["reserved_rupees"]

    # ------------------------------------------------------------------------------------------------------------- auto-admit while offline
    def test_auto_admit_without_the_server_creates_a_request_not_a_position(self):
        s, did, r = self.request()
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertEqual(r["events"], ["decision:" + did, "admission_requested:" + did])           # NOT "admission:" (position opened)
        self.assertEqual(r["card"]["admission"]["status"], "ADMISSION_PENDING")
        self.assertNotEqual(r["card"]["state"], "HOLD")                                              # the card does not claim a monitored position
        pos = next(p for p in r["card"]["positions"] if p["plan_id"] == did)
        self.assertIn("ENTRY REQUESTED, NOT YET A POSITION", pos["state_note"])
        self.assertGreater(self.reserved(s), 0)                                                      # capital is held from the request on
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])                      # evening count: nothing yet
        rows = {x["kind"] for x in outbox.pending(self.root)["rows"]}
        self.assertEqual(rows, {"decision", "admission"})                                            # immutable evidence is durable BEFORE any send
        plan = plans.get_plan(entry.store_dir(self.root), did)
        adm = plan["admission"]
        exp = adm["request"]["expires_ms"]
        self.assertLessEqual(exp - adm["request"]["requested_ms"], plans.ADMISSION_REQUEST_TTL_MS)
        self.assertLess(exp, plans._policy_ticks(plan['decision'])[0])
        for fill in adm['fills']:
            from datetime import datetime
            self.assertLessEqual(exp, int(datetime.fromisoformat(fill['snapshot_ts']).timestamp()*1000) + 90_000)

    def test_request_expiry_respects_oldest_fill_and_first_tick(self):
        from datetime import datetime, timezone
        t = 1_790_000_000_000
        dec = {'entry_provenance': {'cutoff_ms': t-20_000, 'economics_basis': {'path_model': {'tick_ms': [t+40_000]}}},
               'exit_contract': {'deadline_ms': t+100_000}}
        stamp = lambda n: datetime.fromtimestamp(n / 1000, timezone.utc).isoformat()
        fill = {'snapshot_ts': stamp(t-80_000), 'snapshot_receipt_ms': t-75_000}
        self.assertEqual(plans._admission_expiry(dec, {'a': fill}, t), t+10_000)
        fill2 = {'snapshot_ts': stamp(t), 'snapshot_receipt_ms': t}
        self.assertEqual(plans._admission_expiry(dec, {'a': fill2}, t), t+39_999)
        self.assertEqual(plans._admission_expiry(dec, {'a': fill2, 'b': fill}, t), t+10_000)
        with self.assertRaisesRegex(plans.PlanError, 'REQUEST_CLOCK_INVALID'):
            plans._admission_expiry(dec, {'a': dict(fill2, snapshot_receipt_ms=t+1)}, t)

    def test_a_pending_entry_is_never_monitored_exited_or_realized(self):
        s, did, _ = self.request()
        for k in range(1, 6):                                                                         # many ticks, quotes moving: no exit may fire
            self.synth(T0, T0 + k * 5_000)
            r = self.cycle(T0 + k * 5_000, s=s)
            self.assertEqual([a for a in r["actions"] if a.get("plan_id") == did], [], r["actions"])
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 40_000))        # even a manual 'close now' cannot exit a request
        self.assertIsNone(plans.get_plan(entry.store_dir(self.root), did)["close"])
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertEqual(entry.capital_state(s, self.overview(), T0 + 40_000)["realized_since_rupees"], 0.0)
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])

    def test_a_second_tap_or_cycle_cannot_double_spend_while_a_request_is_pending(self):
        s, did, _ = self.request()
        r2 = self.cycle(T0 + 2_000, s=s)                                                              # the same legs recommended again
        self.assertEqual(len([p for p in self.overview()]), 1)
        self.assertEqual(r2["card"]["admission"]["status"], "REFUSED")
        self.assertEqual(r2["card"]["admission"]["reason"], "DUPLICATE_OPEN_LEGS")

    # ------------------------------------------------------------------------------------------------------------- confirmation
    def test_confirmation_is_one_transition_to_open_then_it_is_monitored_announced_and_counted(self):
        s, did, _ = self.request()
        reserved = self.reserved(s)
        res = entry.apply_admission_result(self.root, did, {"status": "ADMITTED"}, T0 + 3_000)
        self.assertEqual((res["action"], res["state"], res["events"]), ("ACK", "CONFIRMED", ["admission:" + did]))
        self.assertEqual(self.status(did), "OPEN")
        self.assertEqual(self.reserved(s), reserved)                                                  # reservation unchanged by confirmation
        again = entry.apply_admission_result(self.root, did, {"status": "ALREADY_ADMITTED"}, T0 + 4_000)
        self.assertEqual((again["events"], again["status"]), ([], "UNCHANGED"))                       # no second transition, no second notice
        rows, _ = entry.review_outcomes(self.root, "2026-12-04")
        self.assertEqual([x["status"] for x in rows], ["OPEN"])                                      # NOW it is counted (unresolved, once)
        self.synth(T0, T0 + STEP - 1000)
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))          # now it can be managed and exited
        self.assertEqual(res["request"]["status"], "CLOSED")

    def test_response_lost_after_the_server_committed_is_recovered_by_lookup_even_after_expiry(self):
        s, did, _ = self.request()
        exp = plans.get_plan(entry.store_dir(self.root), did)["admission"]["request"]["expires_ms"]
        outbox.mark_failed(self.root, "admission__" + did, "NETWORK_UNAVAILABLE", T0 + 1_000)         # the send happened; no answer came back
        row_attempts = next(r["attempts"] for r in outbox.pending(self.root)["rows"] if r["kind"] == "admission")
        self.assertEqual(entry.admission_gate(self.root, did, row_attempts, exp - 1)["action"], "SEND")
        self.assertEqual(entry.admission_gate(self.root, did, row_attempts, exp + 1)["action"], "WAIT")               # inside the clock skew
        g = entry.admission_gate(self.root, did, row_attempts, exp + plans.ADMISSION_CLOCK_SKEW_MS + 1)
        self.assertEqual((g["action"], g["operation_id"]), ("LOOKUP", plans.get_plan(entry.store_dir(self.root), did)["admission"]["admission_id"]))
        res = entry.apply_admission_lookup(self.root, did, True, exp + 60_000)                         # the server HOLDS it: it is a position
        self.assertEqual((res["state"], res["events"], self.status(did)), ("CONFIRMED", ["admission:" + did], "OPEN"))

    def test_lookup_finding_nothing_after_expiry_voids_the_request_and_releases_capital(self):
        s, did, _ = self.request()
        exp = plans.get_plan(entry.store_dir(self.root), did)["admission"]["request"]["expires_ms"]
        res = entry.apply_admission_lookup(self.root, did, False, exp + plans.ADMISSION_CLOCK_SKEW_MS + 1)
        self.assertEqual((res["state"], self.status(did)), ("EXPIRED", plans.ADMISSION_EXPIRED))
        self.assertEqual(self.reserved(s, exp + 60_000), 0.0)
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])

    # ------------------------------------------------------------------------------------------------------------- stale / offline requests
    def test_a_stale_offline_request_never_becomes_a_new_managed_trade_on_reconnect(self):
        s, did, _ = self.request()
        exp = plans.get_plan(entry.store_dir(self.root), did)["admission"]["request"]["expires_ms"]
        g = entry.admission_gate(self.root, did, 0, exp + 5 * 60_000)
        self.assertEqual(g["action"], "LOOKUP")
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertGreater(self.reserved(s, exp + 5 * 60_000), 0.0)
        entry.apply_admission_lookup(self.root, did, False, exp + 5 * 60_000)
        self.assertEqual(self.status(did), plans.ADMISSION_EXPIRED)
        self.assertEqual(self.reserved(s, exp + 5 * 60_000), 0.0)
        # even if a late 'accepted' verdict somehow arrives it can only be a server-held admission; the gate has dropped the unsent row
        self.assertEqual(entry.admission_gate(self.root, did, 0, exp + 6 * 60_000)["action"], "DROP")
        pos = next(p for p in entry._positions_view(self.root)[1] if p["plan_id"] == did)
        self.assertIn("expired before the server accepted it", pos["state_note"])
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])

    def test_crash_after_server_commit_before_attempt_record_is_reconciled(self):
        s, did, _ = self.request()
        exp = plans.get_plan(entry.store_dir(self.root), did)["admission"]["request"]["expires_ms"]
        self.assertEqual(entry.admission_gate(self.root, did, 0, exp + 1)["action"], "WAIT")
        self.assertEqual(entry.admission_gate(self.root, did, 0, exp + plans.ADMISSION_CLOCK_SKEW_MS + 1)["action"], "LOOKUP")
        self.assertGreater(self.reserved(s), 0)
        entry.apply_admission_lookup(self.root, did, True, exp + plans.ADMISSION_CLOCK_SKEW_MS + 1)
        self.assertEqual(self.status(did), "OPEN")

    def test_recovery_request_requires_the_exact_local_admission(self):
        _, did, _ = self.request()
        row = next(r for r in outbox.pending(self.root)["rows"] if r["kind"] == "admission")
        body = json.loads(row["body_json"])
        op = body["admission"]["admission_id"]
        check = lambda event, operation=op: json.loads(entry.validate_admission_recovery_json(self.root, did, operation, event))
        self.assertTrue(check(row["body_json"])["valid"])
        body["admission"]["request"]["expires_ms"] -= 1
        self.assertFalse(check(json.dumps(body))["valid"])
        self.assertFalse(check(row["body_json"], "other-operation")["valid"])
        self.assertFalse(check("not-json")["valid"])

    def test_missing_outbox_rows_are_rebuilt_from_verified_pending_plan(self):
        s, did, _ = self.request()
        before = {r['kind']: r['body_json'] for r in outbox.pending(self.root)['rows']}
        self.assertEqual(set(before), {'decision', 'admission'})
        outbox.ack(self.root, 'decision__' + did)
        outbox.ack(self.root, 'admission__' + did)
        result = entry.recover_pending_admission_outbox(self.root, T0 + 1000)
        self.assertEqual(result['recovered'], [did])
        rows = outbox.pending(self.root)['rows']
        self.assertEqual([r['kind'] for r in rows], ['decision', 'admission'])
        self.assertEqual({r['kind']: r['body_json'] for r in rows}, before)
        self.assertGreater(self.reserved(s), 0)
        self.assertEqual(entry.recover_pending_admission_outbox(self.root, T0 + 2000)['recovered'], [])

    def test_missing_admission_does_not_overwrite_quarantined_evidence(self):
        s, did, _ = self.request()
        outbox.ack(self.root, 'admission__' + did)
        outbox.quarantine(self.root, 'decision__' + did, 'IMMUTABLE_CONFLICT', T0 + 100)
        result = entry.recover_pending_admission_outbox(self.root, T0 + 1000)
        self.assertEqual(result['blocked'], [did])
        self.assertEqual(outbox.pending(self.root)['rows'], [])
        self.assertGreater(self.reserved(s), 0)

    def test_quarantined_decision_cannot_send_admission_but_expired_plan_can_reconcile(self):
        s, did, _ = self.request()
        plan = plans.get_plan(entry.store_dir(self.root), did)
        exp = plan["admission"]["request"]["expires_ms"]
        self.assertTrue(outbox.quarantine(self.root, "decision__" + did, "HTTP_400", T0 + 100))
        self.assertEqual(entry.admission_gate(self.root, did, 0, T0 + 200)["action"], "WAIT")
        rows = lambda t: json.loads(entry.pending_blocked_reconciliations_json(self.root, t))["rows"]
        self.assertEqual(rows(exp + 1), [])
        row, = rows(exp + plans.ADMISSION_CLOCK_SKEW_MS + 1)
        self.assertFalse(row["absence_only"])
        self.assertTrue(json.loads(entry.validate_admission_recovery_json(
            self.root, did, row["operation_id"], row["body_json"]))["valid"])
        self.assertGreater(self.reserved(s), 0)
        entry.apply_admission_lookup(self.root, did, False, exp + 60_000)
        self.assertEqual(self.reserved(s, exp + 60_000), 0)
        self.assertEqual(rows(exp + 60_001), [])
        self.assertEqual(len(outbox.conflicts(self.root)), 1)

    def test_quarantined_oversize_admission_uses_absence_only_identity(self):
        from unittest.mock import patch
        s, did, _ = self.request()
        plan = plans.get_plan(entry.store_dir(self.root), did)
        now = plan["admission"]["request"]["expires_ms"] + plans.ADMISSION_CLOCK_SKEW_MS + 1
        outbox.quarantine(self.root, "admission__" + did, "OVERSIZE", T0 + 100)
        with patch.object(outbox, "MAX_BODY_BYTES", 512):
            row, = json.loads(entry.pending_blocked_reconciliations_json(self.root, now))["rows"]
            self.assertTrue(row["absence_only"])
            self.assertLess(len(row["body_json"]), 512)
            self.assertTrue(json.loads(entry.validate_admission_recovery_json(
                self.root, did, row["operation_id"], row["body_json"], True))["valid"])
            self.assertFalse(json.loads(entry.validate_admission_recovery_json(
                self.root, did, row["operation_id"], row["body_json"]))["valid"])
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertGreater(self.reserved(s, now), 0)
        self.assertEqual(len(outbox.conflicts(self.root)), 1)

    def test_corrupt_admission_file_retained_and_expired_lookup_work_recovered(self):
        s, did, _ = self.request()
        path = os.path.join(self.root, outbox.DIRECTORY, "admission__" + did + ".json")
        with open(path, "w") as f:
            f.write("corrupt")
        plan = plans.get_plan(entry.store_dir(self.root), did)
        now = plan["admission"]["request"]["expires_ms"] + plans.ADMISSION_CLOCK_SKEW_MS + 1
        result = entry.recover_pending_admission_outbox(self.root, now)
        self.assertEqual(result["blocked"], [did])
        row, = json.loads(entry.pending_blocked_reconciliations_json(self.root, now))["rows"]
        self.assertEqual(row["decision_id"], did)
        with open(path) as f:
            self.assertEqual(f.read(), "corrupt")
        self.assertGreater(self.reserved(s, now), 0)

    def test_checksummed_but_mismatched_row_never_proves_local_admission(self):
        s, did, _ = self.request()
        plan = plans.get_plan(entry.store_dir(self.root), did)
        now = plan["admission"]["request"]["expires_ms"] + plans.ADMISSION_CLOCK_SKEW_MS + 1
        body = entry._sealed_admission_event(plan)
        body = json.loads(json.dumps(body))
        body["decision_hash"] = "different-immutable-event"
        outbox.enqueue(self.root, "admission", did, body, T0 + 100)
        bad = next(r for r in outbox.pending(self.root)["rows"] if r["kind"] == "admission")
        op = plan["admission"]["admission_id"]
        self.assertFalse(json.loads(entry.validate_admission_recovery_json(
            self.root, did, op, bad["body_json"]))["valid"])
        row, = json.loads(entry.pending_blocked_reconciliations_json(self.root, now))["rows"]
        self.assertTrue(json.loads(entry.validate_admission_recovery_json(
            self.root, did, op, row["body_json"]))["valid"])
        self.assertGreater(self.reserved(s, now), 0)

    def test_new_oversize_or_quarantined_requests_never_reserve_capital(self):
        from unittest.mock import patch
        # Oversize decision is preserved but cannot support a new request.
        with patch.object(outbox, "MAX_BODY_BYTES", 512):
            s, did, r = self.request()
        self.assertEqual(r["card"]["admission"]["reason"], "DECISION_EVENT_OVERSIZE")
        self.assertEqual(self.reserved(s), 0)
        self.assertEqual(self.overview(), [])

    def test_pending_admission_preflight_refuses_before_store_write(self):
        from unittest.mock import patch
        original = outbox.body_fits
        with patch.object(outbox, "body_fits", side_effect=lambda body: False if "admission" in body else original(body)):
            s, did, r = self.request()
        self.assertEqual(r["card"]["admission"]["reason"], "ADMISSION_EVENT_OVERSIZE")
        self.assertEqual(self.reserved(s), 0)
        self.assertEqual(self.overview(), [])

    def test_released_duplicate_does_not_reopen_pending_position(self):
        s, did, _ = self.request()
        result = entry.apply_admission_result(self.root, did, {"status": "ALREADY_ADMITTED", "reservation_status": "RELEASED"}, T0 + 1000)
        self.assertEqual(result["action"], "RETRY")
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertGreater(self.reserved(s), 0)

    def test_released_admission_recovers_verified_close_once(self):
        s, did, _ = self.request()
        self.synth(T0, T0 + STEP - 1000)
        remote = tempfile.mkdtemp(prefix="bnf_remote_")
        self.addCleanup(shutil.rmtree, remote, ignore_errors=True)
        shutil.copytree(self.root, remote, dirs_exist_ok=True)
        admission = next(r["body_json"] for r in outbox.pending(remote)["rows"] if r["kind"] == "admission")
        entry.apply_admission_result(remote, did, {"status": "ADMITTED"}, T0 + 1000)
        json.loads(entry.request_close_json(remote, json.dumps(s), did, T0 + STEP))
        close = next(r["body_json"] for r in outbox.pending(remote)["rows"] if r["kind"] == "close")
        forged = json.loads(close)
        forged["close"]["net_rupees"] += 1
        op = json.loads(admission)['admission']['admission_id']
        response = lambda payload: json.dumps({'status': 'RELEASED_IDENTICAL', 'decision_id': did, 'operation_id': op, 'close': payload})
        wrong_owner_operation = json.loads(response(json.loads(close)))
        wrong_owner_operation['operation_id'] = 'other-operation'
        mismatch = json.loads(entry.reconcile_released_admission_json(self.root, did, admission, json.dumps(wrong_owner_operation), T0 + STEP + 500))
        self.assertEqual(mismatch['action'], 'RETRY')
        bad = json.loads(entry.reconcile_released_admission_json(self.root, did, admission, response(forged), T0 + STEP + 1000))
        self.assertEqual(bad["action"], "RETRY")
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertGreater(self.reserved(s), 0)
        result = json.loads(entry.reconcile_released_admission_json(self.root, did, admission, response(json.loads(close)), T0 + STEP + 2000))
        self.assertEqual((result["action"], self.status(did)), ("ACK", "CLOSED"))
        self.assertEqual(self.reserved(s), 0)
        repeat = json.loads(entry.reconcile_released_admission_json(self.root, did, admission, response(json.loads(close)), T0 + STEP + 3000))
        self.assertEqual(repeat["action"], "ACK")

    def test_the_servers_own_clock_refusing_an_expired_request_voids_it(self):
        s, did, _ = self.request()
        res = entry.apply_admission_result(self.root, did, {"status": "REJECTED", "reason": "ADMISSION_REQUEST_EXPIRED"}, T0 + 200_000)
        self.assertEqual((res["action"], res["state"], self.status(did)), ("ACK", "EXPIRED", plans.ADMISSION_EXPIRED))

    # ------------------------------------------------------------------------------------------------------------- server rejection, contention
    def test_server_rejection_leaves_no_open_position_and_no_held_capital(self):
        s, did, _ = self.request()
        res = entry.apply_admission_result(self.root, did, {"status": "REJECTED", "reason": "INSUFFICIENT_AVAILABLE_CAPITAL",
                                                            "need_rupees": 9.0, "available_rupees": 1.0, "reserved_rupees": 0.0}, T0 + 2_000)
        self.assertEqual((res["action"], res["plan_status"]), ("ACK", plans.ADMISSION_REJECTED))
        self.assertEqual([p for p in self.overview() if p["status"] in plans.HELD_STATES], [])
        self.assertEqual(self.reserved(s), 0.0)
        self.assertEqual(entry.review_outcomes(self.root, "2026-12-04")[0], [])
        pos = next(p for p in entry._positions_view(self.root)[1] if p["plan_id"] == did)
        self.assertIn("NOT A POSITION", pos["state_note"])

    # ------------------------------------------------------------------------------------------------------------- restart and restore
    def test_pending_request_survives_a_restart_and_a_restored_server_record_opens_it_once(self):
        s, did, _ = self.request()
        code = ("import sys,json; sys.path.insert(0,%r); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; "
                "print(json.dumps([o['status'] for o in p.plan_overview(e.store_dir(%r))]))")
        out = subprocess.run([sys.executable, "-I", "-c", code % (PY, self.root)], capture_output=True, text=True, check=True).stdout
        self.assertEqual(json.loads(out), [plans.ADMISSION_PENDING])                                   # a fresh process still sees a request
        # the server committed (response lost); this phone restores the owner's events: the admission event proves acceptance
        rows = [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(self.root)["rows"]]
        res = restore.restore(entry.store_dir(self.root), rows, T0 + 5_000)
        self.assertEqual([(a["from"], a["to"]) for a in res["advanced"]], [(plans.ADMISSION_PENDING, "OPEN")])
        self.assertEqual(self.status(did), "OPEN")
        self.assertEqual(restore.restore(entry.store_dir(self.root), rows, T0 + 6_000)["advanced"], [])  # idempotent

    def test_a_request_expired_locally_but_committed_on_the_server_is_opened_by_restore(self):
        s, did, _ = self.request()
        exp = plans.get_plan(entry.store_dir(self.root), did)["admission"]["request"]["expires_ms"]
        plans.expire_admission(entry.store_dir(self.root), did, exp + 1, "TEST_EARLY_EXPIRY")
        rows = [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(self.root)["rows"]]
        res = restore.restore(entry.store_dir(self.root), rows, exp + 5_000)
        self.assertEqual([(a["from"], a["to"]) for a in res["advanced"]], [(plans.ADMISSION_EXPIRED, "OPEN")])
        self.assertEqual(self.status(did), "OPEN")

    # ------------------------------------------------------------------------------------------------------------- the tap path
    def test_tap_creates_a_pending_request_and_its_ledger_entry_follows_the_server(self):
        s = settings(**OFF)
        r = self.cycle(T0, s=s)
        did, sig = r["decision_id"], r["card"]["legs_signature"]
        tap = json.loads(entry.admit_request_json(self.root, json.dumps(s), json.dumps({"decision_id": did, "legs_signature": sig}), T0 + 1000))
        self.assertEqual((tap["request"]["status"], tap["request"]["reason"]), ("PENDING", "AWAITING_SERVER_ADMISSION"))
        self.assertEqual(self.status(did), plans.ADMISSION_PENDING)
        self.assertNotIn("admission:" + did, tap["events"])
        entry.apply_admission_result(self.root, did, {"status": "ADMITTED"}, T0 + 2000)
        done = json.loads(entry.admit_process_json(self.root, json.dumps(s), did, T0 + 3000))
        self.assertEqual(done["request"]["status"], "ADMITTED")


class ExistingPositionsKeepTheApprovedOfflineExit(Base):
    """A position the server CONFIRMED keeps the approved provisional exit while Supabase is down (previously confirmed positions)."""
    online = False

    def test_confirmed_position_still_exits_provisionally_offline(self):
        s = settings()
        self.cycle(T0, s=s)                                                        # the stand-in server confirms the entry
        did = self.overview()[0]["plan_id"]
        self.assertEqual(self.overview()[0]["status"], "OPEN")
        self.synth(T0, T0 + STEP - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + STEP))
        p = plans.get_plan(entry.store_dir(self.root), did)
        self.assertEqual((p["status"], p["close_confirmation"]["state"]), ("CLOSED", "PENDING"))


if __name__ == "__main__":
    unittest.main()
