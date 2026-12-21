import {createClient} from '@supabase/supabase-js';
import {readFileSync} from 'node:fs';
import {createHash,webcrypto} from 'node:crypto';
import vm from 'node:vm';
import assert from 'node:assert/strict';
import {test} from 'node:test';
const source=readFileSync(process.env.PWA_APP_JS || new URL('../../../webphase2/app.js',import.meta.url),'utf8');
const section=source.slice(source.indexOf('async function verifiedLegacyExportOwner('),source.indexOf('async function exportAllData()'));
const owner='10000000-0000-4000-8000-000000000001',objectId='30000000-0000-4000-8000-000000000001',body='hello';
const row={owner_id:owner,object_id:objectId,name:'old/file.txt',version:'v1',bytes:5,sha256:createHash('sha256').update(body).digest('hex')};
test('pinned SDK uses signed-user RPC and authenticated storage transport, checks exact bytes',async()=>{
 const requests=[];
 const jwt=['eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9',Buffer.from(JSON.stringify({sub:owner,exp:Math.floor(Date.now()/1000)+3600,role:'authenticated'})).toString('base64url'),'fixture'].join('.');
 const client=createClient('https://fixture.supabase.co','fixture-public-key',{auth:{persistSession:false,autoRefreshToken:false,detectSessionInUrl:false},global:{
   headers:{Authorization:'Bearer '+jwt},fetch:async(input,init)=>{
     const req=new Request(input,init);const path=new URL(req.url).pathname;
     requests.push([req.method,path,req.headers.get('authorization')]);
     assert.equal(req.headers.get('authorization'),'Bearer '+jwt);
     if(path==='/auth/v1/user')return Response.json({id:owner,is_anonymous:false});
     if(path==='/rest/v1/rpc/mr_secure_export_index')return Response.json([row]);
     if(path==='/storage/v1/object/EXPORTS/old/file.txt'||path==='/storage/v1/object/authenticated/EXPORTS/old/file.txt')return new Response(body);
     throw new Error('Unexpected request '+path);
   }
 }});
 const context={crypto:webcrypto,EXPORT_STORAGE_BUCKET:'EXPORTS'};
 vm.createContext(context);vm.runInContext(section,context);
 const out=await context.downloadVerifiedLegacyExport(client,objectId);
 assert.equal(await out.blob.text(),body);assert.equal(out.name,'file.txt');
 assert.equal(requests.filter(x=>x[1].includes('/rpc/mr_secure_export_index')).length,2);
 assert.equal(requests.filter(x=>x[1].includes('/storage/v1/object/')).length,1);
 assert(!requests.some(x=>x[1].includes('/public/')||x[1].includes('/sign/')));
 await client.auth.stopAutoRefresh();
});
