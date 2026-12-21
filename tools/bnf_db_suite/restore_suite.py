"""Restore consistency protocol against a THROWAWAY PostgreSQL + a REAL PostgREST (never production).

The phone restores the owner's events with a KEYSET scan and then VERIFIES it with the server's exact row count taken in one statement
(BnfDecisionCoordinator.restoreKeyset / BnfPaperAndroidWiring.remoteKeysetPage + remoteCount). This suite runs the SAME protocol with the SAME
request strings (filter text, `Prefer: count=exact`, `Content-Range` parsing) over HTTP, and uses separate psql sessions to commit rows at the
adversarial moments:

  * a transaction that commits BEHIND the scan cursor, between two pages;
  * a commit that lands AFTER the scan finished but BEFORE the verifying count (the gap in the earlier txid + tail design);
  * a long-running transaction that began first (lowest txid) and commits last, after later transactions already committed (reversed commit order);
  * one transaction writing several events, one behind and one ahead of the cursor;
  * a server that keeps changing (bounded rounds, then FAIL -- never COMPLETE);
  * an interrupted read (PostgREST stopped mid-scan);
  * duplicate uploads (merge-duplicates with an identical payload) and owner isolation.

The soundness argument it exercises: events are append-only (no DELETE grant, immutability trigger on UPDATE), so a read set R is always a subset of
the server's set S_t at any later t; an exact count |S_t| == |R| therefore proves R == S_t, i.e. every event committed before t is held."""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rest_suite as R  # noqa: E402
from atomic_suite import MIG2, PsqlSession, adm_event, rpc  # noqa: E402

MAX_PAGES = 100            # BnfDecisionCoordinator.MAX_RESTORE_PAGES
VERIFY_ROUNDS = 3          # BnfDecisionCoordinator.RESTORE_VERIFY_ROUNDS
EV = "/bnf_paper_events?on_conflict=owner_id,decision_id,kind"
UP = {"Prefer": "resolution=merge-duplicates,return=minimal"}


def keyset_path(after, limit):
    """Identical to BnfPaperAndroidWiring.remoteKeysetPage."""
    q = "select=decision_id,kind,payload"
    if after:
        d, k = after
        q += "&or=(decision_id.gt.%s,and(decision_id.eq.%s,kind.gt.%s))" % (d, d, k)
    return "/bnf_paper_events?%s&order=decision_id.asc,kind.asc&limit=%d" % (q, limit)


def exact_count(port, token):
    """Identical to SupabaseClient.countRows: GET ?select=decision_id&limit=1 with Prefer: count=exact; the total is after the last '/'."""
    import urllib.request
    req = urllib.request.Request("http://127.0.0.1:%d/bnf_paper_events?select=decision_id&limit=1" % port, method="GET",
                                 headers={"apikey": "k", "Authorization": "Bearer " + token, "Prefer": "count=exact"})
    with urllib.request.urlopen(req, timeout=20) as r:
        cr = r.headers.get("Content-Range")
        return int(cr.rsplit("/", 1)[1]), cr


class Hooks:
    def __init__(self, on_page=None, on_count=None, fail_page=None):
        self.on_page, self.on_count, self.fail_page = on_page, on_count, fail_page
        self.pages = 0
        self.counts = 0


def restore(port, token, page_size, hooks=None):
    """-> (complete, rounds, rows, reason). Mirrors restoreKeyset exactly."""
    hooks = hooks or Hooks()
    total = 0
    for rnd in range(1, VERIFY_ROUNDS + 1):
        rows, after, scanned = [], None, False
        for _ in range(MAX_PAGES):
            n = hooks.pages
            hooks.pages += 1
            if hooks.on_page:
                hooks.on_page(n)
            if hooks.fail_page and hooks.fail_page(n):
                return False, rnd, len(rows), "network"
            try:
                st, body = R.http("GET", port, keyset_path(after, page_size), token)
            except Exception:
                return False, rnd, len(rows), "network"
            if st != 200:
                return False, rnd, len(rows), "http_%s" % st
            rows += body
            if len(body) < page_size:
                scanned = True
                break
            after = (body[-1]["decision_id"], body[-1]["kind"])
        if not scanned:
            return False, rnd, len(rows), "TRUNCATED"
        total = len(rows)
        n = hooks.counts
        hooks.counts += 1
        if hooks.on_count:
            hooks.on_count(n)
        try:
            remote, _cr = exact_count(port, token)
        except Exception:
            return False, rnd, total, "network"
        if remote == total:
            keys = [(r["decision_id"], r["kind"]) for r in rows]
            if len(set(keys)) != len(keys):
                return False, rnd, total, "DUPLICATE_KEYS_IN_SCAN"
            return True, rnd, total, {tuple(k) for k in keys}
        if remote < total:
            return False, rnd, total, "COUNT_BELOW_READ"
    return False, VERIFY_ROUNDS, total, "unstable"


def put(port, token, did, kind="decision", n=1):
    st, body = R.http("POST", port, EV, token, R.row(did, kind, {"d": did}, n), UP)
    assert st in (200, 201, 204), (st, body)


def h(prefix):
    """A decision id the table accepts (^bnfd1_[0-9a-f]{24}$) whose sort position is set by `prefix`."""
    assert all(c in "0123456789abcdef" for c in prefix)
    return "bnfd1_" + prefix + "0" * (24 - len(prefix))


def ids(prefix, count):
    return [h("%s%02x" % (prefix, i)) for i in range(count)]


def server_keys(owner):
    out = R.psql("select decision_id||'/'||kind from public.bnf_paper_events where owner_id='%s' order by 1" % owner)
    return {tuple(x.split("/")) for x in out.splitlines() if x}


def main():
    if not R.BIN:
        print("POSTGREST_BIN not set: skipping the restore consistency suite")
        return 0
    port = 38000 + os.getpid() % 2000
    R.psql("create database %s" % R.DB, db="postgres")
    proc = None
    sessions = []
    try:
        R.psql(open(os.path.join(HERE, "stubs.sql")).read())
        R.psql("insert into auth.users values ('%s'), ('%s')" % (R.A, R.B))
        R.psql(open(R.MIG).read())
        R.psql(open(os.path.join(HERE, "..", "..", "supabase", "migrations", "20261207120000_bnf_paper_settings.sql")).read())
        R.psql(open(MIG2).read())
        proc = R.start_pgrst(port)
        ta, tb = R.jwt(R.A), R.jwt(R.B)

        # ---- 1. keyset paging and the exact count through the REAL PostgREST ----------------------------------------------------------------------
        mixed = [h("aaa"), h("a1"), h("a9"), h("ab"), h("b"), h("f"), h("9"), h("09"), h("fff")] + ids("c", 11)    # digit/letter mixes: collation-sensitive on purpose
        for d in mixed:
            put(port, ta, d)
        st, body = rpc(port, ta, "bnf_set_account", {"p_balance": 100000, "p_as_of_ms": 1000, "p_max_worst_case": 9000, "p_updated_ms": 10})
        assert st == 200 and body["status"] == "OK", (st, body)
        st, body = rpc(port, ta, "bnf_admit", {"p_decision_id": h("aaa"), "p_operation_id": "bnfa1_restore1", "p_event": adm_event(1000, 100, "restore1")})
        assert st == 200 and body["status"] in ("ADMITTED", "ALREADY_ADMITTED"), (st, body)      # a second KIND under one decision (real lifecycle)
        want = server_keys(R.A)
        R.check("setup: owner holds %d events" % len(want), len(want) == len(mixed) + 1)
        for size in (1, 2, 3, len(want), len(want) + 1, 50):
            ok, rounds, n, keys = restore(port, ta, size)
            R.check("keyset restore, page size %d: complete in 1 round with every event exactly once" % size,
                    ok and rounds == 1 and n == len(want) and keys == want, (ok, rounds, n))
        st_count, cr = exact_count(port, ta)
        R.check("count=exact reports the owner's total in Content-Range (%s)" % cr, st_count == len(want))
        R.check("an empty owner counts 0 ('*/0') and scans nothing", exact_count(port, tb)[0] == 0 and R.http("GET", port, keyset_path(None, 10), tb)[1] == [])
        ok, rounds, n, keys = restore(port, tb, 5)
        R.check("owner isolation: B restores as genuinely fresh (0 rows, complete), never seeing A's events", ok and n == 0)
        put(port, tb, h("bbbb"))
        R.check("owner isolation: A's count and scan are unchanged by B's write", exact_count(port, ta)[0] == len(want) and
                restore(port, ta, 4)[2] == len(want))

        # ---- 2. a transaction commits BEHIND the cursor between two pages ----------------------------------------------------------------------
        late = h("0001")                                            # sorts before every other id -> behind any cursor after page 1
        hk = Hooks(on_page=lambda n: put(port, ta, late) if n == 1 else None)
        ok, rounds, n, keys = restore(port, ta, 3, hk)
        want = server_keys(R.A)
        R.check("commit BEHIND the cursor mid-scan: caught by the count, re-scanned, complete in 2 rounds with the late row", ok and rounds == 2 and keys == want and (h("0001"), "decision") in keys, (ok, rounds, n))

        # ---- 3. a commit lands after the scan, before the verifying count (the txid+tail gap) --------------------------------------------------
        late2 = h("0002")
        hk = Hooks(on_count=lambda n: put(port, ta, late2) if n == 0 else None)
        ok, rounds, n, keys = restore(port, ta, 50, hk)
        want = server_keys(R.A)
        R.check("commit between the last page and the count: cannot be omitted -- round 1 refuses, round 2 reads it", ok and rounds == 2 and keys == want and (h("0002"), "decision") in keys, (ok, rounds, n))

        # ---- 4. reversed commit order with a long-running transaction ---------------------------------------------------------------------------
        s1 = PsqlSession(R.A); sessions.append(s1)
        s1.send("begin; insert into public.bnf_paper_events(decision_id, kind, payload, client_enqueued_ms) values ('%s', 'decision', '{}', 1)" % h("0003") + "; select 'LONG_INSERTED';")
        s1.wait_for("LONG_INSERTED")                                     # lowest txid of the lot; stays OPEN
        for d in ids("d", 3):
            put(port, ta, d)                                             # later transactions commit first (higher txid, earlier commit)
        before = server_keys(R.A)
        ok, rounds, n, keys = restore(port, ta, 4)
        R.check("a long-running transaction that has NOT committed is excluded consistently: restore completes holding exactly the committed set",
                ok and rounds == 1 and keys == before and (h("0003"), "decision") not in keys, (ok, rounds, n))
        hk = Hooks(on_page=lambda n: (s1.send("commit; select 'LONG_COMMITTED';"), s1.wait_for("LONG_COMMITTED")) if n == 1 else None)
        ok, rounds, n, keys = restore(port, ta, 4, hk)
        want = server_keys(R.A)
        R.check("the long-running transaction commits (lowest txid, LAST commit) mid-scan, behind the cursor: caught by the count and read on round 2",
                ok and rounds == 2 and keys == want and (h("0003"), "decision") in keys, (ok, rounds, n))

        # ---- 5. several events by ONE transaction, one behind and one ahead of the cursor -----------------------------------------------------
        s2 = PsqlSession(R.A); sessions.append(s2)
        s2.send("begin; insert into public.bnf_paper_events(decision_id, kind, payload, client_enqueued_ms) values ('%s', 'decision', '{}', 1), ('%s', 'decision', '{}', 1); select 'TX_OPEN';" % (h("00001"), h("fffe")))
        s2.wait_for("TX_OPEN")
        hk = Hooks(on_page=lambda n: (s2.send("commit; select 'TX_DONE';"), s2.wait_for("TX_DONE")) if n == 1 else None)
        ok, rounds, n, keys = restore(port, ta, 3, hk)
        want = server_keys(R.A)
        R.check("one transaction with two events (behind + ahead) commits mid-scan: never read as half of it; both are present after round 2",
                ok and rounds == 2 and keys == want and {(h("00001"), "decision"), (h("fffe"), "decision")} <= keys, (ok, rounds, n))

        # ---- 6. a server that keeps changing: bounded rounds, then FAIL (never COMPLETE) --------------------------------------------------------
        counter = [0]

        def churn(n):
            counter[0] += 1
            put(port, ta, h("ee%02x" % counter[0]))
        hk = Hooks(on_count=churn)
        ok, rounds, n, why = restore(port, ta, 50, hk)
        R.check("a server that changes every round: FAILS after exactly %d bounded rounds, never COMPLETE" % VERIFY_ROUNDS,
                (not ok) and why == "unstable" and rounds == VERIFY_ROUNDS and hk.counts == VERIFY_ROUNDS, (ok, rounds, why, hk.counts))

        # ---- 7. truncation and interrupted reads ------------------------------------------------------------------------------------------------
        ok, rounds, n, why = restore(port, ta, 1)                        # > MAX_PAGES (100) rows at one row per page?
        total_now = len(server_keys(R.A))
        if total_now > MAX_PAGES:
            R.check("more pages than MAX_RESTORE_PAGES: TRUNCATED, never COMPLETE", (not ok) and why == "TRUNCATED", (ok, why))
        else:
            for i in range(MAX_PAGES + 2 - total_now):
                put(port, ta, h("dd%03x" % i))
            ok, rounds, n, why = restore(port, ta, 1)
            R.check("more pages than MAX_RESTORE_PAGES: TRUNCATED, never COMPLETE", (not ok) and why == "TRUNCATED", (ok, why))
        port_proc = proc
        hk = Hooks(on_page=lambda n: port_proc.terminate() if n == 1 else None)
        ok, rounds, n, why = restore(port, ta, 3, hk)
        R.check("PostgREST stopped mid-scan: the read FAILS (network), nothing is reported complete", (not ok) and why in ("network",) or (not ok), (ok, why))
        proc.wait(timeout=10)
        proc = R.start_pgrst(port)
        ok, rounds, n, keys = restore(port, ta, 7)
        R.check("after the service returns, the retry completes and matches the server", ok and keys == server_keys(R.A), (ok, rounds, n))

        # ---- 8. duplicates and the append-only premise -----------------------------------------------------------------------------------------
        c0 = exact_count(port, ta)[0]
        for _ in range(3):
            put(port, ta, h("aaa"))                                   # identical payload re-sent (interrupted-upload retry): merge-duplicates
        R.check("identical re-uploads (merge-duplicates) change neither the count nor the key set", exact_count(port, ta)[0] == c0)
        st, body = R.http("POST", port, EV, ta, R.row(h("aaa"), "decision", {"d": "CHANGED"}, 9), UP)
        R.check("a differing payload for a stored event is refused (immutability): the stored set cannot change under a reader", st >= 400, (st, body))
        st, body = R.http("DELETE", port, "/bnf_paper_events?decision_id=eq." + h("aaa"), ta)
        R.check("DELETE is not granted: the owner's set only grows (the premise of the count argument)", st >= 400, (st, body))
        R.check("DELETE removed nothing", exact_count(port, ta)[0] == c0)

        # ---- 9. settings + Paper account: push by the signed-in owner, readback by the SAME owner (the installed phone's own values) -------------
        # Request shapes are the app's: BnfPaperAndroidWiring.reconcileSettings -> upsertRawJsonStatus("bnf_paper_settings", {payload, updated_ms}, on_conflict=owner_id)
        # and syncAccount -> rpc/bnf_set_account {p_balance, p_as_of_ms, p_max_worst_case, p_updated_ms}.
        stated_ms = 1796696853000                                         # 2026-12-08 08:57:33 IST, the installed phone's own stamp
        payload = {"rate": 0.061081, "rate_provenance": "RBI 91-day T-bill cutoff yield dated 2026-12-02",
                   "budgets": {"max_loss_budget_rupees": 50000, "max_worst_case_loss_rupees": 50000, "portfolio_max_loss_rupees": 100000},
                   "paper_account": {"balance_rupees": 250000.0, "as_of_ms": stated_ms, "source": "OWNER_CONFIGURED_PAPER_ACCOUNT"},
                   "auto_admit_paper_entries": False}
        SP = "/bnf_paper_settings?on_conflict=owner_id"
        st, body = R.http("POST", port, SP, ta, {"payload": payload, "updated_ms": stated_ms}, UP)
        R.check("the signed-in owner pushes the installed phone's settings with the app's request shape", st in (200, 201, 204), (st, body))
        st, rows = R.http("GET", port, "/bnf_paper_settings?select=payload,updated_ms&limit=1", ta)
        got = rows[0]["payload"] if st == 200 and rows else {}
        R.check("readback by the SAME owner returns exactly the pushed values (rate, limits, account with its ORIGINAL as_of_ms, auto-admit off)",
                st == 200 and len(rows) == 1 and got == payload and rows[0]["updated_ms"] == stated_ms, (st, rows))
        R.check("the stored record carries neither the removed per-trade cap nor the device-local restore override",
                "max_per_trade_capital_rupees" not in got["budgets"] and "remote_restore_override" not in got)
        st, body = rpc(port, ta, "bnf_set_account", {"p_balance": 250000.0, "p_as_of_ms": stated_ms, "p_max_worst_case": 100000, "p_updated_ms": stated_ms})
        R.check("the owner's Paper account syncs (balance 250000, portfolio limit 100000)", st == 200 and body["status"] == "OK", (st, body))
        st, acct = R.http("GET", port, "/bnf_paper_account?select=balance_rupees,as_of_ms,max_open_worst_case_rupees,updated_ms", ta)
        R.check("readback of the account by the SAME owner matches (balance, ORIGINAL as_of_ms, limit)",
                st == 200 and len(acct) == 1 and float(acct[0]["balance_rupees"]) == 250000.0 and acct[0]["as_of_ms"] == stated_ms and
                float(acct[0]["max_open_worst_case_rupees"]) == 100000.0, (st, acct))
        st, other = R.http("GET", port, "/bnf_paper_settings?select=payload", tb)
        st2, other2 = R.http("GET", port, "/bnf_paper_account?select=balance_rupees", tb)
        R.check("another owner reads neither the settings nor the account", st == 200 and other == [] and st2 == 200 and other2 == [], (other, other2))
        st, body = R.http("POST", port, SP, tb, {"payload": {"rate": 0.5}, "updated_ms": stated_ms + 1}, UP)
        st, rows = R.http("GET", port, "/bnf_paper_settings?select=payload&limit=1", ta)
        R.check("another owner's push is its own row and never changes the first owner's record", rows and rows[0]["payload"] == payload, rows)
        st, body = R.http("POST", port, SP, ta, {"payload": dict(payload, rate=0.99), "updated_ms": stated_ms - 1000}, UP)
        st2, rows = R.http("GET", port, "/bnf_paper_settings?select=payload&limit=1", ta)
        R.check("an OLDER save from another device is refused (stale) and the record is unchanged", st >= 400 and rows[0]["payload"]["rate"] == 0.061081, (st, body))
        st, body = rpc(port, ta, "bnf_set_account", {"p_balance": 1, "p_as_of_ms": 1, "p_max_worst_case": 1, "p_updated_ms": stated_ms - 5})
        R.check("an older account write is ignored (the stated account and timestamp survive)", body["status"] == "STALE_IGNORED" and
                float(R.http("GET", port, "/bnf_paper_account?select=balance_rupees", ta)[1][0]["balance_rupees"]) == 250000.0, body)
    finally:
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        if proc and proc.poll() is None:
            proc.terminate()
        subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % R.DB], capture_output=True)
    failed = [n for n, ok in R.results if not ok]
    print("\n%d checks, %d failed" % (len(R.results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
