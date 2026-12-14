"""Paper research only. Each sample uses the V3 receipts already in the current cycle."""
import bisect
import math
from datetime import date
from functools import lru_cache

import bnf_market_state_v1 as market
import ev_v12_fees as fees
from ev_v12_calendar import DEFAULT_CALENDAR

EXPIRY = '2026-12-29'
SIDES = ('CE', 'PE')
FIRST = date(2026, 12, 15)
LAST = DEFAULT_CALENDAR.next_session(FIRST, 4)
AGE = 90_000
HOUR = 3_600_000


def slot(now):
    local = market.ms_to_ist(now)
    day = local.date()
    if not FIRST <= day <= LAST or not DEFAULT_CALENDAR.is_session(day):
        return None
    minute = local.hour * 60 + local.minute
    for start in (555, *range(590, 831, 60), *range(605, 906, 60)):
        delta = (minute-start)*60_000 + local.second*1000 + local.microsecond//1000
        if 0 <= delta <= AGE:
            return start
    return None


@lru_cache(maxsize=1)
def model():
    from bnf_bounce_fit_v1 import FIT
    return FIT


def predict(forward, since_open, recent_move, breadth):
    fit = model()
    point = (10000*since_open/forward, 10000*recent_move/forward, breadth)
    rank = [(bisect.bisect_left(a,v)+bisect.bisect_right(a,v))/(2*len(a)) for a,v in zip(fit['axes'],point)]
    result = {}
    for arm in ('E0','E1'):
        total = ce = pe = 0.
        for ranks, w, call, put in fit['coefficients']:
            similarity = 1 if arm == 'E0' else math.exp(-sum(abs(x-y) for x,y in zip(rank,ranks)))
            total += w * similarity
            ce += call * similarity
            pe += put * similarity
        ce, pe = ce/total, pe/total
        action = 'WAIT' if max(ce,pe)<=0 or ce==pe else ('CE' if ce>pe else 'PE')
        result[arm] = dict(CE=ce, PE=pe, action=action)
    return dict(result, training_sha256=fit['training_sha256'])


def book(caps, key, now, units=None):
    q = market.exec_quote(caps, key, now, units=units)
    times = q['times']
    if any(not 0 <= now-times[name] <= AGE for name in ('http_receipt_ms','feed_server_ts_ms')):
        raise market.StateRefused('STALE_OR_FUTURE_BOOK')
    return {k:q[k] for k in ('capture_id','bid','ask','bid_qty','ask_qty','mid','instrument_key')} | {
        'receipt_ms':times['http_receipt_ms'],'feed_ms':times['feed_server_ts_ms']}


def context(caps, now, start):
    refs = market.causal(caps, now, '/instrument-master')
    if not refs:
        raise market.StateRefused('NO_DATED_MASTER')
    ref = max(refs, key=lambda c:c['receipt_ms'])
    if ref['body'].get('day') != market.ms_to_ist(now).date().isoformat():
        raise market.StateRefused('NO_DATED_MASTER')
    future = market.futures_identity(market.futures_master_rows([ref],now), EXPIRY, now)
    f = book(caps, future['instrument_key'], now)
    result = dict(slot=start, at=now, master=ref['capture_id'], future=f)
    if start==555:
        return result
    members = [r['instrument_key'] for r in ref['body']['members']]
    if len(set(members)) != 14 or len(members)!=14 or any(not k.startswith('NSE_EQ|') for k in members):
        raise market.StateRefused('INCOMPLETE_BREADTH_UNIVERSE')
    result['members'] = {k:book(caps,k,now) for k in members}
    return result


def pair(caps, now, forward):
    master = market.option_master(caps,now)
    strikes = {}
    for k,ident in master.items():
        if ident['expiry']==EXPIRY:
            strikes.setdefault(ident['strike'],{})[ident['option_type']] = ident
    common = [strike for strike, legs in strikes.items() if set(legs)==set(SIDES)]
    if not common:
        raise market.StateRefused('NO_ATM_PAIR')
    strike = min(common,key=lambda k:(abs(k-forward),k))
    result = {}
    for side,ident in strikes[strike].items():
        units = market.lot_units(ident,market.ms_to_ist(now).date().isoformat())['lot_size']
        result[side] = dict(book(caps,ident['instrument_key'],now,units),units=units,strike=strike,
                            expiry=EXPIRY,master=ident['identity_capture_id'])
    return result


def resolved_entries(sample):
    marks = sample.get('marks') or {}
    resolved = {m['entry_ms'] for m in sample.get('missing_marks', ())}
    if all('net' in marks.get('legs', {}).get(side, {}) for side in SIDES):
        resolved.add(marks['entry_ms'])
    return resolved


def sample(caps, records, now, start, *, resolved=()):
    day = market.ms_to_ist(now).date().isoformat()
    previous = {}
    finished = set(resolved)
    for record in records:
        observation = record.get('forward_study') or {}
        finished.update(resolved_entries(observation))
        if observation.get('context') is not None:
            previous.setdefault(observation['slot'], observation)
    row = dict(slot=start, at=now)
    # Mark independently of the next scheduled prediction. A valid close book
    # must itself be from at or after the original one-hour target.
    for original in sorted(previous.values(), key=lambda observation: observation['at']):
        entry_ms = original['at']
        target_ms = entry_ms + HOUR
        if entry_ms in finished or not original.get('prediction') or now < target_ms:
            continue
        if now > target_ms + AGE:
            row.setdefault('missing_marks', []).append(
                dict(entry_ms=entry_ms, target_ms=target_ms, reason='NO_VALID_BOOK_WITHIN_TARGET_WINDOW'))
            continue
        marks = {}
        for side, leg in original['pair'].items():
            try:
                bid = book(caps, leg['instrument_key'], now)
                if min(bid['feed_ms'], bid['receipt_ms']) < target_ms:
                    raise market.StateRefused('EXIT_BOOK_BEFORE_TARGET')
                units = leg['units']
                if bid['bid_qty'] < units:
                    raise market.StateRefused('EXIT_DEPTH_INSUFFICIENT')
                cost = fees.one_side_fee(0, leg['ask'], 1, units, day) + fees.one_side_fee(bid['bid'], 0, 1, units, day)
                marks[side] = dict(bid, net=(bid['bid'] - leg['ask']) * units - cost)
            except market.StateRefused as error:
                marks[side] = dict(reason=str(error))
        row['marks'] = dict(entry_ms=entry_ms, target_ms=target_ms, elapsed_ms=now - entry_ms, legs=marks)
    if start in (None, 905) or start in previous:
        return row if 'marks' in row or 'missing_marks' in row else None
    try:
        c = context(caps,now,start)
        if start%60!=5:
            return dict(row, context=c)
        prior, opening = previous.get(start-15,{}).get('context'), previous.get(555,{}).get('context')
        if not prior or not opening:
            raise market.StateRefused('MISSING_OPEN_OR_PRIOR')
        f = c['future']
        if any(x['future']['instrument_key']!=f['instrument_key'] for x in (prior,opening)):
            raise market.StateRefused('FUTURES_CONTRACT_CHANGED')
        if set(c['members'])!=set(prior['members']):
            raise market.StateRefused('BREADTH_MEMBERS_CHANGED')
        if abs(now-prior['at']-900000)>AGE:
            raise market.StateRefused('PRIOR_WINDOW_MISMATCH')
        changes = [q['mid']-prior['members'][k]['mid'] for k,q in c['members'].items()]
        breadth = (sum(v>0 for v in changes)-sum(v<0 for v in changes))/len(changes)
        legs = pair(caps,now,f['mid'])
        row.update(context=c,pair=legs,opening_ms=opening['at'],prior_ms=prior['at'],
                   prediction=predict(f['mid'],f['mid']-opening['future']['mid'],f['mid']-prior['future']['mid'],breadth))
    except (ValueError,KeyError,TypeError,market.StateRefused) as e:
        row['reason'] = str(e)[:120]
    return row
