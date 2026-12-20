"""Research-only matured labels from exact owner-restored synchronized shadow seals.

Input is the immutable packed file restored from the verified owner manifest,
not a phone display or an unverified URL. Hash and owner are rechecked; target
window is fixed to first available seal in [target, target+60s].
Missing marks are unknown, not zero, and no fit or trade is authorized here.
"""
import base64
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
DERIVED_LATE_SCHEMA = "mr.bnf.automatic_late_derived_review.v1"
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
    if not isinstance(doc, dict):
        raise ValueError("SEAL_DOCUMENT_INVALID")
    if (doc.get("schema") != sync.SCHEMA or doc.get("authority") != sync.AUTHORITY
            or doc.get("owner_id") != owner or doc.get("issued_ms") != int(m[1])
            or doc.get("cutoff_ms") != int(m[1])):
        raise ValueError("SEAL_OWNER_OR_IDENTITY_INVALID")
    cap = doc.get("capture", {})
    if not isinstance(cap,dict):
        raise ValueError("SEAL_CAPTURE_INVALID")
    if cap.get("status") == "HTTP_RESPONSE":
        try:
            body = base64.b64decode(cap["body_b64"],validate=True)
            if (len(body) != cap["body_bytes"] or len(body) > sync.MAX_BODY or
                    hashlib.sha256(body).hexdigest() != cap["sha256"]):
                raise ValueError("SEAL_CAPTURE_HASH_MISMATCH")
        except (KeyError, TypeError) as exc:
            raise ValueError("SEAL_CAPTURE_INVALID") from exc
    return dict(doc, seal_sha256=m[2])


def finite(x):
    return type(x) in (float,int) and math.isfinite(x)


def surface_rows(exp):
    rows = exp["rows"]
    if not isinstance(rows,list) or not 0 < len(rows) <= 31:
        raise ValueError("SURFACE_ROWS_INVALID")
    out = {}
    for row in rows:
        k = row["strike"]
        if not finite(k) or k <= 0 or k in out:
            raise ValueError("SURFACE_STRIKE_AMBIGUOUS")
        out[k] = row
    return out


def _origin(doc):
    try:
        capture = doc["capture"]
        ms = capture["receipt_ms"]
        issued = doc["issued_ms"]
        surface = doc["surface"]
        schema_ok = doc.get("schema") == sync.SCHEMA or (
            doc.get("schema") == DERIVED_LATE_SCHEMA and
            doc.get("evidence_source") == "DERIVED_AUTOMATIC_LATE_ORIGINALS_NOT_SHADOW_SEAL")
        if (not schema_ok or doc.get("authority") != sync.AUTHORITY or
                type(ms) is not int or type(issued) is not int or doc["cutoff_ms"] != issued or
                capture.get("status") != "HTTP_RESPONSE" or capture.get("http_status") != 200 or
                type(capture["request_started_ms"]) is not int or
                not 0 < capture["request_started_ms"] <= ms <= issued or surface["cutoff_ms"] != ms):
            return None
        exp = surface["expiries"][doc["expiry"]]
        if exp["status"] != "RESEARCH_ONLY":
            return None
        surface_rows(exp)
        return ms, issued, exp
    except (KeyError,TypeError,ValueError,AttributeError):
        return None


def _pair(row):
    try:
        if row.get("status") != "SUPPORTED":
            return None
        keys = tuple(row["keys"][s][0] for s in ("CE", "PE"))
        if any(len(row["keys"][s]) != 1 for s in ("CE", "PE")) or keys[0] == keys[1] or not all(isinstance(k,str) and k.startswith("NSE_FO|") for k in keys):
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
    try:
        # Keep the original requested denominator, not only the surviving priced strikes.
        repricing = f["repricing"]
        scenario, = repricing["scenarios"]
        grid = scenario["strikes"]
        requested = repricing["requested_strikes"]
        if (f["model"] != "UNCHANGED_FORWARD_FROZEN_IV_BASELINE" or scenario["weight"] != 1 or
                not 3 <= len(grid) <= len(requested) <= 31 or
                not all(finite(k) and k > 0 for k in requested) or
                sorted(set(requested)) != requested or sorted(set(grid)) != grid or
                not set(grid).issubset(requested) or len(scenario["ce"]) != len(grid) or
                len(scenario["pe"]) != len(grid) or
                not all(finite(p) and p >= 0 for p in scenario["ce"]+scenario["pe"])):
            raise ValueError("FORECAST_GRID_INVALID")
        baseline = dict(zip(grid,zip(scenario["ce"],scenario["pe"])))
        old = {k:_pair(r) for k,r in surface_rows(base[2]).items()}
    except (KeyError,ValueError,TypeError,AttributeError):
        return {"status":"ORIGIN_FORECAST_INVALID","labels":[]}
    eligible = []
    for d in candidates:
        o = _origin(d)
        if (o is not None and d.get("owner_id") == origin.get("owner_id")
                and d.get("expiry") == origin.get("expiry")
                and target <= o[0] <= target+TARGET_WINDOW_MS and o[1] <= asof_ms):
            eligible.append((o[0], o[1], d["seal_sha256"], d, o[2]))
    # Freeze the first available entire target surface, not the best quote per strike.
    selected = min(eligible, key=lambda x: x[:3]) if eligible else None
    new = {k:_pair(r) for k,r in surface_rows(selected[4]).items()} if selected else {}
    labels = []
    for k in requested:
        a, b = old.get(k), new.get(k)
        status = ("ORIGIN_FORECAST_UNAVAILABLE" if k not in baseline else
                  "MATCHED_MARK" if a and b and a[0] == b[0] else
                  "TARGET_SEAL_MISSING" if selected is None else "EXACT_PAIR_UNAVAILABLE")
        row = {"strike": k, "status": status, "keys": a[0] if a else None}
        if k in baseline:
            row["baseline_marks"] = list(baseline[k])
        if status == "MATCHED_MARK":
            row.update(origin_books=a[1], target_books=b[1])
        labels.append(row)
    return {"status": "MATURED_RESEARCH_ONLY", "authority": sync.AUTHORITY,
            "expiry": origin["expiry"], "origin_sha256": origin["seal_sha256"],
            "origin_receipt_ms":base[0], "origin_issued_ms":base[1], "target_ms": target,
            "target_sha256": selected[2] if selected else None,
            "target_receipt_ms": selected[0] if selected else None,
            "target_issued_ms":selected[1] if selected else None,
            "label_known_ms":max(target+TARGET_WINDOW_MS,selected[1]) if selected else None,
            "expected_pairs": len(requested), "matched_pairs": sum(r["status"] == "MATCHED_MARK" for r in labels),
            "labels": labels, "execution_claim": "NONE_MARKS_NOT_FILLS"}
