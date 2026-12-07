# R5 measurement (read-only). Inputs: decoded raw captures from mr_market_source_captures for the 14:45 IST poll on 2026-12-07 (7 V3 bodies + the /v2/option/contract body). Paths below are the review-session scratch paths; rate is a labelled measurement-only value, never a decision input.
import json,re,base64,gzip,sys,collections
from datetime import datetime,timezone,timedelta
sys.path.insert(0,'wt/app/src/main/python')
import bnf_market_state_v1 as ms, bnf_premium_forecaster_v1 as fc, ev_v12_calendar as cal
TR='/root/.claude/projects/-home-user-Marketapp/268ce485-daff-5c24-9478-cd84813bcb59/tool-results/'
def rows_of(p):
    j=json.loads(open(TR+p).read())['result']
    return json.loads(re.search(r'<untrusted-data-[^>]+>\n(.*)\n</untrusted-data',j,re.S).group(1))
IST=timezone(timedelta(hours=5,minutes=30))
def utc_txt(ist):  # '2026-12-07 14:45:15.189' IST -> '... +00'
    d=datetime.fromisoformat(ist).replace(tzinfo=IST).astimezone(timezone.utc)
    return d.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]+'+00'
caps=[]
for r in rows_of('mcp-Supabase-execute_sql-1796635188688-e17ymc.txt'):
    body=json.loads(gzip.decompress(base64.b64decode(r['b64'])))
    t=utc_txt(r['ist'])
    caps.append(ms.normalize_capture({'capture_id':r['capture_id'],'endpoint':'/v3/market-quote/quotes','request_started_at':t,'response_received_at':t,'original_sha256':r['original_sha256']},body))
cr=rows_of('mcp-Supabase-execute_sql-1796641499415-hfkppz.txt')[1]
cbody=json.loads(gzip.decompress(base64.b64decode(cr['b64'])))
t=utc_txt('2026-12-07 14:40:06.310')  # receipt of contract capture 09:15 UTC = 14:45 IST minus ~; conservative: before the V3 batch
t=utc_txt('2026-12-07 14:45:06.310')
caps.append(ms.normalize_capture({'capture_id':cr['capture_id'],'endpoint':'/v2/option/contract','request_started_at':t,'response_received_at':t,'original_sha256':'27f285fd'},cbody))
cut=ms.ist_to_ms(datetime(2026,12,7,14,45,30,tzinfo=IST))
master=ms.option_master(caps,cut)
print('option master contracts',len(master))
v3keys=set()
for c in caps:
    if c['endpoint'].startswith('/v3'):
        for s,row in (c['body'].get('data') or {}).items(): v3keys.add(row.get('instrument_token'))
print('v3 instruments',len(v3keys))
RATE=0.065; PROV='MEASUREMENT_ONLY_ILLUSTRATIVE_RATE_NOT_A_DECISION_INPUT'
byexp=collections.defaultdict(lambda: collections.Counter()); reasons=collections.defaultdict(collections.Counter)
ivs=collections.defaultdict(list)
for key,m in master.items():
    if key not in v3keys: continue
    e=m['expiry']; byexp[e]['quoted']+=1
    st=ms.build_state(caps,instrument_key=key,cutoff_ms=cut,rate=RATE,rate_provenance=PROV)
    if st['status']=='OK':
        byexp[e]['state_ok']+=1
        q=st['quote']; 
        try:
            iv=fc.solve_iv(q['mid'],st['forward']['forward'],m['strike'],st['tau_entry_years'],m['option_type'],st['discount']['df'])
            byexp[e]['iv_solved']+=1; ivs[e].append(iv if not isinstance(iv,dict) else iv.get('iv'))
        except Exception as ex:
            byexp[e]['iv_fail']+=1; reasons[e]['IV:'+type(ex).__name__+':'+str(ex)[:50]]+=1
    else:
        byexp[e]['refused']+=1
        for r in st['reasons']: reasons[e][r.split('|')[0][:70]]+=1
        if not st['reasons']: reasons[e][str(st.get('refusal') or st.get('error') or 'refused')[:70]]+=1
res={}
for e in sorted(byexp):
    hz=fc.supported_horizons(cut,e,cal.DEFAULT_CALENDAR)
    res[e]={'counts':dict(byexp[e]),'top_reasons':reasons[e].most_common(4),'horizons':{h:(v.get('status'),v.get('reason')) for h,v in hz.items()},'iv_n':len([x for x in ivs[e] if x])}
    print(e,json.dumps(res[e],default=str))
json.dump(res,open('r5_result.json','w'),default=str,indent=1)
