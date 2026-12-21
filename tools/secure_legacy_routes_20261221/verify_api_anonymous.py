"""Verify actual API routes exist and refuse anonymous requests without changing data."""
import json, os, urllib.request, urllib.error
routes = {
 'capture_event_record': {'p_event':{}},
 'ev_submit_decision':{'p_envelope_text':'{}'},
 'ev_submit_outcome':{'p_decision_id':'probe','p_outcome_text':'{}'},
 'paper_decision_menu_collector_status':{},
 'paper_decision_menu_finalize':{'p_menu_id':'probe','p_payload_sha256':'0'*64},
 'paper_decision_menu_ingest_candidates':{'p_menu_id':'probe','p_payload_sha256':'0'*64,'p_rows':[]},
 'paper_decision_menu_ingest_manifest':{'p_manifest':{}},
 'pc2_ingest_compact_batch':{'p_policy':{},'p_batch':{}},
 'pc2_ingest_device_status':{},
}
base=os.environ['SUPABASE_URL'].rstrip('/')
key=os.environ['SUPABASE_ANON_KEY']
for name,args in routes.items():
 req=urllib.request.Request(base+'/rest/v1/rpc/mr_secure_'+name,
  data=json.dumps(dict(p_device_key='0'*64,**args)).encode(),
  headers={'apikey':key,'Content-Type':'application/json'},method='POST')
 try:
  r=urllib.request.urlopen(req,timeout=20)
  raise AssertionError('Unexpected access: '+name+' '+str(r.status))
 except urllib.error.HTTPError as e:
  payload=json.loads(e.read())
  assert e.code in (401,403) and payload.get('code')=='42501',(name,e.code,payload)
  print('PASS',name,'anonymous refused',e.code)
print('PASS 9 live API routes: exact payload signatures resolve, anonymous execution denied')
