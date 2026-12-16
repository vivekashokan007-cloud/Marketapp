"""Isolated review implementation of the Phase 2 range candidate.

The production coordinator stays on its installed control until promotion.
Historical archive bodies are a replaceable, hash-checked research cache.
They are never part of the executable quote or admission source.
"""
import base64
import gzip
import hashlib
import json
from pathlib import Path

import bnf_cycle_context_v1 as context
import bnf_market_state_v1 as market
import bnf_memory_scenarios_v1 as model
import bnf_premium_forecaster_v1 as fc
import bnf_scenario_engine_v1 as engine

VERSION = model.VERSION
FILE = 'bnf_memory_review_input.json'
SCHEMA = 'mr.bnf_memory_review_input.v1'


def archive(files_dir, now, expected_hash):
    path = Path(files_dir)/FILE
    if not expected_hash:
        return [], [], None, 'ARCHIVE_NOT_PINNED'
    try:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_hash:
            raise ValueError('ARCHIVE_HASH_MISMATCH')
        doc = json.loads(raw)
        if not isinstance(doc,dict) or not isinstance(doc.get('captures'),list) or not isinstance(doc.get('weights',[]),list):
            raise ValueError('ARCHIVE_SCHEMA_INVALID')
        day = market.ms_to_ist(now).date().isoformat()
        if doc['schema'] != SCHEMA or doc['session'] != day or doc['model_version'] != VERSION:
            raise ValueError('ARCHIVE_VERSION_OR_SESSION_MISMATCH')
        # The retrospective package supplies a simulated availability clock.
        # Actual publisher and installation receipts are separate promotion requirements.
        if type(doc['available_ms']) is not int or doc['available_ms'] > now:
            raise ValueError('ARCHIVE_NOT_AVAILABLE_AT_CUTOFF')
        rows = {}
        for r in doc['captures']:
            body = gzip.decompress(base64.b64decode(''.join(r['b'].split()), validate=True))
            if hashlib.sha256(body).hexdigest()!=r['original_sha256']:
                raise ValueError('CAPTURE_HASH_MISMATCH')
            c = market.normalize_capture(r,json.loads(body))
            if not 0 < c['request_started_ms'] <= c['receipt_ms'] <= doc['available_ms']:
                raise ValueError('ARCHIVE_CLOCK_INVALID')
            if market.ms_to_ist(c['receipt_ms']).date().isoformat() >= day:
                raise ValueError('ARCHIVE_MUST_CONTAIN_PRIOR_SESSIONS')
            if c['capture_id'] in rows and rows[c['capture_id']] != c:
                raise ValueError('ARCHIVE_DUPLICATE_CONFLICT')
            rows[c['capture_id']] = c
        return list(rows.values()),doc.get('weights',[]),doc['history_start'],'OK'
    except (OSError, ValueError, TypeError, KeyError, EOFError, AttributeError) as exc:
        return [], [], None, ('ARCHIVE_UNAVAILABLE:'+str(exc) if isinstance(exc,ValueError) else
                               'ARCHIVE_UNAVAILABLE:'+type(exc).__name__)


def exact_clocks(state, now):
    if state.get('forward',{}).get('forward_source') != 'MATCHING_EXPIRY_FUTURES_BBO_MID':
        return False
    for field in ('spot','forward','quote'):
        clocks=state.get(field,{}).get('times',{})
        if any(type(clocks.get(k)) is not int or not 0 < clocks[k] <= now
               for k in ('feed_server_ts_ms','http_receipt_ms')):
            return False
    return True


def prepare(files_dir, captures, now, states, expected_hash):
    old,weights,start,status=archive(files_dir,now,expected_hash)
    rows={c['capture_id']:c for c in old}
    for c in market.causal(captures,now):
        other=rows.get(c['capture_id'])
        if other is not None and other['sha256']!=c['sha256']:
            return {},'CAPTURE_ID_CONFLICT'
        rows[c['capture_id']]=c
    output={}
    for expiry in sorted({key[0] for key in states}):
        selected={key:state for key,state in states.items() if key[0]==expiry and exact_clocks(state,now)}
        strikes=sorted({k[1] for k in selected if (expiry,k[1],'CE') in selected
                        and (expiry,k[1],'PE') in selected})
        empty=dict(prior=None,direction=None,iv=None,positioning=0.)
        item=dict(model_version=VERSION, archive_status=status, archive_sha256=expected_hash,
                  signals=empty, anchor=[], context_hash=None, evidence_used={})
        output[expiry]=item
        if not start or not strikes:
            item['reason']='NO_VALID_PRIOR_ARCHIVE_OR_PAIRED_STRIKE'
            continue
        fwd=next(iter(selected.values()))['forward']['forward']
        k=min(strikes,key=lambda strike:(abs(strike-fwd),strike))
        legs=[(selected[(expiry,k,cp)]['instrument_key'],k,cp) for cp in ('CE','PE')]
        try:
            report=context.context(list(rows.values()),now,expiry,legs,start,weights)
            item.update(anchor=[dict(instrument_key=key,strike=strike,option_type=cp) for key,strike,cp in legs],
                        signals=report['signals'],context_hash=engine.canon_hash(report),
                        evidence_used=report['evidence_used'],
                        prior_sessions=len(report['prior_index']))
        except (ValueError, TypeError, KeyError, ArithmeticError, market.StateRefused) as exc:
            item['reason']='CONTEXT_UNAVAILABLE:'+type(exc).__name__
    return output,status


def condition(base, memory):
    """Re-seal the transformed joint distribution. Seed is stable across clock jitter.

    Label every experimental distribution, including missing-context fallback.
    The original artifact and its scenario set remain independently identifiable.
    """
    engine.verify_scenario_set(base)
    memory=memory or dict(signals=dict(prior=None,direction=None,iv=None,positioning=0.),
                          reason='NO_MEMORY_CONTEXT')
    draws,_,status=model.scenarios(base,memory['signals'],'range')
    provenance=dict(memory, status=status, base_scenario_set_id=base['scenario_set_id'], model_version=VERSION)
    body={k:v for k,v in base.items() if k!='scenario_set_id'}
    body.update(scenarios=draws, memory_candidate=provenance,
                path_seed_id=engine.canon_hash(dict(version=VERSION, artifact_id=base['artifact_id'],
                                                  horizon=base['horizon_identity'], expiry=base['expiry'])))
    return dict(body,scenario_set_id=engine.canon_hash(body))
