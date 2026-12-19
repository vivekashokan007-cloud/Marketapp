import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {resolve} from "node:path";
import {PGlite} from "@electric-sql/pglite";
const db=new PGlite();
const fixture=process.env.MARKETAPP_ROOT
  ? resolve(process.env.MARKETAPP_ROOT,"tools/storage_capture_bytea_boundary_test.sql")
  : new URL("../storage_capture_bytea_boundary_test.sql",import.meta.url);
await db.exec((await readFile(fixture,"utf8")).replace(/^\\set[^\n]*\n/m,"").replace(/rollback;\s*$/,""));
const v=(await db.query("select * from fx")).rows[0], owner=v.owner_a, other=v.owner_b;
const base=i=>({capture_id:"CLOCK_FIXTURE_"+i, owner_id:owner,source:"upstox",endpoint:"/v2/option/chain",
 request_params:{instrument_key:"NSE_INDEX|Nifty Bank",expiry_date:"2026-12-29"},
 instrument_key:"NSE_INDEX|Nifty Bank",contract_expiry:"2026-12-29",session_date:"2026-12-18",
 request_started_at:"2026-12-18T04:00:00.123Z",response_received_at:"2026-12-18T04:00:01.123Z",
 http_status:200,result:"RECEIVED",original_bytes:v.raw_bytes,original_sha256:v.raw_sha,
 original_body:"\\x"+v.gz_hex,body_encoding:"gzip",stored_bytes:v.gz_hex.length/2});
const insert=async r=>{
 const cols=Object.keys(r).join(",");
 return (await db.query(`insert into public.mr_market_source_captures(${cols})
 select ${cols} from jsonb_populate_recordset(null::public.mr_market_source_captures,$1::jsonb)
 on conflict(capture_id) do nothing returning capture_id`,[JSON.stringify([r])])).rows;
};
const get=async (i, marker=false)=>(await db.query("select capture_id, owner_id, first_seen_at, original_body::text"+(marker?",first_seen_authority":"")+" from mr_market_source_captures where capture_id=$1",["CLOCK_FIXTURE_"+i])).rows[0];
const clock=async ()=>(await db.query("select clock_timestamp() as t")).rows[0].t.getTime();
await db.exec(`set local role mr_authenticated; select set_config('request.jwt.claim.sub','${owner}',true)`);
const forged="2026-12-18T04:00:02.123Z";
assert.equal((await insert({...base(1),first_seen_at:forged})).length,1);
assert.equal((await get(1)).first_seen_at.toISOString(),forged);
console.log("REPRODUCED: previous schema allows authenticated fixture to insert a supplied first_seen_at");
await db.exec("reset role; create role anon; create role authenticated;");
await db.exec(await readFile(new URL("guard.sql",import.meta.url),"utf8"));
await db.exec(`set local role mr_authenticated; select set_config('request.jwt.claim.sub','${owner}',true)`);
const old=await get(1,true);
assert.equal(old.first_seen_at.toISOString(),forged); assert.equal(old.first_seen_authority,null);
for(const r of [{...base(2),first_seen_at:forged,first_seen_authority:"SERVER_CLOCK_V1"},
                {...base(3),first_seen_at:"2035-01-01T00:00:00Z",first_seen_authority:"FAKE"},
                base(4)]){
 const before=await clock(); assert.equal((await insert(r)).length,1); const after=await clock();
 const row=await get(+r.capture_id.split("_").at(-1),true);
 assert(row.first_seen_at.getTime()>=before&&row.first_seen_at.getTime()<=after);
 assert.equal(row.first_seen_authority,"SERVER_CLOCK_V1"); assert.equal(row.original_body,"\\x"+v.gz_hex);
}
const native=await get(4,true);
assert.equal((await insert({...base(4),first_seen_at:forged,first_seen_authority:"FAKE"})).length,0);
assert.deepEqual(await get(4,true),native);
assert.equal((await insert({...base(1),first_seen_at:forged,first_seen_authority:"SERVER_CLOCK_V1"})).length,0);
assert.deepEqual(await get(1,true),old);
console.log("PASS: backdated, future, forged-marker and omitted native insert clocks; exact payload; old rows untouched; duplicate retry immutable");
await db.exec("savepoint denied_update");
await assert.rejects(db.query("update mr_market_source_captures set first_seen_at=now() where capture_id='CLOCK_FIXTURE_4'"),e=>e.code==="42501");
await db.exec("rollback to denied_update");
await db.exec("savepoint bad_body");
await assert.rejects(insert({...base(5),stored_bytes:3}));
await db.exec("rollback to bad_body");
assert.equal(await get(5,true),undefined);
await db.exec("savepoint wrong_owner");
await assert.rejects(insert({...base(6),owner_id:other}),e=>e.code==="42501");
await db.exec("rollback to wrong_owner");
assert.equal((await db.query("select has_function_privilege('mr_authenticated','public.mr_capture_stamp_first_seen_v1()','EXECUTE') as allowed")).rows[0].allowed,false);
await db.exec(`select set_config('request.jwt.claim.sub','${other}',true)`);
assert.equal(await get(4,true),undefined);
console.log("PASS: UPDATE, malformed body and cross-owner insert denied; no direct trigger execute; foreign read empty");
await db.exec("rollback");
await db.close();
