"""Exploratory dated-rate, trading-clock joint pricing on archived matched labels.
Not a prospective test: original B6/C2 basket depends on target availability.
December intraday only; January and overnight are NOT fabricated.
"""
from pathlib import Path
from collections import Counter,defaultdict
from datetime import timedelta
import json,math,sys,hashlib
import numpy as np
import bnf_forward_research_v2 as m
import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as p
import ev_v12_calendar as cal

def read(p):return json.loads(p.read_text())
def tc(t,exp):return (m.stamp(exp+'T15:30:00+05:30')-t).total_seconds()/31536000
def tt(t,exp):return ms.tau_years(int(t.timestamp()*1000),exp,cal.DEFAULT_CALENDAR)
def quant(values,weights,q):
    idx=np.argsort(values)
    return float(np.asarray(values)[idx][min(np.searchsorted(np.cumsum(np.asarray(weights)[idx]),q),len(idx)-1)])
def main(root):
    paths=[root/'phase_c2/labels.json',root/'phase_b6/replay_outcomes.json',root/'phase_b6/raw_basis_panel.json']
    labels,rows,raw=map(read,paths)
    b6={(r['day'],r['expiry'],r['group'],r['minute']):r for r in rows}
    panel={(r['day'],r['minute']):r for r in raw}
    counts=Counter(); prepared=[]
    for r in labels:
      if r['rate']!='dated_rbi':continue
      if r['expiry']!='2026-12-29':counts['other_expiry_not_priceable']+=1;continue
      if not r['group'].startswith('intraday_'):counts['not_in_intraday_scope']+=1;continue
      b=b6[(r['day'],r['expiry'],r['group'],r['minute'])]
      z=panel.get((r['day'],r['minute']),{})
      fut=z.get('futures_last',{}).get(r['expiry'])
      if not m.finite(fut) or m.stamp(z['known'])>m.stamp(r['cutoff']) or abs(fut-r['f0'])>50:
          counts['origin_ltp_parity_disagreement_or_unavailable']+=1;continue
      if r['origin_rate']!=r['target_measurement_rate']:counts['rate_transition_not_matched']+=1;continue
      exp=r['expiry'];t0=m.stamp(b['origin']);t1=m.stamp(r['target'])
      scheduled=m.stamp(b['target_day']+'T00:00:00+05:30')+timedelta(minutes=b['target_minute'])
      try:a0,b0=tc(t0,exp),tt(t0,exp);a1,b1=tc(t1,exp),tt(t1,exp);ats,bts=tc(scheduled,exp),tt(scheduled,exp)
      except (ValueError,cal.CalendarUnavailable):
          counts['clock_unavailable']+=1;continue
      delta=b0-bts
      if delta<=0:counts['nonpositive_variance_window']+=1;continue
      iv0=m.convert_iv(r['origin_level'],a0,b0)
      change=r['iv_change']+.5*math.log((a1/b1)/(a0/b0))
      prepared.append(dict(day=r['day'],expiry=exp,regime='opening' if r['minute']==555 else 'intraday',
        horizon=r['group'],origin=b['origin'],origin_known=b['origin_known'],target=r['target'],target_known=r['target_known'],
        x=[],y=math.log(r['ft']/r['f0']),origin_iv=iv0,variance_dt=delta,iv_log_change=change,
        cutoff=r['cutoff'],f0=r['f0'],strikes=r['strikes'],
        smile=[m.convert_iv(v,a0,b0) for v in r['initial_iv']],
        target_tau=bts,discount=math.exp(-r['origin_rate']*ats),actual=r['actual_premiums']))
    scored=[]
    for r in prepared:
      args=dict(cutoff=r['cutoff'],expiry=r['expiry'],regime=r['regime'],horizon=r['horizon'])
      primary=m.calibrated_scale(prepared,**args)
      if primary['status']!='RESEARCH_ONLY':counts['registered_15date_scale_fallback']+=1
      # Explicitly an exploratory six-day sensitivity, not registered live model.
      scale=m.calibrated_scale(prepared,min_dates=6,**args)
      if scale['status']!='RESEARCH_ONLY':counts['exploratory_scale_insufficient']+=1;continue
      full=m.joint_draws(prepared,tilt=0.,scale=scale['k']*r['origin_iv']*math.sqrt(r['variance_dt']),min_dates=6,**args)
      if full['status']!='RESEARCH_ONLY':counts[full['status']]+=1;continue
      pred=m.reprice_joint(r['f0'],r['strikes'],r['smile'],tau_trading=r['target_tau'],discount=r['discount'],draws=full['draws'])
      if pred['status']!='RESEARCH_ONLY':counts[pred['status']]+=1;continue
      scenario=pred['scenarios'];w=[s['weight'] for s in scenario]
      # Origin forward selects nearest available interior strike; all others
      # remain available in the scenario grid. No target price used for selection.
      k=min(scenario[0]['strikes'],key=lambda v:(abs(v-r['f0']),v))
      i=scenario[0]['strikes'].index(k); j=r['strikes'].index(k)
      item={'day':r['day'],'horizon':r['horizon'],'regime':r['regime']}
      for side,actual,key in (('CE',r['actual'][0][j],'ce'),('PE',r['actual'][1][j],'pe')):
          vals=[s[key][i] for s in scenario]
          hold=p.black76(r['f0'],k,r['target_tau'],r['smile'][j],side,r['discount'])
          lo,mid,hi=(quant(vals,w,q) for q in (.1,.5,.9))
          item[side]={'hold_error':abs(hold-actual),'joint_error':abs(mid-actual),'covered':lo<=actual<=hi,
                      'width':hi-lo,'winkler':hi-lo+10*max(lo-actual,actual-hi,0)}
      scored.append(item)
    result={'authority':'RESEARCH_ONLY','scope':'December intraday and dated same-rate paired quote-mid proxies; 6-date sensitivity only',
            'limitations':['target-availability selection in original C2 labels','futures LTP discrepancy check not BBO freshness',
             'fitted prior-only paired forward/IV distribution; no directional tilt or executable P&L','no overnight or January premium claim'],
            'input_sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
            'prepared':len(prepared),'scored':len(scored),'independent_dates':len({r['day'] for r in scored}),
            'counts':dict(counts),'metrics':{}}
    for side in ('CE','PE'):
      days=sorted({r['day'] for r in scored})
      result['metrics'][side]={k:float(np.mean([np.mean([r[side][k] for r in scored if r['day']==d]) for d in days])) for k in ('hold_error','joint_error','covered','width','winkler')} if days else {}
    return result

if __name__=='__main__':
    r=main(Path(sys.argv[1]));Path(sys.argv[2]).write_text(json.dumps(r,indent=2,allow_nan=False)+'\n')
    print(json.dumps(r,indent=2,allow_nan=False))
