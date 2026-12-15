"""Individually screen saved 15-Dec opening long-option books against raw captures.

Uses the earlier hash-verifying reconstruction modules in the evidence folder.
The saved 09:15/09:20/09:35 books were reconstructed later than the phone's
old unsuccessful decision, so these are development observations only.
"""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys
import tempfile

from opening_pair_quality import screen_pair


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_root', type=Path)
    args = parser.parse_args()
    root = args.evidence_root.resolve()
    sys.path[:0] = [str(root / 'dec15_wait_replay'), str(root / 'audit15')]
    import reconstruct as rec
    market = rec.M
    docs = rec.docs('marks') + rec.docs('missing')
    capture_meta, grouped, records = {}, defaultdict(list), []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        rec.init(folder)
        for slot in rec.r.CUTS:
            now, cap = rec.getcap(folder, slot)
            master = market.option_master([market.normalize_capture(c['meta'], c['body']) for c in cap['records']], now)
            for c in cap['records']:
                if c['meta']['endpoint'] == '/v3/market-quote/quotes':
                    docs.append(c)
            path = root / 'audit15' / ('intraday_' + slot.replace(':', '') + '.jsonl')
            for line in path.read_text().splitlines():
                row = json.loads(line)
                if row['h'] != '60m':
                    continue
                leg = row['economics']['legs'][0]
                identity = master.get(leg['instrument_key'])
                verified = bool(identity and identity['expiry'] == row['economics']['expiry']
                                and identity['strike'] == leg['strike'] and identity['option_type'] == leg['option_type'])
                records.append((row, leg, verified))
    seen = set()
    for doc in docs:
        meta, body = doc['meta'], doc['body']
        cid = meta['capture_id']
        if cid in seen or meta['endpoint'] != '/v3/market-quote/quotes':
            continue
        seen.add(cid)
        receipt = market.parse_db_ts_ms(meta['response_received_at'])
        for quote in (body.get('data') or {}).values():
            if not isinstance(quote, dict) or not quote.get('instrument_token'):
                continue
            depth = quote.get('depth') or {}
            bid = (depth.get('buy') or [{}])[0]
            ask = (depth.get('sell') or [{}])[0]
            grouped[quote['instrument_token']].append(dict(
                capture_id=cid, feed_ms=market.parse_db_ts_ms(quote.get('timestamp')), receipt_ms=receipt,
                bid=bid.get('price'), ask=ask.get('price'), bid_qty=bid.get('quantity'), ask_qty=ask.get('quantity')))
    counts, by_slot = Counter(), defaultdict(Counter)
    details = []
    for row, leg, verified in records:
        t0 = row['economics']['t0_ms']; target = t0 + 3600000
        key = leg['instrument_key']
        quotes = grouped.get(key, [])
        start = next((q for q in quotes if q['capture_id'] == leg['capture_id']), None)
        # A strict mark needs both feed and receipt in the original window.
        end = next((q for q in sorted(quotes, key=lambda q: q['receipt_ms'])
                    if isinstance(q['feed_ms'], int) and target <= q['feed_ms'] <= target + 90000
                    and target <= q['receipt_ms'] <= target + 90000), None)
        ident = dict(expiry=row['economics']['expiry'], instrument_key=key,
                     side=leg['option_type'], strike=leg['strike'])
        if start is None:
            outcome = {'tier': 'excluded', 'reasons': ['original_start_capture_missing']}
        elif end is None:
            outcome = {'tier': 'excluded', 'reasons': ['strict_window_mark_missing']}
        else:
            outcome = screen_pair(dict(decision_ms=t0, contract_provenance_verified=verified,
                                       start={**ident, **start}, end={**ident, **end}))
        counts[outcome['tier']] += 1
        by_slot[row['slot']][outcome['tier']] += 1
        for why in outcome['reasons']:
            counts['reason:' + why] += 1
        details.append(dict(slot=row['slot'], side=leg['option_type'], strike=leg['strike'],
                            instrument_key=key, decision_ms=t0, start_capture_id=leg['capture_id'],
                            end_capture_id=end['capture_id'] if end else None,
                            master_verified=verified, **outcome))
    print(json.dumps({'records': len(records), 'counts': dict(counts),
                      'slots': {k: dict(v) for k, v in sorted(by_slot.items())},
                      'independent_sessions': 1,
                      'qualification': 'development reconstruction; strict quote screens do not prove execution',
                      'details': details}, indent=2))


if __name__ == '__main__':
    main()
