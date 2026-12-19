"""Point-in-time market and contract history for the offline premium experiment."""
from hashlib import sha256
from math import log, tanh
from statistics import median, mean

import bnf_expiry_memory_v1 as em
from bnf_context_core_v1 import clock, mark_at, opening_fields, SpotIndex

market = em.market


def index_history(rows, cutoff):
    ix = SpotIndex(rows)
    day = market.ms_to_ist(cutoff).date()
    dates = sorted({market.ms_to_ist(t).date() for t in ix.receipts})
    observations = []
    for d in dates:
        end = min(clock(d, 15, 30), cutoff)
        stamps = [t for t in ix.receipts if clock(d, 9, 15) <= t <= end]
        if not stamps or (d < day and end - stamps[-1] > em.PRIOR_ANCHOR_MAX_MS):
            continue
        t = min(end, stamps[-1] + em.MAX_CLOCK_SKEW_MS)
        try:
            spot, raw = mark_at(ix, t, d)
        except market.StateRefused:
            continue
        opening = opening_fields(raw, spot['spot'], d)
        if opening and opening['broker_reference']:
            observations.append(dict(session=str(d), receipt=stamps[-1], evaluated_ms=t, source=spot['capture_id'],
                                     mark=spot['spot'], opening_fields=opening,
                                     gap=log(opening['opening']/opening['broker_reference']),
                                     active=log(spot['spot']/opening['opening'])))
    return observations


def chain_totals(c, expiry, master):
    rows = [r for r in c['body']['data'] if r.get('underlying_key') == market.INDEX_KEY
            and r.get('expiry') == expiry]
    if not rows or len({r['strike_price'] for r in rows}) != len(rows):
        return {}
    out = dict(source=em.evidence(c), strikes=len(rows))
    tokens = [r.get(f,{}).get('instrument_key') for r in rows for f in ('call_options','put_options')]
    if None in tokens or len(tokens) != len(set(tokens)):
        return {}
    out['token_set_sha256'] = sha256('\n'.join(sorted(tokens)).encode()).hexdigest()
    registry = market.option_master([master],c['receipt_ms']) if master else {}
    expected = {k for k,v in registry.items() if v['expiry']==expiry}
    out['listed_contracts'] = len(expected) if expected else None
    out['observed_contracts'] = len(tokens)
    out['known_subset'] = bool(expected) and set(tokens)<=expected
    out['listed_absent'] = sorted(expected-set(tokens)) if expected else None
    for cp, field in [('CE', 'call_options'), ('PE', 'put_options')]:
        books = [(r['strike_price'], (r.get(field) or {}).get('market_data') or {}) for r in rows]
        for k in ['oi', 'prev_oi', 'volume']:
            vals = [b.get(k) for _, b in books]
            out[cp+'_'+k] = sum(vals) if all(em.finite(v) and v >= 0 for v in vals) else None
        total = out[cp+'_oi']
        if total:
            wall = max(b['oi'] for _, b in books)
            out[cp+'_walls'] = sorted(k for k, b in books if b['oi'] == wall)
            out[cp+'_strength'] = wall/total
        prev = out[cp+'_prev_oi']
        if total is not None and prev is not None:
            out[cp+'_change_oi'] = total-prev
        # Pick the closest OTM strike by relative distance first; a missing IV stays missing.
        spot = rows[0]['underlying_spot_price']
        anchor = min(rows, key=lambda r: (abs(log(r['strike_price']/spot) -
                                                 (.01 if cp == 'CE' else -.01)), r['strike_price']))
        out[cp+'_wing_strike'] = anchor['strike_price']
        out[cp+'_wing_iv_pct'] = em.iv_observation(
            ((anchor.get(field) or {}).get('option_greeks') or {}).get('iv'), decimal=False)[0]
    out['pcr'] = out['PE_oi']/out['CE_oi'] if out['CE_oi'] and out['PE_oi'] is not None else None
    return out


def last_flow(rows, cutoff, endpoint, segment):
    c = em.latest(rows, endpoint)
    if not c:
        return None
    series = c['body'].get('data', {}).get(segment, [])
    data = [r for r in series if type(r.get('time_stamp')) is int and r['time_stamp'] <= cutoff]
    if data:
        x = max(data, key=lambda r:r['time_stamp'])
        return dict(scope=segment, source=em.evidence(c), as_of_ms=x['time_stamp'],
                    age_ms=cutoff-x['time_stamp'], data=x)


def weighted_breadth(rows, cutoff, weights, today):
    date = market.ms_to_ist(cutoff).date()
    from bnf_weight_freshness_v1 import month_current
    valid = [w for w in weights if w['status'] == 'VALIDATED' and month_current(w['as_of_date'], date)
             and market.parse_db_ts_ms(w['first_seen_at']) <= cutoff]
    if not valid or not today:
        return None
    w = max(valid, key=lambda x:(x['as_of_date'],x['first_seen_at']))
    c = next(r for r in rows if r['capture_id'] == today['source'])
    quotes = {r['instrument_token']:r for r in c['body']['data'].values()}
    ws = w['weights']
    master = em.latest([r for r in rows if market.ms_to_ist(r['receipt_ms']).date()==date],
                       '/instrument-master')
    roster = {m.get('instrument_key') for m in master['body'].get('members',[])} if master else set()
    if (set(ws) != roster or any(float(v)<=0 for v in ws.values()) or len(ws) != w['expected_count'] or not 99 <= sum(map(float,ws.values())) <= 101
            or any(k not in quotes or not em.timed_price(quotes[k], c, cutoff, date)
                   or not em.finite(quotes[k].get('net_change')) for k in ws)):
        return None
    adv = sum(float(v) for k,v in ws.items() if quotes[k]['net_change'] > 0)
    dec = sum(float(v) for k,v in ws.items() if quotes[k]['net_change'] < 0)
    return dict(advancing_weight_pct=adv, declining_weight_pct=dec, observed=len(ws),
                total_weight_pct=sum(map(float,ws.values())), publication_id=w['publication_id'],
                as_of=w['as_of_date'], known=w['first_seen_at'], source=em.evidence(c))


def context(captures, cutoff, expiry, contracts, start, weights=()):
    rows = market.causal(captures, cutoff)
    by_id = {c['capture_id']:c for c in rows}
    day = market.ms_to_ist(cutoff).date()
    history = index_history(rows, cutoff)
    prior = [x for x in history if x['session'] < str(day)]
    for x in prior:
        at=x['evaluated_ms']
        x['dated_breadth']=weighted_breadth(market.causal(rows,at),at,weights,x)
    today = next((x for x in reversed(history) if x['session'] == str(day)), None)
    last_cash_sample = dict(today, age_ms=cutoff-today['receipt']) if today else None
    if today and cutoff-today['receipt'] > em.MAX_AGE_MS:
        today = None
    memories = {}
    chain_history = {}
    for key, strike, cp in contracts:
        m = em.build(rows, key=key, expiry=expiry, strike=strike, side=cp, start=start, cutoff_ms=cutoff)
        memories[key] = m
        for slot in m['sessions']:
            values = slot['values']
            if values and slot['session'] not in chain_history:
                c = by_id[values['chain']['capture_id']]
                master = by_id.get((values.get('option_master') or {}).get('capture_id'))
                chain_history[slot['session']] = chain_totals(c, expiry, master)
    sessions = next(iter(memories.values()))['sessions']
    prev = sessions[-2] if len(sessions)>1 else {}
    prev_values = (prev.get('values') or {}) if prev.get('status') == 'RECEIPT_RESEARCH' else {}
    current = em.context_values(rows,cutoff,day,expiry)
    prior_group = chain_history.get(prev.get('session'),{}) if prev_values else {}
    group = chain_history.get(str(day),{})
    if group and cutoff-group['source']['receipt_ms'] > em.MAX_AGE_MS:
        group = {}
    if (not group.get('known_subset') or not prior_group.get('known_subset')
            or group.get('token_set_sha256') != prior_group.get('token_set_sha256')):
        prior_group = {}
    for cp in ['CE','PE']:
        wall = cp+'_walls'
        if len(group.get(wall, [])) == len(prior_group.get(wall, [])) == 1:
            group[cp+'_wall_move_points'] = group[wall][0]-prior_group[wall][0]
    breadth = weighted_breadth(rows, cutoff, weights, today)
    active = [x['active'] for x in prior[-5:]]
    scale = max(.001, median(map(abs, active))) if active else None
    eligible = len(active) >= 3 and prior[-1]['session'] == str(em.DEFAULT_CALENDAR.prev_session(day))
    drift_prior = tanh(mean(active)/scale) if eligible else None
    ret = vol = None
    oi_mod = 0.
    evidence_used = {'index_sessions':[x['session'] for x in prior[-5:]] if eligible else [],
                     'exact_iv_keys':[], 'wing_iv_sides':[], 'vix':False,
                     'weighted_breadth':False, 'positioning_terms':0}
    if drift_prior is not None and today and current.get('future_mid'):
        direction = [drift_prior, tanh(today['active']/scale), tanh(today['gap']/scale)]
        if breadth:
            evidence_used['weighted_breadth'] = True
            direction.append((breadth['advancing_weight_pct']-breadth['declining_weight_pct'])/breadth['total_weight_pct'])
        ret = mean(direction)
        if prev_values.get('india_vix') and current.get('india_vix'):
            evidence_used['vix'] = True
            vol = tanh(log(current['india_vix']/prev_values['india_vix'])/.05)
        iv_inputs = [] if vol is None else [vol]
        for m in memories.values():
            pair = m['sessions'][-2:]
            if len(pair) == 2 and all(x['status'] == 'RECEIPT_RESEARCH' and
                                      (x['values'] or {}).get('option_master') for x in pair):
                a,b = [x['values'].get('iv_percent') for x in pair]
                if a and b:
                    evidence_used['exact_iv_keys'].append(m['contract']['instrument_key'])
                    iv_inputs.append(tanh((b-a)/2.))
        for cp in ('CE','PE'):
            col = cp+'_wing_iv_pct'
            if group.get(col) and prior_group.get(col):
                evidence_used['wing_iv_sides'].append(cp)
                iv_inputs.append(tanh((group[col]-prior_group[col])/2.))
        if iv_inputs:
            vol = mean(iv_inputs)
        position_terms = []
        if group.get('pcr') and prior_group.get('pcr'):
            position_terms.append(abs(log(group['pcr']/prior_group['pcr'])))
        for cp in ('CE','PE'):
            den = group.get(cp+'_prev_oi')
            if den and group.get(cp+'_change_oi') is not None:
                position_terms.append(abs(group[cp+'_change_oi'])/den)
            if cp+'_wall_move_points' in group:
                position_terms.append(abs(group[cp+'_wall_move_points']) / (today['mark']*scale))
            if cp+'_strength' in group and cp+'_strength' in prior_group:
                position_terms.append(abs(group[cp+'_strength']-prior_group[cp+'_strength']))
        if position_terms and group.get('known_subset') and prior_group:
            evidence_used['positioning_terms'] = len(position_terms)
            oi_mod = mean(min(1.,v) for v in position_terms)
    for m in memories.values():
        m['first_verified_observation'] = next((dict(session=s['session'],chain=s['values']['chain'],
            option_master=s['values']['option_master']) for s in m['sessions'] if s['values'] and
            s['values'].get('option_master')),None)
    return dict(cutoff_ms=cutoff, evidence_used=evidence_used, last_cash_sample=last_cash_sample, prior_index=prior, today=today, contract_memory=memories,
                positioning=chain_history, current_context=current, breadth=breadth,
                basis_points=(current['future_mid']-current['index_spot'] if current.get('future_mid') else None),
                max_pain=market.max_pain_direct(rows,expiry,cutoff), fii=last_flow(rows,cutoff,'/v2/market/fii','NSE_FO|INDEX_OPTIONS'),
                dii=last_flow(rows,cutoff,'/v2/market/dii','NSE_EQ|CASH'),
                signals=dict(prior=drift_prior, direction=ret, iv=vol, positioning=oi_mod))
