"""Research-only matured labels from exact owner-restored synchronized shadow seals.

Input is the immutable packed file restored from the verified owner manifest,
not a phone display or an unverified URL. Hash and owner are rechecked; target
window is fixed to first available seal in [target, target+60s].
Missing marks are unknown, not zero, and no fit or trade is authorized here.
"""
import gzip
import hashlib
import io
import json
import math
import re
from pathlib import Path
import bnf_candidate_audit_v2 as audit
import bnf_sync_shadow_review_v2 as sync

TARGET_WINDOW_MS = 60_000
NAME = re.compile(r"(\d{1,16})_([a-f0-9]{64})\.json\.gz")


def read_seal(path, owner):
    path = Path(path)
    m = NAME.fullmatch(path.name)
    if not m or not 0 < path.stat().st_size <= audit.MAX_COMPRESSED:
        raise ValueError("SEAL_NAME_OR_SIZE_INVALID")
    packed = path.read_bytes()
    if hashlib.sha256(packed).hexdigest() != m[2]:
        raise ValueError("SEAL_HASH_MISMATCH")
    with gzip.GzipFile(fileobj=io.BytesIO(packed)) as f:
        raw = f.read(audit.MAX_RAW+1)
    if len(raw) > audit.MAX_RAW:
        raise ValueError("SEAL_RAW_CAP")
    doc = json.loads(raw)
    if (doc.get("schema") != sync.SCHEMA or doc.get("authority") != sync.AUTHORITY
            or doc.get("owner_id") != owner or doc.get("issued_ms") != int(m[1])
            or doc.get("cutoff_ms") != int(m[1])):
        raise ValueError("SEAL_OWNER_OR_IDENTITY_INVALID")
    return dict(doc, seal_sha256=m[2])


def _origin(doc):
    capture = doc.get("capture", {})
    ms = capture.get("receipt_ms")
    issued = doc.get("issued_ms")
    surface = doc.get("surface", {})
    if (type(ms) is not int or type(issued) is not int or
            type(capture.get("request_started_ms")) is not int or
            not capture["request_started_ms"] <= ms <= issued or surface.get("cutoff_ms") != ms):
        return None
    exp = surface.get("expiries", {}).get(doc.get("expiry"), {})
    if exp.get("status") != "RESEARCH_ONLY":
        return None
    return ms, issued, exp


def _pair(row):
    try:
        if row.get("status") != "SUPPORTED":
            return None
        keys = tuple(row["keys"][s][0] for s in ("CE", "PE"))
        if any(len(row["keys"][s]) != 1 for s in ("CE", "PE")) or keys[0] == keys[1]:
            return None
        books = []
        for side in ("ce", "pe"):
            q = row[side]
            bid, ask = q["bid"], q["ask"]
            if not all(type(x) in (int, float) and math.isfinite(x) for x in (bid, ask)) or not 0 < bid <= ask:
                return None
            books.append({"bid": bid, "ask": ask, "mid": (bid+ask)/2})
        return keys, books
    except (KeyError, TypeError, IndexError):
        return None


def mature(origin, candidates, *, asof_ms):
    f = origin.get("forecast", {})
    base = _origin(origin)
    target = f.get("target_ms")
    if (base is None or f.get("status") != "RESEARCH_ONLY" or type(target) is not int
            or target != base[0]+sync.HORIZON_MS or not base[1] < target):
        return {"status": "ORIGIN_NOT_SEALED_FORECAST", "labels": []}
    if asof_ms < target + TARGET_WINDOW_MS:
        return {"status": "TARGET_WINDOW_NOT_MATURED", "labels": []}
    grid = f["repricing"]["scenarios"][0]["strikes"]
    old = {r["strike"]: _pair(r) for r in base[2]["rows"]}
    eligible = []
    for d in candidates:
        o = _origin(d)
        if (o is not None and d.get("owner_id") == origin.get("owner_id")
                and d.get("expiry") == origin.get("expiry")
                and target <= o[0] <= target+TARGET_WINDOW_MS and o[1] <= asof_ms):
            eligible.append((o[0], o[1], d["seal_sha256"], d, o[2]))
    # Freeze the first available entire target surface, not the best quote per strike.
    selected = min(eligible, key=lambda x: x[:3]) if eligible else None
    new = {r["strike"]: _pair(r) for r in selected[4]["rows"]} if selected else {}
    # Do not substitute a different exact contract at the same displayed strike.
    labels = []
    for k in grid:
        a, b = old.get(k), new.get(k)
        status = "MATCHED_MARK" if a and b and a[0] == b[0] else (
            "TARGET_SEAL_MISSING" if selected is None else "EXACT_PAIR_UNAVAILABLE")
        row = {"strike": k, "status": status, "keys": a[0] if a else None}
        if status == "MATCHED_MARK":
            row.update(origin_books=a[1], target_books=b[1])
        labels.append(row)
    return {"status": "MATURED_RESEARCH_ONLY", "authority": sync.AUTHORITY,
            "expiry": origin["expiry"], "origin_sha256": origin["seal_sha256"], "target_ms": target,
            "target_sha256": selected[2] if selected else None,
            "target_receipt_ms": selected[0] if selected else None,
            "expected_pairs": len(grid), "matched_pairs": sum(r["status"] == "MATCHED_MARK" for r in labels),
            "labels": labels, "execution_claim": "NONE_MARKS_NOT_FILLS"}
