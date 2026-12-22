import json,glob,math,random,re,statistics as st,datetime as dt,os
W=os.path.dirname(os.path.abspath(__file__));rng=random.Random(4)
I={}
for f in glob.glob(W+'/c/idx_*.json'):
    for c in json.load(open(f))['data']['candles']: I[c[0][:16]]=c[1:5]
V={c[0][:10]:c[4] for c in json.load(open(W+'/../trend_data/v1.json'))['data']['candles']}
days=sorted({k[:10] for k in I});ix={}
for _d in list(days):
    if _d+'T09:15' not in I: days.remove(_d)
ix={d:i for i,d in enumerate(days)}
O={};DY={}
for f in glob.glob(W+'/c/o_*.json'):
    ex,K,t,iv=re.match(r'o_(\S+?)_(\d+)_(CE|PE)_(\w+)\.json',os.path.basename(f)).groups()
    cs=json.load(open(f)).get('data',{}).get('candles',[])
    if iv=='day': DY.setdefault(ex,{})[(int(K),t)]={c[0][:10]:(c[4],c[6]) for c in cs}
    else: O[(ex,int(K),t)]={c[0][:16]:(c[4],c[5]) for c in cs}
exps=sorted({k[0] for k in O})
T=['09:15','09:30','09:45','10:00','10:15','10:30','10:45','11:00','11:15','11:30','11:45','12:00','12:15','12:30','12:45','13:00','13:15','13:30','13:45','14:00','14:15','14:30','14:45','15:00','15:15','15:30']
def px(s,d,t):
    j=T.index(t)
    for b in range(j,max(-1,j-3),-1):
        x=s.get(d+'T'+T[b])
        if x and x[1]>0: return x[0]
def net(a,b): a*=1.0015;b*=.9985;return 30*(b-a)-47.2-30*(a*.00045+b*.00192)
H=['1h','2h','day end','1d','2d','3d','5d','8d','10d','expiry'];R={h:[] for h in H};miss={h:0 for h in H};E=[]
prev='2024-10-01'
for ex in exps:
    for d in [x for x in days if prev<=x<ex]:
        sp=I.get(d+'T10:15')
        if not sp: continue
        dte=(dt.date.fromisoformat(ex)-dt.date.fromisoformat(d)).days;k=round(sp[3]*(1+.06*dte/365)/100)*100
        c,p=O.get((ex,k,'CE'),{}),O.get((ex,k,'PE'),{});c0,p0=px(c,d,'10:15'),px(p,d,'10:15')
        if not c0 or not p0: continue
        i=ix[d];iv=(c0+p0)/(sp[3]*.8*math.sqrt(dte/365))
        cl=[I.get(x+'T15:15',I.get(x+'T15:00'))for x in days[max(0,i-11):i]];cl=[x[3] for x in cl if x]
        rv=st.pstdev([math.log(b/a) for a,b in zip(cl,cl[1:])])*math.sqrt(252) if len(cl)>8 else None
        e=dict(ex=ex,d=d,dte=dte,iv=iv,rv=rv,vix=V.get(days[i-1]) if i else None,s0=sp[3],c0=c0,p0=p0);E.append(e)
        for h in H:
            if h=='1h':x=(d,'11:15')
            elif h=='2h':x=(d,'12:15')
            elif h=='day end':x=(d,'15:00')
            elif h=='expiry':x=(ex,'15:00')
            else:
                j=i+int(h[:-1])
                if j>=len(days) or days[j]>ex: continue
                x=(days[j],'10:15')
            c1,p1=px(c,*x),px(p,*x);s1=I.get(x[0]+'T'+x[1])
            if not c1 or not p1 or not s1: miss[h]+=1;continue
            R[h].append(dict(e,h=h,ce=net(c0,c1),pe=net(p0,p1),mv=s1[3]-sp[3]))
    prev=ex
NEW=lambda r:r['ex']<'2026-06-01'
def cl(rows,f):
    g={}
    for r in rows:g.setdefault(r['ex'],[]).append(f(r))
    K=list(g);b=sorted(st.mean([z for _ in K for z in g[rng.choice(K)]]) for _ in range(800));return b[40],b[759],sum(st.mean(v)>0 for v in g.values()),len(K)
if __name__=='__main__':
    print('expiries',len(exps),'entries',len(E),'missing exits',miss)
    for nm,fl in(('ALL 26',lambda r:True),('UNSEEN before Jun 2026',NEW)):
        print('\n##',nm)
        for h in H:
            X=[r for r in R[h] if fl(r)];co=lambda r:(r['ce']+r['pe'])/2;a,b,g,n=cl(X,co)
            hi=st.mean(max(r['ce'],r['pe']) for r in X);lo=st.mean(min(r['ce'],r['pe']) for r in X)
            rt=[(r['ce'] if r['mv']>0 else r['pe'],r['pe'] if r['mv']>0 else r['ce'],abs(r['mv'])) for r in X]
            print(f"{h:8s} n={len(X):3d} CALL {st.mean(r['ce'] for r in X):7.0f} PUT {st.mean(r['pe'] for r in X):7.0f} coin {st.mean(map(co,X)):6.0f} [{a:6.0f},{b:6.0f}] good expiries {g}/{n} | must be right {100*-lo/(hi-lo):4.1f}% | right but lost {100*st.mean(x[0]<=0 for x in rt):3.0f}% wrong but won {100*st.mean(x[1]>0 for x in rt):3.0f}% | median move {st.median(x[2] for x in rt):5.0f}")
    print('\n## cheapness and VIX: coin-toss result (all expiries), low/mid/high third')
    for h in('day end','1d','3d','5d','expiry'):
        for nm,f in(('IV',lambda r:r['iv']),('IV / recent actual volatility',lambda r:r['iv']/r['rv'] if r['rv'] else None),('VIX',lambda r:r['vix'])):
            X=sorted([(f(r),(r['ce']+r['pe'])/2,r) for r in R[h] if f(r)],key=lambda z:z[0]);m=len(X)//3;o=[]
            for q in(X[:m],X[m:2*m],X[2*m:]):
                a,b,g,n=cl([z[2] for z in q],lambda r:(r['ce']+r['pe'])/2);o.append(f"{st.mean(z[1] for z in q):6.0f} [{a:6.0f},{b:6.0f}]")
            print(f"{h:8s}{nm:32s}",' | '.join(o))
    # OI clues
    def corr(p):
        x,y=zip(*p);mx,my=st.mean(x),st.mean(y);return sum((u-mx)*(v-my) for u,v in p)/math.sqrt(sum((u-mx)**2 for u in x)*sum((v-my)**2 for v in y))
    G={};prev='2024-10-01'
    for ex in sorted(DY):
        ds=[x for x in days if prev<=x<ex];last=None
        for d in ds:
            co=sum(v[d][1] for (k,t),v in DY[ex].items() if t=='CE' and d in v);po=sum(v[d][1] for (k,t),v in DY[ex].items() if t=='PE' and d in v)
            if co<=0: continue
            ks=sorted({k for k,_ in DY[ex]});oi=lambda k,t:DY[ex].get((k,t),{}).get(d,(0,0))[1]
            mp=min(ks,key=lambda s:sum(max(0,s-k)*oi(k,'CE')+max(0,k-s)*oi(k,'PE') for k in ks));sc=I.get(d+'T15:15')
            if not sc: continue
            cw=max(ks,key=lambda k:oi(k,'CE'));pw=max(ks,key=lambda k:oi(k,'PE'))
            g=dict(ex=ex,pcr=po/co,mp=(mp-sc[3])/sc[3],room=(cw-sc[3])-(sc[3]-pw))
            if last: g['doi']=((po-last[1])-(co-last[0]))/(co+po)
            last=(co,po);G[d]=g
        prev=ex
    print('\n## OI clues known at close -> next move (from next open)')
    for h in(1,3,5):
        for s in('pcr','doi','mp','room'):
            X=[(g['ex'],g[s],math.log(I[days[ix[d]+1+h]+'T09:15'][0]/I[days[ix[d]+1]+'T09:15'][0])) for d,g in sorted(G.items()) if s in g and ix[d]+1+h<len(days)]
            q={}
            for e,a,m in X:q.setdefault(e,[]).append((a,m))
            K=list(q);b=sorted(corr([z for _ in K for z in q[rng.choice(K)]]) for _ in range(500));m=len(X)//2
            print(f"{h}d {s:5s} n={len(X)} corr {corr([x[1:] for x in X]):5.2f} [{b[25]:5.2f},{b[474]:5.2f}] halves {corr([x[1:] for x in X[:m]]):5.2f} {corr([x[1:] for x in X[m:]]):5.2f}")
