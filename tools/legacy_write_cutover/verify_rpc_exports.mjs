import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {PGlite} from '@electric-sql/pglite';
const db=new PGlite();
const sql=await readFile(new URL('review_rpc_exports.sql',import.meta.url),'utf8');
const names=['capture_event_record(text,jsonb)','ev_submit_decision(text,text)',
'ev_submit_outcome(text,text,text)','paper_decision_menu_collector_status(text)',
'paper_decision_menu_finalize(text,text,text)','paper_decision_menu_ingest_candidates(text,text,text,jsonb)',
'paper_decision_menu_ingest_manifest(text,jsonb)','pc2_ingest_compact_batch(text,jsonb,jsonb)',
'pc2_ingest_device_status(text)'];
const one=async(q,args=[]) => (await db.query(q,args)).rows[0];
await db.exec(`
create role anon; create role authenticated; create role service_role bypassrls;
create schema storage;
grant usage on schema storage to anon,authenticated,service_role;
create table storage.buckets(id text primary key,public boolean);
create table storage.objects(id text primary key,bucket_id text);
insert into storage.buckets values ('EXPORTS',true),('OTHER',false);
insert into storage.objects values('legacy','EXPORTS'),('other','OTHER');
alter table storage.objects enable row level security;
grant select,insert,update,delete on storage.objects to anon,authenticated,service_role;
create policy old_permissive on storage.objects for all to public using(true) with check(true);
create function public.unrelated_rpc() returns int language sql as $$select 42$$;
`);
for(const sig of names){
 await db.exec(`create function public.${sig} returns int language sql security definer set search_path='' as $$select 1$$;`);
}
const allowed=async(role,sig)=>(await one('select has_function_privilege($1,$2,\'EXECUTE\') as ok',[role,'public.'+sig])).ok;
for(const sig of names) for(const role of ['anon','authenticated','service_role']) assert(await allowed(role,sig));
await assert.rejects(db.exec(sql),/ISOLATED_FIXTURE_REQUIRED/);
await db.exec("begin; set local market_radar.review_cutover='isolated_fixture'; create function public.ev_submit_decision(text) returns int language sql security definer as $$select 1$$");
await assert.rejects(db.exec(sql),/RPC_SIGNATURE_DRIFT/);
await db.exec('rollback');
await db.exec("begin; set local market_radar.review_cutover='isolated_fixture'; grant service_role to authenticated");
await assert.rejects(db.exec(sql),/RPC_INHERITED_PERMISSION_DRIFT/);
await db.exec('rollback');
await db.exec("begin; set local market_radar.review_cutover='isolated_fixture'");
await db.exec(sql); await db.exec(sql); // idempotent
for(const sig of names){
 for(const role of ['anon','authenticated']) assert.equal(await allowed(role,sig),false);
 assert(await allowed('service_role',sig));
}
assert.equal((await one("select public from storage.buckets where id='EXPORTS'")).public,false);
assert.equal((await one("select public from storage.buckets where id='OTHER'")).public,false);
for(const role of ['anon','authenticated']){
 await db.exec('set local role '+role);
 assert.equal((await one('select count(*)::int as n from storage.objects')).n,1);
 assert.equal((await one("select count(*)::int as n from storage.objects where bucket_id='EXPORTS'")).n,0);
 assert.equal((await one("select public.unrelated_rpc() as n")).n,42);
 for(const [n,q] of [
 ['new','insert into storage.objects values(\'blocked\',\'EXPORTS\')'],
 ['move',"update storage.objects set bucket_id='EXPORTS' where id='other'"],
 ['call',"select public.ev_submit_decision('fixture','fixture')"]]){
  await db.exec('savepoint denied');
  await assert.rejects(db.exec(q),e=>e.code==='42501',n);
  await db.exec('rollback to denied; release denied');
 }
 assert.equal((await db.query("delete from storage.objects where id='legacy' returning id")).rows.length,0);
 await db.exec("insert into storage.objects values('test-other','OTHER'); delete from storage.objects where id='test-other'; reset role");
}
await db.exec('set local role service_role');
assert.equal((await one('select count(*)::int as n from storage.objects')).n,2);
assert.equal((await one("select public.ev_submit_decision('fixture','fixture') as n")).n,1);
await db.exec('reset role; rollback');
for(const sig of names) for(const role of ['anon','authenticated']) assert(await allowed(role,sig));
assert.equal((await one("select public from storage.buckets where id='EXPORTS'")).public,true);
assert.equal((await one("select count(*)::int as n from storage.objects")).n,2);
console.log('PASS: nine exact RPC ACLs, overload/fixture guards, idempotency, anonymous and unrelated authenticated denial, other bucket and RPC retained, service-role path, transaction rollback.');
await db.close();
