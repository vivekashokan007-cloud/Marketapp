import unittest
from draw_identity_audit import audit


def artifact(sessions, identities):
    return {'draws': [[0., 0.]] * len(sessions), 'draw_sessions': sessions, 'draw_identity': identities}


def row(expiry, t0=1, t1=2):
    return {'expiry': expiry, 't0_ms': t0, 't1_ms': t1}


class AuditTest(unittest.TestCase):
    def test_one_cycle_per_day(self):
        out = audit(artifact(['2026-01-02', '2026-01-03'], [row('2026-01-27'), row('2026-01-27')]))
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(out['distinct_entry_sessions'], 2)
        self.assertEqual(out['source_expiry_cycles'], 1)

    def test_mixed_cycle_day_is_not_silently_labeled(self):
        out = audit(artifact(['2026-01-02'] * 2, [row('2026-01-27'), row('2026-02-24')]))
        self.assertEqual(out['status'], 'AMBIGUOUS_MIXED_EXPIRIES_PER_SESSION')

    def test_missing_and_invalid_identity(self):
        self.assertEqual(audit({'draws': [[0, 0]], 'draw_sessions': ['2026-01-02']})['status'], 'UNAVAILABLE_MISSING_DRAW_IDENTITIES')
        self.assertEqual(audit(artifact(['2026-01-02'], [row('2026-01-27', 2, 1)]))['status'], 'UNAVAILABLE_INVALID_DRAW_IDENTITY')
        self.assertEqual(audit(artifact(['2026-01-02'], []))['status'], 'UNAVAILABLE_IDENTITY_COUNT_MISMATCH')


if __name__ == '__main__':
    unittest.main()
