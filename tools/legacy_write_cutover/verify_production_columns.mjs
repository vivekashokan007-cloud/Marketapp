import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {PGlite} from '@electric-sql/pglite';
const catalog=JSON.parse(await readFile(new URL('./production_columns.json',import.meta.url),'utf8'));
const db=new PGlite();
const owner='11111111-1111-1111-1111-111111111111', other='22222222-2222-2222-2222-222222222222';
const qi=s=>'"'+s.replaceAll('"','""')+'"';
await db.exec(`create role anon; create role authenticated; create role service_role bypassrls;
create schema auth; grant usage on schema auth to anon,authenticated;
create table auth.users(id uuid primary key); insert into auth.users values('${owner}'),('${other}');
create function auth.uid() returns uuid language sql stable as $$select nullif(current_setting('request.jwt.claim.sub',true),'')::uuid$$;`);
for(const table of catalog.tables){
 for(const col of table.columns)if(col.sequence&&!col.identity)await db.exec(`create sequence if not exists ${col.sequence}`);
 const cols=table.columns.map(c=>qi(c.name)+' '+c.type+(c.identity?' generated '+(c.identity==='a'?'always':'by default')+' as identity':c.default?' default '+c.default:'')+(c.required?' not null':''));
 const constraints=catalog.constraints.filter(c=>c.relname===table.relname).map(c=>c.def);
 await db.exec(`create table public.${qi(table.relname)} (${cols.concat(constraints).join(',')});
 alter table public.${qi(table.relname)} enable row level security;
 grant select,insert,update on public.${qi(table.relname)} to anon,authenticated,service_role;
 create policy legacy_open on public.${qi(table.relname)} for all to public using(true) with check(true);`);
 for(const col of table.columns)if(col.sequence&&!col.identity)await db.exec(`alter sequence ${col.sequence} owned by public.${qi(table.relname)}.${qi(col.name)}`);
 for(const col of table.columns)if(col.sequence)await db.exec(`grant usage on sequence ${col.sequence} to anon,service_role`);
}
await db.exec(`create policy forecast_insert on public.app_config as restrictive for insert to anon,authenticated with check(left(key,14)<>'bnf_artifacts_');
create policy forecast_update on public.app_config as restrictive for update to anon,authenticated using(left(key,14)<>'bnf_artifacts_') with check(left(key,14)<>'bnf_artifacts_');
set market_radar.verified_writer='${owner}';`);
await db.exec(await readFile(new URL('./prepare.sql',import.meta.url),'utf8'));
const enforce=await readFile(new URL('./enforce.sql',import.meta.url),'utf8');
await db.exec('begin;'+enforce+'commit;');
await db.exec('begin;'+enforce+'commit;');
const role=async(r,u='')=>db.exec(`reset role;set role ${r};set request.jwt.claim.sub='${u}'`);
let checks=0;
for(const table of catalog.tables){
 const row={};
 for(const c of table.columns.filter(c=>c.required&&!c.default&&!c.identity)){
  row[c.name]=c.type==='date'?'2026-12-11':c.type.includes('timestamp')?'2026-12-11T04:30:00Z':c.type==='boolean'?false:c.type==='jsonb'?{}:/int|numeric|double|real/.test(c.type)?1:'fixture';
 }
 Object.assign(row,Object.fromEntries(Object.entries({api:'place',role:table.relname==='ml_rejected_candidate_outcomes'?'rejected':'primary',authority_state:'SHADOW',option_type:'CE',index_key:'BNF',strategy:'BUY_CE',strategy_type:'BUY_CE',value:{fixture:true}}).filter(([k])=>table.columns.some(c=>c.name===k))));
 const cols=Object.keys(row), values=Object.values(row);
 const query=`insert into public.${qi(table.relname)} (${cols.map(qi).join(',')}) values (${cols.map((_,i)=>'$'+(i+1)).join(',')}) returning 1 as ok`;
 await role('authenticated',owner);assert.equal((await db.query(query,values)).rows.length,1);checks++;
 const col=table.columns.find(c=>!c.identity).name;
 assert.equal((await db.query(`update public.${qi(table.relname)} set ${qi(col)}=${qi(col)} returning 1`)).rows.length,['ml_generated_candidates','sandbox_orders'].includes(table.relname)?0:1);checks++;
 await role('authenticated',other);await assert.rejects(db.query(query,values),/row-level security/);checks++;
 assert.equal((await db.query(`update public.${qi(table.relname)} set ${qi(col)}=${qi(col)} returning 1`)).rows.length,0);checks++;
 await role('anon');await assert.rejects(db.query(query,values),/permission denied/);checks++;
 await assert.rejects(db.query(`update public.${qi(table.relname)} set ${qi(col)}=${qi(col)}`),/permission denied/);checks++;
}
await role('authenticated',owner);
await assert.rejects(db.query("insert into app_config(key,value) values ('bnf_artifacts_2026-12-14','{}')"),/row-level security/);checks++;
await role('service_role');await db.query("insert into app_config(key,value) values ('bnf_artifacts_2026-12-14','{}')");checks++;
await db.close();
console.log(`Passed ${checks} access checks against ${catalog.tables.length} production column/constraint definitions. Triggers, foreign keys, existing policies and REST/token refresh are outside this fixture.`);
