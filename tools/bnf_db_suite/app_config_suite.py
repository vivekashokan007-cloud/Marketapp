"""bnf_artifacts_ write protection (migration 20261208150000) against a THROWAWAY PostgreSQL. Never production, no network.
Mirrors production's observed state: RLS on, ONE permissive policy "Allow all" FOR ALL to PUBLIC, grants anon S/I/U and authenticated S/I/U/D."""
import os, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
MIG = os.path.join(ROOT, "supabase", "migrations", "20261208150000_bnf_artifacts_write_protect.sql")
DOWN = os.path.join(ROOT, "supabase", "migrations", "rollback", "20261208150000_bnf_artifacts_write_protect_down.sql")
DB = "appcfg_suite"
FAILS = []
N = [0]


def psql(sql, db=DB, role=None, expect_error=False):
    pre = ("set role %s;\n" % role) if role else ""
    p = subprocess.run(["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", pre + sql], capture_output=True, text=True)
    if expect_error:
        return p.returncode != 0, p.stderr.strip()
    if p.returncode != 0:
        raise SystemExit("SQL FAILED: %s\n%s" % (sql, p.stderr))
    return p.stdout.strip()


def check(name, ok, detail=""):
    N[0] += 1
    print("%s  %s %s" % ("PASS" if ok else "FAIL", name, "" if ok else detail))
    if not ok:
        FAILS.append(name)


def can_write(role, sql):
    denied, err = psql(sql, role=role, expect_error=True)
    return (not denied), err


subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % DB], check=True)
subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "create database %s" % DB], check=True)
psql("""do $$ begin
  if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname='service_role') then create role service_role nologin bypassrls; end if;
end $$;
create table public.app_config(key text primary key, value jsonb, updated_at timestamptz default now());
alter table public.app_config enable row level security;
create policy "Allow all" on public.app_config for all using (true) with check (true);
grant select, insert, update on public.app_config to anon;
grant select, insert, update, delete on public.app_config to authenticated;
grant all on public.app_config to service_role;
insert into public.app_config values ('candle_data_2026-05-11','{}'), ('bnf_artifacts_2026-12-09','{"seed":1}');""")

# BEFORE the migration: the hole is real (this is what production does today)
ok, _ = can_write("anon", "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-10','{\"evil\":1}')")
check("BEFORE: anon can insert a forecast bundle key (the production hole)", ok)
ok, _ = can_write("anon", "update public.app_config set value='{\"evil\":2}' where key='bnf_artifacts_2026-12-09'")
check("BEFORE: anon can overwrite a published bundle", ok)
psql("delete from public.app_config where key='bnf_artifacts_2026-12-10'")
psql("update public.app_config set value='{\"seed\":1}' where key='bnf_artifacts_2026-12-09'")

psql(open(MIG).read())
psql(open(MIG).read())                                                                   # idempotent

for role in ("anon", "authenticated"):
    ok, err = can_write(role, "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-11','{\"evil\":1}')")
    check("AFTER: %s cannot insert a bnf_artifacts_ key" % role, not ok, err)
    n = psql("with u as (update public.app_config set value='{\"evil\":3}' where key='bnf_artifacts_2026-12-09' returning 1) select count(*) from u", role=role)
    check("AFTER: %s cannot overwrite a bnf_artifacts_ key (0 rows touched)" % role, n.splitlines()[-1] == "0", n)
    # a client cannot launder a normal key INTO the protected prefix by updating its key
    ok, err = can_write(role, "update public.app_config set key='bnf_artifacts_2026-12-12' where key='candle_data_2026-05-11'")
    check("AFTER: %s cannot rename a normal key into the protected prefix (WITH CHECK refuses)" % role, not ok, err)
ok, err = can_write("authenticated", "delete from public.app_config where key='bnf_artifacts_2026-12-09'")
n = psql("select count(*) from public.app_config where key='bnf_artifacts_2026-12-09'")
check("AFTER: authenticated cannot delete a bnf_artifacts_ key", n == "1", n)
check("AFTER: the seeded bundle is unchanged", psql("select value::text from public.app_config where key='bnf_artifacts_2026-12-09'") == '{"seed": 1}')

# everything else behaves exactly as before
ok, err = can_write("anon", "insert into public.app_config(key,value) values ('poll_history_2026-12-08','{}')")
check("AFTER: anon still inserts ordinary keys", ok, err)
ok, err = can_write("anon", "update public.app_config set value='{\"x\":1}' where key='poll_history_2026-12-08'")
check("AFTER: anon still updates ordinary keys", ok, err)
check("AFTER: anon still reads bundles", psql("select count(*) from public.app_config where key like 'bnf\\_artifacts\\_%'", role="anon") == "1")
ok, err = can_write("service_role", "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-13','{\"ok\":1}')")
check("AFTER: service_role (bypass RLS) still publishes a bundle", ok, err)
# near-miss prefixes are NOT protected (the pattern is anchored and the underscores are literal)
ok, err = can_write("anon", "insert into public.app_config(key,value) values ('bnfXartifactsX_1','{}')")
check("AFTER: keys that merely resemble the prefix are not blocked", ok, err)

# ---- additional properties asked for in review (8 Dec 2026) ---------------------------------------------------------------------------------
# key changes OUT of the protected prefix (the old row matches USING, so the update is refused)
for role in ("anon", "authenticated"):
    ok, err = can_write(role, "update public.app_config set key='zz_moved_out' where key='bnf_artifacts_2026-12-09'")
    # the old row fails USING, so it is simply invisible to the UPDATE: 0 rows touched, no error -- what matters is that the row did not move
    n = psql("select count(*) from public.app_config where key='bnf_artifacts_2026-12-09'")
    moved = psql("select count(*) from public.app_config where key='zz_moved_out'")
    check("AFTER: %s cannot rename a protected key OUT of the prefix (row stays, nothing appears under the new key)" % role, n == "1" and moved == "0", "%s/%s" % (n, moved))
# INSERT ... ON CONFLICT DO UPDATE (the PostgREST 'upsert' shape) on an existing and on a new protected key
for role in ("anon", "authenticated"):
    ok, err = can_write(role, "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-09','{\"evil\":9}') on conflict (key) do update set value=excluded.value")
    check("AFTER: %s cannot UPSERT over a published bundle" % role, not ok and psql("select value::text from public.app_config where key='bnf_artifacts_2026-12-09'") == '{"seed": 1}', err)
    ok, err = can_write(role, "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-15','{}') on conflict (key) do update set value=excluded.value")
    check("AFTER: %s cannot UPSERT a new protected key" % role, not ok, err)
# reads of protected keys stay open to both client roles
for role in ("anon", "authenticated"):
    check("AFTER: %s can still SELECT a protected key (the phone read path)" % role, psql("select count(*) from public.app_config where key='bnf_artifacts_2026-12-09'", role=role) == "1")
# service_role (BYPASSRLS): publish (insert), repair (update) and delete of a protected key still work
ok, err = can_write("service_role", "update public.app_config set value='{\"seed\": 2}' where key='bnf_artifacts_2026-12-13'")
check("AFTER: service_role can UPDATE a protected key (explicit repair path)", ok, err)
ok, err = can_write("service_role", "delete from public.app_config where key='bnf_artifacts_2026-12-13'")
check("AFTER: service_role can DELETE a protected key", ok, err)
# DELETE by anon has no grant at all (production: anon lacks DELETE) -> refused by privilege, not by the policy
ok, err = can_write("anon", "delete from public.app_config where key='candle_data_2026-05-11'")
check("AFTER: anon DELETE is refused (no table privilege, as in production)", not ok, err)
# ordinary keys: authenticated DELETE keeps working exactly as before
ok, err = can_write("authenticated", "delete from public.app_config where key='poll_history_2026-12-08'")
check("AFTER: authenticated can still DELETE ordinary keys", ok, err)
# a SECURITY DEFINER function owned by the table owner bypasses RLS (documented; production has NO function or view that references app_config)
psql("create function public.cfg_definer_write() returns void language sql security definer as $$ insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-16','{\"via\":\"definer\"}') $$; grant execute on function public.cfg_definer_write() to anon")
ok, err = can_write("anon", "select public.cfg_definer_write()")
check("DOCUMENTED: a table-owner SECURITY DEFINER function can still write a protected key (none exists in production)", ok, err)
psql("drop function public.cfg_definer_write(); delete from public.app_config where key='bnf_artifacts_2026-12-16'")
# case variants and surrounding whitespace are NOT the prefix; the phone requests the exact lower-case key only
for k in ("BNF_ARTIFACTS_2026-12-17", " bnf_artifacts_2026-12-17"):
    ok, err = can_write("anon", "insert into public.app_config(key,value) values ('%s','{}')" % k)
    check("AFTER: %r is not the protected prefix (never read by the phone: exact key regex)" % k, ok, err)
psql("delete from public.app_config where key in ('BNF_ARTIFACTS_2026-12-17',' bnf_artifacts_2026-12-17')")

# composition with the (unapplied) s1a split permissive policies: replace "Allow all" by per-command policies, the restrictive ones must still bind
psql("""drop policy "Allow all" on public.app_config;
create policy "Allow all (select)" on public.app_config as permissive for select to public using (true);
create policy "Allow all (insert)" on public.app_config as permissive for insert to public with check (true);
create policy "Allow all (update)" on public.app_config as permissive for update to public using (true) with check (true);""")
ok, err = can_write("anon", "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-18','{}')")
check("COMPOSITION s1a-split policies: anon still cannot insert a protected key", not ok, err)
ok, err = can_write("anon", "insert into public.app_config(key,value) values ('ordinary_2026-12-18','{}')")
check("COMPOSITION s1a-split policies: anon still inserts an ordinary key", ok, err)
psql("drop policy \"Allow all (select)\" on public.app_config; drop policy \"Allow all (insert)\" on public.app_config; drop policy \"Allow all (update)\" on public.app_config; create policy \"Allow all\" on public.app_config for all using (true) with check (true)")

psql(open(DOWN).read())
ok, _ = can_write("anon", "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-14','{}')")
check("ROLLBACK restores the previous behaviour exactly", ok)
print("RESULT: %d checks, %d failed -> %s" % (N[0], len(FAILS), ("FAILED: %s" % FAILS) if FAILS else "ALL PASS"))
sys.exit(1 if FAILS else 0)
