"""Atomic cross-device admission and commit-safe sync (migration 20261208090000) against a THROWAWAY PostgreSQL + a REAL PostgREST.
Never production. Covered: concurrent admissions with insufficient shared capital, idempotent operation ids and lost-response lookup,
explicit conflicts, owner isolation, ordering guards, close releases capital exactly once, a conflicting close from another device,
REVERSED TRANSACTION COMMIT ORDER against the sync cursor (and why a max-seen watermark would lose a row)."""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rest_suite as R  # noqa: E402

MIG1, MIG2 = R.MIG, os.path.join(HERE, "..", "..", "supabase", "migrations", "20261208090000_bnf_paper_atomic_admission.sql")
DOWN = os.path.join(HERE, "..", "..", "supabase", "migrations", "rollback", "20261208090000_bnf_paper_atomic_admission_down.sql")
EV = "/bnf_paper_events?on_conflict=owner_id,decision_id,kind"
UP = {"Prefer": "resolution=merge-duplicates,return=minimal"}


def did(c):
    return "bnfd1_" + c * 24


def adm_event(need, worst, tag="x"):
    return {"decision_hash": "h", "admission": {"admission_id": "bnfa1_" + tag, "economics": {"affordability_capital_rupees": need, "worst_case_loss_rupees": -worst}}}


def rpc(port, token, name, body):
    return R.http("POST", port, "/rpc/" + name, token, body)


def decision(port, token, d, n=1):
    st, body = R.http("POST", port, EV, token, R.row(d, "decision", {"d": d}, n), UP)
    R.check("decision event %s uploaded" % d[6:12], st in (200, 201, 204), (st, body))


class PsqlSession:
    """A long-lived psql connection acting as an authenticated owner, to hold a transaction open across other commits."""
    def __init__(self, owner):
        self.p = subprocess.Popen(["psql", "-X", "-q", "-At", "-d", R.DB], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.send("set role authenticated; select set_config('request.jwt.claim.sub','%s',false); select 'SESSION_READY';" % owner)
        self.wait_for("SESSION_READY")

    def send(self, sql):
        self.p.stdin.write(sql + "\n")
        self.p.stdin.flush()

    def wait_for(self, marker):
        out = []
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("psql ended: " + "".join(out))
            out.append(line)
            if marker in line:
                return "".join(out)

    def close(self):
        self.send("\\q")
        self.p.wait(timeout=10)


def main():
    if not R.BIN:
        print("POSTGREST_BIN not set: skipping the atomic admission suite")
        return 0
    port = 36000 + os.getpid() % 2000
    R.psql("create database %s" % R.DB, db="postgres")
    proc = None
    try:
        R.psql(open(os.path.join(HERE, "stubs.sql")).read())
        R.psql("insert into auth.users values ('%s'), ('%s')" % (R.A, R.B))
        R.psql(open(MIG1).read())
        R.psql(open(MIG2).read())
        proc = R.start_pgrst(port)
        ta, tb = R.jwt(R.A), R.jwt(R.B)
        ta2 = R.jwt(R.A, exp_in=7200)                               # the owner's SECOND device (same account, separate session)
        d1, d2, d3 = did("1"), did("2"), did("3")

        # ---- ordering and the direct-write guard -----------------------------------------------------------------------------------------------
        st, body = R.http("POST", port, EV, ta, R.row(d1, "close", {"plan_id": d1, "close": {"close_id": "c1"}}), UP)
        R.check("a close before its admission is refused (event ordering)", st >= 400 and "BNF_EVENT_ORDER" in json.dumps(body), (st, body))
        decision(port, ta, d1)
        st, body = R.http("POST", port, "/rpc/bnf_admit", R.jwt(None, role="anon"), {"p_decision_id": d1, "p_operation_id": "bnfa1_anon0", "p_event": adm_event(1, 1)})
        R.check("the anon role cannot call bnf_admit", st >= 400, (st, body))
        st, body = R.http("POST", port, "/rpc/bnf_set_account", R.jwt(None, role="anon"), {"p_balance": 1, "p_as_of_ms": 1, "p_max_worst_case": None, "p_updated_ms": 1})
        R.check("the anon role cannot set an account", st >= 400, (st, body))
        st, body = R.http("POST", port, EV, ta, R.row(d1, "exit_intent", {"plan_id": d2}), UP)
        R.check("an event filed under one decision but naming another plan is refused (integrity)", st >= 400 and "BNF_EVENT_" in json.dumps(body), (st, body))
        st, body = R.http("POST", port, EV, ta, R.row(d1, "admission", adm_event(1, 1)), UP)
        R.check("a DIRECT admission write is refused: only bnf_admit() may create one", st >= 400, (st, body))
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": d1, "p_operation_id": "bnfa1_op1", "p_event": adm_event(60000, 4000, "op1")})
        R.check("admission is rejected until a paper account exists", st == 200 and body["status"] == "REJECTED" and body["reason"] == "PAPER_ACCOUNT_NOT_SET", (st, body))
        st, body = rpc(port, ta, "bnf_set_account", {"p_balance": 100000, "p_as_of_ms": 1000, "p_max_worst_case": 9000, "p_updated_ms": 10})
        R.check("owner sets the paper account", st == 200 and body["status"] == "OK", (st, body))
        st, body = rpc(port, ta, "bnf_set_account", {"p_balance": 1, "p_as_of_ms": 1, "p_max_worst_case": 1, "p_updated_ms": 5})
        R.check("an older device's account write is ignored (monotonic updated_ms)", body["status"] == "STALE_IGNORED" and
                R.psql("select balance_rupees from public.bnf_paper_account where owner_id='%s'" % R.A) == "100000", body)
        st, body = rpc(port, tb, "bnf_admit", {"p_decision_id": d1, "p_operation_id": "bnfa1_opB", "p_event": adm_event(10, 1, "B")})
        R.check("another owner cannot admit against A's decision/account", body["status"] == "REJECTED", body)

        # ---- concurrent admissions on two devices with insufficient shared capital ---------------------------------------------------------------
        decision(port, ta, d2)
        out = {}

        def go(name, token, d, op):
            out[name] = rpc(port, token, "bnf_admit", {"p_decision_id": d, "p_operation_id": op, "p_event": adm_event(60000, 4000, op[-3:])})[1]

        th = [threading.Thread(target=go, args=("dev1", ta, d1, "bnfa1_dev1")), threading.Thread(target=go, args=("dev2", ta2, d2, "bnfa1_dev2"))]
        [t.start() for t in th]
        [t.join() for t in th]
        statuses = sorted(v["status"] for v in out.values())
        R.check("two devices, 60,000 each of 100,000: exactly ONE is admitted and the other refused", statuses == ["ADMITTED", "REJECTED"], out)
        loser = next(v for v in out.values() if v["status"] == "REJECTED")
        R.check("the refusal names the shared shortfall", loser["reason"] == "INSUFFICIENT_AVAILABLE_CAPITAL" and loser["reserved_rupees"] == 60000, loser)
        R.check("one reservation and one admission event exist", R.psql("select count(*) from public.bnf_paper_reservations where owner_id='%s'" % R.A) == "1" and
                R.psql("select count(*) from public.bnf_paper_events where owner_id='%s' and kind='admission'" % R.A) == "1")
        win_d = d1 if out["dev1"]["status"] == "ADMITTED" else d2
        win_op = "bnfa1_dev1" if win_d == d1 else "bnfa1_dev2"
        lose_d = d2 if win_d == d1 else d1
        lose_op = "bnfa1_dev2" if win_d == d1 else "bnfa1_dev1"

        # ---- idempotent operation ids, lost response, conflicts ----------------------------------------------------------------------------------
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": win_d, "p_operation_id": win_op, "p_event": adm_event(60000, 4000, win_op[-3:])})
        R.check("replay of the winning operation (response was lost) is ALREADY_ADMITTED, nothing doubled",
                body["status"] == "ALREADY_ADMITTED" and R.psql("select count(*) from public.bnf_paper_reservations where owner_id='%s'" % R.A) == "1", body)
        st, body = R.http("GET", port, "/bnf_paper_reservations?operation_id=eq.%s&select=decision_id,status" % win_op, ta2)
        R.check("lookup after a lost response by operation id works from another device", st == 200 and body == [{"decision_id": win_d, "status": "RESERVED"}], (st, body))
        # an IDENTICAL retry (lost response) is accepted; the same ids with a CHANGED fill or quantity are a visible conflict and change nothing
        same = adm_event(60000, 4000, win_op[-3:])
        changed_fill = json.loads(json.dumps(same)); changed_fill["admission"]["fills"] = [{"fill_px": 123.45}]
        changed_qty = json.loads(json.dumps(same)); changed_qty["admission"]["economics"]["units"] = 99
        changed_cap = adm_event(10, 4000, win_op[-3:])
        before = R.psql("select reserved_rupees||'/'||worst_case_rupees from public.bnf_paper_reservations where decision_id='%s'" % win_d)
        before_ev = R.psql("select md5(payload::text) from public.bnf_paper_events where decision_id='%s' and kind='admission'" % win_d)
        for label, ev in (("fill", changed_fill), ("quantity", changed_qty), ("reserved capital", changed_cap)):
            st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": win_d, "p_operation_id": win_op, "p_event": ev})
            R.check("same operation, changed %s: CONFLICT ADMISSION_EVIDENCE_CHANGED" % label,
                    body["status"] == "CONFLICT" and body["reason"] == "ADMISSION_EVIDENCE_CHANGED_UNDER_SAME_OPERATION", body)
        R.check("the original reservation and admission evidence are untouched", before == R.psql("select reserved_rupees||'/'||worst_case_rupees from public.bnf_paper_reservations where decision_id='%s'" % win_d)
                and before_ev == R.psql("select md5(payload::text) from public.bnf_paper_events where decision_id='%s' and kind='admission'" % win_d))
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": win_d, "p_operation_id": win_op, "p_event": same})
        R.check("the identical retry is still ALREADY_ADMITTED", body["status"] == "ALREADY_ADMITTED", body)
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": win_d, "p_operation_id": "bnfa1_other0", "p_event": adm_event(1, 1, "o")})
        R.check("same decision, different operation: explicit CONFLICT", body["status"] == "CONFLICT", body)
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": lose_d, "p_operation_id": win_op, "p_event": adm_event(1, 1, "o")})
        R.check("operation id reused for another decision: explicit CONFLICT", body["status"] == "CONFLICT", body)
        st, body = R.http("GET", port, "/bnf_paper_reservations", tb)
        R.check("owner B sees none of A's reservations", st == 200 and body == [], (st, body))
        st, body = R.http("GET", port, "/bnf_paper_account", tb)
        R.check("owner B sees none of A's account", st == 200 and body == [], (st, body))

        # ---- request expiry is decided by the SERVER's clock; a replay of an already-committed admission is still answered after expiry -------------
        d4, d5 = did("4"), did("5")
        decision(port, ta, d4); decision(port, ta, d5)
        now_ms = int(time.time() * 1000)
        expired = adm_event(1000, 100, "x4"); expired["admission"]["request"] = {"requested_ms": now_ms - 200_000, "expires_ms": now_ms - 110_000}
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": d4, "p_operation_id": "bnfa1_exp04", "p_event": expired})
        R.check("an EXPIRED request is refused by the server clock and reserves nothing",
                body["status"] == "REJECTED" and body["reason"] == "ADMISSION_REQUEST_EXPIRED" and
                R.psql("select count(*) from public.bnf_paper_reservations where decision_id='%s'" % d4) == "0", body)
        short = adm_event(1000, 100, "x5"); short["admission"]["request"] = {"requested_ms": now_ms, "expires_ms": now_ms + 2500}
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": d5, "p_operation_id": "bnfa1_exp05", "p_event": short})
        R.check("a request inside its expiry is admitted", body["status"] == "ADMITTED", body)
        time.sleep(3.2)
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": d5, "p_operation_id": "bnfa1_exp05", "p_event": short})
        R.check("the SAME committed request replayed after its expiry (late recovery) is still ALREADY_ADMITTED", body["status"] == "ALREADY_ADMITTED", body)
        st, body = R.http("GET", port, "/bnf_paper_reservations?operation_id=eq.bnfa1_exp05&select=status", ta)
        R.check("and the lookup by operation id finds the committed reservation", st == 200 and body == [{"status": "RESERVED"}], (st, body))
        st, body = R.http("GET", port, "/bnf_paper_reservations?operation_id=eq.bnfa1_exp04&select=status", ta)
        R.check("the expired, never-committed operation is NOT found (so the phone may void it)", st == 200 and body == [], (st, body))
        rpc(port, ta, "bnf_set_account", {"p_balance": 100000, "p_as_of_ms": 1000, "p_max_worst_case": 9000, "p_updated_ms": 11})   # unchanged account

        # ---- portfolio worst-case exposure is enforced with the same lock -------------------------------------------------------------------------
        decision(port, ta, d3)
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": d3, "p_operation_id": "bnfa1_exp03", "p_event": adm_event(1000, 6000, "e3")})
        R.check("worst-case exposure over the owner's portfolio limit is refused (4,000 + 6,000 > 9,000)",
                body["status"] == "REJECTED" and body["reason"] == "PORTFOLIO_WORST_CASE_EXCEEDED", body)

        # ---- close releases capital exactly once; a conflicting close from another device is an explicit database conflict ---------------------------
        close = {"close": {"close_id": "bnfc1_aaa", "closed_ms": 5000, "net_rupees": -20000.5}, "plan_id": win_d}
        st, _ = R.http("POST", port, EV, ta, R.row(win_d, "close", close), UP)
        R.check("the close is accepted after its admission", st in (200, 201, 204), st)
        R.check("the reservation is RELEASED once", R.psql("select status||'/'||close_id from public.bnf_paper_reservations where decision_id='%s'" % win_d) == "RELEASED/bnfc1_aaa")
        st, _ = R.http("POST", port, EV, ta2, R.row(win_d, "close", close, 9), UP)
        R.check("duplicate delivery of the same close from another device is idempotent", st in (200, 201, 204), st)
        st, body = R.http("POST", port, EV, ta2, R.row(win_d, "close", {"close": {"close_id": "bnfc1_bbb", "closed_ms": 5000, "net_rupees": 99999}, "plan_id": win_d}, 10), UP)
        R.check("a DIFFERENT close for the same position is refused: BNF_EVENT_PAYLOAD_IMMUTABLE", st >= 400 and "BNF_EVENT_PAYLOAD_IMMUTABLE" in json.dumps(body), (st, body))
        R.check("capital was released once, not twice", R.psql("select count(*) from public.bnf_paper_reservations where status='RELEASED'") == "1")
        st, body = rpc(port, ta2, "bnf_admit", {"p_decision_id": lose_d, "p_operation_id": lose_op, "p_event": adm_event(90000, 4000, lose_op[-3:])})
        R.check("the realized LOSS of the close (-20,000.50) reduces what is available: 90,000 no longer fits in 79,999.50",
                body["status"] == "REJECTED" and abs(body["available_rupees"] - 79999.5) < 1e-6, body)
        st, body = rpc(port, ta2, "bnf_admit", {"p_decision_id": lose_d, "p_operation_id": lose_op, "p_event": adm_event(60000, 4000, lose_op[-3:])})
        R.check("the capital freed by the single close is now available to the other device's retry", body["status"] == "ADMITTED", body)

        # ---- reversed transaction commit order vs the sync cursor ---------------------------------------------------------------------------------
        slow, fast = PsqlSession(R.A), PsqlSession(R.A)
        dslow, dfast = did("a"), did("b")
        slow.send("begin; insert into public.bnf_paper_events(decision_id, kind, payload) values ('%s','decision','{\"s\":1}'); select 'SLOW_STAGED';" % dslow)
        slow.wait_for("SLOW_STAGED")                                      # transaction S starts FIRST (lower txid) and stays uncommitted
        fast.send("insert into public.bnf_paper_events(decision_id, kind, payload) values ('%s','decision','{\"f\":1}'); select 'FAST_DONE';" % dfast)
        fast.wait_for("FAST_DONE")                                        # transaction F starts later and COMMITS FIRST
        st, cur = R.http("POST", port, "/rpc/bnf_sync_cursor", ta, {})
        st2, seen = R.http("GET", port, "/bnf_paper_events?select=decision_id,txid&txid=gte.0&order=txid", ta)
        have = {r["decision_id"] for r in seen}
        R.check("first read sees the fast transaction only (the slow one is not committed)", dfast in have and dslow not in have, seen)
        max_seen = max(r["txid"] for r in seen)                           # what a naive 'last seen txid' watermark would store
        R.check("the cursor sits at or below the still-open transaction's id (never beyond an unfinished transaction)", cur <= max_seen, (cur, max_seen))
        slow.send("commit; select 'SLOW_COMMITTED';")
        slow.wait_for("SLOW_COMMITTED")                                   # the slow transaction commits AFTER the fast one
        st3, naive = R.http("GET", port, "/bnf_paper_events?select=decision_id&txid=gt.%d" % max_seen, ta)
        R.check("a max-seen watermark LOSES the late-committing row (the defect this replaces)", dslow not in {r["decision_id"] for r in naive}, naive)
        st4, safe = R.http("GET", port, "/bnf_paper_events?select=decision_id&txid=gte.%d" % cur, ta)
        R.check("the cursor-based read picks up the late-committing row", dslow in {r["decision_id"] for r in safe}, safe)
        slow.close(); fast.close()

        # ---- rollback leaves the immutable event log intact ----------------------------------------------------------------------------------------
        before = R.psql("select count(*) from public.bnf_paper_events")
        R.psql(open(DOWN).read())
        R.check("rollback keeps every event row", R.psql("select count(*) from public.bnf_paper_events") == before)
        R.check("rollback removes the added objects", R.psql("select count(*) from pg_proc where proname in ('bnf_admit','bnf_set_account','bnf_sync_cursor')") == "0" and
                R.psql("select to_regclass('public.bnf_paper_reservations') is null") == "t")
        R.psql(open(MIG2).read())
        R.check("the migration re-applies cleanly after a rollback", R.psql("select count(*) from pg_proc where proname='bnf_admit'") == "1")
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % R.DB], capture_output=True)
    failed = [n for n, ok in R.results if not ok]
    print("\n%d checks, %d failed" % (len(R.results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
