"""PostgREST + JWT integration for supabase/migrations/20261206120000_bnf_paper_events.sql.

Starts a REAL PostgREST (set POSTGREST_BIN) against a throwaway PostgreSQL, mints HS256 JWTs for two accounts and exercises the
exact request shape the app sends (SupabaseClient.upsertStatus: POST /rest/v1/bnf_paper_events?on_conflict=owner_id,decision_id,kind
with Prefer: resolution=merge-duplicates, apikey + Authorization: Bearer <session JWT>). Covers cross-account isolation, retry
idempotence, immutability, anonymous / expired / tampered / refreshed sessions and restart. It does NOT run the hosted Supabase
project, GoTrue (the JWT is minted locally with the PostgREST secret) or the Android HTTP stack."""
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
MIG = os.path.join(HERE, "..", "..", "supabase", "migrations", "20261206120000_bnf_paper_events.sql")
BIN = os.environ.get("POSTGREST_BIN")
SECRET = "test-secret-" + "x" * 40          # throwaway, only for this scratch PostgREST
DB = "bnf_rest_%d" % os.getpid()
A, B = str(uuid.uuid4()), str(uuid.uuid4())
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- " + str(detail)[:300]))


def b64(x):
    return base64.urlsafe_b64encode(x).rstrip(b"=").decode()


def jwt(sub, role="authenticated", exp_in=3600, secret=SECRET):
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = {"role": role, "exp": int(time.time()) + exp_in}
    if sub:
        body["sub"] = sub
    pay = b64(json.dumps(body).encode())
    sig = b64(hmac.new(secret.encode(), (head + "." + pay).encode(), hashlib.sha256).digest())
    return "%s.%s.%s" % (head, pay, sig)


def psql(sql, db=None):
    p = subprocess.run(["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db or DB], input=sql, text=True, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(p.stderr)
    return p.stdout.strip()


def http(method, port, path, token=None, body=None, headers=None):
    h = {"Content-Type": "application/json", "apikey": "anon-publishable-key-placeholder"}
    if token:
        h["Authorization"] = "Bearer " + token
    h.update(headers or {})
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method, headers=h,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


def start_pgrst(port):
    env = dict(os.environ, PGRST_DB_URI="postgres://authenticator@/%s?host=%s" % (DB, os.environ["PGHOST"]),
               PGRST_DB_SCHEMAS="public", PGRST_DB_ANON_ROLE="anon", PGRST_JWT_SECRET=SECRET, PGRST_SERVER_HOST="127.0.0.1",
               PGRST_SERVER_PORT=str(port), PGRST_DB_POOL="3")
    cmd = [BIN]      # PostgREST itself needs no special OS user; it connects to the throwaway cluster as role `authenticator`
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL, stderr=open(os.environ.get("PGRST_LOG", os.devnull), "w"))
    for _ in range(100):
        try:
            if http("GET", port, "/", jwt(None, role="anon"))[0] == 200:      # 503 PGRST002 = schema cache still loading
                return proc
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError("PostgREST did not start: " + ("exited" if proc.poll() is not None else "timeout"))


def row(did, kind, payload, n=1):
    return {"decision_id": did, "kind": kind, "payload": payload, "client_enqueued_ms": n}


def main():
    if not BIN:
        print("POSTGREST_BIN not set: skipping the PostgREST/JWT suite")
        return 0
    port = 33000 + os.getpid() % 2000
    psql("create database %s" % DB, db="postgres")
    proc = None
    try:
        psql(open(os.path.join(HERE, "stubs.sql")).read())
        psql("insert into auth.users values ('%s'), ('%s')" % (A, B))
        psql(open(MIG).read())
        proc = start_pgrst(port)
        P = "/bnf_paper_events?on_conflict=owner_id,decision_id,kind"
        UP = {"Prefer": "resolution=merge-duplicates,return=minimal"}
        did = "bnfd1_" + "c" * 24
        ta, tb = jwt(A), jwt(B)

        st, _ = http("POST", port, P, ta, row(did, "admission", {"plan": 1}), UP)
        check("owner upserts with the app's request shape (201)", st in (200, 201, 204), st)
        for i in range(3):
            st, _ = http("POST", port, P, ta, row(did, "admission", {"plan": 1}, i + 2), UP)       # interrupted-upload retries
        check("retried upload: still exactly one row", psql("select count(*) from public.bnf_paper_events") == "1")
        st, body = http("POST", port, P, ta, row(did, "admission", {"plan": 999}), UP)
        check("a different payload for the same event is refused by the database", st >= 400 and "BNF_EVENT_PAYLOAD_IMMUTABLE" in json.dumps(body), (st, body))
        st, body = http("GET", port, "/bnf_paper_events?select=decision_id,kind", ta)
        check("owner reads own row", st == 200 and len(body) == 1, (st, body))
        st, body = http("GET", port, "/bnf_paper_events?select=decision_id", tb)
        check("another account reads nothing", st == 200 and body == [], (st, body))
        st, body = http("PATCH", port, "/bnf_paper_events?decision_id=eq." + did, tb, {"client_enqueued_ms": 5}, {"Prefer": "return=representation"})
        check("another account cannot modify the owner's row", st in (200, 204) and not body, (st, body))
        st, body = http("POST", port, "/bnf_paper_events", tb, dict(row(did, "close", {}), owner_id=A))
        check("another account cannot write a row AS the owner", st >= 400, (st, body))
        st, _ = http("POST", port, P, tb, row(did, "admission", {"b": 1}), UP)
        check("same decision/kind from another account is its own row", st in (200, 201, 204) and psql("select count(*) from public.bnf_paper_events") == "2", st)
        st, body = http("DELETE", port, "/bnf_paper_events?decision_id=eq." + did, ta)
        check("delete is not granted", st >= 400, (st, body))

        # ---- sessions: anonymous, expired, tampered, refreshed ------------------------------------------------------------
        st, body = http("POST", port, P, None, row(did, "close", {}), UP)
        check("anonymous (no session) cannot write", st in (401, 403), (st, body))
        st, body = http("POST", port, P, jwt(None, role="anon"), row(did, "close", {}), UP)
        check("anon-role token cannot write", st in (401, 403), (st, body))
        old = jwt(A, exp_in=-60)
        st, body = http("POST", port, P, old, row(did, "close", {"x": 1}), UP)
        check("expired session is rejected (401), nothing written", st == 401 and psql("select count(*) from public.bnf_paper_events where kind='close'") == "0", (st, body))
        st, body = http("POST", port, P, jwt(A, secret="wrong-secret-" + "y" * 40), row(did, "close", {"x": 1}), UP)
        check("tampered/forged signature is rejected (401)", st == 401, (st, body))
        fresh = jwt(A, exp_in=7200)
        st, _ = http("POST", port, P, fresh, row(did, "close", {"x": 1}), UP)
        check("a refreshed session for the same user works and writes under the same owner", st in (200, 201, 204) and
              psql("select count(*) from public.bnf_paper_events where kind='close' and owner_id='%s'" % A) == "1", st)

        # ---- restart: PostgREST (and the app) restart; durable rows and the retry stay consistent -----------------------
        proc.terminate(); proc.wait(timeout=10)
        proc = start_pgrst(port)
        st, _ = http("POST", port, P, fresh, row(did, "close", {"x": 1}), UP)
        check("after a service restart the same retry is idempotent", st in (200, 201, 204) and
              psql("select count(*) from public.bnf_paper_events where owner_id='%s'" % A) == "2", st)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
        subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % DB], capture_output=True)
    failed = [n for n, ok in results if not ok]
    print("\n%d checks, %d failed" % (len(results), len(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
