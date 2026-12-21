"""Qualify broker day context without modifying retained historical evidence."""
import math
RANGE = {'bnfHigh','bnfLow','bnfDayRange','dayRangeSigma','day_range_sigma','rangeSigma','range_sigma','realized_day_range','realized_vs_implied_range_ratio'}
PREVIOUS = {'bnfPrevClose','bnfChange','gapSigma','gap_sigma','overnight_gap','overnightGap','moveSigma','move_sigma'}
GAP = {'gapSigma','gap_sigma','overnight_gap','overnightGap'}
def qualified(row, keys):
    if not isinstance(row, dict): return False
    keys = {k.removeprefix('pct_') for k in keys}
    if not keys & (RANGE | PREVIOUS): return True
    if row.get('market_context_version') != 2: return False
    if keys & GAP and row.get('gapSigmaStatus') not in (None, 'AVAILABLE'): return False
    if keys & RANGE and row.get('bnfDayRangeStatus') != 'BROKER_SESSION_OHLC': return False
    if keys & PREVIOUS and row.get('bnfPreviousCloseStatus') != 'BROKER_LAST_PRICE_MINUS_NET_CHANGE': return False
    return True

def training_ready(row):
    return qualified(row, RANGE | PREVIOUS) and all(type(row.get(k)) in (int,float) and math.isfinite(row[k]) for k in ('gapSigma','moveSigma','dayRangeSigma'))


def feature_row_ready(row):
    if not isinstance(row, dict): return False
    mapped = dict(row, gapSigma=row.get('gap_sigma'), moveSigma=row.get('move_sigma'), dayRangeSigma=row.get('day_range_sigma'))
    if mapped.get('market_context_version') == '2': mapped['market_context_version'] = 2
    for key in ('gapSigma', 'moveSigma', 'dayRangeSigma'):
        if isinstance(mapped.get(key), str):
            try: mapped[key] = float(mapped[key])
            except ValueError: return False
    return training_ready(mapped)
