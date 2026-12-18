"""Owner isolation for the phone's BNF Paper cache (owner decision 2026-12-07: Supabase is the durable source, the phone a cache).

Every durable BNF store on the phone -- the plan store, the unsent outbox, the restore state -- belongs to ONE signed-in account. The server
sets owner_id from the session JWT, so an outbox row written under account A and delivered while account B is signed in would be stored as
B's record, and B's brain would manage A's positions. This module makes the binding explicit and moves, never merges, stores on an account
change:

    bind(files_dir, owner_id, now_ms)
        first use            -> binds an existing cache to that owner (a single-owner phone from before this release); `adopted_existing_cache`
        same owner           -> nothing
        a different owner    -> the previous owner's stores are MOVED to bnf_owners/<previous>/ intact (unsent events stay with their owner and
                                are delivered when that owner signs in again); the new owner's own archived stores, if any, are moved back;
                                otherwise the phone starts EMPTY for the new owner and the restore gate reads that owner's remote events.
Market-data captures are not owner data and are untouched. No row is ever copied between owners, rewritten, or deleted.
"""
import json
import os
import re
import shutil

BINDING = "bnf_owner_binding.json"
ARCHIVE = "bnf_owners"
STORES = ("bnf_decision_v1", "bnf_sync_outbox_v1", "bnf_restore_v1", "bnf_decisions_v1")
_UUID = re.compile(r"^[0-9a-fA-F-]{32,40}$")


def _read(files_dir):
    try:
        with open(os.path.join(files_dir, BINDING), "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(files_dir, doc):
    tmp = os.path.join(files_dir, BINDING + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(doc, sort_keys=True, separators=(",", ":")))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, os.path.join(files_dir, BINDING))


def _has_data(files_dir):
    return any(os.path.isdir(os.path.join(files_dir, s)) and os.listdir(os.path.join(files_dir, s)) for s in STORES)


def _move_stores(src_root, dst_root):
    os.makedirs(dst_root, exist_ok=True)
    moved = []
    for s in STORES:
        a = os.path.join(src_root, s)
        if os.path.isdir(a):
            b = os.path.join(dst_root, s)
            if os.path.exists(b):
                raise RuntimeError("ARCHIVE_TARGET_EXISTS:" + s)          # never overwrite another owner's archive
            shutil.move(a, b)
            moved.append(s)
    return moved


def bind(files_dir, owner_id, now_ms):
    """-> {status, owner_id, previous_owner_id?, moved?, restored_archive?, adopted_existing_cache?}. Refuses a malformed owner id."""
    if not isinstance(owner_id, str) or not _UUID.match(owner_id):
        return {"status": "REFUSED", "reason": "OWNER_ID_INVALID"}
    owner_id = owner_id.lower()
    cur = _read(files_dir)
    prev = cur.get("owner_id")
    if os.path.lexists(os.path.join(files_dir, BINDING)) and (
            not isinstance(prev, str) or not _UUID.fullmatch(prev)):
        return {"status": "REFUSED", "reason": "OWNER_BINDING_CORRUPT"}
    if prev == owner_id:
        return {"status": "OK", "owner_id": owner_id}
    if prev is None:
        adopted = _has_data(files_dir)
        _write(files_dir, {"owner_id": owner_id, "bound_ms": now_ms, "adopted_existing_cache": adopted})
        return {"status": "BOUND", "owner_id": owner_id, "adopted_existing_cache": adopted}
    # an account change: archive the previous owner's stores, bring this owner's own back if it has been here before
    arch = os.path.join(files_dir, ARCHIVE)
    moved = _move_stores(files_dir, os.path.join(arch, prev))
    back = os.path.join(arch, owner_id)
    restored = []
    if os.path.isdir(back):
        restored = _move_stores(back, files_dir)
        try:
            os.rmdir(back)
        except OSError:
            pass
    _write(files_dir, {"owner_id": owner_id, "bound_ms": now_ms, "previous_owner_id": prev})
    return {"status": "SWITCHED", "owner_id": owner_id, "previous_owner_id": prev, "moved": moved, "restored_archive": restored}


def bind_json(files_dir, owner_id, now_ms):
    return json.dumps(bind(files_dir, owner_id, int(now_ms)), sort_keys=True)


def current_owner(files_dir):
    return _read(files_dir).get("owner_id")
