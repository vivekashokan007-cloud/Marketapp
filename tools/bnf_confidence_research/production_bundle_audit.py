"""Aggregate-only research inspection of a bundle, never a publication or accuracy test."""
import hashlib
import json
from collections import Counter

import bnf_scenario_engine_v1 as engine
import bnf_premium_forecaster_v1 as forecast
import ev_v12_calendar as calendar
from draw_identity_audit import audit
from scenario_identity_join import join_source_identities
from interval_overlap_audit import interval_overlap_audit


def audit_bundle(bundle, cutoff_ms):
    payload = bundle.get('payload')
    if not isinstance(payload, str) or hashlib.sha256(payload.encode()).hexdigest() != bundle.get('payload_sha256'):
        raise ValueError('BUNDLE_PAYLOAD_HASH_MISMATCH')
    artifacts = json.loads(payload)['artifacts']
    result = {}
    for expiry, horizons in sorted(artifacts.items()):
        available = forecast.projection_horizons(cutoff_ms, expiry, calendar.DEFAULT_CALENDAR)
        result[expiry] = {}
        for name, artifact in sorted(horizons.items()):
            try:
                h = dict(available[name], name=name)
                ss = engine.scenario_set(artifact, cutoff_ms=cutoff_ms, horizon=h, calendar=calendar.DEFAULT_CALENDAR)
                ids = join_source_identities(artifact, ss, cutoff_ms)
                counts = audit(artifact)
                overlap = interval_overlap_audit(ids)
                result[expiry][name] = {'status': counts['status'], 'draws': len(ids),
                    'distinct_entry_sessions': counts['distinct_entry_sessions'],
                    'source_expiry_cycles': counts['source_expiry_cycles'],
                    'mixed_entry_sessions': len(counts['mixed_expiry_entry_sessions']),
                    'overlap_pair_counts': overlap}
            except (ValueError, KeyError, TypeError, OverflowError) as ex:
                # Class only: no source rows, prices or credentials are output.
                result[expiry][name] = {'status': 'REFUSED', 'error_type': type(ex).__name__}
    return {'inspection_clock_ms': cutoff_ms, 'note': 'hypothetical scenario clock, not evidence of delivery or forecast skill', 'horizons': result}
