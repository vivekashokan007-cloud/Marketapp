"""Read-only, multi-expiry research input. No legacy upsert, publication or trading authority.

Consume an already authorized owner-scoped export of original Supabase rows, not decoded
subsets, synthetic poll clocks or copied legacy snapshots. The clock for cloud knowledge
is recorded first_seen_at (in addition to the independent HTTP receipt). Legacy rows
are clock-unverified; even a server marker requires trusted provenance and readback. Chain quotes are
receipt-research marks, NEVER executable quotes or independently qualified shadow seals.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
import math
import re
import zlib
from uuid import UUID

import ev_v12_calendar as cal

VERSION = "bnf_raw_training_panel_v1"
SERVER_CLOCK_MARKER = "SERVER_CLOCK_V1"
LEGACY_CLOCK = "RECORDED_FIRST_SEEN_UNVERIFIED"
INDEX = "NSE_INDEX|Nifty Bank"
ENDPOINT = "/v2/option/chain"
MAX_RAW = 16 * 1024 * 1024
MAX_STORED = 4 * 1024 * 1024
MAX_RECEIPTS = 20000
MAX_PAIRS = 150000  # bounded in-memory panel; chunk by whole session dates
MAX_STRIKES = 1024
TOKEN = re.compile(r"NSE_FO\|[1-9][0-9]*\Z")
CAPTURE_ID = re.compile(r"[0-9]+_[0-9a-fA-F-]{36}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")


class Refused(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def exact_day(value):
    try:
        require(isinstance(value, str) and date.fromisoformat(value).isoformat() == value, "DATE_INVALID")
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        raise Refused("DATE_INVALID") from None


def timestamp(value):
    try:
        require(isinstance(value, str), "CLOCK_INVALID")
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        require(dt.tzinfo is not None, "CLOCK_INVALID")
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise Refused("CLOCK_INVALID") from None


def utc_text(dt):
    return dt.astimezone(timezone.utc).isoformat()


def owner_id(value):
    try:
        require(isinstance(value, str) and str(UUID(value)) == value, "OWNER_INVALID")
        return value
    except (ValueError, TypeError, AttributeError):
        raise Refused("OWNER_INVALID") from None


def number(v):
    try:
        return isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v)
    except OverflowError:
        return False


def unique_json_pairs(pairs):
    obj = {}
    for k, v in pairs:
        require(k not in obj, "DUPLICATE_JSON_KEY")
        obj[k] = v
    return obj


def json_object(raw):
    def bad_constant(_):
        raise Refused("NONFINITE_JSON")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_pairs,
                           parse_constant=bad_constant)
    except Refused:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise Refused("BODY_JSON_INVALID") from None
    require(isinstance(value, dict), "BODY_JSON_INVALID")
    return value


def verify_envelope(row, owner, cutoff, *, final_report=False):
    """Exact time and byte validation; callers must already have authorized access."""
    require(isinstance(row, dict), "ROW_INVALID")
    require(row.get("owner_id") == owner, "OWNER_MISMATCH")
    cid = row.get("capture_id")
    require(isinstance(cid, str) and CAPTURE_ID.fullmatch(cid), "CAPTURE_ID_INVALID")
    try:
        UUID(cid.split("_", 1)[1])
    except ValueError:
        raise Refused("CAPTURE_ID_INVALID") from None
    require(row.get("http_status") == 200 and row.get("result") == "RECEIVED", "RECEIPT_NOT_SUCCESS")
    start, receipt, seen = (timestamp(row.get(k)) for k in
                           ("request_started_at", "response_received_at", "first_seen_at"))
    require(start <= receipt <= seen, "CLOCK_ORDER")
    require(seen <= cutoff, "NOT_KNOWN_AT_CUTOFF")
    day = exact_day(row.get("session_date"))
    if final_report:
        require(day <= start.astimezone(cal.IST).date() == receipt.astimezone(cal.IST).date(),
                "REPORT_SESSION_CLOCK_MISMATCH")
    else:
        require(start.astimezone(cal.IST).date() == day == receipt.astimezone(cal.IST).date(), "SESSION_CLOCK_MISMATCH")
        # Overnight uploads are not converted into same-day cloud training observations.
        require(seen.astimezone(cal.IST).date() == day, "LATE_CLOUD_DAY")
    return day, start, receipt, seen, json_object(verify_original_bytes(row))


def verify_original_bytes(row):
    """Bounded byte-integrity verification independent of timestamp authority."""
    rawsize, packedsize = row.get("original_bytes"), row.get("stored_bytes")
    require(type(rawsize) is int and 0 < rawsize <= MAX_RAW, "RAW_SIZE_INVALID")
    require(type(packedsize) is int and 0 < packedsize <= MAX_STORED, "STORED_SIZE_INVALID")
    digest = row.get("original_sha256")
    require(isinstance(digest, str) and SHA.fullmatch(digest), "HASH_INVALID")
    packed = row.get("original_body")
    require(isinstance(packed, str) and packed.startswith("\\x") and len(packed) == 2 + 2 * packedsize
            and re.fullmatch(r"[0-9a-fA-F]+", packed[2:]), "BYTEA_INVALID")
    try:
        data = bytes.fromhex(packed[2:])
        if row.get("body_encoding") == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
                raw = g.read(rawsize + 1)
        elif row.get("body_encoding") == "identity":
            raw = data
        else:
            raise Refused("ENCODING_INVALID")
    except Refused:
        raise
    except (ValueError, OSError, EOFError, zlib.error):
        raise Refused("GZIP_INVALID") from None
    require(len(raw) == rawsize, "RAW_SIZE_MISMATCH")
    require(hashlib.sha256(raw).hexdigest() == digest, "HASH_MISMATCH")
    return raw


def normalize_chain(row, owner, cutoff, calendar=cal.DEFAULT_CALENDAR):
    day, start, receipt, seen, doc = verify_envelope(row, owner, cutoff)
    require(row.get("source") == "upstox" and row.get("endpoint") == ENDPOINT, "ENDPOINT_INVALID")
    expiry = exact_day(row.get("contract_expiry"))
    params = row.get("request_params")
    require(isinstance(params, dict) and params.get("expiry_date") == expiry.isoformat()
            and params.get("instrument_key") == INDEX and row.get("instrument_key") == INDEX, "REQUEST_IDENTITY_MISMATCH")
    require(expiry >= day, "EXPIRED_CONTRACT")
    try:
        require(calendar.is_session(day), "NON_SESSION")
        close, rule = cal.derivative_close_s(day, expiry)
    except cal.CalendarUnavailable as e:
        raise Refused(str(e)) from None
    # Future broker-listed expiry is observed identity, not an independently verified
    # expiry calendar. No horizon fit/publish on this evidence alone.
    try:
        expiry_calendar_covered = calendar.is_session(expiry)
    except cal.CalendarUnavailable:
        expiry_calendar_covered = False
    opening = datetime.combine(day, datetime.min.time(), cal.IST) + timedelta(seconds=cal.SESSION_OPEN_S)
    closing = opening + timedelta(seconds=close - cal.SESSION_OPEN_S)
    require(opening <= start <= receipt <= closing, "OUTSIDE_CONTRACT_SESSION")
    slot = opening + timedelta(minutes=5 * ((receipt - opening) // timedelta(minutes=5)))
    require(doc.get("status") == "success" and isinstance(doc.get("data"), list) and 0 < len(doc["data"]) <= MAX_STRIKES, "CHAIN_INVALID")
    pairs, strikes, tokens, excluded = {}, set(), set(), 0
    for option in doc["data"]:
        require(isinstance(option, dict) and option.get("expiry") == expiry.isoformat()
                and option.get("underlying_key") == INDEX, "CHAIN_ROW_IDENTITY_MISMATCH")
        strike = option.get("strike_price")
        require(number(strike) and strike > 0 and strike not in strikes, "STRIKE_INVALID_OR_DUPLICATE")
        strikes.add(strike)
        legs = []
        for key, side in (("call_options", "CE"), ("put_options", "PE")):
            leg = option.get(key)
            if leg is None or leg == {}:
                legs.append(None)
                continue
            require(isinstance(leg, dict), "LEG_INVALID")
            token = leg.get("instrument_key")
            if token is None or token == "":
                legs.append(None)
                continue
            require(isinstance(token, str) and TOKEN.fullmatch(token) and token not in tokens, "TOKEN_INVALID_OR_DUPLICATE")
            tokens.add(token)
            md = leg.get("market_data")
            if not isinstance(md, dict):
                legs.append(None)
                continue
            bid, ask = md.get("bid_price"), md.get("ask_price")
            if not (number(bid) and number(ask) and 0 < bid <= ask):
                legs.append(None)
                continue
            greeks = leg.get("option_greeks")
            iv = greeks.get("iv") if isinstance(greeks, dict) else None
            legs.append({"instrument_key": token, "side": side, "bid": bid, "ask": ask,
                         "iv": iv if number(iv) and iv > 0 else None})
        if None in legs:
            excluded += 1
        else:
            pairs[strike] = {"CE": legs[0], "PE": legs[1]}
    require(bool(pairs), "NO_COMPLETE_PAIR")
    return {"owner_id": owner, "capture_id": row["capture_id"], "sha256": row["original_sha256"],
            "session_date": day.isoformat(), "expiry": expiry.isoformat(), "receipt": receipt,
            "known_at": seen, "request_started": start, "slot": slot, "session_rule": rule,
            # The separate DB guard, if deployed and independently verified, stamps this.
            # The marker in arbitrary offline JSON is not authentication.
            "known_at_authority": SERVER_CLOCK_MARKER if row.get("first_seen_authority") == SERVER_CLOCK_MARKER else LEGACY_CLOCK,
            "close": closing, "expiry_calendar_covered": expiry_calendar_covered,
            "quote_basis": "RECEIPT_RESEARCH_V2_CHAIN", "exchange_quote_time": None,
            "pairs": pairs, "excluded_pair_count": excluded, "raw_strikes": len(strikes)}


def read_panel(rows, *, owner, cutoff, calendar=cal.DEFAULT_CALENDAR, max_receipts=MAX_RECEIPTS):
    """Return accepted exact receipt surfaces (not a fitted model), plus rejection counts.
    A repeated capture ID is a batch integrity error, even when other rows appear valid.
    Multiple different receipts in one slot are preserved, not merged."""
    owner = owner_id(owner)
    cutoff = timestamp(cutoff)
    require(type(max_receipts) is int and 0 < max_receipts <= MAX_RECEIPTS, "LIMIT_INVALID")
    accepted, rejected, ids = [], Counter(), set()
    pair_count = 0
    for n, row in enumerate(rows, 1):
        require(n <= max_receipts, "RECEIPT_LIMIT_EXCEEDED")
        require(isinstance(row, dict) and row.get("owner_id") == owner, "OWNER_MISMATCH")
        cid = row.get("capture_id")
        require(isinstance(cid, str) and cid not in ids, "CAPTURE_ID_DUPLICATE_OR_INVALID")
        ids.add(cid)
        try:
            surface = normalize_chain(row, owner, cutoff, calendar)
        except Refused as e:
            rejected[str(e)] += 1
            continue
        pair_count += len(surface["pairs"])
        require(pair_count <= MAX_PAIRS, "PANEL_PAIR_LIMIT_CHUNK_BY_WHOLE_DATES")
        accepted.append(surface)
    # Reject contradictory token identities within a session even across expiries,
    # but do not assume an exchange token never gets reused on a different date.
    identities = defaultdict(set)
    for surface in accepted:
        for strike, legs in surface["pairs"].items():
            for side, leg in legs.items():
                identities[(surface["session_date"], leg["instrument_key"])].add((surface["expiry"], strike, side))
    conflicting = {k for k, v in identities.items() if len(v) > 1}
    clean = []
    for surface in accepted:
        if any((surface["session_date"], leg["instrument_key"]) in conflicting
               for legs in surface["pairs"].values() for leg in legs.values()):
            rejected["CROSS_RECEIPT_TOKEN_CONFLICT"] += 1
        else:
            clean.append(surface)
    clean.sort(key=lambda s: (s["session_date"], s["expiry"], s["receipt"], s["known_at"], s["capture_id"]))
    return clean, dict(sorted(rejected.items()))


def read_session_panels(rows, *, owner, cutoff, calendar=cal.DEFAULT_CALENDAR,
                        max_receipts=MAX_RECEIPTS):
    """Stream a date-ordered export as whole-session panels. Keep all expiries
    of each date together for token-conflict detection; enforce global receipt
    identity and limit across chunks. A partial/unsorted export is not silently
    reordered or fitted as a complete panel. Callers must exhaust this iterator
    before accepting a manifest or producing any research artifact.
    """
    from itertools import groupby
    owner = owner_id(owner)
    timestamp(cutoff)
    require(type(max_receipts) is int and 0 < max_receipts <= MAX_RECEIPTS,
            "LIMIT_INVALID")
    seen, previous = set(), None

    def checked():
        for row in rows:
            require(isinstance(row, dict) and row.get("owner_id") == owner,
                    "OWNER_MISMATCH")
            cid = row.get("capture_id")
            require(isinstance(cid, str) and cid not in seen,
                    "CAPTURE_ID_DUPLICATE_OR_INVALID")
            require(len(seen) < max_receipts, "RECEIPT_LIMIT_EXCEEDED")
            seen.add(cid)
            exact_day(row.get("session_date"))
            yield row

    for day, group in groupby(checked(), key=lambda row: row["session_date"]):
        require(previous is None or previous < day, "SESSION_EXPORT_NOT_DATE_ORDERED")
        previous = day
        yield day, *read_panel(group, owner=owner, cutoff=cutoff,
                               calendar=calendar, max_receipts=max_receipts)


def surface_at(surfaces, *, session, expiry, cutoff, max_age_s=300):
    """Latest actually known whole same-expiry surface; never mixes two receipts.
    max_age_s bounds receipt age, not proof of exchange freshness."""
    when = timestamp(cutoff)
    require(type(max_age_s) is int and 0 <= max_age_s <= 300, "AGE_LIMIT_INVALID")
    valid = [s for s in surfaces if s["session_date"] == session and s["expiry"] == expiry
             and s["known_at"] <= when and timedelta(0) <= when - s["receipt"] <= timedelta(seconds=max_age_s)
             and when <= s["close"]]
    return max(valid, key=lambda s: (s["receipt"], s["known_at"], s["capture_id"]), default=None)


def pair_target(origin, surfaces, *, target, evaluation_cutoff, tolerance_s=60):
    """Match one whole future surface to all requested origin CE+PE pairs.
    No target/horizon inference: callers supply a dated target from their registered
    study. Preserve the requested pair denominator and availability. Not a net fill."""
    t, cutoff = timestamp(target), timestamp(evaluation_cutoff)
    require(origin["known_at"] < t <= cutoff and type(tolerance_s) is int and 0 <= tolerance_s <= 60, "TARGET_INVALID")
    eligible = sorted((s for s in surfaces if s["expiry"] == origin["expiry"]
                       and s["owner_id"] == origin["owner_id"] and t <= s["receipt"] <= t + timedelta(seconds=tolerance_s)
                       and s["known_at"] <= cutoff), key=lambda s: (s["receipt"], s["known_at"], s["capture_id"]))
    requested = len(origin["pairs"])
    matches = {}
    chosen = eligible[0] if eligible else None
    if chosen:
        for strike, legs in origin["pairs"].items():
            later = chosen["pairs"].get(strike)
            if later is not None and all(legs[side]["instrument_key"] == later[side]["instrument_key"] for side in ("CE", "PE")):
                matches[strike] = {"origin": legs, "target": later}
    return {"requested": requested, "matched": len(matches), "missing": requested - len(matches),
            "target_capture_id": chosen["capture_id"] if chosen else None,
            "target_known_at": utc_text(chosen["known_at"]) if chosen else None, "matches": matches,
            "origin_clock_marked": origin.get("known_at_authority") == SERVER_CLOCK_MARKER,
            "target_clock_marked": bool(chosen and chosen.get("known_at_authority") == SERVER_CLOCK_MARKER),
            "basis": "RECEIPT_RESEARCH_ONLY"}


def coverage(surfaces, rejected):
    groups = defaultdict(list)
    for s in surfaces:
        groups[(s["session_date"], s["expiry"])].append(s)
    out = []
    for (day, expiry), group in sorted(groups.items()):
        slots = {s["slot"] for s in group}
        opening = datetime.combine(exact_day(day), datetime.min.time(), cal.IST) + timedelta(seconds=cal.SESSION_OPEN_S)
        total = 1 + (group[0]["close"] - opening) // timedelta(minutes=5)
        expected = {opening + timedelta(minutes=5 * i) for i in range(total)}
        out.append({"session": day, "expiry": expiry, "receipt_count": len(group),
                    "slot_count": len(slots), "expected_slots": total,
                    "server_clock_marked_receipts": sum(s.get("known_at_authority") == SERVER_CLOCK_MARKER for s in group),
                    "legacy_unverified_clock_receipts": sum(s.get("known_at_authority") != SERVER_CLOCK_MARKER for s in group),
                    "missing_slots_ist": sorted(s.strftime("%H:%M") for s in expected - slots),
                    "expiry_calendar_covered": group[0]["expiry_calendar_covered"],
                    "complete_pairs": sum(len(s["pairs"]) for s in group),
                    "excluded_pairs": sum(s["excluded_pair_count"] for s in group),
                    "session_rule": group[0]["session_rule"]})
    return {"version": VERSION, "status": "RESEARCH_INPUT_ONLY_NOT_FIT_OR_PUBLISHED",
            "accepted_receipts": len(surfaces), "rejected": rejected, "observed_groups_only": out,
            "independent_session_count": len({s["session_date"] for s in surfaces}),
            "limitations": ["NO_EXCHANGE_QUOTE_CLOCK", "NOT_EXECUTION_OR_SEALS",
                            "ABSENT_EXPIRY_GROUPS_REQUIRE_INDEPENDENT_MASTER_DENOMINATOR",
                            "CLOCK_MARKER_REQUIRES_VERIFIED_DB_GUARD_AND_AUTHORIZED_EXPORT"]}
