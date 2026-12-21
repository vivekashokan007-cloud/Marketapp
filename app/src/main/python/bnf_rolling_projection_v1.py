"""Verified research projections refreshed independently of daily decision artifacts."""
import hashlib
import json
import math
import os
from datetime import date

from bnf_market_state_v1 import ms_to_ist
from bnf_research_forecast_view import CONTRACT, DIGEST
from ev_v12_calendar import DEFAULT_CALENDAR, derivative_close_s
from local_lock_v1 import FileLock, LockTimeout

FORMAT = "bnf_rolling_projection_v1"
CACHE = "bnf_research_projection_cache"
MAX_BYTES = 1048576
REFRESH_MS = 300000


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def validate(packet, session, now_ms):
    if not isinstance(packet, dict) or packet.get("format") != FORMAT or packet.get("scope") != "RESEARCH_ONLY":
        raise ValueError("projection format or scope")
    body = {key: value for key, value in packet.items() if key != "sha256"}
    if packet.get("sha256") != digest(body):
        raise ValueError("projection digest")
    today = date.fromisoformat(session)
    expiry = date.fromisoformat(packet["expiry"])
    if packet["session"] != session or today > expiry or not DEFAULT_CALENDAR.is_session(today):
        raise ValueError("projection session")
    if not DEFAULT_CALENDAR.is_session(expiry):
        raise ValueError("projection expiry")
    clocks = [packet[key] for key in ("origin_ms", "input_cutoff_ms", "issued_ms")]
    if (any(type(value) is not int for value in clocks) or type(now_ms) is not int
            or not 0 < clocks[0] <= clocks[1] <= clocks[2] <= now_ms
            or ms_to_ist(clocks[0]).date() != today or ms_to_ist(clocks[2]).date() != today):
        raise ValueError("projection chronology")
    if any(not DIGEST.fullmatch(str(packet[key])) for key in ("input_sha256", "model_sha256")):
        raise ValueError("projection provenance")
    pairs, targets = packet["pairs"], packet["clocks"]
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= 64 or not isinstance(targets, list) or not 1 <= len(targets) <= 1024:
        raise ValueError("projection dimensions")
    strikes, keys = set(), set()
    for strike, call, put in pairs:
        if type(strike) not in (int, float) or not math.isfinite(strike) or strike <= 0 or strike in strikes:
            raise ValueError("projection strike")
        strikes.add(strike)
        for key in (call, put):
            if not isinstance(key, str) or not CONTRACT.fullmatch(key) or key in keys:
                raise ValueError("projection contract")
            keys.add(key)
    previous = packet["issued_ms"]
    for target, bands in targets:
        if type(target) is not int or target <= previous:
            raise ValueError("projection target order")
        local = ms_to_ist(target)
        close, _ = derivative_close_s(local.date().isoformat(), packet["expiry"])
        seconds = local.hour * 3600 + local.minute * 60 + local.second
        if not today <= local.date() <= expiry or not DEFAULT_CALENDAR.is_session(local.date()) or not 33300 <= seconds < close:
            raise ValueError("projection trading clock")
        if not isinstance(bands, list) or len(bands) != len(pairs):
            raise ValueError("projection band dimensions")
        for band in bands:
            if (not isinstance(band, list) or len(band) != 6
                    or any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in band)
                    or not band[0] <= band[1] <= band[2] or not band[3] <= band[4] <= band[5]):
                raise ValueError("projection quantiles")
        previous = target
    if len(canonical(packet).encode()) > MAX_BYTES:
        raise ValueError("projection byte limit")
    return packet


def validate_current(packet, session, now_ms):
    checked = validate(packet, session, now_ms)
    if checked.get("issue_basis") != "CURRENT_ISSUANCE":
        raise ValueError("projection requires current issuance")
    if checked["issued_ms"] - checked["origin_ms"] > 120000:
        raise ValueError("projection source stale at issuance")
    return checked


def install(files_dir, text, now_ms, session):
    from bnf_paper_entry_v1 import _atomic_write
    try:
        if not isinstance(text, str) or len(text.encode()) > MAX_BYTES:
            raise ValueError("projection byte limit")
        packet = validate_current(json.loads(text), session, now_ms)
        from bnf_joint_cache_v1 import decode_issue
        capsules = decode_issue(packet)
        receipt = {"sha256": packet["sha256"], "capsule_sha256": [c["sha256"] for c, _ in capsules]}
        if ms_to_ist(now_ms).date().isoformat() != session:
            raise ValueError("projection arrival session")
        directory = os.path.join(files_dir, CACHE)
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, session + ".json")
        with FileLock(path + ".lock"):
            old = read_document(path)
            prior = None
            if old:
                try:
                    prior = validate_current(old["packet"], session, now_ms)
                    if type(old["installed_ms"]) is not int:
                        prior = None
                except (ValueError, KeyError, TypeError, OverflowError):
                    prior = None
            if prior:
                if prior["sha256"] == packet["sha256"]:
                    return {"status": "ALREADY_INSTALLED", "installed_ms": old["installed_ms"], **receipt}
                if packet["origin_ms"] < prior["origin_ms"] or packet["issued_ms"] < prior["issued_ms"]:
                    return {"status": "REFUSED", "reason": "OLDER_PROJECTION"}
                if packet["issued_ms"] == prior["issued_ms"]:
                    return {"status": "REFUSED", "reason": "CONFLICTING_ISSUE"}
            _atomic_write(path, canonical({"packet": packet, "installed_ms": now_ms}))
        return {"status": "INSTALLED", "installed_ms": now_ms, **receipt}
    except (ValueError, KeyError, TypeError, OverflowError, OSError, LockTimeout) as error:
        return {"status": "REFUSED", "reason": str(error)[:120]}


def read_document(path):
    try:
        if os.path.getsize(path) > MAX_BYTES + 128:
            return None
        with open(path, encoding="utf-8") as handle:
            result = json.load(handle)
        return result if isinstance(result, dict) else None
    except (OSError, ValueError):
        return None


def view(files_dir, session, now_ms):
    path = os.path.join(files_dir, CACHE, session + ".json")
    document = read_document(path)
    if document is None:
        return {"status": "MISSING"}
    try:
        installed = document["installed_ms"]
        if type(installed) is not int or installed > now_ms:
            return {"status": "NOT_YET_INSTALLED"}
        packet = validate_current(document["packet"], session, now_ms)
        if ms_to_ist(now_ms).date().isoformat() != session:
            return {"status": "SESSION_ENDED"}
        upcoming = [(target, bands) for target, bands in packet["clocks"] if target > now_ms]
        if not upcoming:
            return {"status": "MATURED"}
        target, bands = upcoming[0]
        return {"status": "AVAILABLE" if now_ms - packet["issued_ms"] < REFRESH_MS else "REFRESH_DUE",
                "scope": "RESEARCH_ONLY", "origin_ms": packet["origin_ms"], "issued_ms": packet["issued_ms"],
                "installed_ms": installed, "sha256": packet["sha256"], "expiry": packet["expiry"],
                "target_ms": target, "premium_quantiles": bands, "pairs": packet["pairs"],
                "remaining_clocks": len(upcoming), "last_target_ms": upcoming[-1][0]}
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return {"status": "INVALID_CACHE"}
