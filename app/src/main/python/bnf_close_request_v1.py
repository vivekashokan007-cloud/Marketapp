"""Durable manual-close requests ("Close now") for BNF Paper positions.

A request is registered once per plan (idempotent), BEFORE any quote is fetched, and survives restarts. Statuses:
  PENDING   registered, not yet acted on
  CONSUMED  the exit intent (EXIT_MANUAL) is durably recorded in the plan store; the close is retried every tick until both
            legs can fill (a spread leg without an executable quote keeps it pending; never a one-leg close)
  CLOSED    the paired close happened (the plan store holds the single economic close; this only mirrors it)
  REJECTED_UNKNOWN_PLAN / REJECTED_ALREADY_CLOSED / REJECTED_NOT_CLOSABLE (e.g. the contract already ceased trading at 15:30)
The economic single-close guarantee lives in plans.close (close_id is deterministic, a repeat returns the original close); this
ledger only guarantees the owner's intent is recorded once and acknowledged after durable consumption.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager

try:
    import fcntl
except ImportError:                                  # pragma: no cover
    fcntl = None

VERSION = "bnf_close_request_v1"
LEDGER_FILE = "bnf_close_requests_v1.json"
LOCK_FILE = "bnf_close_requests_v1.lock"
ACTIVE = ("PENDING", "CONSUMED")
_ID = re.compile(r"^bnfd1_[0-9a-f]{24}$")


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
    return {"version": VERSION, "requests": {}}


def _write(files_dir, doc):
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


def request(files_dir, plan_id, now_ms, *, plan_status):
    """Register (once) the owner's request to close `plan_id`. `plan_status` is the plan's current status or None if unknown."""
    if not isinstance(plan_id, str) or not _ID.match(plan_id):
        return {"status": "REJECTED_MALFORMED_REQUEST"}
    with _locked(files_dir):
        doc = _read(files_dir)
        ex = doc["requests"].get(plan_id)
        if ex is not None:
            return dict(ex, replayed=True)
        if plan_status is None:
            ent = {"plan_id": plan_id, "requested_ms": now_ms, "updated_ms": now_ms, "status": "REJECTED_UNKNOWN_PLAN"}
        elif plan_status == "CLOSED":
            ent = {"plan_id": plan_id, "requested_ms": now_ms, "updated_ms": now_ms, "status": "REJECTED_ALREADY_CLOSED"}
        elif plan_status not in ("OPEN", "EXIT_PENDING"):
            ent = {"plan_id": plan_id, "requested_ms": now_ms, "updated_ms": now_ms, "status": "REJECTED_NOT_CLOSABLE",
                   "reason": plan_status}
        else:
            ent = {"plan_id": plan_id, "requested_ms": now_ms, "updated_ms": now_ms, "status": "PENDING"}
        ent["history"] = [{"ms": now_ms, "status": ent["status"]}]
        doc["requests"][plan_id] = ent
        _write(files_dir, doc)
        return dict(ent, replayed=False)


def get(files_dir, plan_id):
    with _locked(files_dir):
        return _read(files_dir)["requests"].get(plan_id)


def active(files_dir):
    with _locked(files_dir):
        return [e for e in _read(files_dir)["requests"].values() if e["status"] in ACTIVE]


def mark(files_dir, plan_id, status, now_ms, **extra):
    with _locked(files_dir):
        doc = _read(files_dir)
        e = doc["requests"].get(plan_id)
        if e is None or e["status"] == status or e["status"] == "CLOSED":
            return e
        e["status"], e["updated_ms"] = status, now_ms
        e.update(extra)
        e["history"].append({"ms": now_ms, "status": status})
        _write(files_dir, doc)
        return dict(e)
