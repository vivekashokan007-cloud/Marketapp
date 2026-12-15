"""Causal cash-clock context for exact-expiry option research, not live authority.

The 60-minute active-market span can cross a closure. The broker-derived gap
is separate from active returns; it is never an official previous daily close.
Only immutable raw captures verified by replay_inputs.load_captures are inputs.
"""
from bisect import bisect_right
from datetime import datetime, time, timedelta
import math

import bnf_market_state_v1 as market
from ev_v12_calendar import CalendarUnavailable, DEFAULT_CALENDAR
from direction_surface import SpotIndex

VERSION = 'BNF_CONTINUOUS_DIRECTION_SURFACE_RESEARCH_V2'
SCOPE = 'OFFLINE_CONTINUOUS_DIRECTION_SURFACE_V2_NOT_LIVE'
LOOKBACK_MS = 3600_000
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


def context(captures, cutoff, calendar=DEFAULT_CALENDAR):
    """As-of context. Missing evidence returns None, never a zero or trade WAIT.

    At exactly one active hour the anchor is today's reported open. After cash
    close explicitly freeze the last causal cash-close context, without calling
    that mark a fresh executable option quote.
    """
    ix = captures if isinstance(captures, SpotIndex) else SpotIndex(captures)
    try:
        day = market.ms_to_ist(cutoff).date()
        if not calendar.is_session(day):
            return None
        op, cl = clock(day, 9, 15), clock(day, 15, 30)
        if cutoff < op:
            return None
        effective = min(cutoff, cl)
        now, raw = mark_at(ix, effective, day)
        elapsed = effective-op
        fields = opening_fields(raw, now['spot'], day)
        boundary = elapsed < LOOKBACK_MS
        late = cutoff >= cl
        gap = None
        prior = None
        close_proxy = None
        if boundary:
            prev = calendar.prev_session(day)
            previous_close = clock(prev, 15, 30)
            start = previous_close-(LOOKBACK_MS-elapsed)
            old, _ = mark_at(ix, start, prev)
            if not fields or fields['broker_reference'] is None:
                return None
            ref, opening = fields['broker_reference'], fields['opening']
            prior = math.log(ref/old['spot'])
            gap = math.log(opening/ref)
            today = math.log(now['spot']/opening)
            # Compare independent near-close *proxy* for audit only. A proxy
            # is not the exact daily historical candle; absent is not zero.
            try:
                close_proxy, _ = mark_at(ix, previous_close, prev)
            except market.StateRefused:
                pass
            anchor = old
            anchor_kind = 'PRIOR_SESSION_ACTIVE_MARK'
            regime = 'CLOSURE_CROSSING'
        else:
            start = effective-LOOKBACK_MS
            if start == op:
                if not fields:
                    return None
                anchor = dict(spot=fields['opening'], capture_id=now['capture_id'],
                              raw_sha256=now['raw_sha256'], times=now['times'])
                anchor_kind = 'BROKER_REPORTED_OPEN_AVAILABLE_AT_CUTOFF'
            else:
                anchor, _ = mark_at(ix, start, day)
                if anchor['capture_id']==now['capture_id']:
                    return None
                anchor_kind = 'SAME_SESSION_ACTIVE_MARK'
            today = math.log(now['spot']/anchor['spot'])
            regime = 'POST_CASH_CLOSE_FROZEN' if late else 'IN_SESSION'
        active = today + (prior if prior is not None else 0.)
        total = active + (gap if gap is not None else 0.)
        return dict(version=VERSION, cutoff_ms=cutoff, effective_cash_cutoff_ms=effective,
                    cash_context_age_ms=cutoff-effective, previous_ms=start,
                    regime=regime, direction=sign(total), active_direction=sign(active),
                    gap_direction=sign(gap) if gap is not None else None,
                    total_log_return=total, active_log_return=active,
                    previous_session_active_log_return=prior, overnight_gap_log_return=gap,
                    current_session_active_log_return=today, opening_evidence=fields,
                    prior_close_proxy=close_proxy,
                    proxy_minus_broker_reference=(close_proxy['spot']-fields['broker_reference']
                                                    if close_proxy else None),
                    anchor_kind=anchor_kind, previous=anchor,current=now)
    except (market.StateRefused, CalendarUnavailable, OverflowError, ValueError):
        return None


def matches(h, c):
    """Freeze regime and signs; gap never substitutes for prior active movement."""
    return (h.get('version')==c.get('version')==VERSION
            and h['regime']==c['regime'] and h['direction']==c['direction']
            and h['active_direction']==c['active_direction']
            and h['gap_direction']==c['gap_direction'])
