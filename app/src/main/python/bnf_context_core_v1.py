"""Shared causal index observation helpers for the review and native candidate."""
from bisect import bisect_right, bisect_left
from datetime import datetime, time
import math
import bnf_market_state_v1 as market

class SpotIndex:
    """Index the authenticated raw index captures once for all horizons/draws."""
    def __init__(self,captures):
        self.rows=sorted((c for c in captures if c.get('endpoint')=='/v3/market-quote/quotes'
                          and any(isinstance(v,dict) and v.get('instrument_token')==market.INDEX_KEY
                                  for v in ((c.get('body') or {}).get('data') or {}).values())),
                         key=lambda c:c['receipt_ms'])
        self.receipts=[c['receipt_ms'] for c in self.rows]

    def at(self,t):
        i=bisect_right(self.receipts,t)
        if not i:
            raise market.StateRefused('NO_CAUSAL_SPOT')
        start=bisect_left(self.receipts,self.receipts[i-1])
        if i-start!=1:
            raise market.StateRefused('AMBIGUOUS_SIMULTANEOUS_SPOT_CAPTURES')
        c=self.rows[i-1]
        mark=market.spot([c],t)
        if (not isinstance(c.get('sha256'),str) or len(c['sha256'])!=64
                or c['request_started_ms']>c['receipt_ms']):
            raise market.StateRefused('SPOT_CAPTURE_PROVENANCE_MISSING')
        return dict(mark,raw_sha256=c['sha256'],request_started_ms=c['request_started_ms'])


MAX_AGE_MS = 90_000
# Same source-clock discrepancy tolerance as native broker snapshots, but
# NEITHER recorded timestamp may be after the decision or historical anchor.
MAX_CLOCK_SKEW_MS = 5_000


def clock(day, hour, minute):
    return market.ist_to_ms(datetime.combine(day, time(hour, minute), market.IST))


def number(x):
    return type(x) in (int, float) and math.isfinite(x)


def sign(x):
    return (x > 0) - (x < 0)


def mark_at(index, t, day):
    """Latest causal, exact-token fresh mark within the named cash session."""
    mark = index.at(t)
    c = index.rows[bisect_right(index.receipts, t)-1]
    rows = [v for v in c['body']['data'].values()
            if isinstance(v, dict) and v.get('instrument_token') == market.INDEX_KEY]
    if len(rows) != 1 or c['body'].get('status') != 'success':
        raise market.StateRefused('AMBIGUOUS_OR_UNSUCCESSFUL_INDEX_RESPONSE')
    ts, receipt = mark['times']['feed_server_ts_ms'], mark['times']['http_receipt_ms']
    op, cl = clock(day, 9, 15), clock(day, 15, 30)
    if not (op <= ts <= min(t, cl) and op <= receipt <= min(t, cl)
            and 0 <= t-ts <= MAX_AGE_MS and 0 <= t-receipt <= MAX_AGE_MS
            and c['request_started_ms']-MAX_CLOCK_SKEW_MS <= ts <= receipt+MAX_CLOCK_SKEW_MS
            and all(ch in '0123456789abcdef' for ch in mark['raw_sha256'])):
        raise market.StateRefused('CONTINUOUS_INDEX_CLOCK_OR_PROVENANCE_INVALID')
    # A refreshed transport timestamp must not silently turn an older-session
    # index print into today's fresh mark. This field is required in V2.
    ltt = mark['times']['last_trade_ts_ms']
    if type(ltt) is not int or not op <= ltt <= ts or ts-ltt > MAX_AGE_MS:
        raise market.StateRefused('INDEX_PRINT_CLOCK_INVALID')
    return dict(mark, feed_minus_receipt_ms=ts-receipt), rows[0]


def opening_fields(row, spot, day):
    ohlc = row.get('ohlc')
    opening = ohlc.get('open') if isinstance(ohlc, dict) else None
    change = row.get('net_change')
    bar_date = ohlc.get('ts') if isinstance(ohlc, dict) else None
    # V3 OHLC day timestamp when present is additional identity evidence.
    if bar_date is not None and (type(bar_date) is not int or
            market.ms_to_ist(bar_date).date()!=day):
        return None
    if not number(opening) or opening <= 0:
        return None
    ref = spot-change if number(change) else None
    return dict(opening=opening, broker_reference=ref if number(ref) and ref>0 else None,
                source='V3_INDEX_OHLC_OPEN_AND_LAST_MINUS_NET_CHANGE',
                reference_qualification='BROKER_DERIVED_NOT_OFFICIAL_DAILY_CLOSE')
