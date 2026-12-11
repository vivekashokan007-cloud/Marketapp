"""Bounded, local diagnostic records for BNF decision polls."""
import fcntl
import hashlib
import json
import os
import tempfile
import time
from datetime import date

MAX_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 10 * 1024 * 1024


def release_verified(files_dir, session, today, expected_sha256, deadline_ms):
    """Remove a sealed session only after the caller verifies an owner-bound remote manifest."""
    if date.fromisoformat(session).isoformat() != session or date.fromisoformat(today).isoformat() != today or session >= today:
        raise ValueError('session is not sealed')
    if len(expected_sha256) != 64 or any(c not in '0123456789abcdef' for c in expected_sha256):
        raise ValueError('invalid hash')
    directory = os.path.join(files_dir, 'bnf_poll_evidence_v1')
    path = os.path.join(directory, session + '.json')
    with open(os.path.join(directory, '.lock'), 'a', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, 'rb') as stream:
                data = stream.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return 'ALREADY_RELEASED'
        if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
            return 'CHANGED'
        if time.time() * 1000 > deadline_ms:
            return 'PROOF_EXPIRED'
        os.unlink(path)
        return 'RELEASED'


def decision_summary(decision):
    """Bounded diagnostic view, never the sealed input used by admission.

    WAIT metadata stays complete. ENTER's full sealed body remains in its durable
    outbox event and active cache; this view keeps identity, budgets, forecast
    statistics and the exit contract without path arrays or duplicate UI text.
    """
    if not isinstance(decision, dict):
        return None
    if decision.get("action") != "ENTER":
        return dict(decision)
    prov = decision.get("entry_provenance") or {}
    basis = prov.get("economics_basis") or {}
    path = basis.get("path_model") or {}
    ticks = path.get("tick_ms") or []
    fields = ("cutoff_ms", "session_date", "selector_version", "budgets", "module_versions", "candidate_id",
              "model_id", "artifact_id", "scenario_set_id", "horizon", "forecast_stats", "entry_fee_rupees")
    slim_prov = {k: prov[k] for k in fields if k in prov}
    if "policy" in prov:
        slim_prov["policy_sha256"] = hashlib.sha256(json.dumps(prov["policy"], sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    slim_prov["forecast_clock_authorization"] = (prov.get("model_notes") or {}).get("forecast_clock_authorization")
    slim_prov["path_summary"] = {"n_ticks": path.get("n_ticks"), "cadence_ms": path.get("cadence_ms"),
        "first_tick_ms": ticks[0] if ticks else None, "last_tick_ms": ticks[-1] if ticks else None,
        "scenario_count": len(basis.get("scenario_sessions") or {}),
        "n_independent_sessions": basis.get("n_independent_sessions")}
    out = {k: decision[k] for k in ("schema", "authority", "activation", "action", "decision_id",
                                    "decision_hash", "exit_contract", "review") if k in decision}
    out["representation"] = "DIAGNOSTIC_SUMMARY_NOT_ADMISSION_DECISION"
    out["entry_provenance"] = slim_prov
    out["omitted_detail"] = "FULL_PATHS_POLICY_AND_INPUTS_IN_SEALED_ENTER_EVENT"
    did = decision.get("decision_id")
    if isinstance(did, str):
        out["sealed_decision_ref"] = "bnf_decisions_v1/" + did + ".json"
        out["sealed_decision_event"] = {"kind": "decision", "decision_id": did}
    return out


def record(files_dir, session, now_ms, card, counts, decision=None):
    directory = os.path.join(files_dir, 'bnf_poll_evidence_v1')
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, session + '.json')
    with open(os.path.join(directory, '.lock'), 'a', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding='utf-8') as stream:
                doc = json.load(stream)
            if doc.get('session') != session or not isinstance(doc.get('records'), list):
                raise ValueError('invalid poll evidence')
        except FileNotFoundError:
            doc = {'schema': 'bnf_poll_evidence_v1', 'session': session, 'records': [], 'omitted': 0}
        artifacts = (card.get('inputs') or {}).get('forecast_artifacts') or {}
        row = {'as_of_ms': now_ms, 'decision_id': card.get('decision_id'),
               'state': card.get('state'), 'why': card.get('why'),
               'binding_reason': card.get('binding_reason'), 'evaluation': card.get('evaluation'),
               'inputs': {name: {'status': value.get('status')} for name, value in (card.get('inputs') or {}).items()
                          if isinstance(value, dict)},
               'artifacts': [{'session_date': item.get('session_date'), 'payload_sha256': item.get('payload_sha256')}
                             for item in artifacts.get('bundles', []) if isinstance(item, dict)],
               'counts': counts, 'decision': decision_summary(decision)}
        if not any(item.get('as_of_ms') == now_ms for item in doc['records']):
            doc['records'].append(row)
        encoded = json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_BYTES:
            raise OSError('poll session evidence capacity reached')
        other_bytes = sum(os.path.getsize(os.path.join(directory, name)) for name in os.listdir(directory)
                          if name.endswith('.json') and name != session + '.json')
        if other_bytes + len(encoded) > MAX_TOTAL_BYTES:
            raise OSError('poll evidence capacity reached')
        fd, tmp = tempfile.mkstemp(prefix='.poll-', dir=directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
