"""New retrospective investigation, separate from immutable B6 opening trial.
Uses only already verified historical features; futures LTP proxy and parity labels
are distinct, not treated as executable. No DB or market access.
"""
from pathlib import Path
from collections import defaultdict,Counter
from datetime import timedelta
from statistics import median
import hashlib,json,math,sys
import numpy as np
import bnf_forward_research_v2 as m
import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as p
import ev_v12_calendar as cal

def read(path):return json.loads(path.read_text())
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def report(root):
    panelp=root/'phase_b6/raw_basis_panel.json'; outp=root/'phase_b6/replay_outcomes.json'
    labelp=root/'phase_c2/labels.json'; ratep=root/'phase_c2/dated_rate_sources.json'
    panel=read(panelp); rows=read(outp); rates=read(ratep)
    marks={(r['day'],r['minute']):r for r in panel}
    assert len(marks)==len(panel)
    days=sorted({r['day'] for r in panel})
    exps=('2026-12-29','2027-01-25')
    def known(r):return m.stamp(r['known'])
    def valid(r,exp,cutoff=None):
        return r and m.finite(r.get('spot')) and r['spot']>0 and m.finite(r['futures_last'].get(exp)) and r['futures_last'][exp]>0 and (cutoff is None or known(r)<=cutoff)
    def rate_at(t):
        r=[r for r in rates if m.stamp(r['available_from_ist'])<=t][-1]
        return -365/r['tenor_days']*math.log(r['cutoff_price_per_100']/100)
    def point(day,minute):
        return m.stamp(day+'T00:00:00+05:30')+timedelta(minutes=minute)
    def tau_cal(t,exp):
        return (m.stamp(exp+'T15:30:00+05:30')-t).total_seconds()/(86400*365)
    # One parity proxy per origin/expiry from fixed basket in original B6 outcomes.
    # Its basket may depend on target, so this diagnostic does not define new features.
    gap=defaultdict(list);seen=set()
    for r in rows:
        key=(r['day'],r['expiry'],r['minute'])
        if key in seen:continue
        seen.add(key); z=marks.get((r['day'],r['minute']))
        if valid(z,r['expiry'],m.stamp(r['cutoff'])):
            d=abs(z['futures_last'][r['expiry']]-r['estimates']['0.0']['origin'])
            gap[(r['expiry'],'open' if r['minute']==555 else 'later')].append(d)
    gap_report={ '|'.join(k):{'marks':len(v),'median_abs_gap':median(v),'over_50':sum(x>50 for x in v)} for k,v in sorted(gap.items())}
    cases=[];cov=Counter();missing=Counter()
    for day in days:
      for exp in exps:
       for (d,minute),r in sorted(marks.items()):
        if d!=day:continue
        cutoff=point(day,minute)+timedelta(seconds=120)
        if not valid(r,exp,cutoff):continue
        ref=None
        if minute==555:
            prev=cal.DEFAULT_CALENDAR.prev_session(day).isoformat()
            ref=marks.get((prev,930))
            regime='opening'
        else:
            prior=[x for (d0,mi),x in marks.items() if d0==day and 0<minute-mi<=70 and valid(x,exp,cutoff)]
            ref=max(prior,key=lambda q:q['minute']) if prior else None
            regime='intraday'
        if not valid(ref,exp,cutoff):continue
        current=r['futures_last'][exp];cash=r['spot']
        x_cash=math.log(cash/ref['spot'])
        rate=rate_at(cutoff)
        x_basis=m.excess_basis(current,cash,rate,tau_cal(m.stamp(r['received']),exp))
        for horizon,td,tm in m.targets(day,minute,last_observed_day=days[-1]):
            key=(exp,horizon)
            cov['|'.join(key)]+=1
            target=marks.get((td,tm))
            if not valid(target,exp) or not cutoff<m.stamp(target['received'])<=known(target):
                missing['|'.join(key)]+=1;continue
            cases.append(dict(day=day,expiry=exp,regime=regime if horizon.startswith('intraday') else 'overnight_or_multisession',
                horizon=horizon,minute=minute,cutoff=cutoff.isoformat(),origin=r['received'],origin_known=r['known'],
                target=target['received'],target_known=target['known'],x=[x_cash,x_basis],
                y=math.log(target['futures_last'][exp]/current),origin_forward=current))
    preds=[]; models={}
    for r in cases:
        k=(r['day'],r['expiry'],r['regime'],r['horizon'])
        if k not in models:
            args=dict(cutoff=point(r['day'],0).isoformat(),expiry=r['expiry'],regime=r['regime'],horizon=r['horizon'])
            cash=[dict(q,x=q['x'][:1]) for q in cases]
            models[k]=(m.fit(cases,feature_count=2,**args),
                       m.fit(cases,feature_count=2,min_dates=6,**args),
                       m.fit(cash,feature_count=1,min_dates=6,**args))
        primary,sensitivity,cash_sensitivity=models[k]
        actual=r['origin_forward']*math.exp(r['y'])
        error=lambda v:abs(actual-r['origin_forward']*math.exp(v))
        preds.append(dict(day=r['day'],expiry=r['expiry'],horizon=r['horizon'],regime=r['regime'],
           primary_status=primary['status'],exploratory_status=sensitivity['status'],
           errors=dict(unchanged=error(0),registered=error(m.predict(primary,r['x'])),
                       exploratory_cash_basis=error(m.predict(sensitivity,r['x'])),
                       exploratory_cash_only=error(m.predict(cash_sensitivity,r['x'][:1])))))
    summaries={}
    for e in exps:
        eligible=[r for r in preds if r['expiry']==e and r['exploratory_status']=='FIT_EXPLORATORY_SMALL_SAMPLE']
        days2=sorted({r['day'] for r in eligible})
        summaries[e]={'all_matched':sum(r['expiry']==e for r in preds),
            'registered_fitted':sum(r['expiry']==e and r['primary_status']=='FIT_RESEARCH_ONLY' for r in preds),
            'exploratory_fitted_rows':len(eligible),'exploratory_dates':len(days2),
            'exploratory_date_weighted_mae':{k:float(np.mean([np.mean([r['errors'][k] for r in eligible if r['day']==d]) for d in days2])) for k in ('unchanged','exploratory_cash_basis','exploratory_cash_only')} if days2 else {}}
    # Quote identity test uses actual archived C2 origin IV & same discount from dated rate.
    # January must fail closed until the official trading clock is available.
    keyed={(r['day'],r['expiry'],r['group'],r['minute']):r for r in rows}
    identity=Counter();max_error=0.
    for row in read(labelp):
        if row['rate']!='dated_rbi':continue
        b=keyed[(row['day'],row['expiry'],row['group'],row['minute'])]
        t=m.stamp(b['origin']);tc=tau_cal(t,row['expiry'])
        try:tt=ms.tau_years(int(t.timestamp()*1000),row['expiry'],cal.DEFAULT_CALENDAR)
        except (ValueError,cal.CalendarUnavailable) as exc:
            identity['calendar_refused_'+row['expiry']]+=1;continue
        df=math.exp(-row['origin_rate']*tc)
        for K,iv in zip(row['strikes'],row['initial_iv']):
            vi=m.convert_iv(iv,tc,tt)
            for side in ('CE','PE'):
                a=p.black76(row['f0'],K,tc,iv,side,df)
                v=p.black76(row['f0'],K,tt,vi,side,df)
                max_error=max(max_error,abs(a-v));identity['prices_checked_'+row['expiry']]+=1
    return {'authority':'RESEARCH_ONLY','limitations':['LTP is not BBO/executable','Retrospective inspected dates',
      'Primary 15-date fit requires independent matured support per expiry/regime/horizon','Parity crosscheck uses historical B6 target-matched basket, diagnostic only',
      'Clock conversion checks price identity, not predictive skill','No January trading clock or invented holidays'],
      'input_sha256':{a.name:sha(a) for a in [panelp,outp,labelp,ratep]},
      'opening_gap_audit':gap_report,'issued_on_origin_feature_support':dict(cov),
      'missing_matched_target':dict(missing),'matching_summary':summaries,
      'clock_identity':dict(identity,max_abs_price_error=max_error)}

if __name__=='__main__':
    root=Path(sys.argv[1]).resolve()
    result=report(root)
    Path(sys.argv[2]).write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
    print(json.dumps(result,indent=2,allow_nan=False))
