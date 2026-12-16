"""BNF exact-instrument, exact-expiry market state from raw captures (research adapter; NO decision authority).

Blueprint: GEMINI_DESIGN_REVIEW_b554_AUDIT_20261205.md module 1 `bnf_market_state` (L92), Mandatory Core vs
Optional Context (L88), feature availability rules (L105-L113), quote validity (L135), 2027 fail-closed (L77, L175).

Inputs are the raw bodies already captured by the existing BNF route (mr_market_source_captures):
  /v3/market-quote/quotes (option batches + context batch: index, futures), /v2/option/chain (per expiry),
  /v2/option/contract (option master), /v2/market/timings/<date>, plus optional instrument-master FUT rows
  (files/bnf_reference_v1/<day>.json "futures", BnfReferenceCapture.kt:56-72).

Four clocks are kept apart and never relabelled:
  EXCHANGE_QUOTE_TIME  - not present in any Upstox REST source used here -> always None + reason.
  LAST_TRADE_TIME      - V3 row `last_trade_time` (epoch ms).
  FEED_SERVER_TIME     - V3 row `timestamp` (one value per response; the broker snapshot generation time).
  HTTP_RECEIPT         - device receipt of the response (`response_received_at`); request start kept too.
  (POLL_SLOT           - poll schedule time; used only for the brain spot path, labelled.)
V2 option-chain market_data has no time field: its bid/ask is a RECEIPT_RESEARCH quote, labelled as such and
never accepted as execution evidence.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone, timedelta

import ev_v12_calendar as _cal
import ev_v12_fees as _fees
import paper_broker_snapshot_v1 as _pbs

VERSION = "bnf_market_state_v1"
IST = timezone(timedelta(hours=5, minutes=30))
INDEX_KEY = "NSE_INDEX|Nifty Bank"
UNDERLYING = "BANKNIFTY"
MAX_QUOTE_AGE_S = _pbs.MAX_AGE_S          # 90 s (paper_broker_snapshot_v1.py:33; blueprint L135)
MAX_REL_SPREAD = 0.03                     # blueprint L135 initial engineering guard (b554 index_single_leg_v1.py:47)
PARITY_MAX_LEG_SKEW_MS = 5000             # CE and PE feed times must be contemporaneous
YEAR_TRADING_SECONDS = 252 * _cal.SESSION_SECONDS   # blueprint L20: tau = trading_seconds / (252 x 22500)
QUOTE_BASIS_EXEC = "BROKER_SNAPSHOT_V3"
QUOTE_BASIS_RESEARCH = "RECEIPT_RESEARCH_V2_CHAIN"
OPTIONAL_CONTEXT = ("pcr_near_atm", "pcr_total_oi", "max_pain", "fii_dii", "bank_breadth_14", "india_vix")
_MON = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


class StateRefused(ValueError):
    pass


def _num(x):
    if isinstance(x, bool) or x is None:
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def ms_to_ist(ms):
    return datetime.fromtimestamp(ms / 1000.0, timezone.utc).astimezone(IST)


def ist_to_ms(dt):
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise StateRefused("NAIVE_TIMESTAMP")
    return int(round(dt.timestamp() * 1000))


def parse_db_ts_ms(raw):
    """Supabase timestamptz text ('2026-12-04 08:35:05.53+00') -> epoch ms."""
    s = str(raw).strip().replace(" ", "T")
    if s.endswith("+00"):
        s += ":00"
    # Python 3.10 accepts only three or six fractional digits.
    import re
    s = re.sub(r"(?<=:\d\d)\.(\d{1,6})(?=[+-]|Z|$)",
               lambda match: "." + match[1].ljust(6, "0"), s)
    return ist_to_ms(datetime.fromisoformat(s.replace("Z", "+00:00")))


def expiry_code(expiry):
    """'2026-12-29' -> '26DEC' (month code used inside Upstox V3 trading symbols)."""
    return expiry[2:4] + _MON[int(expiry[5:7]) - 1]


# ---------------------------------------------------------------------------- captures
def normalize_capture(meta, body):
    """meta: a mr_market_source_captures row (capture_id, endpoint, request_started_at, response_received_at,
    original_sha256, url). body: the decoded original JSON. Times become epoch ms; nothing is inferred."""
    return {"capture_id": meta["capture_id"], "endpoint": meta["endpoint"],
            "request_started_ms": parse_db_ts_ms(meta["request_started_at"]),
            "receipt_ms": parse_db_ts_ms(meta["response_received_at"]),
            "sha256": meta.get("original_sha256"), "url": meta.get("url"),
            "contract_expiry": meta.get("contract_expiry"), "request_date": meta.get("request_date"), "body": body}


def causal(captures, cutoff_ms, endpoint=None):
    """Captures whose HTTP receipt is at or before the forecast cutoff (blueprint L92: receipt_ms <= decision_ts)."""
    return [c for c in captures if (endpoint is None or c["endpoint"].startswith(endpoint)) and c["receipt_ms"] <= cutoff_ms]


# ---------------------------------------------------------------------------- identity
def option_master(captures, cutoff_ms):
    """Exact option identity from the latest causal /v2/option/contract response."""
    rows = sorted(causal(captures, cutoff_ms, "/v2/option/contract"), key=lambda c: c["receipt_ms"])
    if not rows:
        raise StateRefused("OPTION_MASTER_UNAVAILABLE")
    src = rows[-1]
    out = {}
    for r in (src["body"] or {}).get("data") or []:
        if (r.get("underlying_key") != INDEX_KEY or r.get("segment") != "NSE_FO"
                or r.get("instrument_type") not in ("CE", "PE")):
            continue
        key = r.get("instrument_key")
        out[key] = {"instrument_key": key, "strike": _num(r.get("strike_price")), "option_type": r["instrument_type"],
                    "expiry": str(r.get("expiry"))[:10], "lot_size_master": _num(r.get("lot_size")),
                    "tick_size_raw": _num(r.get("tick_size")), "trading_symbol": r.get("trading_symbol"),
                    "weekly": r.get("weekly"), "identity_source": "UPSTOX_V2_OPTION_CONTRACT",
                    "identity_capture_id": src["capture_id"], "identity_receipt_ms": src["receipt_ms"]}
    if not out:
        raise StateRefused("OPTION_MASTER_EMPTY")
    return out


def futures_identity(fut_master_rows, expiry, cutoff_ms):
    """Matching-expiry future from instrument-master rows (numeric NSE_FO key + exact expiry). The V3 response
    symbol (e.g. BANKNIFTY26DECFUT) carries only a month code, so it is NOT accepted as exact-expiry identity."""
    cands = []
    for r in fut_master_rows or []:
        if r.get("instrument_type") != "FUT" or r.get("underlying_symbol", UNDERLYING) != UNDERLYING:
            continue
        rec = _num(r.get("receipt_ms"))
        if rec is None or rec > cutoff_ms:
            continue
        exp = r.get("expiry")
        exp = ms_to_ist(float(exp)).date().isoformat() if _num(exp) is not None and not isinstance(exp, str) else str(exp)[:10]
        key = r.get("instrument_key", "")
        if exp == expiry and key.startswith("NSE_FO|") and key.split("|", 1)[1].isdigit():
            cands.append(dict(r, expiry=exp))
    keys = sorted({c["instrument_key"] for c in cands})
    if not keys:
        raise StateRefused("FUTURES_EXPIRY_IDENTITY_UNVERIFIED")
    if len(keys) > 1:
        raise StateRefused("FUTURES_IDENTITY_AMBIGUOUS")
    return [c for c in cands if c["instrument_key"] == keys[0]][0]


def futures_master_rows(captures, cutoff_ms):
    """BNF FUT rows from the latest causal raw instrument-master capture (the same BNF-selected NSE.json.gz rows that
    BnfReferenceCapture.daily() caches on the phone; BnfReferenceCapture.kt:56-72). Each row inherits the capture's
    HTTP receipt as its availability time."""
    rows = sorted(causal(captures, cutoff_ms, "/instrument-master"), key=lambda c: c["receipt_ms"])
    if not rows:
        return []
    src = rows[-1]
    return [dict(r, receipt_ms=src["receipt_ms"], source="BNF_REFERENCE_INSTRUMENT_MASTER", source_capture_id=src["capture_id"])
            for r in (src["body"] or {}).get("futures") or []]


def verify_multi_expiry_identity(master, captures):
    """Raw-data cross-check of every option row seen in V3 bodies and V2 chains against the option master."""
    rep = {"v3_rows": 0, "v3_matched": 0, "v2_rows": 0, "v2_matched": 0, "by_expiry": {}, "mismatches": []}
    for c in captures:
        data = (c["body"] or {}).get("data")
        if c["endpoint"] == "/v3/market-quote/quotes" and isinstance(data, dict):
            for sym, row in data.items():
                key = row.get("instrument_token", "")
                s = row.get("symbol") or ""
                if not s.startswith(UNDERLYING) or s.endswith("FUT") or not key.startswith("NSE_FO|"):
                    continue
                rep["v3_rows"] += 1
                m = master.get(key)
                if m is None:
                    rep["mismatches"].append({"capture_id": c["capture_id"], "key": key, "reason": "TOKEN_NOT_IN_MASTER"}); continue
                want = UNDERLYING + expiry_code(m["expiry"]) + "%d" % m["strike"] + m["option_type"]
                if s != want:
                    rep["mismatches"].append({"capture_id": c["capture_id"], "key": key, "reason": "SYMBOL_IDENTITY_MISMATCH", "symbol": s, "expected": want}); continue
                rep["v3_matched"] += 1
                b = rep["by_expiry"].setdefault(m["expiry"], {"v3": 0, "v2": 0})
                b["v3"] += 1
        elif c["endpoint"] == "/v2/option/chain" and isinstance(data, list):
            for row in data:
                for side, cp in (("call_options", "CE"), ("put_options", "PE")):
                    o = row.get(side) or {}
                    key = o.get("instrument_key")
                    if not key:
                        continue
                    rep["v2_rows"] += 1
                    m = master.get(key)
                    reason = None
                    if m is None:
                        reason = "TOKEN_NOT_IN_MASTER"
                    elif m["expiry"] != str(row.get("expiry"))[:10] or m["strike"] != _num(row.get("strike_price")) or m["option_type"] != cp:
                        reason = "CHAIN_IDENTITY_MISMATCH"
                    elif c.get("contract_expiry") and str(c["contract_expiry"])[:10] != m["expiry"]:
                        reason = "CHAIN_REQUEST_EXPIRY_MISMATCH"
                    if reason:
                        rep["mismatches"].append({"capture_id": c["capture_id"], "key": key, "reason": reason}); continue
                    rep["v2_matched"] += 1
                    b = rep["by_expiry"].setdefault(m["expiry"], {"v3": 0, "v2": 0})
                    b["v2"] += 1
    rep["mismatch_count"] = len(rep["mismatches"])
    rep["mismatches"] = rep["mismatches"][:50]
    return rep


# ---------------------------------------------------------------------------- quotes
def _v3_rows(captures, key, cutoff_ms):
    """All V3 rows for one exact instrument with receipt <= cutoff, newest first; plus whether a later one exists."""
    got, later = [], False
    for c in captures:
        if c["endpoint"] != "/v3/market-quote/quotes":
            continue
        data = (c["body"] or {}).get("data") or {}
        for sym, row in data.items():
            if isinstance(row, dict) and row.get("instrument_token") == key:
                if c["receipt_ms"] <= cutoff_ms:
                    got.append((c, sym, row))
                else:
                    later = True
    got.sort(key=lambda t: t[0]["receipt_ms"], reverse=True)
    return got, later


def exec_quote(captures, key, cutoff_ms, *, units=None, max_age_s=MAX_QUOTE_AGE_S, max_rel_spread=MAX_REL_SPREAD):
    """Latest causal BROKER_SNAPSHOT for one exact contract, validated with b554 paper_broker_snapshot_v1 at the cutoff.
    Returns the quote dict (status OK) or raises StateRefused(reason)."""
    rows, later = _v3_rows(captures, key, cutoff_ms)
    if not rows:
        raise StateRefused("NO_CAUSAL_QUOTE:LATEST_RECEIPT_AFTER_CUTOFF" if later else "MISSING_EXEC_BBO")
    c, sym, row = rows[0]
    snaps, _rej = _pbs.parse_v3_response([key], {"status": "success", "data": {sym: row}},
                                         request_start_ms=c["request_started_ms"], receipt_ms=c["receipt_ms"])
    snap = snaps.get(key)
    ok, reason, info = _pbs.validate(snap, key, ms_to_ist(cutoff_ms), side="BUY", units=units)
    if ok and units is not None:
        ok2, reason2, _ = _pbs.validate(snap, key, ms_to_ist(cutoff_ms), side="SELL", units=units)
        ok, reason = ok2, reason2
    if not ok:
        raise StateRefused(reason)
    gen = _pbs.parse_generation_ts(row.get("timestamp"))
    if (ist_to_ms(ms_to_ist(cutoff_ms)) - gen.timestamp() * 1000.0) > max_age_s * 1000:
        raise StateRefused("SNAPSHOT_STALE")
    bid, ask = snap["bid"], snap["ask"]
    if ask <= bid:
        raise StateRefused("CROSSED_OR_LOCKED_QUOTE")
    mid = (bid + ask) / 2.0
    rel = (ask - bid) / mid
    if rel > max_rel_spread:
        raise StateRefused("WIDE_SPREAD")
    ltt = _num(row.get("last_trade_time"))
    return {"instrument_key": key, "response_symbol": sym, "bid": bid, "ask": ask, "bid_qty": snap["bid_qty"],
            "ask_qty": snap["ask_qty"], "mid": mid, "rel_spread": rel, "ltp": _num(row.get("last_price")),
            "quote_basis": QUOTE_BASIS_EXEC, "capture_id": c["capture_id"],
            "times": {"exchange_quote_ts_ms": None, "exchange_quote_ts_reason": "EXCHANGE_QUOTE_TIME_NOT_IN_SOURCE",
                      "last_trade_ts_ms": int(ltt) if ltt else None,
                      "feed_server_ts_ms": int(round(gen.timestamp() * 1000)), "feed_server_ts_raw": row.get("timestamp"),
                      "http_request_started_ms": c["request_started_ms"], "http_receipt_ms": c["receipt_ms"]},
            "snapshot": snap}


def research_quote(captures, key, cutoff_ms):
    """V2 option-chain bid/ask for one contract: labelled RECEIPT_RESEARCH, no exchange/feed time, never execution."""
    best = None
    for c in causal(captures, cutoff_ms, "/v2/option/chain"):
        for row in (c["body"] or {}).get("data") or []:
            for side in ("call_options", "put_options"):
                o = row.get(side) or {}
                if o.get("instrument_key") == key and (best is None or c["receipt_ms"] > best[0]["receipt_ms"]):
                    best = (c, o)
    if best is None:
        raise StateRefused("MISSING_RESEARCH_QUOTE")
    c, o = best
    md, gk = o.get("market_data") or {}, o.get("option_greeks") or {}
    return {"instrument_key": key, "bid": _num(md.get("bid_price")), "ask": _num(md.get("ask_price")),
            "bid_qty": _num(md.get("bid_qty")), "ask_qty": _num(md.get("ask_qty")), "ltp": _num(md.get("ltp")),
            "v2_iv_percent": _num(gk.get("iv")), "quote_basis": QUOTE_BASIS_RESEARCH, "capture_id": c["capture_id"],
            "execution_evidence": False,
            "times": {"exchange_quote_ts_ms": None, "exchange_quote_ts_reason": "EXCHANGE_QUOTE_TIME_NOT_IN_SOURCE",
                      "last_trade_ts_ms": None, "feed_server_ts_ms": None, "feed_server_ts_reason": "V2_CHAIN_HAS_NO_TIME_FIELD",
                      "http_request_started_ms": c["request_started_ms"], "http_receipt_ms": c["receipt_ms"]}}


def admission_evidence(quote, now_ms, units):
    """Paper-admission evidence check (no authority): only a fresh exact-contract BROKER_SNAPSHOT passes, re-validated
    with b554 paper_broker_snapshot_v1 at the ACTUAL admission time. Research quotes are refused."""
    if not isinstance(quote, dict) or quote.get("quote_basis") != QUOTE_BASIS_EXEC:
        return False, "RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE"
    ok, reason, _ = _pbs.validate(quote.get("snapshot"), quote["instrument_key"], ms_to_ist(now_ms), side="BUY", units=units)
    return (True, None) if ok else (False, reason)


def admission_fill(quote, now_ms, units, order_side, instrument_key=None):
    """Side-specific Paper fill from a fresh exact-contract BROKER_SNAPSHOT re-validated at the ACTUAL time:
    BUY fills at the snapshot ask (needs ask_qty >= units), SELL at the snapshot bid (needs bid_qty >= units).
    The outer quote must carry the same bid/ask as the validated snapshot. Returns (fill, None) or (None, reason)."""
    if order_side not in ("BUY", "SELL"):
        return None, "ORDER_SIDE_INVALID"
    if not isinstance(quote, dict) or quote.get("quote_basis") != QUOTE_BASIS_EXEC:
        return None, "RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE"
    if instrument_key is not None and quote.get("instrument_key") != instrument_key:
        return None, "QUOTE_INSTRUMENT_MISMATCH"
    ok, reason, info = _pbs.validate(quote.get("snapshot"), quote["instrument_key"], ms_to_ist(now_ms),
                                     side=order_side, units=units)
    if not ok:
        return None, reason
    if _num(quote.get("bid")) != info["bid"] or _num(quote.get("ask")) != info["ask"]:
        return None, "QUOTE_SNAPSHOT_MISMATCH"
    return {"instrument_key": quote["instrument_key"], "order_side": order_side,
            "fill_px": info["ask"] if order_side == "BUY" else info["bid"], "bid": info["bid"], "ask": info["ask"],
            "bid_qty": info["bid_qty"], "ask_qty": info["ask_qty"], "snapshot_ts": info["ts"],
            "snapshot_receipt_ms": info["receipt_ms"], "capture_id": quote.get("capture_id")}, None


def entry_book_refusal(fill, max_rel_spread=MAX_REL_SPREAD):
    """Gemini B4: an ENTRY fill also needs a strictly two-sided, unlocked book within the existing L135 spread guard
    (MAX_REL_SPREAD, the same guard exec_quote applies at the forecast cutoff). Exits are never spread-capped."""
    bid, ask = fill["bid"], fill["ask"]
    if not ask > bid:
        return "CROSSED_OR_LOCKED_QUOTE"
    if (ask - bid) / ((ask + bid) / 2.0) > max_rel_spread:
        return "WIDE_SPREAD"
    return None


def spot(captures, cutoff_ms, max_age_s=MAX_QUOTE_AGE_S):
    rows, later = _v3_rows(captures, INDEX_KEY, cutoff_ms)
    if not rows:
        raise StateRefused("NO_CAUSAL_SPOT:LATEST_RECEIPT_AFTER_CUTOFF" if later else "MISSING_SPOT")
    c, sym, row = rows[0]
    gen = _pbs.parse_generation_ts(row.get("timestamp"))
    px = _num(row.get("last_price"))
    if gen is None or px is None or px <= 0:
        raise StateRefused("MISSING_SPOT")
    age = cutoff_ms - gen.timestamp() * 1000.0
    if age > max_age_s * 1000 or age < -_pbs.FUTURE_SKEW_S * 1000:
        raise StateRefused("STALE_SPOT")
    ltt = _num(row.get("last_trade_time"))
    return {"spot": px, "capture_id": c["capture_id"], "source": "V3_INDEX_LAST_PRICE",
            "times": {"last_trade_ts_ms": int(ltt) if ltt else None, "feed_server_ts_ms": int(round(gen.timestamp() * 1000)),
                      "http_receipt_ms": c["receipt_ms"], "exchange_quote_ts_ms": None}}


def futures_quote(captures, fut_identity, cutoff_ms, max_age_s=MAX_QUOTE_AGE_S):
    """Futures BBO midpoint is the forward; futures LTP is reported separately and never used as F."""
    q = exec_quote(captures, fut_identity["instrument_key"], cutoff_ms, max_age_s=max_age_s, max_rel_spread=1.0)
    return {"forward": q["mid"], "forward_source": "MATCHING_EXPIRY_FUTURES_BBO_MID", "futures_bid": q["bid"],
            "futures_ask": q["ask"], "futures_ltp": q["ltp"], "futures_ltp_role": "DIAGNOSTIC_ONLY_NOT_FORWARD",
            "futures_key": q["instrument_key"], "capture_id": q["capture_id"], "times": q["times"]}


def parity_forward(captures, master, expiry, strike, cutoff_ms, *, discount, max_age_s=MAX_QUOTE_AGE_S):
    """Same-strike put-call parity F = K + (C_mid - P_mid) / DF using paired two-sided CE and PE at strike K."""
    keys = {m["option_type"]: k for k, m in master.items() if m["expiry"] == expiry and m["strike"] == strike}
    if set(keys) != {"CE", "PE"}:
        raise StateRefused("PARITY_PAIR_NOT_IN_MASTER")
    try:
        ce = exec_quote(captures, keys["CE"], cutoff_ms, max_age_s=max_age_s, max_rel_spread=1.0)
        pe = exec_quote(captures, keys["PE"], cutoff_ms, max_age_s=max_age_s, max_rel_spread=1.0)
    except StateRefused as e:
        raise StateRefused("PARITY_LEG_" + str(e))
    if abs(ce["times"]["feed_server_ts_ms"] - pe["times"]["feed_server_ts_ms"]) > PARITY_MAX_LEG_SKEW_MS:
        raise StateRefused("PARITY_LEGS_NOT_CONTEMPORANEOUS")
    df = _num(discount)
    if df is None or not 0 < df <= 1:
        raise StateRefused("INVALID_DISCOUNT")
    return {"forward": strike + (ce["mid"] - pe["mid"]) / df, "forward_source": "SAME_STRIKE_PARITY_TWO_SIDED_MID",
            "parity_strike": strike, "ce_key": keys["CE"], "pe_key": keys["PE"], "ce_mid": ce["mid"], "pe_mid": pe["mid"],
            "capture_ids": sorted({ce["capture_id"], pe["capture_id"]}),
            "times": {"ce_feed_server_ts_ms": ce["times"]["feed_server_ts_ms"], "pe_feed_server_ts_ms": pe["times"]["feed_server_ts_ms"],
                      "latest_http_receipt_ms": max(ce["times"]["http_receipt_ms"], pe["times"]["http_receipt_ms"])}}


# ---------------------------------------------------------------------------- calendar / fees / lot / tick
def expiry_close(expiry):
    return _cal.expiring_contract_close(expiry)


def execution_window_refusal(expiry, t_ms):
    """None when an option on `expiry` may still be FILLED at `t_ms`; otherwise the named reason. The ONE definition of "the
    contract is trading", used at the final execution point of every entry and exit fill.

    The window is [09:15:00, close) IST on a session day, where `close` is the EXPIRING-contract close (15:30:00) on the contract's own
    expiry date and the ordinary derivatives close otherwise (15:45:00 from 2026-12-07, 15:40:00 before it; ev_v12_calendar
    SESSION_RULES). The close instant itself is already outside the window: at 15:30:00 an expiring contract no longer trades.
    Fails closed on a date the calendar does not cover."""
    try:
        t = ms_to_ist(t_ms)
        day = t.date()
        e = _cal._d(expiry)
        if day > e:
            return "CONTRACT_EXPIRED"
        if not _cal.DEFAULT_CALENDAR.is_session(day):
            return "NOT_A_TRADING_SESSION"
        close_s, rule = _cal.derivative_close_s(day, e)
    except _cal.CalendarUnavailable as err:
        return "CALENDAR_UNAVAILABLE:" + str(err)
    sod = t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6
    if sod < _cal.SESSION_OPEN_S:
        return "BEFORE_SESSION_OPEN"
    if sod >= close_s:
        return "CONTRACT_CEASED_TRADING" if day == e else "SESSION_CLOSED"
    return None


def tau_years(t_ms, expiry, calendar=None):
    """Trading-time years to expiry close on the b554 calendar; 2027 dates fail closed (CALENDAR_YEAR_NOT_COVERED)."""
    cal = calendar or _cal.DEFAULT_CALENDAR
    try:
        if not cal.is_session(expiry):
            raise StateRefused("EXPIRY_NOT_A_SESSION")
        secs = cal.trading_seconds(ms_to_ist(t_ms), expiry_close(expiry))
    except _cal.CalendarUnavailable as e:
        raise StateRefused("CALENDAR_UNAVAILABLE:" + str(e))
    if secs <= 0:
        raise StateRefused("AT_OR_AFTER_EXPIRY")
    return secs / YEAR_TRADING_SECONDS


def tick_points(identity, quotes):
    """Upstox option master tick_size is reported as 5.0 for a 0.05-point grid. Accept tick = raw/100 only when every
    observed price is on that grid; otherwise refuse (TICK_UNITS_UNVERIFIED)."""
    raw = identity.get("tick_size_raw")
    if raw is None or raw <= 0:
        raise StateRefused("TICK_UNAVAILABLE")
    tick = raw / 100.0
    for p in quotes:
        if p is not None and abs(round(p / tick) * tick - p) > 1e-6:
            raise StateRefused("TICK_UNITS_UNVERIFIED")
    return tick


def lot_units(identity, as_of):
    import contract_lot_table as _lot
    r = _lot.resolve_contract_lot("BNF", as_of, expiry=identity["expiry"], instrument_key=identity["instrument_key"],
                                  captured_contract_lot=identity["lot_size_master"])
    if not r.get("resolved") or not r.get("authoritative") or _num(r.get("lot_size")) != identity["lot_size_master"]:
        raise StateRefused("LOT_UNVERIFIED:" + str(r.get("unavailable_reason")))
    return {"lot_size": int(r["lot_size"]), "lot_source": r["lot_source"], "lot_table_version": r["lot_table_version"]}


def fee_identity(trade_date):
    try:
        return _fees.fee_identity(trade_date)
    except _fees.FeeUnavailable as e:
        raise StateRefused("FEES_UNAVAILABLE:" + str(e))


def session_timing(captures, day, cutoff_ms):
    """NFO session window from the latest causal /v2/market/timings/<day> body (diagnostic cross-check)."""
    rows = sorted(causal(captures, cutoff_ms, "/v2/market/timings/" + day), key=lambda c: c["receipt_ms"])
    if not rows:
        return {"status": "UNAVAILABLE"}
    for r in (rows[-1]["body"] or {}).get("data") or []:
        if r.get("exchange") == "NFO":
            return {"status": "OK", "nfo_start_ist": ms_to_ist(r["start_time"]).isoformat(),
                    "nfo_end_ist": ms_to_ist(r["end_time"]).isoformat(), "capture_id": rows[-1]["capture_id"]}
    return {"status": "NFO_ROW_MISSING"}


# ---------------------------------------------------------------------------- b554 authority + optional context
def b554_bnf_decision(snapshot):
    """b554 decisions come from the per-index authority by_index.BNF (blueprint L43-L44). The top-level verdict.action
    is hardcoded WAIT by _ia_apply_cutover (brain.py:27952-27959) and is never read as a decision."""
    ia = (snapshot or {}).get("snapshot_index_authority_primary") or (snapshot or {}).get("ia_primary") or {}
    bnf = (ia.get("by_index") or {}).get("BNF")
    if not isinstance(bnf, dict):
        raise StateRefused("B554_PER_INDEX_AUTHORITY_MISSING")
    view = (((snapshot or {}).get("verdict_by_index") or {}).get("BNF")) or {}
    return {"source": "by_index.BNF", "action": bnf.get("action"), "direction": bnf.get("direction"),
            "direction_strength": bnf.get("direction_strength") or view.get("direction_strength"),
            "verdict_by_index_bnf_action": view.get("action"), "analysis_ts": bnf.get("analysis_ts"),
            "decision_id": bnf.get("decision_id"), "candidate_ids": bnf.get("candidate_ids") or [],
            "top_level_action_ignored": (snapshot or {}).get("top_level_action")}


def optional_context(available=None, details=None):
    """Unreconciled optional context carries ZERO weight (blueprint L88, L111; owner 13:21). `details` holds the direct, provenance-carrying
    value of an input that matched (Upstox max pain): it is DISPLAYED and recorded, never a decision input until a matched chronological
    test supports it."""
    available = available or {}
    out = {"weights": {k: 0.0 for k in OPTIONAL_CONTEXT},
           "status": {k: ("UNRECONCILED_ZERO_WEIGHT" if k in available else "MISSING_ZERO_WEIGHT") for k in OPTIONAL_CONTEXT},
           "degraded_context_features": list(OPTIONAL_CONTEXT), "baseline": "core_price_iv_only"}
    if details:
        out["details"] = details
        for k, v in details.items():
            if isinstance(v, dict) and v.get("status") == "MATCHED":
                out["status"][k] = "MATCHED_ZERO_WEIGHT"
    return out


MAX_PAIN_ENDPOINT = "/v2/market/max-pain"
MAX_PAIN_MAX_AGE_S = 2 * 3600          # a max-pain bucket older than two buckets (bucket_interval 60) is not "the current observation"


def max_pain_direct(captures, expiry, cutoff_ms):
    """The UPSTOX max-pain value, used directly (owner 2026-12-07) -- never recomputed from the chain, never taken from another underlying or
    another expiry. It must match: underlying (BANK NIFTY index key), expiry (the contract's own), and the OBSERVATION: the response must have
    been received at or before the cutoff and the value is the latest intraday bucket whose time is at or before the cutoff on the request's
    date. Returns {status: MATCHED, value, bucket_ist, ...} or {status: UNAVAILABLE, reason} with the precise reason; never a fallback."""
    rows = sorted(causal(captures, cutoff_ms, MAX_PAIN_ENDPOINT), key=lambda c: c["receipt_ms"], reverse=True)
    if not rows:
        return {"status": "UNAVAILABLE", "reason": "MAX_PAIN_NOT_CAPTURED"}
    want = "%s-%s-%s" % (expiry[8:10], expiry[5:7], expiry[0:4])                  # Upstox reports expiry_date as DD-MM-YYYY
    seen_other = False
    for c in rows:
        data = (c["body"] or {}).get("data") if isinstance(c.get("body"), dict) else None
        if not isinstance(data, dict):
            continue
        if data.get("instrument_key") != INDEX_KEY:
            seen_other = True
            continue
        if data.get("expiry_date") != want:
            seen_other = True
            continue
        day = ms_to_ist(cutoff_ms).date()
        # The request names the DATE whose intraday buckets it asked for. A capture asked for another date can never be "the current observation",
        # whatever its receipt time (do not infer the date from the cutoff alone).
        rd = c.get("request_date")
        if rd is not None and rd != day.isoformat():
            seen_other = True
            continue
        best = None
        for b in data.get("insights") or []:
            try:
                hh, mm = str(b["time"]).split(":")
                t = datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=IST)
                mp = _num(b.get("max_pain"))
            except (KeyError, ValueError, TypeError):
                continue
            if mp is None or ist_to_ms(t) > cutoff_ms or ist_to_ms(t) > c["receipt_ms"]:
                continue
            if best is None or t > best[0]:
                best = (t, mp)
        if best is None:
            return {"status": "UNAVAILABLE", "reason": "MAX_PAIN_NO_CAUSAL_BUCKET", "capture_id": c["capture_id"]}
        age_s = (cutoff_ms - ist_to_ms(best[0])) / 1000.0
        if age_s > MAX_PAIN_MAX_AGE_S:
            return {"status": "UNAVAILABLE", "reason": "MAX_PAIN_BUCKET_NOT_CURRENT", "bucket_ist": best[0].isoformat(), "age_s": age_s,
                    "capture_id": c["capture_id"]}
        return {"status": "MATCHED", "value": best[1], "bucket_ist": best[0].isoformat(), "age_s": age_s, "expiry": expiry,
                "underlying": INDEX_KEY, "source": "UPSTOX_V2_MARKET_MAX_PAIN_DIRECT", "capture_id": c["capture_id"],
                "http_receipt_ms": c["receipt_ms"], "recomputed_from_chain": False}
    return {"status": "UNAVAILABLE", "reason": "MAX_PAIN_UNDERLYING_OR_EXPIRY_MISMATCH" if seen_other else "MAX_PAIN_BODY_UNUSABLE"}


# ---------------------------------------------------------------------------- state
def build_state(captures, *, instrument_key, cutoff_ms, rate=None, rate_provenance=None, use_futures_master=True,
                calendar=None, use_research_quote=False):
    """One exact-contract MarketState at the forecast cutoff, or a REFUSED record with ordered reason codes."""
    out = {"version": VERSION, "authority": "NONE_RESEARCH_ONLY", "instrument_key": instrument_key,
           "cutoff_ms": cutoff_ms, "cutoff_ist": ms_to_ist(cutoff_ms).isoformat(), "status": "REFUSED", "reasons": []}
    try:
        master = option_master(captures, cutoff_ms)
        ident = master.get(instrument_key)
        if ident is None:
            raise StateRefused("CONTRACT_NOT_IN_MASTER")
        out["identity"] = ident
        day = ms_to_ist(cutoff_ms).date().isoformat()
        out["tau_entry_years"] = tau_years(cutoff_ms, ident["expiry"], calendar)
        out["lot"] = lot_units(ident, day)
        out["fees"] = fee_identity(day)
        units = out["lot"]["lot_size"]
        if rate is None or rate_provenance is None:
            raise StateRefused("RATE_INPUT_MISSING")
        # Gemini B2: finite, non-boolean numeric rate with non-empty provenance.
        # Unit guard (live review 2026-12-08, documented basis): the rate is a DECIMAL FRACTION per annum (the PWA divides "% p.a." by 100). A value
        # >= 1.0 is an undivided percentage (6.1081 would mean 610 % p.a.) and a negative one would make the discount factor exceed 1; neither is a
        # rate this model can price with, so both are refused. The bound is deliberately the unit boundary, not an opinion about what rates are plausible.
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate):
            raise StateRefused("RATE_INVALID")
        if rate < 0.0 or rate >= 1.0:
            raise StateRefused("RATE_OUT_OF_RANGE")
        if not isinstance(rate_provenance, str) or not rate_provenance.strip():
            raise StateRefused("RATE_PROVENANCE_INVALID")
        cal_days = (expiry_close(ident["expiry"]) - ms_to_ist(cutoff_ms)).total_seconds() / 86400.0
        disc = math.exp(-float(rate) * cal_days / 365.0)
        out["discount"] = {"rate": float(rate), "rate_provenance": rate_provenance, "calendar_days": cal_days, "df": disc}
        # Mandatory Core components are evaluated independently so every missing input is reported (blueprint L88).
        try:
            out["spot"] = spot(captures, cutoff_ms)
        except StateRefused as e:
            out["reasons"].append("SPOT:" + str(e))
        try:
            if use_research_quote:
                q = research_quote(captures, instrument_key, cutoff_ms)
                if not (q["bid"] and q["ask"] and q["ask"] > q["bid"] > 0):
                    raise StateRefused("RESEARCH_QUOTE_NOT_TWO_SIDED")
                q["mid"] = (q["bid"] + q["ask"]) / 2.0
            else:
                q = exec_quote(captures, instrument_key, cutoff_ms, units=units)
            out["quote"] = {k: v for k, v in q.items() if k != "snapshot"}
            out["_snapshot"] = q.get("snapshot")
            out["tick_points"] = tick_points(ident, [q["bid"], q["ask"]])
        except StateRefused as e:
            out["reasons"].append("QUOTE:" + str(e))
        fwd, fwd_reasons, parity = None, [], None
        try:
            if not use_futures_master:
                raise StateRefused("FUTURES_MASTER_WITHHELD")
            fid = futures_identity(futures_master_rows(captures, cutoff_ms), ident["expiry"], cutoff_ms)
            fwd = futures_quote(captures, fid, cutoff_ms)
            fwd["futures_identity_source"] = fid.get("source")
            fwd["futures_trading_symbol"] = fid.get("trading_symbol")
        except StateRefused as e:
            fwd_reasons.append("FUTURES:" + str(e))
        strikes = sorted({m["strike"] for m in master.values() if m["expiry"] == ident["expiry"]})
        anchor = (fwd or {}).get("forward") or (out.get("spot") or {}).get("spot")
        try:
            if anchor is None:
                raise StateRefused("NO_SPOT_FOR_STRIKE_ANCHOR")
            ks = min(strikes, key=lambda k: (abs(k - anchor), k))
            p0 = parity_forward(captures, master, ident["expiry"], ks, cutoff_ms, discount=disc)
            k0 = min(strikes, key=lambda k: (abs(k - p0["forward"]), k))
            parity = p0 if k0 == ks else parity_forward(captures, master, ident["expiry"], k0, cutoff_ms, discount=disc)
        except StateRefused as e:
            fwd_reasons.append("PARITY:" + str(e))
        if fwd is None and parity is not None:
            fwd = parity
        elif fwd is not None and parity is not None:
            fwd["parity_crosscheck"] = {"forward": parity["forward"], "parity_strike": parity["parity_strike"],
                                        "futures_minus_parity_points": fwd["forward"] - parity["forward"]}
        if fwd is None:
            out["reasons"].append("FORWARD:MISSING_FORWARD|" + "|".join(fwd_reasons))
        else:
            fwd["fallback_reasons"] = fwd_reasons
            out["forward"] = fwd
        if out["reasons"]:
            raise StateRefused(None)
        out["optional_context"] = optional_context(details={"max_pain": max_pain_direct(captures, ident["expiry"], cutoff_ms)})
        out["status"] = "RESEARCH_ONLY" if use_research_quote else "OK"
    except StateRefused as e:
        if e.args and e.args[0] is not None:
            out["reasons"].append(str(e))
        out["status"] = "REFUSED"
    return out
