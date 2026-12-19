"""Identity binding for actual Upstox Paper margin evidence. No order placement."""
import re

LIVE_SOURCE = "UPSTOX_POST_/v2/charges/margin_MULTI_LEG"
BASIS = "DEBIT_BASIS_UNVERIFIED_CONSERVATIVE"


def requires_identity(row):
    return isinstance(row, dict) and (row.get("source") == LIVE_SOURCE or row.get("basis") == BASIS)


def matches(row, legs, units):
    """Exact ordered keys, side, product and quantity; no strike/name-only substitution.

    Existing labelled synthetic and explicitly supplied research evidence retains its
    existing parser contract. Actual native broker evidence must have exact identity.
    """
    if not requires_identity(row):
        return True
    if (row.get("source") != LIVE_SOURCE or row.get("basis") != BASIS
            or type(units) is not int or units <= 0 or not isinstance(legs, list)):
        return False
    req = row.get("request")
    observed = req.get("instruments") if isinstance(req, dict) else None
    if not isinstance(observed, list) or len(observed) != len(legs) or not 2 <= len(legs) <= 20:
        return False
    expected = []
    for leg in legs:
        if not isinstance(leg, dict):
            return False
        st = leg.get("state")
        key = st.get("instrument_key") if isinstance(st, dict) else leg.get("instrument_key")
        side = leg.get("side")
        if not isinstance(key, str) or not re.fullmatch(r"NSE_FO\|[1-9][0-9]*",key) or side not in ("LONG","SHORT"):
            return False
        expected.append((key,units,"D","BUY" if side=="LONG" else "SELL"))
    actual = []
    for leg in observed:
        if not isinstance(leg, dict) or type(leg.get("quantity")) is not int:
            return False
        actual.append(tuple(leg.get(k) for k in ("instrument_key","quantity","product","transaction_type")))
    return len({x[0] for x in expected}) == len(expected) and actual == expected
