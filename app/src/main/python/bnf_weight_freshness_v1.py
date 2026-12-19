"""Dated monthly publication availability, separate from calendar/market hours.

A prior completed calendar month is a conservative freshness requirement, not a
prediction of the official publication's release day. A stale optional context is
unavailable; this does not lock manual Paper or invent substitute weights.
"""
from datetime import date
import re
import bnf_market_state_v1 as market


def month_current(as_of, day):
    try:
        published = date.fromisoformat(as_of)
        return (as_of == published.isoformat() and published <= day
                and (day.year - published.year) * 12 + day.month - published.month <= 1)
    except (ValueError, TypeError):
        return False


def local_status(doc, now_ms):
    if not isinstance(doc, dict) or doc.get("schema") != "bnf_monthly_weights_v1" or doc.get("status") != "VALIDATED":
        return "WEIGHTS_UNAVAILABLE"
    try:
        day = market.ms_to_ist(now_ms).date()
        as_of = date.fromisoformat(doc["as_of_date"])
        if as_of > day:
            return "WEIGHTS_UNAVAILABLE"
        if not month_current(doc["as_of_date"], day):
            return "STALE_MONTHLY_PUBLICATION"
        receipt = doc.get("receipt_ms")
        if (type(receipt) is not int or not 0 < receipt <= now_ms
                or market.ms_to_ist(receipt).date() < as_of
                or not isinstance(doc.get("source_pdf_sha256"), str)
                or not re.fullmatch("[a-f0-9]{64}", doc["source_pdf_sha256"])):
            return "PUBLICATION_RECEIPT_UNVERIFIED"
        return "CURRENT_LOCAL_VALIDATED"
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        return "WEIGHTS_UNAVAILABLE"
