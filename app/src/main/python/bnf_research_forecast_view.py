"""Bounded display of dated expiry projections transported inside the verified V2 payload."""
import math
import re
from datetime import date
from bnf_market_state_v1 import ms_to_ist
from ev_v12_calendar import derivative_close_s, DEFAULT_CALENDAR

MODEL = "conditioned_expiry"
V10_MODEL = "v10_five_minute_control"
CONTRACT = re.compile(r"NSE_FO\|[0-9]{1,12}")
DIGEST = re.compile(r"[a-f0-9]{64}")


def validate(packet, session, produced):
    if not isinstance(packet, dict) or packet.get("model") not in (MODEL, V10_MODEL) or packet.get("session") != session:
        raise ValueError("forecast session or model")
    issued = packet.get("sealed_ms")
    origin = packet.get("origin_ms")
    if type(issued) is not int or type(origin) is not int or not 0 < origin <= issued <= produced:
        raise ValueError("forecast chronology")
    if not DIGEST.fullmatch(str(packet.get("journal_sha256",""))):
        raise ValueError("forecast digest")
    expiry = date.fromisoformat(packet["expiry"])
    session_date = date.fromisoformat(session)
    if expiry < session_date or not DEFAULT_CALENDAR.is_session(session_date) or not DEFAULT_CALENDAR.is_session(expiry):
        raise ValueError("forecast expiry or session")
    if packet["model"] == V10_MODEL and (ms_to_ist(origin).date() >= session_date or ms_to_ist(issued).date() >= session_date):
        raise ValueError("V10 benchmark requires a previous-session seal")
    pairs, clocks = packet["pairs"], packet["clocks"]
    if not isinstance(pairs,list) or not 1<=len(pairs)<=64 or not isinstance(clocks,list) or not 1<=len(clocks)<=96:
        raise ValueError("forecast dimensions")
    seen=set()
    strikes=set()
    for strike,call,put in pairs:
        if type(strike) not in (int,float) or not math.isfinite(strike) or strike<=0 or strike in strikes:
            raise ValueError("forecast strike")
        strikes.add(strike)
        for k in (call,put):
            if not isinstance(k,str) or not CONTRACT.fullmatch(k) or k in seen:
                raise ValueError("forecast contract")
            seen.add(k)
    prev = issued
    close,_ = derivative_close_s(session,expiry)
    for target,bands in clocks:
        if type(target) is not int or target<=prev or not isinstance(bands,list) or len(bands)!=len(pairs):
            raise ValueError("forecast target")
        local = ms_to_ist(target)
        clock = local.hour*3600+local.minute*60+local.second
        if local.date()!=session_date or not 9*3600+15*60<=clock<close:
            raise ValueError("forecast trading clock")
        prev=target
        for band in bands:
            if len(band)!=6 or any(type(v) not in (float,int) or not math.isfinite(v) or v<0 for v in band):
                raise ValueError("forecast quantiles")
            if not (band[0]<=band[1]<=band[2] and band[3]<=band[4]<=band[5]):
                raise ValueError("forecast quantile order")
    return {k:packet[k] for k in ("model","session","expiry","origin_ms","sealed_ms","journal_sha256","pairs","clocks")}


def upcoming(packet, now):
    if type(now) is not int or now<packet["sealed_ms"] or ms_to_ist(now).date().isoformat()!=packet["session"]:
        return None
    for target,bands in packet["clocks"]:
        if target>now:
            return dict(model=packet["model"], scope="RESEARCH_PROJECTION", session=packet["session"], expiry=packet["expiry"],
                        origin_ms=packet["origin_ms"],sealed_ms=packet["sealed_ms"],target_ms=target,
                        journal_sha256=packet["journal_sha256"], pairs=packet["pairs"], premium_quantiles=bands)
    return None
