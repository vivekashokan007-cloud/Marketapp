"""Exact joint premium paths for the existing selector and continuation engine.

Monte Carlo draws have no independent-session identity. This model remains
unqualified in the canonical registry. Hashes bind content, not permission.
"""
import base64,binascii,hashlib,json,math,struct,zlib
from datetime import date
import bnf_budget as budget

FORMAT='bnf_joint_path_v1'
MODEL='bnf_joint_path_v1_unqualified'
MAX_VALUES=2_000_000
MAX_RAW=MAX_VALUES*8
MAX_ENCODED=22_000_000

def canon(x):return json.dumps(x,sort_keys=True,separators=(',',':'),allow_nan=False)
def digest(x):return hashlib.sha256(canon(x).encode()).hexdigest()

def quantile(values,weights,p):
    rows=sorted((v,w) for v,w in zip(values,weights) if w>0);mass=0.
    for value,w in rows:
        mass+=w
        if mass+1e-13>=p:return value
    return rows[-1][0]

def stats(values,weights):
    import bnf_scenario_engine_v1 as se
    if len(values)!=len(weights) or not values or any(type(w) not in (float,int) or not math.isfinite(w) or w<0 for w in weights) or not math.isclose(sum(weights),1,abs_tol=1e-10):raise ValueError('joint weights')
    s=se.stats([v for v,w in zip(values,weights) if w>0]);s["effective_draws"]=1/math.fsum(w*w for w in weights);mean=math.fsum(v*w for v,w in zip(values,weights))
    s.update(mean=mean,median=quantile(values,weights,.5),p10_var10=quantile(values,weights,.1),
        p25=quantile(values,weights,.25),p75=quantile(values,weights,.75),p90=quantile(values,weights,.9),
        prob_positive=math.fsum(w for v,w in zip(values,weights) if v>0),sd=None,
        n_sessions=0,uncertainty_status='UNAVAILABLE_LINKED_DRAWS_NOT_INDEPENDENT_SESSIONS',session_mean=None)
    return s

def build(projection,paths,times,weights,*,contract_subset=False, discounts=None, rate_source=None):
    import bnf_rolling_projection_v1 as rp
    rp.validate(projection,projection['session'],projection['issued_ms'])
    source_sha=projection['sha256']
    if contract_subset:
        # Host has already compared the full universe. Transfer only exact
        # shortlisted/held keys; bind the slice to its original full issue.
        selected=[i for i,pair in enumerate(projection['pairs']) if any(k in paths for k in pair[1:])]
        body={k:v for k,v in projection.items() if k!='sha256'}
        body['pairs']=[projection['pairs'][i] for i in selected]
        requested=set(times)
        original=[t for t,_ in projection['clocks']]
        if list(times)!=original[:len(times)]:raise ValueError('joint subset must preserve clock prefix')
        body['clocks']=[[t,[bands[i] for i in selected]] for t,bands in projection['clocks'] if t in requested]
        projection=dict(body,sha256=rp.digest(body))
        rp.validate(projection,projection['session'],projection['issued_ms'])
    keys=sorted(paths);n=len(weights);t=len(times)
    if not 1<=n<=256 or not 1<=t<=512 or not 1<=len(keys)<=64 or n*t*len(keys)>MAX_VALUES:raise ValueError('joint capacity')
    # Preserve every double and draw order, including across both spread legs.
    raw=bytearray()
    for k in keys:
        if len(paths[k])!=n:raise ValueError('joint scenario count')
        for row in paths[k]:
            if len(row)!=t:raise ValueError('joint clock count')
            raw.extend(struct.pack('>'+str(t)+'d',*row))
    body=dict(format=FORMAT,model_id=MODEL,scope='RESEARCH_ONLY',projection_sha256=projection['sha256'],
        source_projection_sha256=source_sha,coverage='EXACT_CONTRACT_SUBSET' if contract_subset else 'ALL_ISSUED_CONTRACTS',
        projection=projection,keys=keys,times=list(map(int,times)),weights=list(map(float,weights)),
        shape=[len(keys),n,t],raw_sha256=hashlib.sha256(raw).hexdigest(),
        encoded=base64.b64encode(zlib.compress(raw,6)).decode())
    if discounts is not None:
        body["discount_factors"] = list(discounts)
        body["rate_source"] = rate_source
    result=dict(body,sha256=digest(body));validate(result);return result

def validate(packet):
    import bnf_rolling_projection_v1 as rp
    if packet.get('format')!=FORMAT or packet.get('scope')!='RESEARCH_ONLY' or packet.get('model_id')!=MODEL:raise ValueError('joint format')
    if len(packet.get('encoded',''))>MAX_ENCODED:raise ValueError('joint encoded limit')
    if packet.get('sha256')!=digest({k:v for k,v in packet.items() if k!='sha256'}):raise ValueError('joint digest')
    p=packet['projection'];rp.validate(p,p['session'],p['issued_ms'])
    if packet['projection_sha256']!=p['sha256']:raise ValueError('joint source mismatch')
    keys,times,w=packet['keys'],packet['times'],packet['weights'];K,N,T=packet['shape']
    if type(K)!=int or type(N)!=int or type(T)!=int or not 1<=K<=64 or not 1<=N<=256 or not 1<=T<=512 or K*N*T>MAX_VALUES:raise ValueError('joint dimensions')
    expected={k for pair in p['pairs'] for k in pair[1:]}
    from bnf_research_forecast_view import DIGEST
    if not DIGEST.fullmatch(str(packet.get('source_projection_sha256',''))):raise ValueError('joint original issue')
    subset=packet.get('coverage')=='EXACT_CONTRACT_SUBSET'
    if not subset and packet.get('coverage')!='ALL_ISSUED_CONTRACTS':raise ValueError('joint coverage')
    if len(keys)!=K or len(set(keys))!=K or (not set(keys)<=expected if subset else set(keys)!=expected) or len(times)!=T or len(w)!=N:raise ValueError('joint identity dimensions')
    if [v[0] for v in p['clocks']]!=times:raise ValueError('joint clock binding')
    if "discount_factors" in packet or "rate_source" in packet:
        factors = packet.get("discount_factors")
        if (not isinstance(factors, list) or len(factors) != T
                or not all(type(v) in (int,float) and math.isfinite(v) and 0 < v <= 1 for v in factors)
                or not isinstance(packet.get("rate_source"), str) or not packet["rate_source"].strip()):
            raise ValueError("joint discount inputs")
    stats([0.]*N,w)
    try:
        decoder=zlib.decompressobj();data=decoder.decompress(base64.b64decode(packet['encoded'],validate=True),K*N*T*8+1)
        if len(data)!=K*N*T*8 or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:raise ValueError('joint raw size')
    except (binascii.Error,zlib.error) as e:raise ValueError('joint encoding') from e
    if hashlib.sha256(data).hexdigest()!=packet['raw_sha256']:raise ValueError('joint raw digest')
    if any(not math.isfinite(v) or v<0 for (v,) in struct.iter_unpack('>d',data)):raise ValueError('joint invalid premium')
    return data

def scenario_set(packet,cutoff_ms,end_ms):
    validate(packet)
    return _scenario_metadata(packet, cutoff_ms, end_ms)


class _DecodedScenario(dict):
    """In-process only, created from a private, freshly parsed issue during a poll."""


def _decoded_scenario(packet, data, cutoff_ms, end_ms):
    scenario = _DecodedScenario(_scenario_metadata(packet, cutoff_ms, end_ms))
    scenario.data = data
    return scenario


def _scenario_metadata(packet, cutoff_ms, end_ms):
    p=packet['projection']
    if type(cutoff_ms)!=int or not p['issued_ms']<=cutoff_ms<p['issued_ms']+300000:raise ValueError('joint stale')
    if end_ms not in packet['times'] or end_ms<=cutoff_ms:raise ValueError('joint horizon')
    from bnf_market_state_v1 import ms_to_ist
    if ms_to_ist(cutoff_ms).date().isoformat()!=p['session']:raise ValueError('joint session ended')
    return dict(format=FORMAT,packet=packet,model_id=MODEL,scenario_set_id=packet['sha256'],artifact_id=p['sha256'],
        cutoff_ms=cutoff_ms,expiry=p['expiry'],n_independent_sessions=0,crosses_close=ms_to_ist(cutoff_ms).date()!=ms_to_ist(end_ms).date(),
        horizon=dict(status='OK',t1_ms=end_ms,t1_ist=ms_to_ist(end_ms).isoformat()),
        horizon_identity=dict(name='joint_'+str(end_ms),kind='JOINT_MARK_ENDPOINT'))

def evaluate_structure(legs,sset,fee_fn,haircut_multiplier=1.):
    import bnf_premium_forecaster_v1 as fc
    import bnf_market_state_v1 as ms
    packet=sset['packet'];data=sset.data if isinstance(sset, _DecodedScenario) else validate(packet);p=packet['projection'];now=sset['cutoff_ms'];end=sset['horizon']['t1_ms']
    checked=_scenario_metadata(packet,now,end)
    if any(sset.get(k)!=checked[k] for k in checked if k!='packet'):raise ValueError('joint scenario identity')
    if len(legs) not in (1,2) or len(legs)==1 and legs[0]['side']!='LONG':raise ValueError('joint unsupported naked leg')
    if len(legs)==2 and ({l['side'] for l in legs}!={'LONG','SHORT'} or len({l['state']['identity']['option_type'] for l in legs})!=1 or len({l['state']['identity']['strike'] for l in legs})!=2):raise ValueError('joint vertical identity')
    indices=[i for i,t in enumerate(packet['times']) if now<t<=end]
    times=[packet['times'][i] for i in indices];K,N,T=packet['shape'];w=packet['weights']
    keys=[l['state']['instrument_key'] for l in legs]
    if len(set(keys))!=len(keys):raise ValueError('joint duplicate legs')
    units={l['state']['lot']['lot_size'] for l in legs}
    if len(units)!=1 or type(next(iter(units)))!=int or next(iter(units))<=0:raise ValueError('joint lot')
    units=units.pop();priced=[];buy0=sell0=0.
    for leg in legs:
        st=leg['state'];fc._require_evaluable(st,sset['horizon'],ms);ident=st['identity'];key=st['instrument_key']
        if st['cutoff_ms']!=now or ident['expiry']!=p['expiry']:raise ValueError('joint state cutoff or expiry')
        column=1 if ident['option_type']=='CE' else 2 if ident['option_type']=='PE' else 0
        if not column or not any(pair[0]==ident['strike'] and pair[column]==key for pair in p['pairs']):raise ValueError('joint contract mismatch')
        bid,ask=st['quote']['bid'],st['quote']['ask']
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (bid,ask)) or not 0<bid<=ask:raise ValueError('joint quote')
        if leg['side'] not in ('LONG','SHORT'):raise ValueError('joint side')
        px=ask if leg['side']=='LONG' else bid
        if leg['side']=='LONG':buy0+=px
        else:sell0+=px
        index=packet['keys'].index(key);rows=[]
        for i in range(N):
            row=struct.unpack_from('>'+str(T)+'d',data,(index*N+i)*T*8)
            rows.append([row[j] for j in indices])
        priced.append((leg,px,(ask-bid)/2*haircut_multiplier,rows))
    if len(legs)==2:
        lo,hi=sorted(range(2),key=lambda i:legs[i]['state']['identity']['strike']);width=abs(legs[lo]['state']['identity']['strike']-legs[hi]['state']['identity']['strike'])
        factors = packet.get("discount_factors")
        limits = [width * factors[j] if factors is not None else width for j in indices]
        for i in range(N):
            for j in range(len(times)):
                diff=priced[lo][3][i][j]-priced[hi][3][i][j]
                if legs[lo]['state']['identity']['option_type']=='PE':diff=-diff
                if diff < -1e-7 or diff>limits[j]+1e-7:raise ValueError('joint vertical path inconsistency')
    entry_fee=fee_fn(sell0,buy0,len(legs),units,ms.ms_to_ist(now).date().isoformat());paths={};exit_prices=[[] for l in legs];max_sell=max_buy=0.
    for i in range(N):
        if i % 8 == 0:
            budget.check("joint path pricing")
        values=[]
        for j,t in enumerate(times):
            sell=buy=0.
            for k,(l,px,hc,rows) in enumerate(priced):
                exit_px=max(0.,rows[i][j]-hc) if l['side']=='LONG' else rows[i][j]+hc
                if l['side']=='LONG':sell+=exit_px
                else:buy+=exit_px
                if j==len(times)-1:exit_prices[k].append(exit_px)
            max_sell=max(max_sell,sell);max_buy=max(max_buy,buy)
            fee=fee_fn(sell,buy,len(legs),units,ms.ms_to_ist(t).date().isoformat())
            values.append((sell-buy-buy0+sell0)*units-entry_fee-fee)
        paths[str(i)]=values
    terminal=[v[-1] for v in paths.values()]
    return dict(version=FORMAT,model_id=MODEL,scenario_set_id=sset['scenario_set_id'],artifact_id=sset['artifact_id'],
        t0_ms=now,t1_ms=end,expiry=p['expiry'],units=units,net_debit_points=buy0-sell0,entry_fee_rupees=entry_fee,
        legs=[dict(instrument_key=l['state']['instrument_key'],side=l['side'],strike=l['state']['identity']['strike'],option_type=l['state']['identity']['option_type'],entry_px=px,bid=l['state']['quote']['bid'],ask=l['state']['quote']['ask']) for l,px,_,_ in priced],
        forecast_exit_legs=[dict(instrument_key=l['state']['instrument_key'],side=l['side'],entry_price_points=px,forecast_exit_mean_points=math.fsum(v*weight for v,weight in zip(prices,w)),forecast_exit_p10_points=quantile(prices,w,.1),forecast_exit_p50_points=quantile(prices,w,.5),forecast_exit_p90_points=quantile(prices,w,.9)) for (l,px,_,_),prices in zip(priced,exit_prices)],
        max_exit_sell_premium_points=max_sell,max_exit_buy_premium_points=max_buy,
        tick_pnl_by_sid=paths,pnl_by_sid={k:v[-1] for k,v in paths.items()},scenario_sessions=None,scenario_weights=w,
        path_model=dict(model='LINKED_SAMPLED_MARKS_NOT_EXECUTABLE_TICKS',tick_ms=times,n_ticks=len(times),cadence_ms=None),stats=stats(terminal,w))
