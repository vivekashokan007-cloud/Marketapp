"""Exploratory walk-forward direction diagnostic on the existing legacy panel.

No runtime imports of this module. Same fit, draw identities, expiry and cutoff
as the archived M2X walk-forward study. No look-ahead or weight tuning: sign of
the previous same-session spot change (45–75 min), equal session weights,
50% shrinkage to baseline, >=5 matching historical sessions. Direction-only
changes positive/negative draw mass; location/scale changes return moments.
Neither is a complete premium projection/exit policy. Old clocks and quotes
are proxies; this is development evidence, not a prospective trading test.
"""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
PANEL = ROOT / 'research/bnf_legacy_panel_20261205'
sys.path.insert(0, str(PANEL / 'tools'))
import legacy_oos_score as legacy
import contract_lot_table as lots
import ev_v12_fees as fees


def mean(values):
    return math.fsum(values) / len(values)


def sign(x):
    return (x > 0) - (x < 0)


def context(snaps):
    result, previous = {}, {}
    for s in sorted(snaps, key=lambda x: x['t_ms']):
        if s['status'] != 'OK':
            continue
        day, t, spot = s['session_date'], s['t_ms'], s['spot']
        old = previous.get(day)
        if old and 45*60_000 <= t-old[0] <= 75*60_000:
            result[t] = sign(spot-old[1])
        previous[day] = (t, spot)
    return result


def probabilities(art, signs, current):
    r = [d[0] for d in art['draws']]
    by_day = defaultdict(list)
    for identity, day, value in zip(art['draw_identity'], art['draw_sessions'], r):
        if signs.get(identity['t0_ms']) == current:
            by_day[day].append(value)
    if current not in (-1, 1) or len(by_day) < 5:
        return None
    # Base artifact has equal mass per session. Match group explicitly restores
    # equal day weights, rather than weighting days by how many matches exist.
    m0 = mean(r)
    v0 = mean([(v-m0)**2 for v in r])
    m1 = mean([mean(v) for v in by_day.values()])
    v1 = mean([mean([(x-m1)**2 for x in v]) for v in by_day.values()])
    p0 = mean([float(v > 0) for v in r])
    p1 = mean([mean([float(x > 0) for x in v]) for v in by_day.values()])
    # Half-shrink both moments; mixture variance includes the between-mean term.
    m = (m0+m1)/2
    variance = (v0+v1)/2 + (m0-m1)**2/4
    if v0 <= 0 or variance <= 0 or p0 in (0, 1) or any(v == 0 for v in r):
        return None
    shifted = [m + (v-m0)*math.sqrt(variance/v0) for v in r]
    return {'M2X_DIRECTION': p0, 'DIRECTION_WEIGHT': (p0+p1)/2,
            'CONDITIONAL_LOCATION_SCALE': mean([float(v>0) for v in shifted]),
            'matching_training_sessions': len(by_day)}


def paired_books(pairs, obs, day, expiry, excluded):
    by_entry = defaultdict(lambda: defaultdict(dict))
    look = {(o['instrument_key'], o['t_ms']): o for o in obs}
    labels = {(p['instrument_key'], p['t0_ms']): p for p in pairs}
    # Choose independently of later quote availability. An ATM pair without
    # both outcome labels is missing evidence, not permission to substitute.
    for a in obs:
        if a['session_date']==day and a['expiry']==expiry and 0 < a['bid'] < a['ask']:
            by_entry[a['t_ms']][a['strike']][a['option_type']] = a
    for t, options in sorted(by_entry.items()):
        valid = [(k, v) for k, v in options.items() if set(v) == {'CE', 'PE'}]
        if not valid:
            excluded['ENTRY_PAIR_MISSING'] += 1
            continue
        strike, sides = min(valid, key=lambda kv: (abs(kv[0]-kv[1]['CE']['forward']), kv[0]))
        if legacy.ms.ms_to_ist(t).date().isoformat() != day:
            raise ValueError('entry day mismatch')
        mark, ends, returns = {}, set(), set()
        for side, a in sides.items():
            # Dated project lot table, not a captured contract-master lot.
            lot = lots.resolve_contract_lot('BNF', day, expiry=expiry, expiry_cycle='monthly', instrument_key=a['instrument_key'])
            if not lot.get('resolved') or not lot.get('authoritative'):
                excluded['LOT_TABLE_UNAVAILABLE'] += 1
                break
            n = lot['lot_size']
            entry_fee = fees.one_side_fee(0., a['ask'], 1, n, day)
            if n*a['ask']+entry_fee > 25_000:
                excluded['ENTRY_COST_OVER_25000'] += 1
                break
            p = labels.get((a['instrument_key'], t))
            b = look.get((a['instrument_key'], p['t1_ms'])) if p else None
            if not b or not 0 < b['bid'] < b['ask']:
                excluded['MATCHED_EXIT_QUOTE_MISSING'] += 1
                break
            exit_fee = fees.one_side_fee(b['bid'], 0., 1, n, p['t1_session_date'])
            mark[side] = n*(b['bid']-a['ask'])-entry_fee-exit_fee
            ends.add(p['t1_ms']); returns.add(p['r'])
        if len(mark) == 2 and len(ends)==len(returns)==1:
            yield t, next(iter(ends)), strike, next(iter(returns)), sides['CE']['forward'], mark
        elif len(mark)==2:
            excluded['MATCHED_OUTCOME_CLOCK_OR_FORWARD_DISAGREEMENT'] += 1


def run():
    snaps = legacy.normalize(legacy.load_rows(PANEL / 'raw_v2'))
    signs = context(snaps)
    saved = json.loads((PANEL / 'out_v2/oos_score.json').read_text())
    rows, excluded = [], defaultdict(int)
    for horizon, folds in saved['folds'].items():
        for fold in folds:
            if fold.get('status') != 'OK' or 'heldout' not in fold:
                continue
            day, expiry, cutoff = (fold[k] for k in ('target_session', 'target_expiry', 'decision_cutoff_ms'))
            train = [s for s in snaps if s['status']=='OK' and s['t_ms'] < cutoff]
            verdict = legacy.leg.iv_unit_verdict(train, calendar=legacy.C)
            train_obs, _ = legacy.leg.observations(train, iv_verdict=verdict, repeated_mark_scan=False, calendar=legacy.C)
            lo, hi = fold['dte_window']
            ix = {(o['instrument_key'],o['t_ms']):o['dte_days'] for o in train_obs}
            pairs = legacy.se.m2_pairs_from_observations(train_obs, horizon_name=horizon, calendar=legacy.C)
            pairs = [p for p in pairs if lo <= ix[p['instrument_key'],p['t0_ms']] <= hi]
            art = legacy.se.fit_m2_cross_expiry(pairs, cutoff_ms=cutoff, session_date=day, horizon_name=horizon,
                       expiry=expiry, expiry_regime='MONTHLY', k=saved['settings'].get('k_draws',64), calendar=legacy.C,
                       evidence_time_basis=legacy.leg.CLOCK_BASIS)
            if art.get('status') != 'OK' or art.get('artifact_id') != fold.get('artifact_id'):
                excluded['ARCHIVED_ARTIFACT_ID_NOT_REPRODUCED'] += 1
                continue
            if any(i['t1_ms'] >= cutoff for i in art['draw_identity']):
                raise ValueError('future training label')
            next_day = sorted({s['session_date'] for s in snaps if s['session_date'] > day})[:1]
            target = [s for s in snaps if s['session_date'] in {day, *next_day}]
            obs, _ = legacy.leg.observations(target, iv_verdict=verdict, repeated_mark_scan=False, calendar=legacy.C)
            outcomes = [p for p in legacy.se.m2_pairs_from_observations(obs, horizon_name=horizon, calendar=legacy.C) if p['session_date']==day]
            for t, end, strike, r, forward, mark in paired_books(outcomes, obs, day, expiry, excluded):
                if t < cutoff or r == 0 or legacy.gate_admits(art,expiry,day,math.log(strike/forward)):
                    excluded['CUTOFF_OR_SURFACE_OR_ZERO_RETURN'] += 1
                    continue
                p = probabilities(art, signs, signs.get(t))
                if p is None:
                    excluded['MATCHED_CONTEXT_UNAVAILABLE'] += 1
                    continue
                arms = {}
                for name, prob in p.items():
                    if name == 'matching_training_sessions':
                        continue
                    action = 'CE' if prob > .5 else 'PE' if prob < .5 else 'WAIT'
                    arms[name] = {'prob_up': prob, 'action': action, 'brier': (prob-float(r>0))**2,
                                  'net_proxy_rupees': mark.get(action,0.)}
                arms['WAIT'] = {'action':'WAIT', 'net_proxy_rupees':0.}
                rows.append(dict(horizon=horizon, day=day, expiry=expiry, entry_ms=t, exit_ms=end, strike=strike,
                                 context=signs[t], observed_return=r, side_proxy=mark, arms=arms,
                                 artifact_id=art['artifact_id'], matching_training_sessions=p['matching_training_sessions']))
    summary = {}
    for horizon in saved['folds']:
        subset = [r for r in rows if r['horizon']==horizon]
        days = sorted({r['day'] for r in subset})
        if not days:
            continue
        out = {}
        for name in subset[0]['arms']:
            per_day = [[r['arms'][name] for r in subset if r['day']==day] for day in days]
            out[name] = {'mean_day_proxy_rupees': mean([mean([r['net_proxy_rupees'] for r in d]) for d in per_day]),
                         'call':sum(r['arms'][name]['action']=='CE' for r in subset),
                         'put':sum(r['arms'][name]['action']=='PE' for r in subset)}
            if name!='WAIT':
                out[name]['mean_day_brier'] = mean([mean([r['brier'] for r in d]) for d in per_day])
        summary[horizon] = {'slots':len(subset),'sessions':len(days),'expiries':sorted({r['expiry'] for r in subset}), 'arms':out}
    return {'scope':'EXPLORATORY_DIRECTION_POLICY_PROXY_NOT_FULL_M2X_SELECTOR_OR_EXECUTION',
            'method':'fixed prior-poll direction; half shrinkage; identical supported contracts and slots; one lot from dated project table, fee model; overlapping horizons are not portfolios',
            'excluded':dict(excluded), 'summary':summary, 'rows':rows}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    result = run()
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k!='rows'}, indent=2))
