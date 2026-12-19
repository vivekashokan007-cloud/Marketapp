import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {gzipSync,gunzipSync} from "node:zlib";
import {createHash} from "node:crypto";
import {PGlite} from "@electric-sql/pglite";
const db=new PGlite();
const root=new URL("./storage_capture_bytea_boundary_test.sql",import.meta.url);
const existing=(await readFile(root,"utf8")).replace(/^\\set[^\n]*\n/m,"").replace(/rollback;\s*$/,"");
await db.exec(existing);
const previous=(await db.query("select outcome from results order by ord")).rows.map(r=>r.outcome);
assert(!previous.some(r=>r.startsWith("FAIL")));
assert(previous.some(r=>r.includes("rows=1 unchanged=t")));
assert(previous.some(r=>r.includes("owner B rows visible under RLS: 0")));
assert(previous.some(r=>r.includes("rows stored for any failure case: 0")));
console.log("Existing capture boundary result rows:",previous.length);
for(const r of previous)console.log(r);
const data=(await db.query("select * from fx")).rows[0];
const owner=data.owner_a, foreign=data.owner_b;
const row=(i,options={})=>({capture_id:`1766030400000_11111111-1111-4111-8111-${String(i).padStart(12,"0")}`,
 owner_id:owner,source:"market_radar",endpoint:"/slot-ledger",request_params:{},instrument_key:null,contract_expiry:null,
 session_date:"2026-12-18",request_started_at:"2026-12-18T04:00:00.123Z",response_received_at:"2026-12-18T04:00:00.123Z",
 http_status:200,result:"RECEIVED",original_bytes:data.raw_bytes,original_sha256:data.raw_sha,original_body:"\\x"+data.gz_hex,
 body_encoding:"gzip",stored_bytes:data.gz_hex.length/2,notes:{url:"marketradar://capture/slot-ledger"},...options});
const cols=Object.keys(row(1)).join(",");
const insert=`insert into public.mr_market_source_captures(${cols}) select ${cols} from jsonb_populate_recordset(null::public.mr_market_source_captures,$1::jsonb) on conflict(capture_id) do nothing returning capture_id`;
await db.exec(`set local role mr_authenticated; select set_config('request.jwt.claim.sub','${owner}',true)`);
const batch=Array.from({length:20},(_,i)=>row(i+100));
batch[19]=row(119,{http_status:0,result:"NETWORK_ERROR",original_bytes:0,original_sha256:null,original_body:null,stored_bytes:null,body_encoding:"identity"});
assert.equal((await db.query(insert,[JSON.stringify(batch)])).rows.length,20);
const read=async ids=>(await db.query("select capture_id,owner_id,original_body::text,stored_bytes,request_started_at,endpoint,http_status from mr_market_source_captures where capture_id=any($1::text[]) order by capture_id",[ids])).rows;
let restored=await read(batch.map(r=>r.capture_id));
assert.equal(restored.length,20);
assert(restored.slice(0,-1).every(r=>r.original_body==="\\x"+data.gz_hex&&r.stored_bytes===data.gz_hex.length/2&&r.endpoint==="/slot-ledger"&&r.owner_id===owner));
assert.equal(restored[19].original_body,null);assert.equal(restored[19].http_status,0);
assert.equal(restored[0].request_started_at.toISOString(),batch[0].request_started_at);
console.log("PASS 20-row JSON array insert and exact owner-scoped bytea readback, including explicit bodyless error");
assert.equal((await db.query(insert,[JSON.stringify(batch.map(r=>({...r,http_status:404,result:"HTTP_ERROR"})))] )).rows.length,0);
assert.deepEqual(await read(batch.map(r=>r.capture_id)),restored);
console.log("PASS immutable duplicate batch retry leaves original data unchanged");
await db.exec("savepoint bad");
await assert.rejects(db.query(insert,[JSON.stringify([row(200),row(201,{stored_bytes:3})])]));
await db.exec("rollback to bad");
assert.equal((await read([row(200).capture_id,row(201).capture_id])).length,0);
assert.equal((await db.query(insert,[JSON.stringify([row(200)])])).rows.length,1);
console.log("PASS a poison row rolls back entire batch; isolated valid row progresses");
await db.exec("savepoint crossowner");
await assert.rejects(db.query(insert,[JSON.stringify([row(210),row(211,{owner_id:foreign})])]));
await db.exec("rollback to crossowner");
assert.equal((await read([row(210).capture_id,row(211).capture_id])).length,0);
await db.exec(`select set_config('request.jwt.claim.sub','${foreign}',true)`);
assert.equal((await read(batch.map(r=>r.capture_id))).length,0);
console.log("PASS cross-owner mixed batch rejected atomically; foreign account cannot read originals");

// A full grid and its next-day revision, using the same owner-scoped gzip/bytea
// boundary as the app. Synthetic slot evidence only; no broker or Supabase call.
await db.exec(`select set_config('request.jwt.claim.sub','${owner}',true)`);
const session="2026-12-18", start=Date.parse(`${session}T09:15:00+05:30`);
const sha=bytes=>createHash("sha256").update(bytes).digest("hex");
function archiveRow(i,doc,observed,sessionDate=session) {
 const raw=Buffer.from(JSON.stringify(doc)), gz=gzipSync(raw);
 return row(i,{capture_id:`${observed}_11111111-1111-4111-8111-${String(i).padStart(12,"0")}`,
  session_date:sessionDate,request_started_at:new Date(observed).toISOString(),response_received_at:new Date(observed).toISOString(),
  original_bytes:raw.length,original_sha256:sha(raw),original_body:"\\x"+gz.toString("hex"),stored_bytes:gz.length,
  notes:{url:"marketradar://capture/slot-ledger",schema:doc.schema}});
}
const grid=Array.from({length:79},(_,i)=>{
 const ordinal=i+1,origin=start+i*300_000+5_000;
 const status=i===74?"NO_FORECAST_RECEIPT":i<75?"GENERATED":i<78?"FINAL_MODEL_REFUSAL":"CLOSE_SNAPSHOT";
 const generated=status==="GENERATED";
 return {ordinal,coverage_status:generated?"WAIT":"FINISHED_WITHOUT_DECISION",forecast_status:status,
  ...(i===74?{}:{forecast:{status,origin_ms:origin,completed_ms:origin+500,projected:generated?48:0,
   by_expiry_horizon:generated?{"2026-12-29":{"60m":24,"sessions_1":24}}:{}}})};
});
const close=start+78*300_000+60_000, next=close+86_400_000;
const hash1=sha(JSON.stringify(grid));
const finalReport=(rows,observed,previous)=>({schema:"mr.bnf.scheduled_slot_final_report.v1",event:"session_final_report",
 session_date:session,expected_slots:79,due_slots:79,observed_ms:observed,rows,ledger_sha256:sha(JSON.stringify(rows)),supersedes_ledger_sha256:previous});
const rawReports=[archiveRow(2000,finalReport(grid,close+1,null),close+1)];
const priorRows=structuredClone(grid);
const origin=start+74*300_000+5_000;
priorRows[74]={ordinal:75,coverage_status:"FINISHED_WITHOUT_DECISION",forecast_status:"GENERATED_LATE",
 forecast:{status:"GENERATED_LATE",origin_ms:origin,completed_ms:next,projected:48,by_expiry_horizon:{"2026-12-29":{"60m":24,"sessions_1":24}}}};
rawReports.push(archiveRow(2001,finalReport(priorRows,next+5,hash1),next+5));
const observations=grid.filter(r=>r.forecast).map(r=>archiveRow(3000+r.ordinal,{
 schema:"mr.bnf.scheduled_slot_observation.v1",session_date:session,expected_slots:79,observed_ms:r.forecast.completed_ms,event:"forecast",row:r
},r.forecast.completed_ms));
const recovered=archiveRow(4000,{schema:"mr.bnf.scheduled_slot_observation.v1",session_date:session,expected_slots:79,
 observed_ms:next+1,event:"forecast",row:priorRows[74]},next+1,"2026-12-19"); // legacy capture-day indexing
const all=[...observations,...rawReports,recovered];
for(let i=0;i<all.length;i+=20) {
 const page=all.slice(i,i+20);assert.equal((await db.query(insert,[JSON.stringify(page)])).rows.length,page.length);
 assert.equal((await db.query(insert,[JSON.stringify(page)])).rows.length,0);
}
const stored=await read(all.map(r=>r.capture_id));assert.equal(stored.length,all.length);
const originals=new Map(all.map(r=>[r.capture_id,r]));
for(const r of stored) {
 const original=originals.get(r.capture_id), bytes=Buffer.from(r.original_body.slice(2),"hex"), body=gunzipSync(bytes);
 assert.equal(r.original_body,original.original_body);assert.equal(sha(body),original.original_sha256);
 assert.equal(body.length,original.original_bytes);assert.equal(r.owner_id,owner);
}
const reportRows=(await db.query("select session_date::text,response_received_at,original_body::text from mr_market_source_captures where endpoint='/slot-ledger' and session_date=$1 and capture_id=any($2::text[]) order by response_received_at",[session,rawReports.map(r=>r.capture_id)])).rows;
assert.equal(reportRows.length,2);assert(reportRows.every(r=>r.session_date===session));
const decoded=reportRows.map(r=>JSON.parse(gunzipSync(Buffer.from(r.original_body.slice(2),"hex")).toString()));
assert.equal(decoded[1].supersedes_ledger_sha256,decoded[0].ledger_sha256);
assert.equal(decoded[1].rows.length,79);assert.equal(decoded[1].rows[74].forecast_status,"GENERATED_LATE");
assert.equal(decoded[1].rows.filter(r=>r.forecast_status==="GENERATED").length,74);
assert.equal(reportRows[1].response_received_at.toISOString(),new Date(next+5).toISOString());
assert(decoded[1].observed_ms>close);assert.equal(decoded[1].rows[78].forecast_status,"CLOSE_SNAPSHOT");
await db.exec(`select set_config('request.jwt.claim.sub','${foreign}',true)`);
assert.equal((await read(all.map(r=>r.capture_id))).length,0);
console.log(`PASS ${all.length} immutable slot observations/reports; gzip and raw SHA verified, two revisions under original date, actual next-day clock preserved, 79 outcomes, late counted separately, foreign owner denied`);
// Evaluation checkpoints are owner-bound receipts for the *covered* day,
 // and the independent readback still preserves the observed next-day clock.
await db.exec(`select set_config('request.jwt.claim.sub','${owner}',true)`);
const runText=JSON.stringify({run_id:"erun_"+"1".repeat(32),evidence_owner_id:owner,session_date:session});
const ev={schema:"mr.evaluation_run_receipt.v1",event:"evaluation_run_checkpoint",owner_id:owner,
 session_date:session,run_id:"erun_"+"1".repeat(32),observed_ms:next,run_text:runText,run_sha256:sha(runText),previous_run_sha256:null};
const evRow={...archiveRow(5000,ev,next,session),endpoint:"/evaluation-run",notes:{url:"marketradar://capture/evaluation-run"}};
assert.equal((await db.query(insert,[JSON.stringify([evRow])])).rows.length,1);
assert.equal((await db.query(insert,[JSON.stringify([evRow])])).rows.length,0);
const evStored=(await read([evRow.capture_id]))[0];
assert.equal(evStored.original_body,evRow.original_body);
assert.equal(evStored.owner_id,owner);assert.equal(evStored.endpoint,"/evaluation-run");
assert.equal(evStored.request_started_at.toISOString(),new Date(next).toISOString());
assert.equal(sha(gunzipSync(Buffer.from(evStored.original_body.slice(2),"hex"))),evRow.original_sha256);
await db.exec(`select set_config('request.jwt.claim.sub','${foreign}',true)`);
assert.equal((await read([evRow.capture_id])).length,0);
console.log("PASS evaluation checkpoint exact gzip/hash, owner isolation, immutable retry and next-day observation");
await db.exec("rollback");
await db.close();
