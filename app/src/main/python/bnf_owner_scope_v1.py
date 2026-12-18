"""Durable, forward-only owner switch; never merge or overwrite account state.

The journal is written before moving any store. A crash after any rename resumes
the same transaction (even if a third account requests a bind on restart).
The binding is not usable while a journal is present. Shared broker observations
and the published forecast artifacts are not owner-specific and stay in place.
"""
import fcntl
import json
import os
import uuid

BINDING = "bnf_owner_binding.json"
ARCHIVE = "bnf_owners"
JOURNAL = "bnf_owner_switch_v1.json"
# Include the root-level ledgers, cached card, pending requests and evidence.
STORES = (
    "bnf_decision_v1", "bnf_sync_outbox_v1", "bnf_restore_v1", "bnf_decisions_v1",
    "bnf_paper_card_v1.json", "bnf_cycle_state_v1.json", "bnf_projection_status_v1.json",
    "bnf_admit_requests_v1.json", "bnf_close_requests_v1.json",
    "bnf_margin_evidence_v1.json", "bnf_margin_targets_v1.json",
    "bnf_poll_evidence_v1", "bnf_candidate_audit_v2_review",
)


def _valid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except (ValueError, TypeError, AttributeError):
        return False


def _read(root, name=BINDING):
    try:
        if os.path.islink(os.path.join(root, name)):
            return {}
        with open(os.path.join(root, name), encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(root, doc, name=BINDING):
    path = os.path.join(root, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, sort_keys=True, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _sync_dir(root)


def _exists(path):
    if os.path.islink(path):
        raise RuntimeError("OWNER_SCOPE_SYMLINK")
    return os.path.exists(path)


def _mkdir(path):
    if not _exists(path):
        os.mkdir(path)
        _sync_dir(os.path.dirname(path))
    if not os.path.isdir(path):
        raise RuntimeError("OWNER_SCOPE_NOT_DIRECTORY")


def _inventory(root):
    return [s for s in STORES if _exists(os.path.join(root, s))]


def _move(src, dst, names):
    for name in names:
        a, b = os.path.join(src, name), os.path.join(dst, name)
        left, right = _exists(a), _exists(b)
        if left == right:
            raise RuntimeError("OWNER_MOVE_CONFLICT:" + name)
        if left:
            os.rename(a, b)  # same filesystem; no copying/overwrites
            _sync_dir(src)
            _sync_dir(dst)


def _resume(root, j, now_ms):
    prev, owner, phase = j.get("from"), j.get("to"), j.get("phase")
    outgoing, incoming = j.get("outgoing"), j.get("incoming")
    if (not _valid(prev) or not _valid(owner) or prev == owner or
            phase not in ("archive", "restore", "commit") or
            any(not isinstance(names, list) or any(n not in STORES for n in names)
                or len(names) != len(set(names)) for names in (outgoing, incoming))):
        raise RuntimeError("OWNER_JOURNAL_CORRUPT")
    bound = _read(root).get("owner_id")
    if bound != prev and not (phase == "commit" and bound == owner):
        raise RuntimeError("OWNER_JOURNAL_BINDING_CONFLICT")
    arch = os.path.join(root, ARCHIVE)
    old, new = os.path.join(arch, prev), os.path.join(arch, owner)
    _mkdir(arch); _mkdir(old); _mkdir(new)
    if phase == "archive":
        _move(root, old, outgoing)
        if _inventory(root):
            raise RuntimeError("OWNER_UNEXPECTED_ACTIVE_STORE")
        j["phase"] = "restore"; _write(root, j, JOURNAL)
        phase = "restore"
    if phase == "restore":
        _move(new, root, incoming)
        if _inventory(new) or set(_inventory(root)) != set(incoming):
            raise RuntimeError("OWNER_RESTORE_INVENTORY_CONFLICT")
        j["phase"] = "commit"; _write(root, j, JOURNAL)
    if set(_inventory(root)) != set(incoming) or _inventory(new):
        raise RuntimeError("OWNER_COMMIT_INVENTORY_CONFLICT")
    _write(root, {"owner_id": owner, "bound_ms": now_ms, "previous_owner_id": prev})
    # The journal is the gate until the binding itself has durably committed.
    os.unlink(os.path.join(root, JOURNAL))
    _sync_dir(root)
    return {"status": "SWITCHED", "owner_id": owner, "previous_owner_id": prev,
            "moved": outgoing, "restored_archive": incoming}


def bind(files_dir, owner_id, now_ms):
    if not _valid(owner_id):
        return {"status": "REFUSED", "reason": "OWNER_ID_INVALID"}
    owner_id = owner_id.lower()
    try:
        with open(os.path.join(files_dir, "bnf_owner_switch.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if os.path.lexists(os.path.join(files_dir, JOURNAL)):
                r = _resume(files_dir, _read(files_dir, JOURNAL), now_ms)
                if r["owner_id"] == owner_id:
                    return r
            prev = _read(files_dir).get("owner_id")
            if os.path.lexists(os.path.join(files_dir, BINDING)) and not _valid(prev):
                return {"status": "REFUSED", "reason": "OWNER_BINDING_CORRUPT"}
            if prev == owner_id:
                return {"status": "OK", "owner_id": owner_id}
            if prev is None:
                adopted = bool(_inventory(files_dir))
                _write(files_dir, {"owner_id": owner_id, "bound_ms": now_ms,
                                   "adopted_existing_cache": adopted})
                return {"status": "BOUND", "owner_id": owner_id, "adopted_existing_cache": adopted}
            arch = os.path.join(files_dir, ARCHIVE)
            _mkdir(arch)
            old, new = os.path.join(arch, prev), os.path.join(arch, owner_id)
            _mkdir(old); _mkdir(new)
            # A previous owner can never have both an active and archived store.
            if _inventory(old):
                raise RuntimeError("OWNER_ARCHIVE_ALREADY_POPULATED")
            j = {"from": prev, "to": owner_id, "phase": "archive",
                 "outgoing": _inventory(files_dir), "incoming": _inventory(new)}
            _write(files_dir, j, JOURNAL)
            return _resume(files_dir, j, now_ms)
    except (OSError, RuntimeError) as ex:
        return {"status": "REFUSED", "reason": str(ex).split(":")[0]}


def bind_json(files_dir, owner_id, now_ms):
    return json.dumps(bind(files_dir, owner_id, int(now_ms)), sort_keys=True)


def current_owner(files_dir):
    if os.path.lexists(os.path.join(files_dir, JOURNAL)):
        return None
    owner = _read(files_dir).get("owner_id")
    return owner if _valid(owner) else None
