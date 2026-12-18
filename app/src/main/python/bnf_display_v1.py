"""Small read-only display projection. Never used by selection, admission or monitoring."""
import json
import os
import tempfile
from collections import Counter

FILE = 'bnf_projection_status_v1.json'


def write_status(files_dir, session, now_ms, card, counts, evidence_status, requests, outcomes):
    from bnf_poll_evidence_v1 import MAX_BYTES
    path = os.path.join(files_dir, 'bnf_poll_evidence_v1', session + '.json')
    records, journal_status = [], 'MISSING'
    rollup = {}
    try:
        with open(path, 'rb') as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError('journal over limit')
        journal = json.loads(data)
        if journal.get('session') != session or not isinstance(journal.get('records'), list):
            raise ValueError('journal identity')
        records, journal_status = journal['records'], 'READ'
        rollup = journal.get('rollup', {})
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        journal_status = 'UNREADABLE'
    rows, outcome_status = outcomes
    # Source is the actual admitted plan store. Unresolved is never a zero-profit result.
    resolved = [r for r in rows if r.get('status') == 'CLOSED']
    progress = counts.get('poll_progress') or {}
    durations = [r['counts']['elapsed_ms'] for r in records
                 if isinstance((r.get('counts') or {}).get('elapsed_ms'), (float, int))]
    durations.extend(v for v in (rollup.get('min_ms'),rollup.get('max_ms')) if v is not None)
    from bnf_market_state_v1 import ms_to_ist
    reqs = [r for r in requests if ms_to_ist(r['requested_ms']).date().isoformat() == session]
    status = {'schema': 'bnf_projection_status_v1', 'session': session, 'as_of_ms': now_ms,
              'evidence_status': evidence_status, 'journal_status': journal_status,
              'decision_id': card.get('decision_id'), 'decision_hash': card.get('decision_hash'),
              'retained_poll_count': len(records)+sum(rollup.get('states',{}).values()),
              'states': dict(Counter(rollup.get('states',{})) + Counter(r.get('state', 'UNKNOWN') for r in records)),
              'wait_reasons': dict(Counter(rollup.get('wait_reasons',{})) + Counter(str((r.get('binding_reason') or {}).get('code') or
                                               (r.get('why') or ['UNKNOWN'])[0])
                                           for r in records if r.get('state') == 'WAIT')),
              'poll_duration_ms': {'min': min(durations, default=None), 'max': max(durations, default=None)},
              'latest_counts': counts, 'artifacts': (card.get('inputs') or {}).get('forecast_artifacts'),
              'native_pricing': progress.get('native_pricing'),
              'retained_admission_requests': len(reqs),
              'request_states': dict(Counter(r['status'] for r in reqs)),
              'request_reasons': dict(Counter(r.get('reason') for r in reqs if r.get('reason'))),
              'outcomes': {'status': outcome_status, 'rows': len(rows), 'resolved': len(resolved),
                           'unresolved': len(rows) - len(resolved)},
              'calibration': 'IMPLEMENTATION_PENDING', 'retraining': 'NOT_RUN',
              'recent_decisions': [{k: r.get(k) for k in ('as_of_ms', 'decision_id', 'state', 'why')}
                                   for r in records[-12:]]}
    encoded = json.dumps(status, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if len(encoded.encode()) > 128 * 1024:
        raise ValueError('display projection over limit')
    fd, tmp = tempfile.mkstemp(prefix='.display-', dir=files_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, os.path.join(files_dir, FILE))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
