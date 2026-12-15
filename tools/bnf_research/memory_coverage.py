"""Count contract coverage in one supplied chain. No payoff or P&L inference."""
import argparse
from collections import Counter
import json

import expiry_memory as em


def coverage(captures, *, start, expiry, cutoff_ms):
    day = em.market.ms_to_ist(cutoff_ms).date()
    op, cl = em.clock(day, 9, 15), min(cutoff_ms, em.clock(day, 15, 30))
    chain = em.latest([c for c in captures if c.get('contract_expiry') == expiry
                       and op <= c['request_started_ms'] <= c['receipt_ms'] <= cl], em.CHAIN)
    if not chain or chain['body'].get('status') != 'success' or not chain['body'].get('data'):
        raise ValueError('no sampled chain')
    counts = {}
    for name, side in [('call_options', 'CE'), ('put_options', 'PE')]:
        count = Counter()
        for row in chain['body']['data']:
            count['sampled_strikes'] += 1
            key = (row.get(name) or {}).get('instrument_key')
            if not key:
                count['missing_token'] += 1
                continue
            try:
                r = em.build(captures, key=key, strike=row['strike_price'], side=side,
                             expiry=expiry, start=start, cutoff_ms=cutoff_ms)
            except (ValueError, em.market.StateRefused) as exc:
                count['refused'] += 1
                count['refused_'+str(exc)] += 1
                continue
            slots = r['sessions']
            count['absent_in_at_least_one_master_and_chain'] += int(any(
                s['status'] == 'ABSENT_FROM_SAMPLED_MASTER_AND_CHAIN' for s in slots))
            count['all_sessions_observed'] += int(len(slots) == r['sessions_observed'])
            count['all_sessions_iv'] += int(all((s['values'] or {}).get('iv_percent') for s in slots))
            count['all_sessions_mid'] += int(all((s['values'] or {}).get('mid') for s in slots))
            last = slots[-1]
            now = last['values'] if last['status'] == 'RECEIPT_RESEARCH' else None
            count['current_iv'] += int(bool(now and now['iv_percent']))
            count['current_mid'] += int(bool(now and now['mid']))
            count['research_point'] += int(em.research_point(r) is not None)
        counts[side] = dict(count)
    return dict(scope='RESEARCH_SAMPLE_COVERAGE_ONLY', cutoff_ms=cutoff_ms, window_start=start,
                expiry=expiry, source=em.evidence(chain), counts=counts)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expiry', required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--cutoff-ms', type=int, required=True)
    parser.add_argument('files', nargs='+')
    args = vars(parser.parse_args())
    print(json.dumps(coverage(em.load_captures(args.pop('files')), **args), indent=2))
