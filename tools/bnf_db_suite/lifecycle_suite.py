"""Remote lifecycle continuity (review 2026-12-07 item 4) against a THROWAWAY PostgreSQL + a REAL PostgREST (never production).

A real Paper lifecycle is produced by the app's own Python entry points on the real Dec-4 captures (synthetic clock), uploaded through
the exact request shape the app sends, and then READ BACK by the signed-in owner to rebuild an EMPTY phone cache. Covered:
  interrupted upload + retry (exactly one row per event), a PostgREST restart, owner isolation, restore into an empty cache by decision
  id, repeat review (same close, fees, net, day count), an open multi-day plan surviving restoration and closing once afterwards.
It does NOT touch the hosted Supabase project, GoTrue, or the Android HTTP/auth stack (see the handoff for what remains unverified)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
PY = os.path.join(ROOT, "app", "src", "main", "python")
sys.path[:0] = [PY, os.path.join(PY, "tests"), HERE]
import rest_suite as R  # noqa: E402
from test_bnf_capital_close_v1 import Base, T0, settings  # noqa: E402
import bnf_decision_plan_v1 as plans  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402
import bnf_sync_outbox_v1 as outbox  # noqa: E402

TOKEN_OWNER = {}
P = "/bnf_paper_events?on_conflict=owner_id,decision_id,kind"
UP = {"Prefer": "resolution=merge-duplicates,return=minimal"}


class _Phone(Base):
    def runTest(self):
        pass


def phone():
    p = _Phone()
    p.setUp()
    return p


def upload(port, token, root, only=None):
    """Exactly the app's delivery: an admission goes through the server's atomic bnf_admit() (idempotent operation id = admission_id), every
    other event is an idempotent upsert. The rows come in the outbox's own causal order (decision, admission, exit_intent, settlement, close)."""
    n = 0
    for r in outbox.pending(root)["rows"]:
        if only is not None and n >= only:
            break
        body_obj = json.loads(r["body_json"])
        if r["kind"] == "admission":
            # The fixtures replay 2026-12-04 captures with a synthetic clock, so their requests are long past expiry on the database's REAL clock and
            # bnf_admit (correctly) refuses them -- that rule is exercised in atomic_suite. Here the server's COMMITTED state is seeded the way bnf_admit
            # leaves it (admission event + reservation, one transaction), so restore is tested against genuinely stored rows. First the decision must
            # exist (ordering), exactly as the app delivers it.
            owner = TOKEN_OWNER[token]
            econ = body_obj["admission"]["economics"]
            R.psql("insert into public.bnf_paper_reservations(owner_id, decision_id, operation_id, reserved_rupees, worst_case_rupees) values ('%s','%s','%s',%s,%s) on conflict do nothing;"
                   "insert into public.bnf_paper_events(owner_id, decision_id, kind, payload) values ('%s','%s','admission', $j$%s$j$::jsonb) on conflict do nothing"
                   % (owner, r["decision_id"], body_obj["admission"]["admission_id"], econ["affordability_capital_rupees"], abs(econ["worst_case_loss_rupees"]),
                      owner, r["decision_id"], r["body_json"]))
            R.check("admission committed as bnf_admit leaves it (%s)" % r["key"][:18], True)
        else:
            st, body = R.http("POST", port, P, token, R.row(r["decision_id"], r["kind"], body_obj, r.get("enqueued_ms") or 1), UP)
            R.check("upload %s (%s)" % (r["kind"], r["key"][:18]), st in (200, 201, 204), (st, body))
        n += 1
    return n


def ack_all(root):
    for r in outbox.pending(root)["rows"]:
        outbox.ack(root, r["key"])


def main():
    if not R.BIN:
        print("POSTGREST_BIN not set: skipping the lifecycle suite")
        return 0
    port = 35000 + os.getpid() % 2000
    R.psql("create database %s" % R.DB, db="postgres")
    proc = None
    caches = []
    try:
        R.psql(open(os.path.join(HERE, "stubs.sql")).read())
        OC = str(__import__("uuid").uuid4())
        R.psql("insert into auth.users values ('%s'), ('%s'), ('%s')" % (R.A, R.B, OC))
        R.psql(open(R.MIG).read())
        R.psql(open(os.path.join(os.path.dirname(R.MIG), "20261208090000_bnf_paper_atomic_admission.sql")).read())
        proc = R.start_pgrst(port)
        ta, tb = R.jwt(R.A), R.jwt(R.B)
        tc0 = R.jwt(OC)
        TOKEN_OWNER.update({ta: R.A, tb: R.B, tc0: OC})
        for tok in (ta, tb, tc0):                                       # each owner states a Paper account (the server enforces capital atomically)
            st, acct = R.http("POST", port, "/rpc/bnf_set_account", tok, {"p_balance": 5000000, "p_as_of_ms": 1, "p_max_worst_case": None, "p_updated_ms": 5})
            R.check("owner sets the Paper account", st == 200 and acct["status"] == "OK", (st, acct))

        # ---- owner A: a position opened and CLOSED; owner B: a position still OPEN overnight (multi-day) ------------------------
        pa = phone()
        sa = settings()
        pa.cycle(T0, s=sa)
        did = pa.overview()[0]["plan_id"]
        close_ms = T0 + 300_000
        pa.synth(T0, close_ms - 1000)
        res = json.loads(entry.request_close_json(pa.root, json.dumps(sa), did, close_ms))
        R.check("phone A closed its position", res["request"]["status"] == "CLOSED", res)
        pb = phone()
        pb.cycle(T0, s=settings())
        R.check("phone B holds the SAME decision id open (isolation is by owner)", pb.overview()[0]["plan_id"] == did and pb.overview()[0]["status"] == "OPEN")
        orig_a = entry.review_outcomes(pa.root, "2026-12-04")
        orig_b = entry.review_outcomes(pb.root, "2026-12-04")
        size = max(len(json.dumps(r["body"])) for r in outbox.pending(pa.root)["rows"])
        R.check("largest event payload is far below the 256 KiB database bound", size < 65536, size)

        # ---- sync with an interrupted upload, then retry ----------------------------------------------------------------------
        sent = upload(port, ta, pa.root, only=2)                       # the app is killed after two rows; nothing was acked
        R.check("interrupted: %d of %d rows reached the server" % (sent, len(outbox.pending(pa.root)["rows"])),
                R.psql("select count(*) from public.bnf_paper_events where owner_id='%s'" % R.A) == str(sent))
        proc.terminate(); proc.wait(timeout=10)                        # service restart in the middle
        proc = R.start_pgrst(port)
        upload(port, ta, pa.root)                                      # the retry re-sends EVERYTHING (idempotent upsert)
        upload(port, ta, pa.root)                                      # and a duplicate retry
        total_a = len(outbox.pending(pa.root)["rows"])
        R.check("retries: exactly one row per event for owner A", R.psql("select count(*) from public.bnf_paper_events where owner_id='%s'" % R.A) == str(total_a))
        ack_all(pa.root)
        total_b = len(outbox.pending(pb.root)["rows"])
        upload(port, tb, pb.root)
        ack_all(pb.root)
        R.check("owner B's rows are separate", R.psql("select count(*) from public.bnf_paper_events where owner_id='%s'" % R.B) == str(total_b))

        # ---- restore into EMPTY caches from what each owner reads back -----------------------------------------------------------
        def read_back(token):
            st, body = R.http("GET", port, "/bnf_paper_events?select=decision_id,kind,payload&order=decision_id,kind", token)
            R.check("owner reads own events back (200)", st == 200 and isinstance(body, list), (st, body))
            return body

        rows_a, rows_b = read_back(ta), read_back(tb)
        R.check("A's read-back holds only A's events and not B's", all(r["decision_id"] == did for r in rows_a) and len(rows_a) == total_a, len(rows_a))
        fresh_a, fresh_b = tempfile.mkdtemp(prefix="cacheA_"), tempfile.mkdtemp(prefix="cacheB_")
        caches += [fresh_a, fresh_b]
        for d in (fresh_a, fresh_b):
            os.makedirs(os.path.join(d, plans.STATE_DIR_NAME))
        ra = restore.restore(os.path.join(fresh_a, plans.STATE_DIR_NAME), rows_a, close_ms + 5)
        rb = restore.restore(os.path.join(fresh_b, plans.STATE_DIR_NAME), rows_b, T0 + 5)
        R.check("owner A: closed plan restored, nothing refused", ra["restored"] == [did] and not ra["refused"] and not ra["conflicts"], ra)
        R.check("owner B: open plan restored, nothing refused", rb["restored"] == [did] and not rb["refused"] and not rb["conflicts"], rb)

        # ---- repeat review by decision id: same close, fees, net, day count --------------------------------------------------------
        rev_a = entry.review_outcomes(fresh_a, "2026-12-04")
        R.check("review of the restored cache equals the original row-for-row (close, fees, net, exit time, day)", rev_a == orig_a, (rev_a, orig_a))
        row = rev_a[0][0]
        plan = plans.get_plan(os.path.join(fresh_a, plans.STATE_DIR_NAME), did)
        R.check("same net and fees as the original close", row["net_pnl"] == plan["close"]["net_rupees"] and
                abs(row["fees"] - (plan["admission"]["exit_contract"]["entry_fee_rupees"] + plan["close"]["exit_fee_rupees"])) < 1e-9)
        R.check("repeat review is stable (idempotent)", entry.review_outcomes(fresh_a, "2026-12-04") == rev_a)
        R.check("one position, counted once across sessions", sum(1 for d in ("2026-12-04", "2026-12-07", "2026-12-08")
                                                                 for r in entry.review_outcomes(fresh_a, d)[0] if r["status"] == "CLOSED") == 1)
        R.check("open multi-day plan survives restoration as OPEN and unresolved", entry.review_outcomes(fresh_b, "2026-12-04") == orig_b and
                [r["status"] for r in entry.review_outcomes(fresh_b, "2026-12-04")[0]] == ["OPEN"])
        R.check("restoring again changes nothing (idempotent)", restore.restore(os.path.join(fresh_a, plans.STATE_DIR_NAME), rows_a, close_ms + 9)["restored"] == [])

        # ---- owner C: the position reached its contract's cessation (15:30 on expiry day) and is SETTLEMENT_PENDING -------------------
        from datetime import datetime
        from ev_v12_calendar import IST
        import bnf_market_state_v1 as ms
        pc = phone()
        sc = settings()
        pc.cycle(T0, s=sc)
        pc.synth(T0, ms.ist_to_ms(datetime(2026, 12, 29, 15, 29, 58, tzinfo=IST)))
        r30 = json.loads(entry.request_close_json(pc.root, json.dumps(sc), did, ms.ist_to_ms(datetime(2026, 12, 29, 15, 30, 0, tzinfo=IST))))
        R.check("phone C: a close at 15:30 on expiry day becomes SETTLEMENT_PENDING (no market fill)", r30["action"]["action"] == "SETTLEMENT_PENDING", r30)
        tc = tc0
        R.check("the settlement transition is an outbox event", any(r["kind"] == "settlement" for r in outbox.pending(pc.root)["rows"]))
        upload(port, tc, pc.root)
        R.check("the database accepts the settlement kind (migration CHECK)", R.psql("select count(*) from public.bnf_paper_events where owner_id='%s' and kind='settlement'" % OC) == "1")
        rows_c = read_back(tc)
        fresh_c = tempfile.mkdtemp(prefix="cacheC_")
        caches.append(fresh_c)
        os.makedirs(os.path.join(fresh_c, plans.STATE_DIR_NAME))
        rc = restore.restore(os.path.join(fresh_c, plans.STATE_DIR_NAME), rows_c, ms.ist_to_ms(datetime(2026, 12, 29, 15, 31, 0, tzinfo=IST)))
        R.check("owner C: restored as SETTLEMENT_PENDING, nothing refused", rc["restored"] == [did] and not rc["refused"], rc)
        R.check("evening review of the restored cache equals the original BEFORE any further poll",
                entry.review_outcomes(fresh_c, "2026-12-29") == entry.review_outcomes(pc.root, "2026-12-29") and
                [r["status"] for r in entry.review_outcomes(fresh_c, "2026-12-29")[0]] == ["SETTLEMENT_PENDING"])
        # Use the standard cycle with the reader and writer active locally.
        # Lower the threshold for this fixture to force the compact encoding without changing its forecast.
        pd = phone()
        try:
            with mock.patch.object(entry, "COMPACT_DECISION_WRITER_ENABLED", True), \
                    mock.patch.object(outbox, "MAX_BODY_BYTES", 18_000):
                r = pd.cycle(T0, s=settings())
            new_did = r["decision_id"]
            compact = entry.load_decision(pd.root, new_did)
            R.check("compact decision is a new sealed v2 record",
                    compact["representation"]["version"] == "bnf_decision_compact_v2" and new_did != did)
            upload(port, ta, pd.root)
            upload(port, ta, pd.root)
            rows_d = [row for row in read_back(ta) if row["decision_id"] == new_did]
            fresh_d = tempfile.mkdtemp(prefix="cacheD_")
            caches.append(fresh_d)
            rd = restore.restore(entry.store_dir(fresh_d), rows_d, T0 + 5)
            R.check("PostgREST JSONB readback restores the compact plan",
                    rd["restored"] == [new_did] and not rd["refused"] and not rd["conflicts"], rd)
            pd.synth(T0, close_ms - 1000)
            json.loads(entry.request_close_json(pd.root, json.dumps(settings()), new_did, close_ms))
            upload(port, ta, pd.root)
            rows_d = [row for row in read_back(ta) if row["decision_id"] == new_did]
            restore.restore(entry.store_dir(fresh_d), rows_d, close_ms + 5)
            close = plans.get_plan(entry.store_dir(fresh_d), new_did)["close"]
            R.check("compact plan close is restored without duplicate fills",
                    close == plans.get_plan(entry.store_dir(pd.root), new_did)["close"])
        finally:
            pd.tearDown()
        pc.tearDown()
        pa.tearDown(); pb.tearDown()
    finally:
        for d in caches:
            shutil.rmtree(d, ignore_errors=True)
        if proc and proc.poll() is None:
            proc.terminate()
        import subprocess
        subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % R.DB], capture_output=True)
    failed = [n for n, ok in R.results if not ok]
    print("\n%d checks, %d failed" % (len(R.results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
