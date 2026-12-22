import json,os,sys,time,threading,datetime as dt,urllib.request,urllib.error,urllib.parse,concurrent.futures as cf
W=os.path.dirname(os.path.abspath(__file__));os.makedirs(W+'/c',exist_ok=True)
lock=threading.Lock();last=[0.];cnt=[0]
def get(path,fn=None):
    if fn and os.path.exists(W+'/c/'+fn): return json.load(open(W+'/c/'+fn))
    for a in range(5):
        with lock:
            w=max(0,last[0]+0.16-time.time());time.sleep(w);last[0]=time.time();cnt[0]+=1
        try:
            r=urllib.request.Request('https://api.upstox.com'+path,headers={'Accept':'application/json','User-Agent':'research-client'})
            j=json.loads(urllib.request.urlopen(r,timeout=45).read())
            if fn: json.dump(j,open(W+'/c/'+fn,'w'))
            return j
        except urllib.error.HTTPError as e:
            b=e.read()[:200]
            if e.code==429: time.sleep(20*(a+1));continue
            return {'err':e.code,'body':b.decode(errors='ignore')}
        except Exception as e: time.sleep(3)
    return {'err':'retries'}
q=urllib.parse.quote
IDX=q('NSE_INDEX|Nifty Bank')
def index():
    out={}
    d=dt.date(2024,9,25)
    while d<dt.date(2026,12,22):
        e=min(d+dt.timedelta(27),dt.date(2026,12,21))
        j=get(f'/v3/historical-candle/{IDX}/minutes/15/{e}/{d}',f'idx_{d}.json')
        for c in j.get('data',{}).get('candles',[]): out[c[0][:16]]=c[1:5]
        d=e+dt.timedelta(1)
    return out
if __name__=='__main__':
    I=index();print('index bars',len(I),min(I),max(I))
    days=sorted({k[:10] for k in I})
    spot={d:I.get(d+'T10:15',[None]*4)[3] for d in days}
    exps=[e for e in json.load(open(W+'/../trend_data/exp.json'))['data'] if e not in('2024-10-01','2024-10-09','2024-10-16','2024-10-23','2024-11-06','2024-11-13')]
    print(len(exps),'monthly-type expiries',exps[0],exps[-1])
    jobs=[];prev='2024-10-01';missing=0
    for ex in exps:
        c=get(f'/v2/expired-instruments/option/contract?instrument_key={IDX}&expiry_date={ex}',f'con_{ex}.json').get('data') or []
        M={(int(x['strike_price']),x['instrument_type']):x['instrument_key'] for x in c}
        ds=[d for d in days if prev<=d<ex and spot[d]]
        if not ds: prev=ex;continue
        need={}
        for d in ds:
            dte=(dt.date.fromisoformat(ex)-dt.date.fromisoformat(d)).days
            k=round(spot[d]*(1+.06*dte/365)/100)*100
            for t in('CE','PE'):
                if (k,t) in M: need[(k,t)]='15minute'
                else: missing+=1
        lo,hi=min(spot[d] for d in ds),max(spot[d] for d in ds)
        for (k,t) in M:
            if k%500==0 and lo*.93<=k<=hi*1.07: need.setdefault((k,t,'day'),'day')
        s=min(ds)
        for key,iv in need.items(): jobs.append((M[key[:2]],iv,ex,s,key[0],key[1]))
        prev=ex
    print('jobs',len(jobs),'missing atm',missing,flush=True)
    def run(j):
        k,iv,ex,s,K,t=j
        r=get(f'/v2/expired-instruments/historical-candle/{q(k)}/{iv}/{ex}/{s}',f'o_{ex}_{K}_{t}_{iv}.json')
        return r.get('err'),r.get('body')
    bad={}
    with cf.ThreadPoolExecutor(4) as p:
        for n,(e,b) in enumerate(p.map(run,jobs)):
            if e: bad[(e,b)]=bad.get((e,b),0)+1
            if n%200==0: print(n,cnt[0],bad,flush=True)
    print('DONE',cnt[0],bad)
