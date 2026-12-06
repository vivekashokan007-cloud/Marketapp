"""Scratch-database suite for supabase/migrations/20261206120000_bnf_paper_events.sql (driven through psql).

Run via tools/bnf_db_suite/run.sh, which starts a throwaway PostgreSQL cluster. The Supabase pieces the migration
relies on are stubbed minimally and IDENTICALLY to their contract: roles anon/authenticated, auth.users, and
auth.uid() = nullif(current_setting('request.jwt.claim.sub', true),'')::uuid (PostgREST sets that setting per request
after `set role`). What this does NOT cover: PostgREST HTTP/JWT verification itself, and the real Supabase project.

The outbox rows uploaded here are produced by the SHIPPED Python lifecycle (cycle_json) -- real decision, admission,
exit-intent and close payloads -- and sent exactly the way BnfPaperAndroidWiring.upsertRow maps them."""
import json
import os
import subprocess
import sys
import tempfile
import uuid

ROOT = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
PY = os.path.join(ROOT, "app", "src", "main", "python")
sys.path.insert(0, PY)
sys.path.insert(0, os.path.join(PY, "tests"))
DB = "bnf_events_%d" % os.getpid()
MIG = os.path.join(ROOT, "supabase", "migrations", "20261206120000_bnf_paper_events.sql")
A, B = str(uuid.uuid4()), str(uuid.uuid4())
results = []


def psql(sql, db=None, check=True):
    p = subprocess.run(["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db or DB], input=sql, text=True,
                       capture_output=True)
    if check and p.returncode != 0:
        raise RuntimeError(p.stderr)
    return p


def as_user(uid, sql, role="authenticated"):
    pre = "set role %s;\n" % role
    if uid:
        pre += "select set_config('request.jwt.claim.sub', %s, false);\n" % q(uid)
    return psql(pre + sql, check=False)


def val(sql):
    return psql(sql).stdout.strip()


def q(s):
    return "'" + s.replace("'", "''") + "'"


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- " + str(detail)[:300]))


def upsert_sql(did, kind, payload, enq=1):
    """What PostgREST executes for SupabaseClient.upsert(on_conflict=owner_id,decision_id,kind) + merge-duplicates."""
    return ("insert into public.bnf_paper_events(decision_id, kind, payload, client_enqueued_ms) values (%s, %s, %s::jsonb, %d) "
            "on conflict (owner_id, decision_id, kind) do update set payload = excluded.payload, "
            "client_enqueued_ms = excluded.client_enqueued_ms;" % (q(did), q(kind), q(json.dumps(payload)), enq))


def lifecycle_rows():
    """Real outbox rows (decision, admission, exit_intent?, close) from the shipped lifecycle on the real Dec-4 captures."""
    import bnf_paper_entry_v1 as entry
    import bnf_sync_outbox_v1 as outbox
    from bnf_cp2_testlib import T0
    from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files
    import test_bnf_paper_cycle_v1 as t
    root = tempfile.mkdtemp(prefix="dbsuite_cycle_")
    write_device_files(root)
    entry.write_artifacts(root, t.SESSION, t.artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
    r0 = json.loads(entry.cycle_json(root, json.dumps(t.settings()), T0))
    import bnf_decision_plan_v1 as plans
    plan = plans.plan_overview(entry.store_dir(root))[0]
    move = {f["instrument_key"]: 400.0 for f in plans._read(entry.store_dir(root))["plans"][0]["admission"]["fills"]}
    write_device_files(root, shifted_quote_records(fixture_records(), T0, T0 + 300_000, points_by_key=move))
    json.loads(entry.cycle_json(root, json.dumps(t.settings()), T0 + 300_000))
    rows = outbox.pending(root)["rows"]
    return r0["decision_id"], rows


def main():
    psql("create database %s" % DB, db="postgres")
    try:
        psql("""
          create role anon nologin; create role authenticated nologin;
          create schema auth; create table auth.users(id uuid primary key);
          create function auth.uid() returns uuid language sql stable as
            $$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
          grant usage on schema auth, public to anon, authenticated;
          grant execute on function auth.uid() to anon, authenticated;
          insert into auth.users values (%s), (%s);""" % (q(A), q(B)))
        psql(open(MIG).read())
        did = "bnfd1_" + "a" * 24
        pay = {"x": 1}

        # ---- ownership and isolation -------------------------------------------------------------------------------
        p = as_user(A, upsert_sql(did, "decision", pay))
        check("owner can insert (owner_id defaulted from the session, never sent)", p.returncode == 0, p.stderr)
        check("owner_id equals the caller", val("select owner_id = %s::uuid from public.bnf_paper_events" % q(A)) == "t")
        check("owner reads own row", as_user(A, "select count(*) from public.bnf_paper_events;").stdout.split()[-1] == "1")
        check("other account reads NOTHING", as_user(B, "select count(*) from public.bnf_paper_events;").stdout.split()[-1] == "0")
        p = as_user(B, "update public.bnf_paper_events set client_enqueued_ms = 2 returning 1;")
        check("other account cannot modify the owner's row", p.returncode == 0 and "1" not in p.stdout.split("\n")[-2:], p.stdout + p.stderr)
        check("row unchanged after the attempt", val("select client_enqueued_ms from public.bnf_paper_events") == "1")
        p = as_user(B, "insert into public.bnf_paper_events(owner_id, decision_id, kind, payload) values (%s, %s, 'close', '{}');" % (q(A), q(did)))
        check("other account cannot insert a row AS the owner (forged owner_id)", p.returncode != 0 and "row-level security" in p.stderr, p.stderr)
        p = as_user(B, upsert_sql(did, "decision", {"y": 2}))
        check("same (decision, kind) from another account is its OWN row (owner is part of the key)", p.returncode == 0, p.stderr)
        check("two accounts, two rows; each sees one",
              val("select count(*) from public.bnf_paper_events") == "2"
              and as_user(A, "select count(*) from public.bnf_paper_events;").stdout.split()[-1] == "1"
              and as_user(B, "select count(*) from public.bnf_paper_events;").stdout.split()[-1] == "1")

        # ---- no anonymous access, no delete -----------------------------------------------------------------------------
        for what, sql in (("select", "select 1 from public.bnf_paper_events limit 1;"),
                          ("insert", "insert into public.bnf_paper_events(decision_id,kind,payload) values (%s,'close','{}');" % q(did))):
            p = as_user(None, sql, role="anon")
            check("anon %s is denied" % what, p.returncode != 0 and "permission denied" in p.stderr, p.stderr)
        p = as_user(None, upsert_sql(did, "close", pay))
        check("authenticated role WITHOUT a user session cannot write (no owner)", p.returncode != 0, p.stdout)
        p = as_user(A, "delete from public.bnf_paper_events;")
        check("owner cannot delete events", p.returncode != 0 and "permission denied" in p.stderr, p.stderr)

        # ---- idempotent retry + immutability ----------------------------------------------------------------------------
        for _ in range(3):
            as_user(A, upsert_sql(did, "decision", pay))
        check("retried identical upload leaves exactly one row", val("select count(*) from public.bnf_paper_events where owner_id=%s" % q(A)) == "1")
        p = as_user(A, upsert_sql(did, "decision", {"x": 999}))
        check("a replay with a DIFFERENT payload is refused", p.returncode != 0 and "BNF_EVENT_PAYLOAD_IMMUTABLE" in p.stderr, p.stderr)
        check("stored payload unchanged", val("select payload::text from public.bnf_paper_events where owner_id=%s" % q(A)) == '{"x": 1}')
        p = as_user(A, "update public.bnf_paper_events set kind = 'close';")
        check("key columns cannot be rewritten", p.returncode != 0, p.stdout)

        # ---- bounds -----------------------------------------------------------------------------------------------------
        for name, d, k, pl in (("decision id format", "nope", "close", "{}"), ("kind set", did, "weird", "{}"),
                               ("payload size bound", did, "exit_intent", json.dumps({"p": "z" * 270000}))):
            p = as_user(A, "insert into public.bnf_paper_events(decision_id,kind,payload) values (%s,%s,%s::jsonb);" % (q(d), q(k), q(pl)))
            check("rejects bad " + name, p.returncode != 0 and "violates check constraint" in p.stderr, p.stderr[:200])

        # ---- the shipped lifecycle's real rows, sent twice (interrupted upload -> retry) ------------------------------------
        psql("truncate public.bnf_paper_events;")
        decision_id, rows = lifecycle_rows()
        kinds = sorted(r["kind"] for r in rows)
        check("lifecycle produced decision, admission and close rows", {"decision", "admission", "close"} <= set(kinds), kinds)
        for attempt in (1, 2):                       # attempt 1's response is "lost"; the app retries everything
            for r in rows:
                p = as_user(A, upsert_sql(r["decision_id"], r["kind"], r["body"], r.get("enqueued_ms") or 1))
                if p.returncode != 0:
                    check("upload %s/%s attempt %d" % (r["kind"], r["decision_id"][:12], attempt), False, p.stderr)
        per_kind = {k: val("select count(*) from public.bnf_paper_events where kind=%s and owner_id=%s and decision_id=%s"
                           % (q(k), q(A), q(decision_id))) for k in ("decision", "admission", "close")}
        check("after retries: exactly one decision, one admission and one close row for the position",
              per_kind == {"decision": "1", "admission": "1", "close": "1"}, per_kind)
        check("admission and close carry the same decision/position identity",
              val("select count(distinct decision_id) from public.bnf_paper_events where kind in ('admission','close')") == "1"
              and val("select min(decision_id) from public.bnf_paper_events where kind='close'") == decision_id)
        check("every uploaded row is stored once (retries add nothing)",
              val("select count(*) from public.bnf_paper_events where owner_id=%s" % q(A)) == str(len({(r["kind"], r["decision_id"]) for r in rows})))
        check("the other account sees none of them", as_user(B, "select count(*) from public.bnf_paper_events;").stdout.split()[-1] == "0")
    finally:
        psql("drop database if exists %s" % DB, db="postgres", check=False)
    failed = [n for n, ok in results if not ok]
    print("\n%d checks, %d failed" % (len(results), len(failed)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
