"""Durable, idempotent sync outbox for the BNF Paper lifecycle.

Every decision / admission / exit-intent / close the lifecycle produces is written HERE first, as one small
file per (kind, decision_id), with fsync and an atomic rename. The Android side then sends each row to
Supabase and acknowledges it only after a confirmed success. A failed send leaves the file in place, so:

  * a network failure, a process death or a restart can never lose a row (queued retry, no silent discard);
  * the row key is (kind, decision_id), so re-queueing the same event overwrites it instead of duplicating, and
    the server upsert is keyed the same way -- a retry after an ambiguous failure cannot create a second position
    or a second close;
  * rows carry a content hash, so a corrupted file is refused and surfaced, never sent.

Nothing in here talks to the network. It is the queue, not the sender.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile

DIRECTORY = "bnf_sync_outbox_v1"
SCHEMA = "bnf_sync_outbox_v1"
KINDS = ("decision", "admission", "exit_intent", "settlement", "close")


def _dir(files_dir):
    return os.path.join(files_dir, DIRECTORY)


def row_key(kind, decision_id):
    if kind not in KINDS:
        raise ValueError("OUTBOX_KIND_INVALID")
    if not isinstance(decision_id, str) or not decision_id or any(c in decision_id for c in "/\\\0"):
        raise ValueError("OUTBOX_DECISION_ID_INVALID")
    return "%s__%s" % (kind, decision_id)


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


MAX_BODY_BYTES = 200_000            # the database refuses a payload above 262,144 bytes; stay clear of it
CONFLICTS = "conflicts"             # rows the server refuses for good (immutable-payload conflict, oversize): kept, visible, never blocking


def body_fits(body):
    return len(_canon(body).encode("utf-8")) <= MAX_BODY_BYTES


def row_blocked(files_dir, kind, decision_id):
    """Quarantine or corrupt evidence blocks delivery, not other plans."""
    key = row_key(kind, decision_id)
    root = _dir(files_dir)
    path = os.path.join(root, key + ".json")
    return (os.path.exists(os.path.join(root, CONFLICTS, key + ".json"))
            or os.path.exists(path) and not _valid(_read(path)))


def enqueue(files_dir, kind, decision_id, body, now_ms):
    """Write (or replace) the row for (kind, decision_id). Replacing keeps `attempts` so retries stay visible.
    A body over MAX_BODY_BYTES can never be stored remotely: it is quarantined at once (reason OVERSIZE) instead of blocking the queue."""
    key = row_key(kind, decision_id)
    # Preserve forensic evidence; a replay must not overwrite a quarantine
    # or unreadable durable row. Recovery can still inspect the verified plan.
    if row_blocked(files_dir, kind, decision_id):
        return key
    if not body_fits(body):
        quarantine_body(files_dir, key, kind, decision_id, body, "OVERSIZE_%d_BYTES" % len(_canon(body).encode("utf-8")), now_ms)
        return key
    d = _dir(files_dir)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, key + ".json")
    attempts, first = 0, now_ms
    prev = _read(path)
    if prev is not None:
        attempts, first = prev.get("attempts", 0), prev.get("enqueued_ms", now_ms)
    row = {"schema": SCHEMA, "key": key, "kind": kind, "decision_id": decision_id, "body": body,
           "enqueued_ms": first, "updated_ms": now_ms, "attempts": attempts, "last_error": None}
    row["sha256"] = hashlib.sha256(_canon({k: v for k, v in row.items() if k != "sha256"}).encode()).hexdigest()
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_canon(row))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return key


LEDGER = "enqueued_once.ledger"        # NOT *.json: pending() reads every *.json in this directory as a row


def enqueue_once(files_dir, kind, decision_id, body, now_ms):
    """Enqueue (kind, decision_id) the FIRST time only, even after the row has been delivered and acked. Used for lifecycle
    transitions discovered from durable plan state (settlement), so a retry/late poll/restart never re-sends or re-creates an
    acked event. The row is written first, the ledger second: a crash between them only means one identical re-enqueue."""
    key = row_key(kind, decision_id)
    d = _dir(files_dir)
    os.makedirs(d, exist_ok=True)
    lp = os.path.join(d, LEDGER)
    try:
        with open(lp, "r", encoding="utf-8") as fh:
            ledger = json.load(fh)
    except (FileNotFoundError, ValueError):
        ledger = {}
    if not isinstance(ledger, dict):
        ledger = {}
    if key in ledger:
        return False
    enqueue(files_dir, kind, decision_id, body, now_ms)
    ledger[key] = now_ms
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(ledger, sort_keys=True))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, lp)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return True


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _valid(row):
    if not isinstance(row, dict) or row.get("schema") != SCHEMA or "sha256" not in row:
        return False
    body = {k: v for k, v in row.items() if k != "sha256"}
    try:
        return row["sha256"] == hashlib.sha256(_canon(body).encode()).hexdigest()
    except (TypeError, ValueError):
        return False


def pending(files_dir):
    """Rows still to send, oldest first, plus any corrupted files (reported, never sent, never deleted)."""
    d = _dir(files_dir)
    rows, corrupt = [], []
    if not os.path.isdir(d):
        return {"rows": rows, "corrupt": corrupt}
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        row = _read(os.path.join(d, name))
        if _valid(row):
            # A crash after writing a quarantine but before unlinking its
            # queue file must not revive that row.
            if os.path.exists(os.path.join(d, CONFLICTS, name)):
                continue
            # `body_json` is the EXACT canonical text of the body. The transport must send this text as-is: a parse/print round trip
            # through org.json turns 64300.0 into 64300, which changes the canonical text and breaks every sealed hash on restore.
            rows.append(dict(row, body_json=_canon(row["body"])))
        else:
            corrupt.append(name)
    # Causal order PER DECISION: decision -> admission -> exit_intent -> settlement -> close, whatever their timestamps or file names. Two
    # events enqueued in the same millisecond used to sort by file name ("admission" before "decision"), delivering an admission ahead of the
    # recommendation it belongs to. Decisions themselves are served oldest first.
    first = {}
    for r in rows:
        first[r["decision_id"]] = min(first.get(r["decision_id"], r["enqueued_ms"]), r["enqueued_ms"])
    rows.sort(key=lambda r: (first[r["decision_id"]], r["decision_id"], KINDS.index(r["kind"]), r["enqueued_ms"]))
    return {"rows": rows, "corrupt": corrupt}


def mark_failed(files_dir, key, error, now_ms):
    """Record a failed send: the row stays, with an incremented attempt count and the last error."""
    path = os.path.join(_dir(files_dir), key + ".json")
    row = _read(path)
    if not _valid(row):
        return False
    row["attempts"] = row.get("attempts", 0) + 1
    row["last_error"] = str(error)[:300]
    row["updated_ms"] = now_ms
    row.pop("sha256", None)
    row["sha256"] = hashlib.sha256(_canon(row).encode()).hexdigest()
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=_dir(files_dir))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(_canon(row))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return True


def quarantine_body(files_dir, key, kind, decision_id, body, reason, now_ms):
    d = os.path.join(_dir(files_dir), CONFLICTS)
    os.makedirs(d, exist_ok=True)
    row = {"schema": SCHEMA + ".conflict", "key": key, "kind": kind, "decision_id": decision_id, "body": body,
           "reason": str(reason)[:200], "quarantined_ms": now_ms}
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(_canon(row))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, os.path.join(d, key + ".json"))


def quarantine(files_dir, key, reason, now_ms):
    """The server refused this row for good (e.g. BNF_EVENT_PAYLOAD_IMMUTABLE: another device already holds a different event for the same
    decision/kind). Move it out of the delivery queue -- so it cannot block every later row -- but KEEP it, with its reason, visible in status().
    Never retried, never deleted."""
    path = os.path.join(_dir(files_dir), key + ".json")
    row = _read(path)
    if not _valid(row):
        return False
    quarantine_body(files_dir, key, row["kind"], row["decision_id"], row["body"], reason, now_ms)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    return True


def conflicts(files_dir):
    d = os.path.join(_dir(files_dir), CONFLICTS)
    out = []
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            if name.endswith(".json"):
                r = _read(os.path.join(d, name))
                if isinstance(r, dict):
                    out.append({k: r.get(k) for k in ("key", "kind", "decision_id", "reason", "quarantined_ms")})
    return out


def quarantine_json(files_dir, key, reason, now_ms):
    return json.dumps({"quarantined": quarantine(files_dir, key, reason, int(now_ms))})


def ack(files_dir, key):
    """Remove a row ONLY after the sender confirms success. Idempotent."""
    path = os.path.join(_dir(files_dir), key + ".json")
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return False


def pending_json(files_dir):
    return json.dumps(pending(files_dir), sort_keys=True, separators=(",", ":"))


def ack_json(files_dir, key):
    return json.dumps({"acked": ack(files_dir, key)})


def mark_failed_json(files_dir, key, error, now_ms):
    return json.dumps({"marked": mark_failed(files_dir, key, error, now_ms)})


def status(files_dir, now_ms):
    """What the owner can SEE about unsent rows: how many, the oldest, attempts and the last error. Rows are never dropped."""
    snap = pending(files_dir)
    rows = snap["rows"]
    return {"pending": len(rows), "corrupt": len(snap.get("corrupt", [])),
            "oldest_enqueued_ms": min((r["enqueued_ms"] for r in rows), default=None),
            "oldest_age_s": (now_ms - min(r["enqueued_ms"] for r in rows)) // 1000 if rows else None,
            "max_attempts": max((r["attempts"] for r in rows), default=0),
            "last_error": next((r["last_error"] for r in sorted(rows, key=lambda r: -r["updated_ms"]) if r.get("last_error")), None),
            "kinds": sorted({r["kind"] for r in rows}), "conflicts": conflicts(files_dir)}


def status_json(files_dir, now_ms):
    return json.dumps(status(files_dir, now_ms), sort_keys=True)
