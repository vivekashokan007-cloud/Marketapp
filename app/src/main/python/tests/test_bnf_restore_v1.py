"""Review 2026-12-07 item 4 (local half): the owner's remote events are SUFFICIENT to rebuild the Paper plans into an empty phone cache,
and the evening review of the restored cache equals the original (same close, fees, net, day count; an open multi-day plan survives).
The remote half (real PostgreSQL + PostgREST + JWT) is tools/bnf_db_suite/lifecycle_suite.py. Real Dec-4 captures, synthetic clock."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402
from ev_v12_calendar import IST  # noqa: E402


def at(h, m, day=(2026, 12, 7)):
    return ms.ist_to_ms(datetime(*day, h, m, 0, tzinfo=IST))


def at3(h, m, sec, day=(2026, 12, 29)):
    return ms.ist_to_ms(datetime(*day, h, m, sec, tzinfo=IST))


def remote_rows(root):
    """What the owner reads back from bnf_paper_events: every outbox body, as the app would have uploaded it."""
    return [{"decision_id": r["decision_id"], "kind": r["kind"], "payload": r["body"]} for r in outbox.pending(root)["rows"]]


class Restore(Base):
    def lifecycle(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        return s, did

    def empty_cache(self):
        d = tempfile.mkdtemp(prefix="restore_")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, plans.STATE_DIR_NAME))
        return d

    def test_admission_event_carries_the_sealed_record(self):
        s, did = self.lifecycle()
        row = next(r for r in remote_rows(self.root) if r["kind"] == "admission")
        self.assertEqual(row["payload"]["admission"], plans.get_plan(entry.store_dir(self.root), did)["admission"])

    def test_closed_plan_is_restored_with_the_same_close_fees_net_and_review_row(self):
        s, did = self.lifecycle()
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))
        original = entry.review_outcomes(self.root, "2026-12-04")
        fresh = self.empty_cache()
        res = restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), remote_rows(self.root), close_ms + 1)
        self.assertEqual((res["restored"], res["refused"], res["conflicts"]), ([did], {}, []))
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), original)                # same row: id, fees, net, exit time, day
        a = plans.get_plan(entry.store_dir(self.root), did)
        b = plans.get_plan(entry.store_dir(fresh), did)
        self.assertEqual((b["close"], b["admission"], b["decision"]), (a["close"], a["admission"], a["decision"]))
        self.assertEqual(b["restored"]["monitor_ticks"], "NOT_SYNCED_NOT_RECONSTRUCTED")      # said, not hidden

    def test_open_multi_day_plan_survives_restoration_and_closes_once_later(self):
        s, did = self.lifecycle()
        fresh = self.empty_cache()
        restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), remote_rows(self.root), T0 + 1)
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), entry.review_outcomes(self.root, "2026-12-04"))
        self.assertEqual([r["status"] for r in entry.review_outcomes(fresh, "2026-12-04")[0]], ["OPEN"])
        # the restored plan is a live position: it can be closed on a later day from the restored cache
        t_close = at(10, 0)
        self.synth(T0, t_close - 1000)
        for name in os.listdir(self.root):                                                    # reuse the same device captures
            src = os.path.join(self.root, name)
            if os.path.isdir(src) and name.startswith("bnf_raw"):
                shutil.copytree(src, os.path.join(fresh, name), dirs_exist_ok=True)
        res = json.loads(entry.request_close_json(fresh, json.dumps(s), did, t_close))
        self.assertEqual(res["request"]["status"], "CLOSED")
        rows, _ = entry.review_outcomes(fresh, "2026-12-07")
        self.assertEqual([(r["status"], r["cross_day_exit"]) for r in rows], [("CLOSED", True)])

    def test_restore_is_idempotent_never_overwrites_and_refuses_what_it_cannot_prove(self):
        s, did = self.lifecycle()
        rows = remote_rows(self.root)
        fresh = self.empty_cache()
        d = os.path.join(fresh, plans.STATE_DIR_NAME)
        r1 = restore.restore(d, rows, T0 + 1)
        r2 = restore.restore(d, rows, T0 + 2)
        self.assertEqual((r1["restored"], r2["restored"], r2["already_present"]), ([did], [], [did]))
        self.assertEqual(len(plans.plan_overview(d)), 1)
        # an event written before the sealed record was synced cannot be rebuilt -> refused with a named reason, nothing invented
        old = [dict(r, payload={k: v for k, v in r["payload"].items() if k != "admission"}) if r["kind"] == "admission" else r for r in rows]
        e2 = self.empty_cache()
        r3 = restore.restore(os.path.join(e2, plans.STATE_DIR_NAME), old, T0 + 1)
        self.assertEqual((r3["restored"], r3["refused"]), ([], {did: "ADMISSION_RECORD_NOT_IN_EVENT"}))
        # a tampered admission is refused by its hash
        bad = [dict(r, payload=dict(r["payload"], admission=dict(r["payload"]["admission"], admitted_ms=r["payload"]["admission"]["admitted_ms"] + 1)))
               if r["kind"] == "admission" else r for r in rows]
        e3 = self.empty_cache()
        self.assertEqual(restore.restore(os.path.join(e3, plans.STATE_DIR_NAME), bad, T0 + 1)["refused"], {did: "ADMISSION_HASH_MISMATCH"})

    def test_local_plan_that_is_ahead_or_different_is_reported_not_overwritten(self):
        s, did = self.lifecycle()
        rows = [r for r in remote_rows(self.root) if r["kind"] in ("decision", "admission")]      # remote has only the open state
        close_ms = T0 + 300_000
        self.synth(T0, close_ms - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, close_ms))              # local is CLOSED
        res = restore.restore(entry.store_dir(self.root), rows, close_ms + 1)
        self.assertEqual((res["restored"], res["already_present"]), ([], [did]))
        self.assertEqual(res["conflicts"], [{"plan_id": did, "local": "CLOSED", "remote": "OPEN", "action": "LOCAL_AHEAD_OUTBOX_DELIVERS"}])
        self.assertEqual(plans.get_plan(entry.store_dir(self.root), did)["status"], "CLOSED")


class ReviewDefects(Base):
    """The two defects reproduced in the 0d40d1ec review, and the forward reconciliation that replaces 'report and stay OPEN'."""

    def at_expiry(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        return s, did

    def empty_cache(self):
        d = tempfile.mkdtemp(prefix="restore_")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, plans.STATE_DIR_NAME))
        return d

    # ---- 1. involuntary settlement state survives restoration ------------------------------------------------------------------
    def test_cessation_close_request_is_a_durable_settlement_event_and_restores_as_settlement_pending(self):
        s, did = self.at_expiry()
        t = at(15, 29, day=(2026, 12, 29))
        self.synth(T0, t - 1000 * 59 + 59000)
        res = json.loads(entry.request_close_json(self.root, json.dumps(s), did, at(15, 30, day=(2026, 12, 29))))
        self.assertEqual(res["action"]["action"], "SETTLEMENT_PENDING")
        keys = [r["key"] for r in outbox.pending(self.root)["rows"]]
        self.assertIn("settlement__" + did, keys)                                    # the transition is in the outbox
        rows = remote_rows(self.root)
        fresh = self.empty_cache()
        out = restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), rows, at(15, 30, day=(2026, 12, 29)) + 1)
        self.assertEqual((out["restored"], out["refused"]), ([did], {}))
        a = plans.get_plan(entry.store_dir(self.root), did)
        b = plans.get_plan(entry.store_dir(fresh), did)
        self.assertEqual((b["status"], b["settlement"]["mode"], b["settlement"]["entered_ms"]), ("SETTLEMENT_PENDING", "EXPIRED_WITHOUT_EXIT", a["settlement"]["entered_ms"]))
        for day in ("2026-12-04", "2026-12-29"):                                    # evening rows equal BEFORE any further poll
            self.assertEqual(entry.review_outcomes(fresh, day), entry.review_outcomes(self.root, day))
        self.assertEqual([r["status"] for r in entry.review_outcomes(fresh, "2026-12-29")[0]], ["SETTLEMENT_PENDING"])

    def test_late_poll_and_restart_discover_the_cessation_and_still_emit_one_settlement_event(self):
        s, did = self.at_expiry()
        self.synth(T0, at3(15, 29, 59) - 500)
        self.cycle(at(15, 40, day=(2026, 12, 29)), s=s)                              # the poll that first sees the expired plan is late
        self.cycle(at(15, 45, day=(2026, 12, 29)), s=s)                              # next polls: no second event
        n = [r["key"] for r in outbox.pending(self.root)["rows"]].count("settlement__" + did)
        self.assertEqual(n, 1)
        for r in outbox.pending(self.root)["rows"]:
            if r["kind"] == "settlement":
                outbox.ack(self.root, r["key"])                                       # delivered
        self.cycle(at(15, 50, day=(2026, 12, 29)), s=s)
        self.assertNotIn("settlement__" + did, [r["key"] for r in outbox.pending(self.root)["rows"]])      # never re-created once acked

    def test_settlement_booked_with_unknown_costs_restores_closed_with_unknown_fees(self):
        s, did = self.at_expiry()
        store = entry.store_dir(self.root)
        self.synth(T0, at3(15, 29, 59) - 500)
        self.cycle(at(15, 31, day=(2026, 12, 29)), s=s)
        cease = ms.ist_to_ms(ms.expiry_close("2026-12-29"))
        plans.settle(store, did, official={"value": 64500.0, "published_ms": at(15, 45, day=(2026, 12, 29)), "source": "SYNTHETIC", "source_ref": "t"},
                     now_ms=at(16, 0, day=(2026, 12, 29)), cost_fn=lambda ec, iv: {"total_rupees": 12.0, "unverified": ["X"], "complete": False},
                     expiry_close_ms=cease)
        self.confirm_closes()                                       # the (online) server confirmed the booked settlement
        plan = plans.get_plan(store, did)
        entry._enqueue_close(self.root, did, plan["close"], at(16, 0, day=(2026, 12, 29)))
        fresh = self.empty_cache()
        out = restore.restore(os.path.join(fresh, plans.STATE_DIR_NAME), remote_rows(self.root), at(16, 1, day=(2026, 12, 29)))
        self.assertEqual((out["restored"], out["refused"]), ([did], {}))
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-29"), entry.review_outcomes(self.root, "2026-12-29"))
        self.assertIsNone(entry.review_outcomes(fresh, "2026-12-29")[0][0]["fees"])

    # ---- 2. a modified / foreign / malformed close is refused, independent plans are not aborted -----------------------------
    def closed_rows(self):
        s, did = self.at_expiry()
        t = T0 + 300_000
        self.synth(T0, t - 1000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, t))
        return did, remote_rows(self.root), t

    def tamper(self, rows, fn):
        out = []
        for r in rows:
            r = json.loads(json.dumps(r))
            if r["kind"] == "close":
                fn(r["payload"])
            out.append(r)
        return out

    def test_modified_close_amount_is_refused_by_hash_and_by_recomputation(self):
        did, rows, t = self.closed_rows()
        def bump(p): p["close"]["net_rupees"] = 999999
        bad = self.tamper(rows, bump)
        out = restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), bad, t + 1)
        self.assertEqual((out["restored"], out["refused"]), ([], {did: "CLOSE_HASH_MISMATCH"}))
        # an attacker who re-seals the modified close is still refused: the net does not follow from the admitted fills and fees
        def reseal(p):
            p["close"]["net_rupees"] = 999999
            p["close_hash"] = restore.se.canon_hash({k: v for k, v in p.items() if k != "close_hash"})
        out = restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), self.tamper(rows, reseal), t + 1)
        self.assertEqual(out["refused"], {did: "CLOSE_NET_MISMATCH"})

    def test_modified_fill_fee_and_side_are_each_refused(self):
        did, rows, t = self.closed_rows()
        def fee(p):
            p["close"]["exit_fee_rupees"] += 5.0
            p["close_hash"] = restore.se.canon_hash({k: v for k, v in p.items() if k != "close_hash"})
        def px(p):
            k = next(iter(p["close"]["exit_prices"])); p["close"]["exit_prices"][k] += 1.0
            p["close_hash"] = restore.se.canon_hash({k2: v for k2, v in p.items() if k2 != "close_hash"})
        def side(p):
            k = next(iter(p["close"]["exit_fills"])); p["close"]["exit_fills"][k]["order_side"] = "BUY"
            p["close_hash"] = restore.se.canon_hash({k2: v for k2, v in p.items() if k2 != "close_hash"})
        for fn, want in ((fee, "CLOSE_FEE_MISMATCH"), (px, "CLOSE_FILL_NOT_EXECUTABLE_BOOK"), (side, "CLOSE_FILL_NOT_EXECUTABLE_BOOK")):
            out = restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), self.tamper(rows, fn), t + 1)
            self.assertEqual(out["refused"], {did: want}, want)

    def test_close_for_a_different_plan_unsealed_and_malformed_records_are_refused_precisely(self):
        did, rows, t = self.closed_rows()
        other = "bnfd1_" + "d" * 24
        foreign = self.tamper(rows, lambda p: p.update(plan_id=other))
        self.assertEqual(restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), foreign, t + 1)["refused"], {did: "CLOSE_FOR_DIFFERENT_PLAN"})
        bare = [dict(r, payload=r["payload"]["close"]) if r["kind"] == "close" else r for r in rows]                 # the old, unsealed shape
        self.assertEqual(restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), bare, t + 1)["refused"], {did: "CLOSE_RECORD_NOT_SEALED"})
        def drop(p):
            del p["close"]["exit_prices"]
            p["close_hash"] = restore.se.canon_hash({k: v for k, v in p.items() if k != "close_hash"})
        self.assertEqual(restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), self.tamper(rows, drop), t + 1)["refused"], {did: "CLOSE_RECORD_MALFORMED"})
        def early(p):
            p["close"]["closed_ms"] = 5
            p["close_hash"] = restore.se.canon_hash({k: v for k, v in p.items() if k != "close_hash"})
        self.assertEqual(restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), self.tamper(rows, early), t + 1)["refused"], {did: "CLOSE_BEFORE_ADMISSION"})

    def test_a_bad_row_never_aborts_independent_valid_plans(self):
        did, rows, t = self.closed_rows()
        other = "bnfd1_" + "e" * 24
        junk = [{"decision_id": other, "kind": "close", "payload": {"x": 1}}, {"decision_id": other, "kind": "decision", "payload": {"bad": True}}]
        out = restore.restore(os.path.join(self.empty_cache(), plans.STATE_DIR_NAME), junk + rows, t + 1)
        self.assertEqual(out["restored"], [did])
        self.assertIn(other, out["refused"])

    # ---- 3. forward reconciliation of a partly restored cache ----------------------------------------------------------------
    def test_local_open_plan_is_advanced_forward_by_a_later_remote_close_and_never_backwards(self):
        did, rows, t = self.closed_rows()
        fresh = self.empty_cache()
        d = os.path.join(fresh, plans.STATE_DIR_NAME)
        early = [r for r in rows if r["kind"] in ("decision", "admission")]          # a cache restored before the close existed remotely
        restore.restore(d, early, t - 1)
        self.assertEqual(plans.plan_overview(d)[0]["status"], "OPEN")
        out = restore.restore(d, rows, t + 5)                                         # the later read-back carries the close
        self.assertEqual((out["restored"], out["advanced"], out["conflicts"]), ([], [{"plan_id": did, "from": "OPEN", "to": "CLOSED"}], []))
        self.assertEqual(entry.review_outcomes(fresh, "2026-12-04"), entry.review_outcomes(self.root, "2026-12-04"))
        confirmation = {"state": "CONFIRMED", "source": "SERVER_EVENT_RESTORED"}
        self.assertEqual(plans.get_plan(d, did)["close_confirmation"], confirmation)
        again = restore.restore(d, rows, t + 6)                                       # repeat: nothing moves
        self.assertEqual((again["advanced"], again["restored"]), ([], []))
        self.assertEqual(plans.get_plan(d, did)["close_confirmation"], confirmation)
        back = restore.restore(d, early, t + 7)                                       # an OLDER remote view never moves it backwards
        self.assertEqual(plans.plan_overview(d)[0]["status"], "CLOSED")
        self.assertEqual(back["conflicts"][0]["action"], "LOCAL_AHEAD_OUTBOX_DELIVERS")

    def test_forward_reconcile_refuses_a_remote_close_that_does_not_match_the_local_admission(self):
        did, rows, t = self.closed_rows()
        fresh = self.empty_cache()
        d = os.path.join(fresh, plans.STATE_DIR_NAME)
        restore.restore(d, [r for r in rows if r["kind"] in ("decision", "admission")], t - 1)
        def bump(p):
            p["close"]["net_rupees"] = 1.0
            p["close_hash"] = restore.se.canon_hash({k: v for k, v in p.items() if k != "close_hash"})
        out = restore.restore(d, self.tamper(rows, bump), t + 5)
        self.assertEqual((out["advanced"], out["refused"]), ([], {did: "CLOSE_NET_MISMATCH"}))
        self.assertEqual(plans.plan_overview(d)[0]["status"], "OPEN")


class NumericRepresentation(Base):
    """The Android transport must carry the outbox's canonical TEXT verbatim. An org.json round trip prints 64300.0 as 64300; the sealed
    hashes then no longer match and the restore refuses (named) instead of rebuilding a plan it cannot prove. The raw-text path works."""

    def lossy(self, x):
        if isinstance(x, float) and x == int(x):
            return int(x)
        if isinstance(x, dict):
            return {k: self.lossy(v) for k, v in x.items()}
        if isinstance(x, list):
            return [self.lossy(v) for v in x]
        return x

    def test_lossy_transport_is_refused_and_raw_text_restores(self):
        s = settings()
        self.cycle(T0, s=s)
        rows = remote_rows(self.root)
        raw_pages = json.dumps([json.dumps(rows)])                                   # the page texts exactly as the server returned them
        fresh = tempfile.mkdtemp(prefix="num_"); self.addCleanup(shutil.rmtree, fresh, True)
        out = json.loads(restore.apply_pages_json(fresh, raw_pages, T0 + 1))
        self.assertEqual((len(out["restored"]), out["refused"]), (1, {}))
        bad = tempfile.mkdtemp(prefix="num_"); self.addCleanup(shutil.rmtree, bad, True)
        out2 = restore.apply_rows(bad, self.lossy(rows), T0 + 1)
        self.assertEqual(out2["restored"], [])
        self.assertTrue(list(out2["refused"].values())[0].startswith(("DECISION_INVALID", "ADMISSION_HASH_MISMATCH")), out2["refused"])
        self.assertEqual(restore.gate(bad, {}), "REMOTE_RESTORE_REFUSED_1_PLANS_UNPROVEN")           # and the gate stays closed


if __name__ == "__main__":
    unittest.main()


class RestoreGate(Base):
    """An EMPTY cache must not recommend or admit until its owner-scoped readback has completed (duplicate-exposure guard)."""

    def fresh_settings(self):
        s = settings()
        s.pop("remote_restore_override", None)
        return s

    def test_empty_cache_without_a_completed_readback_recommends_nothing_and_names_why(self):
        r = self.cycle(T0, s=self.fresh_settings())
        self.assertEqual(self.overview(), [])
        self.assertNotEqual(r["card"]["action"], "ENTER")
        self.assertTrue(any("REMOTE_RESTORE_NOT_COMPLETED" in w for w in json.dumps(r["card"]).split('"')))
        st = restore.status(self.root, T0)
        self.assertEqual((st["needed"], st["gating"], st["state"]), (True, True, "NOT_ATTEMPTED"))

    def test_a_completed_readback_opens_the_gate_even_with_zero_remote_rows(self):
        restore.apply_rows(self.root, [], T0 - 1000)
        self.cycle(T0, s=self.fresh_settings())
        self.assertEqual(len(self.overview()), 1)                                    # a genuinely fresh owner proceeds normally
        self.assertFalse(restore.status(self.root, T0)["gating"])

    def test_failed_readback_keeps_the_gate_closed_with_backoff_and_retries_later(self):
        st = restore.record_failure(self.root, "NETWORK_UNAVAILABLE", T0)
        self.assertEqual((st["status"], st["attempts"], st["next_attempt_ms"]), ("FAILED", 1, T0 + 60_000))
        self.assertFalse(restore.status(self.root, T0 + 1)["needed"])                # backing off
        self.assertTrue(restore.status(self.root, T0 + 60_001)["needed"])
        r = self.cycle(T0, s=self.fresh_settings())
        self.assertEqual(self.overview(), [])
        st2 = restore.record_failure(self.root, "NETWORK_UNAVAILABLE", T0 + 70_000)
        self.assertEqual(st2["next_attempt_ms"], T0 + 70_000 + 120_000)

    def test_a_gated_card_reports_the_real_inputs_names_the_cause_and_does_not_claim_candidates(self):
        # live incident 8 Dec 2026: 35 V3 quotes were captured, yet the card said "Broker quotes & chain MISSING" and "1 candidates"
        restore.record_failure(self.root, "NO_SESSION:APP_SIGN_IN_REQUIRED", T0)
        r = self.cycle(T0, s=self.fresh_settings())
        card = r["card"]
        self.assertEqual(card["action"], "WAIT")
        self.assertEqual(card["evaluation"]["status"], "SKIPPED_PENDING_RESTORE")
        self.assertEqual(card["evaluation"]["candidates_evaluated"], 0)
        self.assertGreater(card["evaluation"]["contract_states_built"], 0)                         # the market data WAS read
        self.assertEqual(card["inputs"]["broker_captures"]["status"], "OK")                        # and is reported as present, not MISSING
        self.assertEqual(card["inputs"]["broker_captures"]["contract_states"], card["evaluation"]["contract_states_built"])
        br = card["binding_reason"]
        self.assertEqual(br["code"], "REMOTE_RESTORE_NOT_COMPLETED:FAILED")
        self.assertIsNone(br["count"])                                                             # no "1 candidates"
        self.assertEqual(card["inputs"]["hedged_margin"]["status"], "NOT_EVALUATED")               # not a green OK about candidates nobody evaluated
        self.assertIn("not signed in", br["meaning"])
        self.assertEqual(card["restore"]["cause"], "NO_SESSION:APP_SIGN_IN_REQUIRED")
        self.assertTrue(card["restore"]["gating"])
        self.assertEqual(self.overview(), [])                                                      # still no recommendation, still no plan
        for i, (last, needle) in enumerate((("AUTH_EXPIRED:SESSION_REFRESH_REJECTED", "Sign in again"), ("NETWORK_UNAVAILABLE", "could not be reached"))):
            t = T0 + 600_000 * (i + 1)                                                             # a new poll each time (the same minute replays its card)
            restore.record_failure(self.root, last, t)
            self.assertIn(needle, self.cycle(t, s=self.fresh_settings())["card"]["binding_reason"]["meaning"])

    def test_a_sign_in_failure_does_not_back_off_so_the_gate_reopens_at_the_very_next_poll_after_sign_in(self):
        # live incident 8 Dec 2026: restore read `no_session` every cycle; an escalating backoff would have kept the gate closed for up to an hour
        # after the owner signed in. Session failures never escalate and are retried immediately.
        for reason in ("NO_SESSION:APP_SIGN_IN_REQUIRED", "AUTH_EXPIRED:SESSION_REFRESH_REJECTED", "AUTH_EXPIRED:HTTP_401"):
            for i in range(6):
                st = restore.record_failure(self.root, reason, T0 + i * 1000)
            self.assertEqual((st["status"], st.get("attempts", 0), st["next_attempt_ms"]), ("FAILED", 0, T0 + 5000))
            self.assertEqual(st["last_error"], reason)
            self.assertTrue(restore.status(self.root, T0 + 5000)["needed"])
            self.assertEqual(restore.gate(self.root, self.fresh_settings()), "REMOTE_RESTORE_NOT_COMPLETED:FAILED")   # still closed until a real readback
        # an outage still backs off, and a later session failure does not erase that outage's attempt count
        restore.record_failure(self.root, "NETWORK_UNAVAILABLE", T0)
        st = restore.record_failure(self.root, "NO_SESSION", T0 + 10)
        self.assertEqual(st["attempts"], 1)
        # a complete restore is never downgraded by a later session failure
        restore.apply_rows(self.root, [], T0)
        self.assertEqual(restore.record_failure(self.root, "NO_SESSION", T0 + 20)["status"], "COMPLETE")

    def test_unproven_remote_plans_keep_the_gate_closed_and_the_owner_can_start_fresh_explicitly(self):
        s = settings()
        self.cycle(T0, s=s)
        did = self.overview()[0]["plan_id"]
        # a close (or any lifecycle event) WITHOUT its admission proves a position existed but cannot be rebuilt -> refused, gate closed
        self.synth(T0, T0 + 299_000)
        json.loads(entry.request_close_json(self.root, json.dumps(s), did, T0 + 300_000))
        rows = [r for r in remote_rows(self.root) if r["kind"] in ("decision", "close")]
        fresh = tempfile.mkdtemp(prefix="gate_")
        self.addCleanup(shutil.rmtree, fresh, True)
        out = restore.apply_rows(fresh, rows, T0)
        self.assertEqual(out["refused"], {did: "LIFECYCLE_EVENTS_WITHOUT_ADMISSION"})
        self.assertEqual(restore.gate(fresh, {}), "REMOTE_RESTORE_REFUSED_1_PLANS_UNPROVEN")
        self.assertIsNone(restore.gate(fresh, {"remote_restore_override": True}))

    def test_an_installed_phone_with_its_own_record_is_not_gated(self):
        self.cycle(T0, s=settings())                                                 # has a plan -> it is the writer of its own record
        self.assertFalse(restore.status(self.root, T0 + 1)["gating"])
        self.assertIsNone(restore.gate(self.root, {}))
        self.assertTrue(restore.status(self.root, T0 + 1)["needed"])                 # but it still reconciles forward when it can
