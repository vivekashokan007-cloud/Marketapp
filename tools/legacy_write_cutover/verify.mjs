import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { PGlite } from "@electric-sql/pglite";

const db = new PGlite();
const writer = "11111111-1111-1111-1111-111111111111";
const otherUser = "22222222-2222-2222-2222-222222222222";
const tables = ["app_config", "trades_v2", "ml_brain_snapshots", "ml_option_chain_snapshots",
  "ml_evaluation_outcomes", "ml_recommendation_outcomes", "ml_rejected_candidate_outcomes",
  "ml_daily_accuracy", "ml_pc2_authority_decisions", "ml_decisions", "position_ticks", "ml_generated_candidates", "sandbox_orders"];

await db.exec(`
  create role anon;
  create role authenticated;
  create role service_role bypassrls;
  create schema auth;
  grant usage on schema auth to anon, authenticated;
  create table auth.users (id uuid primary key);
  insert into auth.users values ('${writer}'), ('${otherUser}');
  create function auth.uid() returns uuid language sql stable as
    $$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
`);
for (const t of tables) {
  await db.exec(`
    create table public.${t} (key text primary key, value text not null, id bigserial);
    alter table public.${t} enable row level security;
    grant select, insert, update on public.${t} to anon, authenticated, service_role;
    grant usage on sequence public.${t}_id_seq to anon, service_role;
    create policy legacy_open on public.${t} for all to public using (true) with check (true);
    insert into public.${t} (key, value) values ('baseline', 'original');
  `);
}
await db.exec(`
  create policy forecast_insert on public.app_config as restrictive for insert to anon, authenticated
    with check (left(key, 14) <> 'bnf_artifacts_');
  create policy forecast_update on public.app_config as restrictive for update to anon, authenticated
    using (left(key, 14) <> 'bnf_artifacts_') with check (left(key, 14) <> 'bnf_artifacts_');
  insert into public.app_config (key, value) values ('bnf_artifacts_fixt', 'sealed');
`);
const prep = await readFile(new URL("./prepare.sql", import.meta.url), "utf8");
const enforce = await readFile(new URL("./enforce.sql", import.meta.url), "utf8");
const role = async (actor, subject="") => db.exec(`reset role; set role ${actor}; set request.jwt.claim.sub = '${subject}'`);

await db.exec(`set market_radar.verified_writer = '${writer}';`);
await db.exec(prep);
await role("anon");
await db.exec("insert into public.trades_v2 (key, value) values ('queued-old-client', 'legacy')");
await db.exec("reset role");
await db.exec("begin;" + enforce + "commit;");
await db.exec("begin;" + enforce + "commit;");

let checks = 0;
for (const table of tables) {
  await role("anon");
  assert.equal((await db.query(`select value from public.${table} where key='baseline'`)).rows[0].value, "original");
  await assert.rejects(db.exec(`insert into public.${table} (key, value) values ('anon', 'x')`), /permission denied/);
  await assert.rejects(db.exec(`update public.${table} set value = 'anon' where key='baseline'`), /permission denied/);
  await role("authenticated", otherUser);
  await assert.rejects(db.exec(`insert into public.${table} (key, value) values ('other', 'x')`), /row-level security/);
  await db.exec(`update public.${table} set value = 'blocked' where key='baseline'`);
  assert.equal((await db.query(`select value from public.${table} where key='baseline'`)).rows[0].value, "original");
  await role("authenticated", writer);
  await db.exec(`insert into public.${table} (key, value) values ('owner', 'installed') on conflict(key) do update set value=excluded.value`);
  await db.exec(`update public.${table} set value='closed' where key='owner'`);
  assert.equal((await db.query(`select value from public.${table} where key='owner'`)).rows[0].value, ['ml_generated_candidates', 'sandbox_orders'].includes(table) ? 'installed' : 'closed');
  checks += 6;
}
await assert.rejects(db.exec("insert into app_config (key, value) values ('bnf_artifacts_new', 'forged')"), /row-level security/);
await db.exec("update app_config set value='blocked' where key='bnf_artifacts_fixt'");
assert.equal((await db.query("select value from app_config where key='bnf_artifacts_fixt'")).rows[0].value, "sealed");
await role("service_role");
await db.exec("insert into app_config (key, value) values ('bnf_artifacts_new', 'new-sealed')");
await db.close();
console.log(`Passed ${checks + 4} PostgreSQL access checks across ${tables.length} fixture tables.`);
