"""Bounded, local diagnostic records for BNF decision polls."""
import fcntl
import hashlib
import json
import math
import os
import tempfile
import time
from collections import Counter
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
    for k in ("candidate_forecast", "candidate_seed"):
        if k in prov:
            slim_prov[k] = prov[k]
    if "policy" in prov:
        slim_prov["policy_sha256"] = hashlib.sha256(json.dumps(prov["policy"], sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    slim_prov["forecast_clock_authorization"] = (prov.get("model_notes") or {}).get("forecast_clock_authorization")
    if "recommendation_policy" in (prov.get("model_notes") or {}):
        slim_prov["recommendation_policy"] = prov["model_notes"]["recommendation_policy"]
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


def freeze_candidate(row, states):
    """Bounded exact candidate economics and quote provenance for replay."""
    state_by_key = {s["instrument_key"]: s for s in states.values()}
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
                                      "score", "policy_session_mean_rupees", "se_session_rupees", "t_crit",
                                      "planned_target_rupees", "planned_stop_rupees", "var10_rupees",
                                      "affordability_capital_rupees", "required_margin_rupees", "worst_case_loss_rupees")},
            **{k: ev.get(k) for k in ("expiry", "t1_ms", "artifact_id", "scenario_set_id", "model_id",
                                     "units", "entry_fee_rupees")},
            "legs": legs, "forward": forward["forward"], "forward_source": forward.get("forward_source"),
            "forward_capture_id": forward.get("capture_id"), "tau_years": context["tau_entry_years"],
            **({"candidate_forecast":row["candidate_forecast"]} if "candidate_forecast" in row else {})}


def alternatives(candidates, states):
    """Freeze one candidate per side and one hedged candidate for later quote replay."""
    best = {}
    for row in candidates:
        ev = row.get("economics")
        lcb = row.get("lcb_rupees")
        if not ev or not isinstance(lcb, (int, float)) or not math.isfinite(lcb):
            continue
        kind = row["kind"]
        group = kind if kind in ("LONG_CE", "LONG_PE") else "VERTICAL"
        # Follow the selector for eligible trades. Among refused rows, prefer a
        # supported target and stop before comparing their lower bounds.
        eligible = row.get("eligible") is True
        score = row["score"] if eligible and row.get("score") is not None else lcb
        refused = row.get("refusals", ())
        bad_book = any(reason.startswith("FILL_EVIDENCE_MISSING:") for reason in refused)
        unsupported_plan = "TARGET_STOP_UNSUPPORTED" in refused
        rank = (not eligible, bad_book, unsupported_plan, -score, row["candidate_id"], row["horizon"])
        if group not in best or rank < best[group][0]:
            best[group] = (rank, row)

    return {group: freeze_candidate(best[group][1], states) if group in best else {"status": "NO_SCORED_CANDIDATE"}
            for group in ("LONG_CE", "LONG_PE", "VERTICAL")}


def single_leg_first(alternatives):
    """Shadow policy applied to the exact menu already priced at this cutoff."""
    if set(alternatives) != {"LONG_CE", "LONG_PE", "VERTICAL"}:
        return {"action": "UNAVAILABLE"}
    singles = [r for side in ("LONG_CE", "LONG_PE") if (r := alternatives[side]).get("eligible")]
    eligible = singles or [r for r in (alternatives["VERTICAL"],) if r.get("eligible")]
    if not eligible:
        return {"action": "WAIT"}
    top = min(eligible, key=lambda r: (-r["score"], r["candidate_id"], r["horizon"]))
    return {"action": "ENTER", **{k: top[k] for k in ("candidate_id", "horizon", "kind", "score")}}


def _bytes(doc):
    return json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def roll_session(files_dir, path, doc, row):
    """Stage immutable bytes through the existing cloud history route before advancing the writer."""
    import cloud_archive_v1 as archive
    from bnf_forward_study_v1 import resolved_entries

    previous = doc['records'][:-1]
    hashes = doc.get('segments', [])
    if not previous or len(hashes) >= 18:
        raise OSError('session segment capacity reached')
    old = dict(doc, records=previous)
    raw = _bytes(old)
    digest = hashlib.sha256(raw).hexdigest()
    archive.preserve(path)
    prefix = hashlib.sha256(os.path.relpath(path, files_dir).replace(os.sep,'/').encode()).hexdigest()[:16]
    staged = os.path.join(files_dir, archive.DIRECTORY, prefix + '_' + digest)
    with open(staged + '.bin','rb') as f:
        if f.read(MAX_BYTES+1) != raw:
            raise OSError('staged poll evidence mismatch')
    with open(staged + '.json') as f:
        meta=json.load(f)
    if (meta.get('sha256')!=digest or meta.get('bytes')!=len(raw) or
        meta.get('source_path')!=os.path.relpath(path,files_dir).replace(os.sep,'/')):
        raise OSError('staged poll reference mismatch')
    prior = doc.get('rollup', {})
    states = Counter(prior.get('states',{}))
    reasons = Counter(prior.get('wait_reasons',{}))
    anchors = dict(doc.get('study_anchors',{}))
    resolved = set(doc.get('study_resolved', ()))
    durations = [v for v in (prior.get('min_ms'),prior.get('max_ms')) if v is not None]
    for r in previous:
        states[r.get('state') or 'UNKNOWN']+=1
        if r.get('state')=='WAIT':
            reasons[str((r.get('binding_reason') or {}).get('code') or (r.get('why') or ['UNKNOWN'])[0])]+=1
        elapsed = (r.get('counts') or {}).get('elapsed_ms')
        if isinstance(elapsed,(int,float)):
            durations.append(elapsed)
        sample=r.get('forward_study') or {}
        if sample:
            resolved.update(resolved_entries(sample))
        if sample.get('context'):
            anchors.setdefault(str(sample['slot']),sample)
    return dict(schema=doc['schema'],session=doc['session'],omitted=0,segments=hashes+[digest],
                rollup=dict(states=dict(states), wait_reasons=dict(reasons),
                            min_ms=min(durations,default=None),max_ms=max(durations,default=None)),
                study_anchors=anchors,study_resolved=sorted(resolved),records=[row])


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
        if card.get('position_actions'):
            row['position_checks'] = [{k:a[k] for k in ('plan_id','action','trigger','plan_status','close_now_net_rupees',
                'outlook_evidence','continuation_refusal','close') if k in a} for a in card['position_actions']]
        if not any(item.get('as_of_ms') == now_ms for item in doc['records']):
            slot = now_ms // ALTERNATIVE_SLOT_MS
            seen = any(item.get('alternative_slot') == slot for item in doc['records'])
            if alternatives is not None and (not seen or (decision or {}).get('action') == 'ENTER'):
                row['alternative_slot'] = slot
                row['alternatives'] = alternatives
                row['single_leg_first_comparison'] = single_leg_first(alternatives)
                if counts.get('alternatives_diagnostic_only'):
                    row['alternatives_qualification'] = 'SUPERSEDED_SCAN_COUNTERFACTUAL_ONLY'
            if captures is not None:
                try:
                    import bnf_forward_study_v1 as study
                    start = study.slot(now_ms)
                    anchors = [{'forward_study': s} for s in doc.get('study_anchors', {}).values()]
                    if start is not None or anchors or any(r.get('forward_study') for r in doc['records']):
                        sample = study.sample(captures, anchors + doc['records'], now_ms, start,
                                              resolved=doc.get('study_resolved', ()))
                        if sample is not None:
                            sample['recorded_at_ms'] = time.time_ns() // 1_000_000
                            row['forward_study'] = sample
                except Exception as error:
                    row['forward_study'] = {'reason': type(error).__name__}
            doc['records'].append(row)
        encoded = _bytes(doc)
        if len(encoded)>MAX_BYTES and captures is not None and doc['records'][-1] is row:
            doc = roll_session(files_dir,path,doc,row)
            encoded = _bytes(doc)
        if len(encoded)>MAX_BYTES:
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
