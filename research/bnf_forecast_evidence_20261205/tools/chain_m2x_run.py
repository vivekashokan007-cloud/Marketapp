"""Evidence run (research, SELECT-only exports): v2 option-chain captures -> exact-contract observations ->
se.m2_pairs_from_observations -> se.fit_m2_cross_expiry. Adapter choices are DECLARED, not tuned:
 t_ms = response_received_at (availability clock); session_date = IST date of receipt; regular session 09:15-15:30 IST only;
 iv = option_greeks.iv / 100 (DECIMAL_ANNUALIZED), obs refused if iv <= 0;
 forward = median over the 3 strikes with smallest |C_mid - P_mid| of K + C_mid - P_mid (two-sided bid/ask both legs),
 UNDISCOUNTED put-call parity (declared approximation; same basis at t0/t1).
Usage: chain_m2x_run.py <raw_dir> <out_json>"""
import sys, os, json, glob, collections, statistics, math
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'app', 'src', 'main', 'python')))
from datetime import datetime, timezone, timedelta
import bnf_scenario_engine_v1 as se
IST = timezone(timedelta(hours=5, minutes=30))
raw, out = sys.argv[1], sys.argv[2]
man = {}
for l in open(os.path.join(raw, 'MANIFEST.jsonl')):
    r = json.loads(l); man[r['capture_id']] = r
def ms(s):
    s = s.replace('+00', '+00:00') if s.endswith('+00') else s
    return int(datetime.fromisoformat(s).timestamp() * 1000)
rej, obs, caps = collections.Counter(), [], []
for cid, m in sorted(man.items(), key=lambda kv: kv[1]['response_received_at']):
    t = ms(m['response_received_at']); d = datetime.fromtimestamp(t / 1000, IST)
    if not ((9, 15) <= (d.hour, d.minute) < (15, 30)):
        rej['CAPTURE_OUTSIDE_REGULAR_SESSION'] += 1; continue
    data = (json.load(open(os.path.join(raw, cid + '.json'))) or {}).get('data') or []
    fw = []
    for row in data:
        c, p = row.get('call_options') or {}, row.get('put_options') or {}
        cm, pm = c.get('market_data') or {}, p.get('market_data') or {}
        if all((x or 0) > 0 for x in (cm.get('bid_price'), cm.get('ask_price'), pm.get('bid_price'), pm.get('ask_price'))):
            cmid, pmid = (cm['bid_price'] + cm['ask_price']) / 2, (pm['bid_price'] + pm['ask_price']) / 2
            fw.append((abs(cmid - pmid), row['strike_price'] + cmid - pmid))
    if len(fw) < 3:
        rej['CAPTURE_NO_PARITY_FORWARD'] += 1; continue
    F = statistics.median(f for _, f in sorted(fw)[:3])
    caps.append({'capture_id': cid, 't_ms': t, 'sha256': m['original_sha256'], 'forward': F})
    for row in data:
        for side, ot in (('call_options', 'CE'), ('put_options', 'PE')):
            o = row.get(side) or {}
            iv = (o.get('option_greeks') or {}).get('iv') or 0
            if not o.get('instrument_key'):
                rej['OBS_NO_INSTRUMENT_KEY'] += 1; continue
            if not (isinstance(iv, (int, float)) and math.isfinite(iv) and iv > 0):
                rej['OBS_IV_NONPOSITIVE_OR_MISSING'] += 1; continue
            obs.append({'instrument_key': o['instrument_key'], 'expiry': row['expiry'], 'session_date': d.date().isoformat(),
                        't_ms': t, 'forward': F, 'iv': iv / 100.0, 'strike': row['strike_price'], 'option_type': ot,
                        'expiry_regime': 'MONTHLY', 'iv_unit': 'DECIMAL_ANNUALIZED', 'capture_id': cid})
res = {'captures_in_session_with_forward': len(caps), 'obs': len(obs), 'obs_rejections': dict(rej),
       'sessions': sorted({o['session_date'] for o in obs}), 'contracts': len({o['instrument_key'] for o in obs}),
       'expiries': sorted({o['expiry'] for o in obs}), 'horizons': {}}
for h in ('60m', '120m', 'next_session'):
    pairs = se.m2_pairs_from_observations(obs, horizon_name=h)
    t0s = collections.Counter((o['instrument_key'], o['session_date']) for o in obs)
    hr = {'pairs': len(pairs), 'obs_t0_without_t1_within_tolerance': len(obs) - len(pairs),
          'pair_sessions': dict(collections.Counter(p['session_date'] for p in pairs))}
    if pairs:
        lm = [math.log(p['strike'] / p['f0']) for p in pairs]
        hr['log_moneyness_range'] = [min(lm), max(lm)]
        lastday = max(p['t1_session_date'] for p in pairs)
        cutoff = max(p['label_available_ms'] for p in pairs) + 1
        for exp in sorted({p['expiry'] for p in pairs}):
            try:
                art = se.fit_m2_cross_expiry([p for p in pairs if p['expiry'] == exp], cutoff_ms=cutoff,
                                             session_date='2026-12-07', horizon_name=h, expiry=exp, expiry_regime='MONTHLY')
                hr.setdefault('fit', {})[exp] = {k: art.get(k) for k in ('status', 'reasons', 'n_pairs', 'n_independent_sessions',
                                                 'surface_support', 'artifact_id', 'model_id')}
            except Exception as e:
                hr.setdefault('fit', {})[exp] = {'refused': repr(e)}
    res['horizons'][h] = hr
res['source_ids_sha256'] = {c['capture_id']: c['sha256'] for c in caps}
json.dump(res, open(out, 'w'), indent=1, sort_keys=True, default=str)
print(json.dumps({k: v for k, v in res.items() if k != 'source_ids_sha256'}, default=str)[:3000])
if os.environ.get('DUMP_OBS'):
    import pickle; pickle.dump(obs, open(os.environ['DUMP_OBS'], 'wb'))
