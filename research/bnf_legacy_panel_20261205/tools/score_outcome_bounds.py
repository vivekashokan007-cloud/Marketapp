"""Causal outcome boundaries for the research scorers; no live trading use."""
from datetime import date

import bnf_scenario_engine_v1 as scenarios
import ev_v12_calendar as calendar_rules


def validate_horizons(names):
    if len(set(names)) != len(names):
        raise ValueError('DUPLICATE_HORIZON')
    for name in names:
        ident = scenarios.horizon_identity(name)
        if ident['kind'] not in ('SAME_DAY', 'NEXT_SESSION', 'MULTI_SESSION') or ident.get('role'):
            raise ValueError('UNSUPPORTED_RESEARCH_HORIZON')
    return names


def outcome_dates(target, horizon, calendar):
    """Load the actual exchange exit date, not the next date present in the data."""
    ident = scenarios.horizon_identity(horizon)
    count = 0 if ident['kind'] == 'SAME_DAY' else ident.get('session_count', 1)
    end = calendar.next_session(date.fromisoformat(target), count) if count else date.fromisoformat(target)
    return {target, end.isoformat()}


def eligible_pair(pair, cutoff_ms=None):
    """Reject pre-decision entries, inverted times and outcomes after contract cessation."""
    if pair['t1_ms'] <= pair['t0_ms'] or (cutoff_ms is not None and pair['t0_ms'] < cutoff_ms):
        return False
    try:
        cessation = int(calendar_rules.expiring_contract_close(pair['expiry']).timestamp() * 1000)
    except (ValueError, TypeError, KeyError, calendar_rules.CalendarUnavailable):
        return False
    return pair['t0_ms'] < cessation and pair['t1_ms'] <= cessation
