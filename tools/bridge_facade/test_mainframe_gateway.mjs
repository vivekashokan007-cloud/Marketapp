import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFileSync} from 'node:fs';
import {webcrypto} from 'node:crypto';

const template=readFileSync(new URL('../../app/src/main/assets/mainframe_native_bridge.js',import.meta.url),'utf8');
function page({main=true,origin='https://vivekashokan007-cloud.github.io',path='/MarketVivi/'}={}) {
  const grants=[], calls=[];
  const window={crypto:webcrypto};window.top=main ? window : {};
  window.__MrNativeGrant={postMessage:msg=>grants.push(JSON.parse(msg))};
  window.__MrNativeRpc={call:(key,method,args)=>{
    calls.push({key,method,args:JSON.parse(args)});
    return JSON.stringify({ok:true,void:method==='noResult',value:method==='read'?'exact JSON string':false});
  }};
  const context={window,location:{origin,pathname:path,href:origin+path},Uint8Array,JSON,Object,Array,Error};
  vm.runInNewContext(template.replace('__MR_METHOD_NAMES__',JSON.stringify(['read','write','noResult'])),context);
  return {window,grants,calls};
}
test('only the exact trusted top-level document receives the compatibility facade',()=>{
  for(const options of [{main:false},{origin:'https://evil.example'},{path:'/another-repository/'},{path:'/MarketVivi/app.js'}]) {
    const p=page(options);assert.equal(p.window.AndroidBridge,undefined);assert.equal(p.grants.length,0);
  }
  const p=page();assert.equal(p.grants.length,1);assert.match(p.grants[0].capability,/^[a-f0-9]{64}$/);
  assert.equal(p.window.AndroidBridge.read(),'exact JSON string');
  assert.equal(p.window.AndroidBridge.write(true),false);
  assert.equal(p.window.AndroidBridge.noResult(),undefined);
  assert.equal(p.calls[0].key,p.grants[0].capability);
  assert.ok(Object.isFrozen(p.window.AndroidBridge));
});
test('document keys differ and rejection never looks like a successful write',()=>{
  const first=page(), second=page();assert.notEqual(first.grants[0].capability,second.grants[0].capability);
  first.window.__MrNativeRpc.call=()=>JSON.stringify({ok:false,error:'BRIDGE_DOCUMENT_REVOKED'});
  assert.throws(()=>first.window.AndroidBridge.write(true),/BRIDGE_DOCUMENT_REVOKED/);
});
test('reload and native recovery never reinstall the unrestricted native object',()=>{
  const native=readFileSync(new URL('../../app/src/main/java/com/marketradar/app/MainActivity.kt',import.meta.url),'utf8');
  const gateway=readFileSync(new URL('../../app/src/main/java/com/marketradar/app/MainFrameNativeGateway.kt',import.meta.url),'utf8');
  assert.doesNotMatch(native,/addJavascriptInterface\(NativeBridge/);
  assert.match(native,/installMainFrameGateway\(this\)/);
  assert.match(native,/installMainFrameGateway\(webView\)\s+webView.loadUrl\(restoredWebUrl\(\)\)/);
  assert.match(native,/mainFrameGateway\?\.pageStarted\(url\)/);
  assert.match(gateway,/fun pageStarted\(url: String\?\) = gate.pageStarted\(url\)/);
  assert.match(gateway,/gate\.grant\([^\n]*origin.toString\(\),isMainFrame/);
  assert.match(gateway,/DOCUMENT_START_SCRIPT/);
  assert.match(gateway,/addJavascriptInterface\(MainFrameRpc\(gate\)/);
  assert.match(native,/menu.add\(Menu.NONE, 5, Menu.NONE, "Evaluation evidence recovery"\)/);
  assert.match(native,/createConfirmDeviceCredentialIntent/);
  assert.match(native,/EvaluationRecoveryExport.verify\(saved,it,::recoveryIdle\)/);
});
