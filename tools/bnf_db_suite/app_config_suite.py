"""bnf_artifacts_ write protection (migration 20261208150000) against a THROWAWAY PostgreSQL. Never production, no network.
Mirrors production's observed state: RLS on, ONE permissive policy "Allow all" FOR ALL to PUBLIC, grants anon S/I/U and authenticated S/I/U/D."""
import os, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
MIG = os.path.join(ROOT, "supabase", "migrations", "20261208150000_bnf_artifacts_write_protect.sql")
DOWN = os.path.join(ROOT, "supabase", "migrations", "rollback", "20261208150000_bnf_artifacts_write_protect_down.sql")
DB = "appcfg_suite"
FAILS = []


def psql(sql, db=DB, role=None, expect_error=False):
    pre = ("set role %s;\n" % role) if role else ""
    p = subprocess.run(["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db, "-c", pre + sql], capture_output=True, text=True)
    if expect_error:
        return p.returncode != 0, p.stderr.strip()
    if p.returncode != 0:
        raise SystemExit("SQL FAILED: %s\n%s" % (sql, p.stderr))
    return p.stdout.strip()


def check(name, ok, detail=""):
    print("%s  %s %s" % ("PASS" if ok else "FAIL", name, "" if ok else detail))
    if not ok:
        FAILS.append(name)


def can_write(role, sql):
    denied, err = psql(sql, role=role, expect_error=True)
    return (not denied), err


subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "drop database if exists %s" % DB], check=True)
subprocess.run(["psql", "-X", "-q", "-d", "postgres", "-c", "create database %s" % DB], check=True)
with open(os.path.join(HERE, "stubs.sql")) as fh:
    pass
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

psql(open(DOWN).read())
ok, _ = can_write("anon", "insert into public.app_config(key,value) values ('bnf_artifacts_2026-12-14','{}')")
check("ROLLBACK restores the previous behaviour exactly", ok)
print("FAILED: %s" % FAILS if FAILS else "ALL PASS")
sys.exit(1 if FAILS else 0)
