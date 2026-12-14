"""Bounded, local diagnostic records for BNF decision polls."""
import fcntl
import hashlib
import json
import math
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


ALTERNATIVE_SLOT_MS = 5 * 60_000


def alternatives(candidates, states):
    """Freeze one candidate per side and one hedged candidate for later quote replay."""
    state_by_key = {s["instrument_key"]: s for s in states.values()}
    best = {}
    for row in candidates:
        ev = row.get("economics")
        lcb = row.get("lcb_rupees")
        if not ev or not isinstance(lcb, (int, float)) or not math.isfinite(lcb):
            continue
        kind = row["kind"]
        group = kind if kind in ("LONG_CE", "LONG_PE") else "VERTICAL"
        # Follow the selector for eligible trades. For refused rows retain the greatest LCB.
        eligible = row.get("eligible") is True
        score = row["score"] if eligible and row.get("score") is not None else lcb
        rank = (not eligible, -score, row["candidate_id"], row["horizon"])
        if group not in best or rank < best[group][0]:
            best[group] = (rank, row)

    def freeze(row):
        ev = row["economics"]
        legs = []
        for leg in ev["legs"]:
            state = state_by_key[leg["instrument_key"]]
            quote = state["quote"]
            legs.append({**leg, "bid_qty": quote["bid_qty"], "ask_qty": quote["ask_qty"],
                         "receipt_ms": quote["times"].get("http_receipt_ms"),
                         "feed_server_ts_ms": quote["times"].get("feed_server_ts_ms")})
        context = state_by_key[legs[0]["instrument_key"]]
        forward = context["forward"]
        return {**{k: row.get(k) for k in ("candidate_id", "kind", "horizon", "eligible", "refusals", "lcb_rupees",
                                          "score", "planned_target_rupees", "planned_stop_rupees", "var10_rupees")},
                **{k: ev.get(k) for k in ("expiry", "t1_ms", "artifact_id", "scenario_set_id", "model_id",
                                         "units", "entry_fee_rupees")},
                "legs": legs, "forward": forward["forward"], "forward_source": forward.get("forward_source"),
                "forward_capture_id": forward.get("capture_id"), "tau_years": context["tau_entry_years"]}

    return {group: freeze(best[group][1]) if group in best else {"status": "NO_SCORED_CANDIDATE"}
            for group in ("LONG_CE", "LONG_PE", "VERTICAL")}


def record(files_dir, session, now_ms, card, counts, decision=None, *, alternatives=None, captures=None):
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
            slot = now_ms // ALTERNATIVE_SLOT_MS
            seen = any(item.get('alternative_slot') == slot for item in doc['records'])
            if alternatives is not None and (not seen or (decision or {}).get('action') == 'ENTER'):
                row['alternative_slot'] = slot
                row['alternatives'] = alternatives
            if captures is not None:
                try:
                    import bnf_forward_study_v1 as study
                    start = study.slot(now_ms)
                    if start is not None:
                        sample = study.sample(captures, doc['records'], now_ms, start)
                        if sample is not None:
                            row['forward_study'] = sample
                except Exception as error:
                    row['forward_study'] = {'reason': type(error).__name__}
            doc['records'].append(row)
        encoded = json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_BYTES and 'forward_study' in row:
            row['forward_study'] = {'reason': 'OMITTED_CAPACITY'}
            encoded = json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_BYTES and 'alternatives' in row:
            row.pop('alternatives')
            row['alternative_status'] = 'OMITTED_CAPACITY'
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
