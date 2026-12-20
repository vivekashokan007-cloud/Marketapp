"""Aggregate-only audit of independently owner-exported original chain rows.

Bytes, recorded clock order and independently server-marked time are different
claims. No IDs or original bodies are emitted. No write, network or fit.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from bnf_raw_panel_audit import rows, panel as raw


def audit(source, *, owner, cutoff):
    owner = raw.owner_id(owner)
    cutoff = raw.timestamp(cutoff)
    groups = defaultdict(Counter)
    seen = set()
    for row in source:
        raw.require(isinstance(row, dict) and row.get('owner_id') == owner, 'OWNER_MISMATCH')
        cid = row.get('capture_id')
        raw.require(isinstance(cid, str) and cid not in seen and len(seen) < raw.MAX_RECEIPTS,
                    'DUPLICATE_OR_LIMIT')
        seen.add(cid)
        raw.require(row.get('source') == 'upstox' and row.get('endpoint') == raw.ENDPOINT
                    and row.get('http_status') == 200 and row.get('result') == 'RECEIVED',
                    'SUCCESSFUL_CHAIN_EXPORT_REQUIRED')
        day = raw.exact_day(row.get('session_date')).isoformat()
        expiry = raw.exact_day(row.get('contract_expiry')).isoformat()
        c = groups[day, expiry]
        c['receipts'] += 1
        try:
            raw.verify_original_bytes(row)
            c['byte_integrity_pass'] += 1
        except raw.Refused as e:
            c['bytes_refused:'+str(e)] += 1
        # Full envelope additionally checks JSON and session clock order.
        try:
            raw.verify_envelope(row, owner, cutoff)
            c['envelope_pass'] += 1
            if row.get('first_seen_authority') == raw.SERVER_CLOCK_MARKER:
                c['server_marked_envelope_pass'] += 1
        except raw.Refused as e:
            c['envelope_refused:'+str(e)] += 1
    totals = Counter()
    for c in groups.values():
        totals.update(c)
    return dict(authority='OWNER_EXPORT_BYTE_AUDIT_NOT_MODEL_QUALIFICATION',
                totals=dict(totals), by_date_expiry=[dict(session_date=d, expiry=e, **c)
                                                       for (d,e),c in sorted(groups.items())])


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--authorized-export', type=Path, required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--cutoff', required=True)
    a = p.parse_args()
    try:
        report = audit(rows(a.authorized_export), owner=a.owner, cutoff=a.cutoff)
        print(json.dumps(report, sort_keys=True, indent=2))
        t = report['totals']
        raise SystemExit(0 if t.get('receipts',0) > 0 and t.get('receipts') == t.get('byte_integrity_pass') else 2)
    except raw.Refused as e:
        print(json.dumps(dict(status='REFUSED', reason=str(e))))
        raise SystemExit(2)
