"""Offline BNF opening gap from an immutable, hash-verified Upstox V2 quote.

The inferred reference uses last_price - net_change. It is a broker-derived
reference, not an independently verified official close or a live model input.
"""
import datetime as dt
import math

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
INDEX = 'NSE_INDEX|Nifty Bank'


def _num(value):
    return type(value) in (int, float) and math.isfinite(value)


def derive(record, *, receipt_ms, decision_ms, expected_session, hash_verified, max_age_ms=90_000):
    if hash_verified is not True:
        return {'status': 'MISSING', 'reason': 'CAPTURE_HASH_UNVERIFIED'}
    if (type(receipt_ms) is not int or type(decision_ms) is not int or type(max_age_ms) is not int
            or max_age_ms < 0 or receipt_ms > decision_ms or decision_ms - receipt_ms > max_age_ms):
        return {'status': 'MISSING', 'reason': 'RECEIPT_NOT_CAUSAL'}
    if not isinstance(record, dict) or record.get('instrument_token') != INDEX:
        return {'status': 'MISSING', 'reason': 'INDEX_IDENTITY_MISMATCH'}
    try:
        feed = dt.datetime.fromisoformat(record['timestamp'].replace('Z', '+00:00'))
        if feed.tzinfo is None:
            raise ValueError('naive time')
        feed_ms = round(feed.timestamp() * 1000)
        day = dt.date.fromisoformat(expected_session)
    except (KeyError, TypeError, ValueError, OverflowError):
        return {'status': 'MISSING', 'reason': 'FEED_TIMESTAMP_INVALID'}
    if feed.astimezone(IST).date() != day or feed_ms > decision_ms or decision_ms - feed_ms > max_age_ms:
        return {'status': 'MISSING', 'reason': 'FEED_NOT_CAUSAL_OR_WRONG_SESSION'}
    ohlc = record.get('ohlc')
    if not isinstance(ohlc, dict):
        return {'status': 'MISSING', 'reason': 'OPEN_MISSING'}
    opening, last, change = ohlc.get('open'), record.get('last_price'), record.get('net_change')
    if not all(_num(x) for x in (opening, last, change)) or opening <= 0 or last <= 0:
        return {'status': 'MISSING', 'reason': 'PRICE_OR_CHANGE_INVALID'}
    reference = last - change
    if not math.isfinite(reference) or reference <= 0:
        return {'status': 'MISSING', 'reason': 'REFERENCE_INVALID'}
    difference = opening - reference
    return {'status': 'AVAILABLE', 'reference_type': 'V2_LAST_MINUS_NET_CHANGE',
            'opening': opening, 'reference': reference, 'gap_points': difference,
            'gap_pct': difference / reference * 100, 'feed_ms': feed_ms,
            'receipt_ms': receipt_ms, 'decision_ms': decision_ms,
            'feed_minus_receipt_ms': feed_ms - receipt_ms,
            'qualification': 'broker-derived prior close; independent exchange verification pending'}
