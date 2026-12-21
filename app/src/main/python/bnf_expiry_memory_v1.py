"""Read-only BNF memory from archived HTTP responses. Never emits decisions."""
from datetime import date
import math
import re

import bnf_market_state_v1 as market
import paper_broker_snapshot_v1 as broker
from bnf_context_core_v1 import MAX_AGE_MS, MAX_CLOCK_SKEW_MS, clock, mark_at, SpotIndex
from ev_v12_calendar import DEFAULT_CALENDAR

CHAIN = '/v2/option/chain'
QUOTES = '/v3/market-quote/quotes'
VIX = 'NSE_INDEX|India VIX'
# Conservative review screens. Neither is an entry time or an execution rule.
PRIOR_ANCHOR_MAX_MS = 10 * 60_000
MAX_PAIR_LAG_MS = 5_000
# Deltas are in source units. Neither a level nor a change is a recommendation.
FIELDS = ('mid', 'spread', 'oi', 'iv_percent', 'delta', 'gamma', 'vega', 'theta',
          'strike_pcr', 'chain_spot', 'index_spot', 'india_vix', 'future_mid',
          'sample_advances', 'sample_declines')


def finite(x):
    return type(x) in (int, float) and math.isfinite(x)


def valid(x, *, positive=False):
    if finite(x) and (x > 0 if positive else x >= 0):
        return x


def evidence(c):
    return dict(capture_id=c['capture_id'], sha256=c['sha256'], receipt_ms=c['receipt_ms'],
                request_ms=c['request_started_ms'])


def iv_observation(raw, *, decimal):
    """Preserve positive coverage counts independently of the research screen."""
    if valid(raw, positive=True) is None:
        return None, 'IV_UNAVAILABLE'
    pct = raw * 100 if decimal else raw
    if not 1 <= pct <= 300:
        return None, 'IV_UNIT_SUSPECT'
    return pct, 'IV_IN_RANGE'


def latest(rows, endpoint):
    items = [c for c in rows if c['endpoint'] == endpoint]
    if not items:
        return None
    last = max(items, key=lambda c: c['receipt_ms'])
    if sum(c['receipt_ms'] == last['receipt_ms'] for c in items) != 1:
        raise ValueError('ambiguous simultaneous ' + endpoint)
    return last


def chain_values(c, key, expiry, strike, side):
    body = c['body']
    if body.get('status') != 'success' or not isinstance(body.get('data'), list):
        return None
    hits = []
    for row in body['data']:
        for field, cp in [('call_options', 'CE'), ('put_options', 'PE')]:
            opt = row.get(field) or {}
            match = (row.get('underlying_key') == market.INDEX_KEY and row.get('expiry') == expiry
                     and row.get('strike_price') == strike and cp == side)
            if opt.get('instrument_key') == key:
                if not match:
                    raise ValueError('token reused under a different contract')
                hits.append((row, opt))
            elif match and opt.get('instrument_key'):
                raise ValueError('contract token mismatch')
    if len(hits) > 1:
        raise ValueError('ambiguous contract')
    if not hits:
        return None
    row, opt = hits[0]
    book, g = opt.get('market_data') or {}, opt.get('option_greeks') or {}
    bid, ask = [valid(book.get(k), positive=True) for k in ('bid_price', 'ask_price')]
    two_sided = bid and ask and bid < ask
    iv, iv_status = iv_observation(g.get('iv'), decimal=False)
    book_state = 'TWO_SIDED' if two_sided else 'CROSSED_OR_LOCKED' if bid and ask else 'MISSING_SIDE'
    out = dict(chain=evidence(c), chain_spot=valid(row.get('underlying_spot_price'), positive=True),
               strike_pcr=valid(row.get('pcr')), bid=bid, ask=ask, oi=valid(book.get('oi')),
               mid=(bid+ask)/2 if two_sided else None, spread=ask-bid if two_sided else None,
               book_state=book_state, iv_percent=iv, iv_status=iv_status,
               iv_raw=valid(g.get('iv')))
    # Upstox sometimes sends an all-zero Greek block. Preserve missingness.
    for name in ('delta', 'gamma', 'vega', 'theta'):
        v = g.get(name)
        ok = iv is not None and finite(v)
        if name == 'delta' and ok:
            ok = (0 <= v <= 1) if side == 'CE' else (-1 <= v <= 0)
        if name in ('gamma', 'vega') and ok:
            ok = v >= 0
        out[name] = v if ok else None
    return out


def timed_price(row, c, t, day):
    gen = broker.parse_generation_ts(row.get('timestamp'))
    raw = row.get('last_trade_time')
    if gen is None or not str(raw).isdigit():
        return None
    stamp, last = market.ist_to_ms(gen), int(raw)
    if (clock(day, 9, 15) <= last <= stamp <= t and t-last <= MAX_AGE_MS
            and c['request_started_ms']-MAX_CLOCK_SKEW_MS <= stamp <= c['receipt_ms']+MAX_CLOCK_SKEW_MS):
        return valid(row.get('last_price'), positive=True)


def context_values(rows, t, day, expiry):
    """Use one independently timed V3 response. No forward inferred from LTP."""
    out = {}
    # Bind the context body and its metadata to exactly the same dated receipt.
    rows = [c for c in rows if c['receipt_ms'] <= t and market.ms_to_ist(c['receipt_ms']).date() == day]
    ix = SpotIndex(rows)
    try:
        spot, _ = mark_at(ix, t, day)
    except market.StateRefused as exc:
        return dict(context_reason=str(exc))
    c = ix.rows[-1]
    values = list(c['body']['data'].values())
    out.update(index_spot=spot['spot'], context=evidence(c), index_times=spot['times'])
    vix = [r for r in values if r.get('instrument_token') == VIX]
    if len(vix) == 1:
        out['india_vix'] = timed_price(vix[0], c, t, day)
    # Descriptive *sample* only. Never infer index weights or fill missing stocks.
    stocks = [r for r in values if str(r.get('instrument_token')).startswith('NSE_EQ|')]
    tokens = sorted(r['instrument_token'] for r in stocks)
    master = latest(rows, '/instrument-master')
    if master and master['body'].get('day', day.isoformat()) != day.isoformat():
        master = None
    members = (master['body'].get('members') or []) if master else []
    if (stocks and len(tokens) == len(set(tokens)) and len(tokens) == len(members)
            and set(tokens) == {m.get('instrument_key') for m in members}
            and all(timed_price(r, c, t, day) and finite(r.get('net_change')) for r in stocks)):
        out.update(sample_tokens=tokens, sample_advances=sum(r['net_change'] > 0 for r in stocks),
                   sample_declines=sum(r['net_change'] < 0 for r in stocks), sample_master=evidence(master))
    if master:
        try:
            f = market.futures_identity(market.futures_master_rows([master], t), expiry, t)
            keys = [r for r in values if r.get('instrument_token') == f['instrument_key']]
            if len(keys) != 1 or not timed_price(keys[0], c, t, day):
                return out
            q = market.futures_quote([c], f, t)
            out.update(future_mid=q['forward'], future_key=f['instrument_key'],
                       future_master=evidence(master))
        except market.StateRefused:
            pass
    return out


def difference(a, b):
    def comparable(k):
        if not (a and b and finite(a.get(k)) and finite(b.get(k))):
            return False
        if k.startswith('sample_'):
            return a['sample_tokens'] == b['sample_tokens']
        if k == 'future_mid':
            return a['future_key'] == b['future_key']
        return True
    return {k: round(b[k]-a[k], 8) if comparable(k) else None for k in FIELDS}


def build(captures, *, key, expiry, strike, side, start, cutoff_ms, calendar=DEFAULT_CALENDAR):
    """One latest supplied chain per cash session, plus explicit missing sessions.

    Load verified files with replay_inputs.load_captures. A report date or an
    assumed listing date never proves an observation existed at the cutoff.
    """
    if (type(cutoff_ms) is not int or not re.fullmatch(r'NSE_FO\|[0-9]+', key)
            or not valid(strike, positive=True) or side not in ('CE', 'PE')):
        raise ValueError('invalid contract or cutoff')
    day = market.ms_to_ist(cutoff_ms).date()
    first, end = date.fromisoformat(start), date.fromisoformat(expiry)
    if not (first <= day <= end and calendar.is_session(day) and calendar.is_session(end)):
        raise ValueError('outside contract / session window')
    limit = min(clock(day, 15, 30), cutoff_ms)
    rows = [c for c in captures if c['receipt_ms'] <= limit and c['endpoint'] in
            (CHAIN, QUOTES, '/instrument-master', '/v2/option/contract')]
    for c in rows:
        if (not c.get('capture_id') or not re.fullmatch('[a-f0-9]{64}', c.get('sha256') or '')
                or not 0 < c['request_started_ms'] <= c['receipt_ms']):
            raise ValueError('invalid capture metadata')
    sessions = []
    for d in calendar.sessions(first, day):
        op, cl = clock(d, 9, 15), min(clock(d, 15, 30), limit)
        chain = latest([c for c in rows if c.get('contract_expiry') == expiry
                        and op <= c['request_started_ms'] <= c['receipt_ms'] <= cl], CHAIN)
        slot = dict(session=d.isoformat(), values=None, status='NO_CHAIN')
        sessions.append(slot)
        if not chain:
            continue
        at = chain['receipt_ms']
        master = latest([c for c in rows if c['receipt_ms'] <= at], '/v2/option/contract')
        mark = chain_values(chain, key, expiry, strike, side)
        if not mark:
            slot.update(status='NO_EXACT_CONTRACT', chain=evidence(chain))
            if master and market.ms_to_ist(master['receipt_ms']).date() == d:
                data = master['body'].get('data')
                if (master['body'].get('status') == 'success' and isinstance(data, list)
                        and any(r.get('underlying_key') == market.INDEX_KEY and
                                r.get('expiry') == expiry for r in data)):
                    if not any(r.get('instrument_key') == key or (
                            r.get('underlying_key') == market.INDEX_KEY and
                            r.get('expiry') == expiry and r.get('strike_price') == strike and
                            r.get('instrument_type') == side) for r in data):
                        slot.update(status='ABSENT_FROM_SAMPLED_MASTER_AND_CHAIN',
                                    option_master=evidence(master))
            continue
        stale_master = master and market.ms_to_ist(master['receipt_ms']).date() != d
        if master and (master['body'].get('status') != 'success'
                       or not isinstance(master['body'].get('data'), list)
                       or any(not isinstance(r, dict) or not r.get('instrument_key')
                              for r in master['body']['data'])):
            raise ValueError('invalid option master')
        if stale_master:
            mark['prior_master_receipt_ms'] = master['receipt_ms']
        elif master:
            data = master['body'].get('data')
            if sum(r.get('instrument_key') == key for r in data) != 1:
                raise ValueError('invalid or ambiguous option master')
            info = market.option_master([master], at).get(key)
            if not info or (info['expiry'], info['strike'], info['option_type']) != (expiry, strike, side):
                raise ValueError('master disagrees with chain')
            mark.update(option_master=evidence(master))
        # V3 may arrive later than V2. Label that distinct clock and never
        # exceed the actual as-of time, even by the allowed skew tolerance.
        context_at = min(cl, at+MAX_AGE_MS)
        available = [c for c in rows if c['receipt_ms'] <= context_at]
        if d < day:
            # Evaluate historical context at the completed batch, rather than
            # artificially ageing the trades by the full permitted window.
            ix = SpotIndex(available)
            if ix.receipts:
                context_at = min(context_at, max(at, ix.receipts[-1]+MAX_CLOCK_SKEW_MS))
        mark.update(context_values([c for c in available if c['receipt_ms'] <= context_at],
                                   context_at, d, expiry))
        mark['context_cutoff_ms'] = context_at
        if mark.get('context'):
            lag = mark['context']['receipt_ms'] - at
            mark['context_minus_chain_ms'] = lag
            mark['clock_status'] = 'ASYNC_CLOCKS' if abs(lag) > MAX_PAIR_LAG_MS else 'WITHIN_LAG_SCREEN'
        age = cl-at
        stale = d == day and (age > MAX_AGE_MS or cutoff_ms > cl)
        status = 'RECEIPT_RESEARCH'
        if stale:
            status = 'HISTORICAL_ONLY'
        elif d < day and age > PRIOR_ANCHOR_MAX_MS:
            status = 'EARLY_SESSION_ONLY'
        elif stale_master:
            status = 'PRIOR_DAY_MASTER_ONLY'
        slot.update(status=status, values=mark, age_at_session_cutoff_ms=age)

    def sampled(slot):
        return slot['values'] if slot['status'] == 'RECEIPT_RESEARCH' else None

    current = sampled(sessions[-1])
    prev = sampled(sessions[-2]) if len(sessions) > 1 else None
    return dict(scope='OFFLINE_BNF_MEMORY_V2', execution_evidence=False, live_authority=False,
                max_pair_lag_ms=MAX_PAIR_LAG_MS, prior_anchor_max_ms=PRIOR_ANCHOR_MAX_MS,
                observation='LATEST_SUPPLIED_CASH_CHAIN_HTTP_RECEIPT', cutoff_ms=cutoff_ms,
                contract=dict(instrument_key=key, expiry=expiry, strike=strike, side=side),
                history_start=start, calendar=calendar.version, sessions=sessions,
                sessions_observed=sum(s['values'] is not None for s in sessions),
                change_from_previous_session=difference(prev, current),
                change_from_window_start=difference(sampled(sessions[0]) if len(sessions)>1 else None, current))


def point_status(report):
    """Describe why a joint observation is withheld, including older report inputs."""
    slots = report['sessions']
    if len(slots) < 2:
        return 'NO_PRIOR_SESSION'
    for slot in slots[-2:]:
        if slot['status'] != 'RECEIPT_RESEARCH':
            return slot['status']
        x = slot['values']
        if not x or not all(x.get(k) for k in ('option_master', 'chain', 'context', 'future_master')):
            return 'INCOMPLETE_SOURCES'
        for k in ('option_master', 'chain', 'context', 'future_master'):
            at = x[k]['receipt_ms']
            if at > report['cutoff_ms'] or market.ms_to_ist(at).date().isoformat() != slot['session']:
                return 'WRONG_RECEIPT_CLOCK'
        if abs(x['context']['receipt_ms'] - x['chain']['receipt_ms']) > MAX_PAIR_LAG_MS:
            return 'ASYNC_CLOCKS'
        if iv_observation(x.get('iv_percent'), decimal=False)[0] is None:
            return x.get('iv_status', 'IV_UNAVAILABLE')
        if not valid(x.get('oi'), positive=True) or not valid(x.get('future_mid'), positive=True):
            return 'FUTURE_OR_OI_UNAVAILABLE'
        if x.get('mid') is None or not x.get('future_key'):
            return 'BOOK_OR_IDENTITY_UNAVAILABLE'
    if slots[-2]['age_at_session_cutoff_ms'] > PRIOR_ANCHOR_MAX_MS:
        return 'EARLY_SESSION_ONLY'
    if slots[-2]['values']['future_key'] != slots[-1]['values']['future_key']:
        return 'FUTURE_IDENTITY_CHANGED'
    return 'POINT_AVAILABLE'


def research_point(report):
    """Optional context_weights input. Exploratory only, outside V1 and V2."""
    if point_status(report) != 'POINT_AVAILABLE':
        return None
    a, b = (s['values'] for s in report['sessions'][-2:])
    required = ('option_master', 'chain', 'context', 'future_master')
    return dict(instrument_key=report['contract']['instrument_key'], cutoff_ms=report['cutoff_ms'],
                source_receipts_ms=[x[k]['receipt_ms'] for x in (a, b) for k in required],
                features=[math.log(b['future_mid']/a['future_mid']),
                          b['iv_percent']-a['iv_percent'], math.log(b['oi']/a['oi'])])
