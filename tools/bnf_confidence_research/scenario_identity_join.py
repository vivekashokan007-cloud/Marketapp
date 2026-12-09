"""Research-only source-identity join for already validated M2X artifacts.

The production engine remains authoritative. This diagnostic verifies the artifact and scenario hashes
and uses scenario IDs and ordered draws to detect mismatches before returning source identities.
"""
import bnf_scenario_engine_v1 as engine


def join_source_identities(artifact, scenario_set, cutoff_ms):
    engine.validate_artifact(artifact, cutoff_ms=cutoff_ms, horizon_name=scenario_set.get('horizon_identity', {}).get('name'))
    engine.verify_scenario_set(scenario_set)
    if scenario_set.get('artifact_id') != artifact.get('artifact_id'):
        raise ValueError('ARTIFACT_SCENARIO_MISMATCH')
    rows = artifact.get('draw_identity')
    draws = artifact.get('draws')
    sessions = artifact.get('draw_sessions')
    scenarios = scenario_set.get('scenarios')
    if not isinstance(rows, list) or len(rows) != len(draws) or len(scenarios) != len(draws):
        raise ValueError('SOURCE_IDENTITY_UNAVAILABLE')
    result = {}
    for i, (draw, day, identity, scenario) in enumerate(zip(draws, sessions, rows, scenarios)):
        sid = 'S%03d' % i
        if not isinstance(identity, dict) or not all(k in identity for k in ('expiry', 't0_ms', 't1_ms', 'instrument_key')):
            raise ValueError('SOURCE_IDENTITY_INVALID')
        if scenario != {'sid': sid, 'r': draw[0], 'div': draw[1], 'session': day}:
            raise ValueError('DRAW_IDENTITY_MISMATCH')
        result[sid] = {'source_session': day, 'source_expiry': identity['expiry'],
                       'source_t0_ms': identity['t0_ms'], 'source_t1_ms': identity['t1_ms'],
                       'source_instrument_key': identity['instrument_key']}
    return result
