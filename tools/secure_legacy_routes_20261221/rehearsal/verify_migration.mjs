// Rehearsal of the DRAFT additive migration against the real original RPC definitions (repo migrations,
// fingerprint-identical to production at 2026-12-21 10:23 IST). PGlite only; invented users/keys/payloads.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {actualRpcFixture} from './actual_rpc_fixture.mjs';
const OUT=process.argv[2];
const db=await actualRpcFixture();
const rd=n=>readFile(OUT+'/'+n,'utf8');
const mig=await readFile(new URL('../../../supabase/migrations/20261221051505_mr_secure_legacy_routes_prepare_v1.sql',import.meta.url),'utf8'), rb=await rd('rollback_mr_secure_legacy_routes_v1.sql'), mapT=await rd('operator_map_device_owner_v1.sql');
const sha=s=>createHash('sha256').update(s).digest('hex'), json=JSON.stringify;
const A='10000000-0000-4000-8000-000000000001', B='10000000-0000-4000-8000-000000000002';
const S='20000000-0000-4000-8000-000000000001', T='20000000-0000-4000-8000-000000000002';
const key='a'.repeat(64), other='b'.repeat(64);
const names={capture_event_record:['jsonb'],ev_submit_decision:['text'],ev_submit_outcome:['text','text'],paper_decision_menu_collector_status:[],paper_decision_menu_finalize:['text','text'],paper_decision_menu_ingest_candidates:['text','text','jsonb'],paper_decision_menu_ingest_manifest:['jsonb'],pc2_ingest_compact_batch:['jsonb','jsonb'],pc2_ingest_device_status:[]};
const one=async(q,a=[])=>(await db.query(q,a)).rows[0];
const session=async(uid,sid,anon=false)=>{await db.query("select set_config('request.jwt.claim.sub',$1,false),set_config('request.jwt.claims',$2,false)",[uid,json({session_id:sid,is_anonymous:anon,role:'authenticated'})]);};
const role=async(r,fn)=>{await db.exec('set role '+r);try{return await fn()}finally{await db.exec('reset role')}};
const argsFor=n=>[key,...names[n].map(t=>t==='jsonb'?'{}':'fixture')];
const rpc=async(n,args,prefix='mr_secure_')=>(await one(`select public.${prefix+n}($1::text${names[n].map((t,i)=>`,$${i+2}::${t}`).join('')}) as v`,args)).v;
let checks=0;const check=(v,m)=>{assert(v,m);checks++};const denied=async(p,code)=>{await assert.rejects(p,e=>e.code===code||(console.error('got',e.code,e.message),false));checks++};
const apply=async(sql)=>{await db.exec('begin');try{await db.exec(sql);await db.exec('commit')}catch(e){await db.exec('rollback');throw e}};
try{
 // Production-like default privileges: new public functions are granted to anon/authenticated/service_role.
 await db.exec('alter default privileges in schema public grant execute on functions to anon, authenticated, service_role');
 await db.exec('alter table auth.users add column is_anonymous boolean not null default false'); // production column
 await db.query('insert into auth.users(id) values ($1),($2)',[A,B]); await db.query('insert into auth.sessions values ($1,$2,null),($3,$4,null)',[S,A,T,B]);
 await db.query('insert into market_radar_access.legacy_writers values ($1)',[A]);
 await db.query("insert into pc2_private.ingest_devices(device_key_hash,label) values($1,'fixture device A'),($2,'fixture device B')",[sha(key),sha(other)]);
 await db.query("insert into pdm_private.collectors(device_key_hash,label) values($1,'fixture collector')",[sha(key)]);
 // Match the verified production ACLs on originals (fixture migrations predate service-role default grants).
 for(const n of Object.keys(names)) {
  const sig='public.'+n+'(text'+names[n].map(t=>','+t).join('')+')';
  await db.exec('revoke all on function '+sig+' from public; grant execute on function '+sig+' to anon, authenticated, service_role');
 }
 // 1. Drift guards abort the whole migration and leave nothing behind.
 await db.exec('begin; create function public.ev_submit_decision(text) returns jsonb language sql as $$select null::jsonb$$'); await assert.rejects(db.exec(mig),/RPC_SIGNATURE_DRIFT: ev_submit_decision overloaded/); await db.exec('rollback'); checks++;
 await db.exec("begin; comment on function public.pc2_ingest_device_status(text) is 'x'; create or replace function public.pc2_ingest_device_status(p_device_key text) returns jsonb language sql stable security definer set search_path='' as $$select '{}'::jsonb$$"); await assert.rejects(db.exec(mig),/RPC_DEFINITION_DRIFT: pc2_ingest_device_status/); await db.exec('rollback'); checks++;
 await db.exec("begin; alter function public.pc2_ingest_compact_batch(text,jsonb,jsonb) security invoker"); await assert.rejects(db.exec(mig),/RPC_SIGNATURE_DRIFT: pc2_ingest_compact_batch contract/); await db.exec('rollback'); checks++;
 check((await one("select to_regnamespace('mr_legacy_secure') is null as v")).v,'aborted migrations leave no schema');
 // ACL drift must abort prepare, including partial enforcement on any legacy route.
 for(const n of Object.keys(names)) {
  const sig='public.'+n+'(text'+names[n].map(t=>','+t).join('')+')';
  await db.exec('begin; revoke execute on function '+sig+' from anon');
  await assert.rejects(db.exec(mig),/RPC_ACL_DRIFT/); await db.exec('rollback'); checks++;
 }
 // 2. Apply twice (transactional, re-runnable).
 await apply(mig); await apply(mig); checks++;
 check((await one("select count(*)::int n from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'mr\\_secure\\_%'")).n===9,'9 routes');
 for(const n of Object.keys(names)){const s=`(text${names[n].map(t=>','+t).join('')})`;
  check((await one(`select proacl::text a from pg_proc where oid='public.mr_secure_${n}${s}'::regprocedure`)).a==='{postgres=X/postgres,authenticated=X/postgres}','route acl '+n);
  for(const r of ['anon','service_role']) check(!(await one(`select has_function_privilege($1,'public.mr_secure_${n}${s}','EXECUTE') v`,[r])).v,`${r} cannot call route ${n}`);
  check((await one(`select has_function_privilege('anon','public.${n}${s}','EXECUTE') v`)).v,'original untouched '+n);
 }
 // 3. Before any mapping: every authenticated secure call is PT403 (client keeps and retries); anon is 42501.
 await session(A,S); await role('authenticated',async()=>{for(const n of Object.keys(names))await denied(rpc(n,argsFor(n)),'PT403')});
 await role('anon',async()=>{for(const n of Object.keys(names))await denied(rpc(n,argsFor(n)),'42501')});
 // 4. Operator step: placeholder guard, then mapping.
 await assert.rejects(db.exec(mapT),/MAP_PLACEHOLDERS_NOT_REPLACED/); checks++;
 await assert.rejects(db.exec(mapT.replaceAll('<DEVICE_KEY_HASH>',sha(key)).replaceAll('<OWNER_ID>',B)),/MAP_OWNER_NOT_LEGACY_WRITER/); checks++;
 await assert.rejects(db.exec(mapT.replaceAll('<DEVICE_KEY_HASH>','c'.repeat(64)).replaceAll('<OWNER_ID>',A)),/MAP_DEVICE_NOT_REGISTERED_ACTIVE/); checks++;
 await db.exec(mapT.replaceAll('<DEVICE_KEY_HASH>',sha(key)).replaceAll('<OWNER_ID>',A)); await db.exec(mapT.replaceAll('<DEVICE_KEY_HASH>',sha(key)).replaceAll('<OWNER_ID>',A)); checks++;
 check((await one('select count(*)::int n from mr_legacy_secure.device_owners')).n===1,'one mapping');
 // 5. Negative identities after mapping.
 await session(B,T); await role('authenticated',async()=>{for(const n of Object.keys(names))await denied(rpc(n,argsFor(n)),'PT403')});
 await session(A,T); await role('authenticated',async()=>denied(rpc('pc2_ingest_device_status',[key]),'PT403'));      // session of another user
 await session(A,S,true); await role('authenticated',async()=>denied(rpc('pc2_ingest_device_status',[key]),'PT403'));  // anonymous JWT
 await session(A,S); await role('authenticated',async()=>{await denied(rpc('pc2_ingest_device_status',[other]),'PT403'); await denied(db.query('select * from mr_legacy_secure.device_owners'),'42501'); await denied(db.query('select mr_legacy_secure.require_device($1)',[key]),'42501');});
 await db.query("update auth.sessions set not_after=now()-interval '1 second' where id=$1",[S]); await role('authenticated',async()=>denied(rpc('pc2_ingest_device_status',[key]),'PT403')); await db.query('update auth.sessions set not_after=null where id=$1',[S]);
 await db.query('update pc2_private.ingest_devices set active=false where device_key_hash=$1',[sha(key)]); await role('authenticated',async()=>denied(rpc('pc2_ingest_device_status',[key]),'PT403')); await db.query('update pc2_private.ingest_devices set active=true where device_key_hash=$1',[sha(key)]);
 // 6. Real originals execute through the secure routes; exact text and idempotent replay preserved.
 await db.exec("create or replace function ev_private.ist_today() returns date language sql stable set search_path='' as $$select '2026-10-14'::date$$");
 const event={schema:'capture_event_v1',capture_key:'2026-10-13|8',attempt_id:'att1',event_type:'LATE_DELIVERED',session_date:'2026-10-13',slot_ordinal:8,origin_poll_ts:'2026-10-13T09:50:00+0530',run_id:'run1',app_version:'fixture',version_code:503,brain_version:'fixture',reason:'r',occurred_at_ms:1792000000000,detail:{}};
 event.event_id='cev_'+sha('capture_event_v1|'+event.capture_key+'|'+event.attempt_id+'|'+event.event_type).slice(0,32);
 const day='2026-10-09', policy='paper_menu_capture_v1_first_completed_1230_1255_ist', mid='pdm_'+sha(day+'|'+policy).slice(0,24);
 const candidate={menu_id:mid,candidate_id:'fixture1',generated_rank:1,watchlist_rank:1,surfaced:true,selected_primary:true,control_role:'PRIMARY',index_key:'NF',expiry:'2026-10-13',strategy_family:'IRON_BUTTERFLY',lane:'NF_intraday',lot_size:65,control_eligible:true,legs:[],margin_evidence:{status:'QUOTED_OK',final_margin_inr:10000}};
 const canonical=json(candidate), payload=sha('panel');
 const manifest={menu_id:mid,session_date:day,capture_policy_version:policy,menu_schema_version:'paper_decision_menu_v1',capture_status:'CAPTURED',population_status:'MENU_BUILT',generated_count:1,captured_count:1,duplicate_count:0,expected_candidate_rows:1,candidate_ids_sha256:sha(candidate.candidate_id),content_sha256:sha(sha(canonical)),content_canonicalization:'pc2_compact_contract_v4_pinned_canonical',execution_mode:'paper',attempts:[],manifest:{menu_id:mid},payload_sha256:payload};
 const business={schema_version:'ev_decision_business_v1',index:'NF',session_date:'2026-10-14',status:'DECIDED',expiry:'2026-10-14'}, bh=sha(json(business)), did='ev12:NF:2026-10-14:'+bh.slice(0,16), envelope=json({schema:'ev_decision_envelope_v1',decision_id:did,business_sha256:bh,business}), outcome=json({schema:'ev_outcome_amendment_v1',decision_id:did,x:'1'});
 const cp=json({version:'fixture'}), ph=sha(cp), group=json({schema_version:'pc2_exact_dedup_v1',envelope_completeness:'COMPLETE',source_tail_cap:10,source_possibly_truncated:false,compact_contract_version:'fixture',ordered_count:1,prototypes:[{decision:{fixture:true},indexes:[0]}]});
 const pr={policy_hash:ph,policy_version:'fixture',schema_version:'pc2_exact_dedup_v1',digest_algorithm:'sha256',canonical_bytes:Buffer.byteLength(cp),canonical_policy:cp};
 const batch={session_date_text:'2026-10-14',poll_ts_text:'2026-10-14T10:00:00+05:30',brain_version:'fixture',policy_hash:ph,policy_version:'fixture',authority_diagnostics_version:'fixture',grouping_schema_version:'pc2_exact_dedup_v1',digest_algorithm:'sha256',decision_count:1,distinct_decision_count:1,decision_digest:sha(json([{fixture:true}])),grouped_digest:sha(group),grouped_canonical:group,complete:true}; batch.batch_id=sha([batch.grouping_schema_version,batch.session_date_text,batch.poll_ts_text,batch.brain_version,ph,batch.policy_version,batch.authority_diagnostics_version,batch.decision_digest,batch.grouped_digest].join('|'));
 await session(A,S);
 await role('authenticated',async()=>{
  check((await rpc('pc2_ingest_device_status',[key])).active===true,'status');check((await rpc('paper_decision_menu_collector_status',[key])).active_collector===true,'collector');
  check((await rpc('capture_event_record',[key,json(event)])).status==='INSERTED','capture');check((await rpc('capture_event_record',[key,json(event)])).status==='DUPLICATE','capture replay');
  check((await rpc('paper_decision_menu_ingest_manifest',[key,json(manifest)])).status==='ACCEPTED','manifest');check((await rpc('paper_decision_menu_ingest_manifest',[key,json(manifest)])).status==='REPLAY','manifest replay');
  check((await rpc('paper_decision_menu_ingest_candidates',[key,mid,payload,json([canonical])])).status==='OK','candidates');
  check((await rpc('paper_decision_menu_finalize',[key,mid,payload])).completeness_state==='COMPLETE','finalize');
  check((await rpc('ev_submit_decision',[key,envelope])).status==='ACCEPTED','decision');check((await rpc('ev_submit_decision',[key,envelope])).status==='DUPLICATE','decision replay');
  check((await rpc('ev_submit_outcome',[key,did,outcome])).status==='ACCEPTED','outcome');
  const first=await rpc('pc2_ingest_compact_batch',[key,json(pr),json(batch)]); check(first.batch_inserted===true,'PC2 insert');
  const again=await rpc('pc2_ingest_compact_batch',[key,json(pr),json(batch)]); check(again.replay===true,'PC2 replay is idempotent (no 23505/409 -> no client quarantine)');
 });
 check((await one('select count(*)::int n from ml_pc2_decision_batches')).n===1,'one PC2 batch row');
 check((await one('select envelope_text from ev_decisions')).envelope_text===envelope,'exact envelope text');
 // 7. Legacy route is still open (additive): anon can still call the original directly.
 await role('anon',async()=>check((await rpc('pc2_ingest_device_status',[key],'')).active===true,'original still callable by anon'));
 // 8. Rollback removes only the new objects; evidence rows stay; re-apply works.
 await apply(rb);
 check((await one("select to_regnamespace('mr_legacy_secure') is null v")).v,'schema dropped');
 check((await one("select count(*)::int n from pg_proc p join pg_namespace n on n.oid=p.pronamespace where n.nspname='public' and p.proname like 'mr\\_secure\\_%'")).n===0,'routes dropped');
 check((await one('select count(*)::int n from ml_pc2_decision_batches')).n===1,'evidence kept after rollback');
 await session(A,S); await role('authenticated',async()=>denied(rpc('pc2_ingest_compact_batch',[key,json(pr),json(batch)]),'42883')); // route absent -> PostgREST 404 -> client retains
 await apply(mig); checks++;
 // 9. Every original's partial enforcement must block rollback, without removing secure routes.
 for(const n of Object.keys(names)) {
  const sig='public.'+n+'(text'+names[n].map(t=>','+t).join('')+')';
  for(const revokeRole of ['anon','authenticated','service_role']) {
   await db.exec('begin; revoke execute on function '+sig+' from '+revokeRole);
   await assert.rejects(db.exec(rb),/MR_SECURE_ROLLBACK_REFUSED/); await db.exec('rollback'); checks++;
   check((await one("select to_regnamespace('mr_legacy_secure') is not null v")).v,'refused rollback retains routes');
  }
 }
 // 9. Rollback refuses once enforce has revoked the originals.
 await db.exec('begin; revoke execute on function public.pc2_ingest_compact_batch(text,jsonb,jsonb) from anon'); await assert.rejects(db.exec(rb),/MR_SECURE_ROLLBACK_REFUSED/); await db.exec('rollback'); checks++;
 console.log(`PASS ${checks} checks: drift guards (overload/definition/security), transactional re-apply, exact ACLs under production-like default privileges, PT403 before mapping, operator mapping guards, identity negatives, all nine real originals via secure routes with replay, legacy routes untouched, rollback keeps evidence, re-apply, rollback refused after enforce`);
}finally{await db.close()}
