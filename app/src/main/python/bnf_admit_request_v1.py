"""Decision-bound Paper admission requests (the Trade-card tap).

A tap is bound to the exact decision ID and exact legs the owner was shown. It is consumed ONCE, durably:
the ledger entry is written (fsync + atomic replace, under an exclusive file lock) before any admission is attempted
and completed after, so a restart, a replayed tap or a retried upload can never produce a second admission. A request
can only ever admit its own decision: if the recommendation has since changed (different legs, or WAIT), the request
expires and nothing is opened. All economics (fresh exact-contract V3 fills, affordability, risk, margin) are
re-validated by the admission call itself at the time it runs; this module only decides WHICH decision may be tried.

Ledger statuses: PENDING (transient evidence problem, retried each poll while the decision is still admissible) ->
ADMITTED | REFUSED:<reason> | EXPIRED_TRADE_CHANGED | EXPIRED_STALE | REJECTED_UNKNOWN_DECISION | REJECTED_LEGS_MISMATCH.
Terminal states are never revisited.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager

try:
    import fcntl
except ImportError:                                  # pragma: no cover (non-POSIX)
    fcntl = None

VERSION = "bnf_admit_request_v1"
LEDGER_FILE = "bnf_admit_requests_v1.json"
LOCK_FILE = "bnf_admit_requests_v1.lock"
PENDING, ADMITTED = "PENDING", "ADMITTED"
TERMINAL_PREFIXES = ("ADMITTED", "REFUSED", "EXPIRED", "REJECTED")
MAX_ENTRIES = 200
_ID = re.compile(r"^bnfd1_[0-9a-f]{24}$")
_SIG = re.compile(r"^bnfls1_[0-9a-f]{16}$")


def is_terminal(status):
    return isinstance(status, str) and status.startswith(TERMINAL_PREFIXES)


@contextmanager
def _locked(files_dir):
    os.makedirs(files_dir, exist_ok=True)
    fh = open(os.path.join(files_dir, LOCK_FILE), "a+")
    try:
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _read(files_dir):
    try:
        with open(os.path.join(files_dir, LEDGER_FILE), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        if isinstance(doc, dict) and isinstance(doc.get("requests"), dict):
            return doc
    except (OSError, ValueError):
        pass
    return {"version": VERSION, "requests": {}, "by_decision": {}}


def _write(files_dir, doc):
    if len(doc["requests"]) > MAX_ENTRIES:                       # bounded: drop the oldest terminal entries only
        old = sorted((e["requested_ms"], k) for k, e in doc["requests"].items() if is_terminal(e["status"]))
        for _, k in old[: len(doc["requests"]) - MAX_ENTRIES]:
            ent = doc["requests"].pop(k)
            doc["by_decision"].pop(ent["decision_id"], None)
    doc["version"] = VERSION
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=files_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, sort_keys=True, separators=(",", ":")))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(files_dir, LEDGER_FILE))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _stamp(ent, status, now_ms, reason=None, **extra):
    ent["status"] = status
    ent["updated_ms"] = now_ms
    if reason is not None:
        ent["reason"] = reason
    ent.update(extra)
    ent["history"].append({"ms": now_ms, "status": status, "reason": reason, "detail": json.loads(json.dumps(ent.get("detail")))})


def _classify(result):
    """Map an admission attempt to (status, reason). Transient evidence problems stay PENDING; everything the economics
    or the decision's own age rules refuse is terminal."""
    st, reason = result.get("status"), result.get("reason") or ""
    if st in ("ADMITTED", "ALREADY_ADMITTED"):
        return ADMITTED, None
    if st == "ADMISSION_PENDING":
        return PENDING, "AWAITING_SERVER_ADMISSION"      # the tap is NOT an admission until the server accepts it; retried each tick, becomes ADMITTED then
    if reason.startswith(("DECISION_", "DECISION")):
        return "EXPIRED_STALE", reason
    if reason.startswith(("ADMISSION_EVIDENCE_INVALID", "AVAILABLE_FUNDS_")):
        return PENDING, reason                       # quotes / margin / funds can arrive while the decision is still valid
    return "REFUSED", reason or "ADMISSION_REFUSED"


def _attempt(ent, decision, now_ms, admit_fn):
    result = admit_fn(decision, now_ms)
    status, reason = _classify(result)
    ent.pop("detail", None)
    if isinstance(result.get("detail"), dict):
        ent["detail"] = result["detail"]
    if status == ADMITTED:
        _stamp(ent, ADMITTED, now_ms, plan_id=result.get("plan_id"), admission_id=result.get("admission_id"))
    elif status == PENDING:
        _stamp(ent, PENDING, now_ms, reason)
    else:
        _stamp(ent, status if status != "REFUSED" else "REFUSED", now_ms, reason)
    return result


def request(files_dir, req, now_ms, *, load_decision, current_signature, decision_signature, admit_fn, attempt=True, source="MANUAL"):
    """Register and (once) act on a tap. `req` = {decision_id, legs_signature}. Returns the ledger entry.
    A second tap on the same decision returns the existing entry unchanged (replayed=True)."""
    did, sig = (req or {}).get("decision_id"), (req or {}).get("legs_signature")
    if not isinstance(did, str) or not _ID.match(did) or not isinstance(sig, str) or not _SIG.match(sig):
        return {"status": "REJECTED_MALFORMED_REQUEST", "reason": "decision_id/legs_signature invalid"}
    with _locked(files_dir):
        doc = _read(files_dir)
        rid = doc["by_decision"].get(did)
        if rid and rid in doc["requests"]:
            old = doc["requests"][rid]
            # A new explicit owner tap can take over an unprocessed automatic
            # request for the exact same trade, including after auto is disabled.
            if (source == "MANUAL" and old.get("source") == "AUTO" and old.get("status") == PENDING
                    and old.get("legs_signature") == sig):
                old["source"] = "MANUAL"
                _stamp(old, PENDING, now_ms, "OWNER_TAP_TAKES_OVER_AUTO_REQUEST")
                _write(files_dir, doc)
            return dict(old, replayed=True)
        rid = "areq_" + hashlib.sha256(did.encode()).hexdigest()[:16]
        ent = {"request_id": rid, "decision_id": did, "legs_signature": sig, "requested_ms": now_ms,
               "updated_ms": now_ms, "status": PENDING, "reason": None, "source":source,
               "history": [{"ms": now_ms, "status": PENDING, "reason": "REGISTERED"}]}
        doc["requests"][rid] = ent
        doc["by_decision"][did] = rid
        _write(files_dir, doc)                                   # durable intent BEFORE any admission side effect
        dec = load_decision(did)
        if dec is None:
            _stamp(ent, "REJECTED_UNKNOWN_DECISION", now_ms, "DECISION_NOT_FOUND")
        elif decision_signature(dec) != sig:
            _stamp(ent, "REJECTED_LEGS_MISMATCH", now_ms, "DISPLAYED_LEGS_DO_NOT_MATCH_DECISION")
        elif current_signature is not None and current_signature != sig:
            _stamp(ent, "EXPIRED_TRADE_CHANGED", now_ms, "RECOMMENDATION_CHANGED_BEFORE_ADMISSION")
        elif attempt:
            _attempt(ent, dec, now_ms, admit_fn)
        _write(files_dir, doc)
        return dict(ent, replayed=False)


def process_pending(files_dir, now_ms, *, load_decision, current_signature, admit_fn, only=None, allow_automatic=True):
    """Per poll: every PENDING request is either retried (the recommendation still has the tapped legs and the
    decision is still admissible) or expired. Returns the entries that changed this call."""
    changed = []
    with _locked(files_dir):
        doc = _read(files_dir)
        for ent in doc["requests"].values():
            if ent["status"] != PENDING or (only is not None and ent["decision_id"] != only):
                continue
            if ent.get("source") == "AUTO" and not allow_automatic:
                continue
            dec = load_decision(ent["decision_id"])
            if dec is None:
                _stamp(ent, "REJECTED_UNKNOWN_DECISION", now_ms, "DECISION_NOT_FOUND")
            elif current_signature != ent["legs_signature"]:
                _stamp(ent, "EXPIRED_TRADE_CHANGED", now_ms, "RECOMMENDATION_CHANGED_BEFORE_ADMISSION")
            else:
                _attempt(ent, dec, now_ms, admit_fn)
            changed.append(dict(ent))
        if changed:
            _write(files_dir, doc)
    return changed


def get(files_dir, decision_id):
    with _locked(files_dir):
        doc = _read(files_dir)
    rid = doc["by_decision"].get(decision_id)
    return doc["requests"].get(rid) if rid else None


def all_entries(files_dir):
    with _locked(files_dir):
        return list(_read(files_dir)["requests"].values())
