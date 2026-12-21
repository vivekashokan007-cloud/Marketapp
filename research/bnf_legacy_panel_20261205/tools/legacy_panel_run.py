"""Legacy-panel run: raw SELECT batches -> bnf_legacy_evidence_v1 -> M2X pairs/fit (+ inventory).
Usage: legacy_panel_run.py <raw_dir> <out_json> [--target-dte N --dte-half W --horizon H]
SELECT-only upstream; this script performs no network or database access."""
import sys, os, json, glob, collections, argparse
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                         '..', '..', '..', 'app', 'src', 'main', 'python')))
import bnf_legacy_evidence_v1 as leg
import bnf_scenario_engine_v1 as se
import ev_v12_calendar as cal

ap = argparse.ArgumentParser()
ap.add_argument('raw_dir'); ap.add_argument('out_json')
ap.add_argument('--target-dte', type=int, default=25)
ap.add_argument('--dte-half', type=int, default=5)
a = ap.parse_args()
C = cal.DEFAULT_CALENDAR

rows = []
files = sorted(glob.glob(os.path.join(a.raw_dir, 'batch_*.json')))
for f in files:
    rows += json.load(open(f))
rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))

snaps, refusals = [], collections.Counter()
for r in rows:
    s = leg.normalize_snapshot({'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'],
                                'poll_ms': r['poll_ms'], 'saved_now_ms': r.get('saved_now_ms'),
                                'db_arrival_ms': r.get('db_arrival_ms'), 'expiry': r.get('expiry'),
                                'atm': r.get('atm'), 'spot': r.get('spot'), 'legs': r.get('legs')})
    snaps.append(s)
    if s['status'] != 'OK':
        for x in s['reasons']:
            refusals[str(x).split(':')[0]] += 1

# --- F6: slot occupancy. Missing slots are reported, never silently backfilled. -----------
SLOTS_IST = ('09:45', '10:45', '11:45', '12:45', '13:45', '14:45')
slot_of = {}
for r in rows:
    secs = ((r['slot_ms'] // 1000) + 19800) % 86400          # slot_ms is exact; IST = UTC+5:30
    slot_of[(r['session_date'], '%02d:%02d' % (secs // 3600, (secs % 3600) // 60))] = r
sessions_sorted = sorted({r['session_date'] for r in rows})
missing_slots = [[sd, sl] for sd in sessions_sorted for sl in SLOTS_IST if (sd, sl) not in slot_of]
degraded = [[r['session_date'], r['snapshot_id']] for r in rows if not r.get('legs')]
offs = sorted(r['slot_offset_ms'] for r in rows)

out = {'inputs': {'files': [os.path.basename(f) for f in files], 'rows': len(rows),
                  'sessions': sessions_sorted},
       'slot_coverage': {
           'slots_per_session_target': list(SLOTS_IST),
           'slots_expected': len(sessions_sorted) * len(SLOTS_IST),
           'slots_present': len(rows),
           'slots_missing': len(missing_slots), 'missing_slot_list': missing_slots,
           'degraded_captures_no_legs': len(degraded), 'degraded_list': degraded,
           'slot_offset_ms': {'min': offs[0], 'median': offs[len(offs) // 2], 'max': offs[-1]},
           'selection_order': 'USABLE_NESTED_CHAIN_FILTER_BEFORE_NEAREST_SLOT_RANKING'},
       'sql_side_counters': {k: sum(r.get(k, 0) or 0 for r in rows)
                             for k in ('bad_prefix', 'key_alias_conflict', 'symbol_nonempty',
                                       'key_null')},
       'snapshot_refusals': dict(refusals),
       'leg_diagnostics': {k: sum(s['diagnostics'][k] for s in snaps) for k in snaps[0]['diagnostics']},
       'db_arrival_lag_ms': None, 'absent_clocks': leg.ABSENT_CLOCKS}
lags = [s['db_arrival_lag_ms'] for s in snaps if s.get('db_arrival_lag_ms') is not None]
if lags:
    lags.sort()
    out['db_arrival_lag_ms'] = {'min': lags[0], 'median': lags[len(lags)//2], 'max': lags[-1],
                                'note': 'DB_ARRIVAL minus DEVICE_POLL_CLOCK; diagnostic only, never availability'}

verdict = leg.iv_unit_verdict(snaps, calendar=C)
out['iv_unit_verdict'] = verdict
if verdict['status'] != 'VERIFIED':
    json.dump(out, open(a.out_json, 'w'), indent=1, sort_keys=True, default=str)
    print(json.dumps(out, indent=1, sort_keys=True, default=str)[:4000]); sys.exit(0)

obs, odiag = leg.observations(snaps, iv_verdict=verdict)
out['observation_diagnostics'] = odiag
out['coverage_all'] = leg.coverage(obs)

# --- F3: per-expiry DTE and strike coverage, measured against the observed parity forward. ---
import math
by_exp = collections.defaultdict(lambda: {'n_obs': 0, 'sessions': set(), 'dte': [],
                                          'strike': [], 'log_moneyness': [], 'forward': []})
for o in obs:
    b = by_exp[o['expiry']]
    b['n_obs'] += 1
    b['sessions'].add(o['session_date'])
    b['dte'].append(o['dte_days'])
    b['strike'].append(o['strike'])
    b['forward'].append(o['forward'])
    b['log_moneyness'].append(math.log(o['strike'] / o['forward']))


def _span(v):
    v = sorted(v)
    return {'min': v[0], 'max': v[-1], 'median': v[len(v) // 2]}


out['expiry_coverage'] = {
    e: {'n_obs': b['n_obs'], 'n_sessions': len(b['sessions']),
        'sessions': sorted(b['sessions']),
        'dte_days': _span(b['dte']), 'strike': _span(b['strike']),
        'forward': _span(b['forward']),
        'log_moneyness_vs_parity_forward': {k: round(v, 6)
                                            for k, v in _span(b['log_moneyness']).items()},
        'band_basis': 'STRIKES_SELECTED_WITHIN_700_POINTS_OF_OBSERVED_PARITY_FORWARD'}
    for e, b in sorted(by_exp.items())}

out['horizons'] = {}
for h in ('60m', '120m', 'next_session'):
    pairs = se.m2_pairs_from_observations(obs, horizon_name=h, calendar=C)
    # Entry-DTE conditioning at the PAIR level: the exit observation may sit outside the window.
    lo, hi = a.target_dte - a.dte_half, a.target_dte + a.dte_half
    dte_of = {(o['instrument_key'], o['t_ms']): o['dte_days'] for o in obs}
    cond = [p for p in pairs if lo <= dte_of.get((p['instrument_key'], p['t0_ms']), -1) <= hi]
    hr = {'pairs_all': len(pairs), 'pairs_in_dte_window': len(cond),
          'dte_window': [lo, hi],
          'sessions_all': sorted({p['session_date'] for p in pairs}),
          'sessions_in_window': sorted({p['session_date'] for p in cond}),
          'expiries_in_window': sorted({p['expiry'] for p in cond})}
    out['horizons'][h] = hr
json.dump(dict(out, _obs_count=len(obs)), open(a.out_json, 'w'), indent=1, sort_keys=True, default=str)
import pickle
pickle.dump(obs, open(a.out_json + '.obs.pkl', 'wb'))
print(json.dumps({k: v for k, v in out.items() if k != 'coverage_all'}, indent=1, sort_keys=True, default=str)[:5000])
print('COVERAGE', json.dumps(out['coverage_all'], sort_keys=True, default=str)[:1500])
