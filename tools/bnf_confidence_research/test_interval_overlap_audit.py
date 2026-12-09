import unittest
from interval_overlap_audit import interval_overlap_audit


def draw(start, end, expiry):
    return {'source_t0_ms': start, 'source_t1_ms': end, 'source_expiry': expiry}


class IntervalAuditTest(unittest.TestCase):
    def test_counts_pairs_and_excludes_touching_boundaries(self):
        data = {'a': draw(0, 10, 'X'), 'b': draw(3, 7, 'X'), 'c': draw(8, 12, 'Y'), 'd': draw(12, 20, 'Z')}
        result = interval_overlap_audit(data)
        self.assertEqual(result, {'draws': 4, 'same_expiry_overlapping_pairs': 1, 'cross_expiry_overlapping_pairs': 1})

    def test_cross_expiry_can_overlap_without_same_entry_session(self):
        data = {'monday': draw(0, 100, 'X'), 'tuesday': draw(50, 150, 'Y')}
        self.assertEqual(interval_overlap_audit(data)['cross_expiry_overlapping_pairs'], 1)

    def test_empty(self):
        self.assertEqual(interval_overlap_audit({})['draws'], 0)
