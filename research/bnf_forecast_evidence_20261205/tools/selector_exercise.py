"""Causal selector exercise on genuine evidence: M2X refit for target session 2026-12-04 at T0=14:05:31 IST using only
pairs whose label matured before T0 and whose session < 2026-12-04; genuine fixture states at T0; ACTUAL (unset) budgets."""
import sys, os, json, pickle
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'app', 'src', 'main', 'python')))
from datetime import datetime
import bnf_action_selector_v1 as sel, bnf_market_state_v1 as ms, bnf_premium_forecaster_v1 as fc, bnf_scenario_engine_v1 as se
import ev_v12_calendar as cal, ev_v12_fees as fees
FIX=os.environ['BNF_STEP1_FIXTURE']; C=cal.DEFAULT_CALENDAR; DEC='2026-12-29'
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=ms.IST))
caps=[ms.normalize_capture(c['meta'], c['body']) for c in json.load(open(os.path.join(FIX,'captures_20261204.json')))]
obs=pickle.load(open(sys.argv[1],'rb')); out={}
h60=dict(fc.supported_horizons(T0, DEC, C)['60m'], name='60m'); out['horizon_60m']=h60
pairs=[p for p in se.m2_pairs_from_observations(obs, horizon_name='60m', calendar=C) if p['session_date']<'2026-12-04' and p['label_available_ms']<T0]
art=se.fit_m2_cross_expiry(pairs, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry=DEC, expiry_regime='MONTHLY', calendar=C)
out['artifact']={k:art.get(k) for k in ('status','reasons','n_pairs','n_independent_sessions','surface_support','artifact_id','model_cutoff_ms')}
m=ms.option_master(caps,T0); states={}
for k in (64300.0,64400.0,64500.0,64600.0,64700.0):
    for cp in ('CE','PE'):
        key=next(i for i,v in m.items() if (v['expiry'],v['strike'],v['option_type'])==(DEC,k,cp))
        states[(DEC,k,cp)]=ms.build_state(caps,instrument_key=key,cutoff_ms=T0,rate=0.0,rate_provenance='SYNTHETIC_ZERO_RATE',calendar=C)
try:
    sets={'60m': se.scenario_set(art, cutoff_ms=T0, horizon=h60)}
except fc.EvidenceError as e:
    sets={'60m': {'status':'REFUSED','reason':str(e)}}
s=sel.select(states,{DEC:64500},sets,fee_fn=fees.one_side_fee,budgets=sel.unset_budgets(),calendar=C)
out['selection']={k:s.get(k) for k in ('action','n_candidates','n_eligible','binding_refusal_counts','horizon_refusals')}
from collections import Counter
out['candidate_refusals']=dict(Counter(r for c in s['candidates'] for r in c['refusals']))
json.dump(out, open(sys.argv[2],'w'), indent=1, sort_keys=True, default=str); print(json.dumps(out, default=str)[:2500])
