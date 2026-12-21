import {PGlite} from '@electric-sql/pglite';
import {readFile} from 'node:fs/promises';
export async function actualRpcFixture(){
 const db=new PGlite();
 await db.exec(`create role anon; create role authenticated; create role service_role bypassrls;
 create schema auth; grant usage on schema auth to anon,authenticated,service_role;
 create table auth.users(id uuid primary key);
 create table auth.sessions(id uuid primary key,user_id uuid references auth.users(id),not_after timestamptz);
 create function auth.uid() returns uuid language sql stable as $$select nullif(current_setting('request.jwt.claim.sub',true),'')::uuid$$;
 create function auth.jwt() returns jsonb language sql stable as $$select coalesce(nullif(current_setting('request.jwt.claims',true),'')::jsonb,'{}'::jsonb)$$;
 create schema market_radar_access; revoke all on schema market_radar_access from public,anon,authenticated;
 create table market_radar_access.legacy_writers(owner_id uuid primary key references auth.users(id));
 revoke all on market_radar_access.legacy_writers from public,anon,authenticated;
 create schema storage; grant usage on schema storage to anon,authenticated,service_role;
 create table storage.buckets(id text primary key,public boolean);
 create table storage.objects(id uuid primary key,bucket_id text not null references storage.buckets(id),name text not null,version text,owner_id text,owner uuid,metadata jsonb default '{}'::jsonb,unique(bucket_id,name));
 alter table storage.objects enable row level security;
 grant select,insert,update,delete on storage.objects to anon,authenticated,service_role;
 create policy old_permissive on storage.objects for all to public using(true) with check(true);
 insert into storage.buckets values ('EXPORTS',true),('OTHER',false);
 `);
 for(const name of ['20260929100000_pc2_compact_dual_write.sql','20261009120000_paper_decision_menu_evidence.sql','20261013120000_capture_events.sql','20261013150000_ev_v12_paper_experiment.sql','20261014071354_ev_v12_builder_acl_public_rls.sql']) {
   await db.exec(await readFile(new URL('../../../supabase/migrations/'+name,import.meta.url),'utf8'));
 }
 return db;
}
if(process.argv[1]?.endsWith('actual_rpc_fixture.mjs')){const db=await actualRpcFixture(); console.log('Actual RPC migration definitions loaded into isolated PostgreSQL'); await db.close()}
