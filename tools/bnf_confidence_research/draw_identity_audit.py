"""Read-only diagnostic for source identities retained in M2X forecast artifacts.

This does not verify artifact integrity or authorize use. Call the production artifact validator first.
"""
from collections import defaultdict
from datetime import date


def audit(artifact):
    draws = artifact.get('draws')
    sessions = artifact.get('draw_sessions')
    identities = artifact.get('draw_identity')
    if not isinstance(draws, list) or not draws or not isinstance(sessions, list) or not isinstance(identities, list):
        return {'status': 'UNAVAILABLE_MISSING_DRAW_IDENTITIES'}
    if len(draws) != len(sessions) or len(draws) != len(identities):
        return {'status': 'UNAVAILABLE_IDENTITY_COUNT_MISMATCH'}
    by_session = defaultdict(set)
    for session, identity in zip(sessions, identities):
        try:
            if not isinstance(identity, dict):
                raise ValueError('identity')
            date.fromisoformat(session)
            date.fromisoformat(identity['expiry'])
            t0, t1 = identity['t0_ms'], identity['t1_ms']
            if not all(isinstance(t, int) and not isinstance(t, bool) for t in (t0, t1)) or t1 <= t0:
                raise ValueError('interval')
        except (KeyError, TypeError, ValueError):
            return {'status': 'UNAVAILABLE_INVALID_DRAW_IDENTITY'}
        by_session[session].add(identity['expiry'])
    cycles = set().union(*by_session.values())
    mixed = {day: sorted(values) for day, values in by_session.items() if len(values) > 1}
    return {'status': 'OK' if not mixed else 'AMBIGUOUS_MIXED_EXPIRIES_PER_SESSION',
            'distinct_entry_sessions': len(by_session), 'source_expiry_cycles': len(cycles),
            'mixed_expiry_entry_sessions': mixed}
