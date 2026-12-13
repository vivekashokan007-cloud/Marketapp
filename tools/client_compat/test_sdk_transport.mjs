import {createClient} from '@supabase/supabase-js';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {test} from 'node:test';
const source=readFileSync(process.env.PWA_APP_JS || new URL('../../../webphase2/app.js',import.meta.url),'utf8');
const block=source.slice(source.indexOf('const AUTH_ACCESS ='),source.indexOf('// Storage-only Supabase adapter.'));
test('real pinned SDK preserves single-row Accept semantics through asynchronous native transport',async()=>{
 let sent;const context={URL,Request,Response,Headers,setTimeout,clearTimeout,atob,
  localStorage:{getItem:()=>null},fetch:async()=>{throw new Error('Unexpected direct network write');},
  nativeBridge:()=>({legacyCloudWriteAsync:(id,raw)=>{
   sent=JSON.parse(raw);const body=sent.accept.includes('pgrst.object')?{id:7}:[{id:7}];
   Promise.resolve().then(()=>context.window.onLegacyCloudWriteResult(id,JSON.stringify({status:201,body:JSON.stringify(body)})));return true;
  }}),window:{supabase:{createClient:(url,key,options)=>createClient(url,key,{...options,auth:{persistSession:false,autoRefreshToken:false,detectSessionInUrl:false}})}}};
 vm.runInNewContext(block+'\nglobalThis.adapter=AUTH_ACCESS;',context);
 const client=context.adapter.createClient('https://fixture.supabase.co','fixture-public-key');
 const {data,error}=await client.from('trades_v2').insert({strategy_type:'BUY_CE',index_key:'BNF'}).select('id').single();
 assert.equal(error,null);assert.deepEqual(data,{id:7});assert.equal(sent.accept,'application/vnd.pgrst.object+json');
 assert.equal(JSON.parse(sent.body).strategy_type,'BUY_CE');assert.equal(sent.method,'POST');
 await client.auth.stopAutoRefresh();
});
