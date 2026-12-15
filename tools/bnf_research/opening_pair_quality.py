"""Offline quality screen for proposed exact-contract opening observation pairs.

Input is a reconstructed record, not a raw market feed. A PASS is a screen,
not proof of a fill or permission to train a live model. Times are epoch ms.
"""
import math


def _integer(value):
    return type(value) is int and value >= 0


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def screen_pair(row, *, horizon_ms=3_600_000, tolerance_ms=90_000, max_quote_age_ms=90_000):
    if any(not _integer(x) for x in (horizon_ms, tolerance_ms, max_quote_age_ms)) or horizon_ms == 0:
        raise ValueError('invalid timing configuration')
    reasons = []
    if not isinstance(row, dict):
        raise ValueError('record must be a mapping')
    start, end = row.get('start'), row.get('end')
    if not isinstance(start, dict) or not isinstance(end, dict):
        return {'tier': 'excluded', 'reasons': ['missing_book']}
    keys = ('expiry', 'instrument_key', 'side', 'strike')
    if any(start.get(k) is None or start.get(k) == '' or start.get(k) != end.get(k) for k in keys):
        reasons.append('contract_identity_missing_or_changed')
    if row.get('contract_provenance_verified') is not True:
        reasons.append('contract_provenance_unverified')
    cutoff = row.get('decision_ms')
    if not _integer(cutoff):
        reasons.append('decision_clock_missing')
    for name, book in (('start', start), ('end', end)):
        feed, receipt = book.get('feed_ms'), book.get('receipt_ms')
        if not _integer(feed) or not _integer(receipt):
            reasons.append(name + '_clock_missing')
        elif feed > receipt or receipt - feed > max_quote_age_ms:
            reasons.append(name + '_quote_not_fresh')
        bid, ask = book.get('bid'), book.get('ask')
        if not _number(bid) or not _number(ask) or bid <= 0 or ask <= bid:
            reasons.append(name + '_book_invalid')
    sf, sr = start.get('feed_ms'), start.get('receipt_ms')
    ef, er = end.get('feed_ms'), end.get('receipt_ms')
    if all(_integer(x) for x in (cutoff, sf, sr)) and (sf > cutoff or sr > cutoff):
        reasons.append('start_not_available_at_decision')
    if all(_integer(x) for x in (cutoff, ef, er)):
        target = cutoff + horizon_ms
        if not (target <= ef <= target + tolerance_ms and target <= er <= target + tolerance_ms):
            reasons.append('end_outside_strict_window')
    if reasons:
        return {'tier': 'excluded', 'reasons': reasons}
    # Positive displayed depth is only a prerequisite, not a fill guarantee.
    has_depth = all(_number(book.get(k)) and book[k] > 0
                    for book in (start, end) for k in ('bid_qty', 'ask_qty'))
    return {'tier': 'depth_screened' if has_depth else 'midpoint_proxy',
            'reasons': [] if has_depth else ['depth_missing_or_invalid']}
