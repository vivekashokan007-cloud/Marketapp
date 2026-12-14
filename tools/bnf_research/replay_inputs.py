"""Load dated Paper capture evidence once for entry and monitor comparators."""
import base64
import gzip
import hashlib
import json
from pathlib import Path

import bnf_market_state_v1 as market
import bnf_paper_entry_v1 as entry
import bnf_decision_plan_v1 as plans


def load_captures(paths):
    captures={}
    for path in paths:
        for r in json.loads(Path(path).read_text()):
            body=gzip.decompress(base64.b64decode(''.join(r['b'].split()),validate=True))
            if hashlib.sha256(body).hexdigest()!=r['original_sha256']:
                raise ValueError('Capture checksum mismatch')
            record=market.normalize_capture(r,json.loads(body))
            key=record['capture_id']
            if key in captures and captures[key]!=record:
                raise ValueError('Conflicting capture identity')
            captures[key]=record
    return sorted(captures.values(),key=lambda c:c['receipt_ms'])


def states_at(captures, now, rate, rate_source, calendar, keys=None):
    causal=market.causal(captures,now)
    if keys is None:
        keys=entry._state_keys(causal,now)[0]
    states={}
    for key in keys:
        st=market.build_state(causal,instrument_key=key,cutoff_ms=now,rate=rate,
                              rate_provenance=rate_source,calendar=calendar)
        if not st.get('quote'):
            quotes=plans._exec_quotes_from_captures(causal,[key],now,calendar)
            if key in quotes:
                st['quote']=quotes[key]
                st['_snapshot']=quotes[key]['snapshot']
        states[key]=st
    return states


def installed_at(installs, now):
    candidates=[r for r in installs if r['installed_ms']<=now]
    if not candidates:
        return {}
    latest=max(r['installed_ms'] for r in candidates)
    versions=[r['artifacts'] for r in candidates if r['installed_ms']==latest]
    if any(v!=versions[0] for v in versions):
        raise ValueError('Conflicting installed artifact versions')
    return versions[0]
