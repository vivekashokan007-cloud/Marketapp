"""Research diagnostic for overlaps in selected sealed draw intervals.

Call only after draw identities have been checked. Counts use half-open intervals
[t0,t1); an equal end/start is not an overlap. No statistical independence is implied.
"""
from collections import Counter


def interval_overlap_audit(identities):
    rows = list(identities.values())
    counts = Counter()
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if max(a['source_t0_ms'], b['source_t0_ms']) < min(a['source_t1_ms'], b['source_t1_ms']):
                key = 'same_expiry_overlapping_pairs' if a['source_expiry'] == b['source_expiry'] else 'cross_expiry_overlapping_pairs'
                counts[key] += 1
    return {'draws': len(rows), 'same_expiry_overlapping_pairs': counts['same_expiry_overlapping_pairs'],
            'cross_expiry_overlapping_pairs': counts['cross_expiry_overlapping_pairs']}
