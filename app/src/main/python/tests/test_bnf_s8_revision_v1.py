"""Regression evidence for the section-8 revision (F1, F7.3, challenger invariants)."""
import math, os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from datetime import datetime
import bnf_market_state_v1 as ms         # noqa: E402
import bnf_scenario_engine_v1 as se          # noqa: E402
import bnf_premium_forecaster_v1 as fc       # noqa: E402
import ev_v12_calendar as cal                # noqa: E402


def _pair(j, sess, r=0.001, dv=0.0005):
    y, m, d = (int(x) for x in sess.split('-'))
    t0 = ms.ist_to_ms(datetime(y, m, d, 10, 0, tzinfo=ms.IST))
    t1 = ms.ist_to_ms(datetime(y, m, d, 11, 0, tzinfo=ms.IST))
    return {'instrument_key': 'NSE_FO|%d' % (1000 + j), 'expiry': '2026-06-30', 'option_type': 'CE',
            'strike': 54000.0 + 100 * j, 'session_date': sess, 't0_ms': t0, 't1_ms': t1,
            't1_session_date': sess, 'label_available_ms': t1, 'f0': 54000.0,
            'f1': 54000.0 * math.exp(r), 'r': r, 'iv0': 0.18, 'iv1': 0.18 + dv, 'div': dv,
            'iv_unit': se.IV_UNIT, 'expiry_regime': 'MONTHLY',
            'horizon': dict(se.horizon_identity('60m'))}


class ChallengerInvariants(unittest.TestCase):
    def test_pair_validator_rejects_inconsistent_div(self):
        p = _pair(0, '2026-06-01')
        p['div'] = 0.5                               # no longer iv1 - iv0
        with self.assertRaises(fc.EvidenceError):
            se._m2x_validate_pair(p)

    def test_standardising_underlying_quantities_keeps_invariants(self):
        p = _pair(0, '2026-06-01', r=0.004, dv=0.002)
        s0 = 0.18
        q = dict(p, r=p['r'] / s0, div=p['div'] / s0, f1=p['f0'] * math.exp(p['r'] / s0),
                 iv0=p['iv0'] / s0, iv1=p['iv1'] / s0)
        se._m2x_validate_pair(q)                     # must not raise


class SealedOvernightShare(unittest.TestCase):
    def _fit(self, **kw):
        sessions = ['2026-06-%02d' % d for d in (1, 2, 3, 4, 5, 8, 9)]
        pairs = [_pair(j, s) for s in sessions for j in range(8)]
        cutoff = max(p['label_available_ms'] for p in pairs) + 86_400_000
        return se.fit_m2_cross_expiry(pairs, cutoff_ms=cutoff, session_date='2026-06-10',
                                      horizon_name='60m', expiry='2026-06-30', expiry_regime='MONTHLY',
                                      k=32, evidence_time_basis='DEVICE_POLL_CLOCK_RESEARCH_PROXY', **kw)

    def test_default_is_unchanged_and_still_undeclared(self):
        a = self._fit()
        self.assertIsNone(a.get('overnight_variance_share'))
        self.assertIn('OVERNIGHT_PATH_SHARE_NOT_ESTIMATED', a['limitations'])

    def test_declared_share_is_sealed_and_changes_the_id(self):
        a, b = self._fit(), self._fit(overnight_variance_share=0.6)
        self.assertEqual(b['overnight_variance_share'], 0.6)
        self.assertNotIn('OVERNIGHT_PATH_SHARE_NOT_ESTIMATED', b['limitations'])
        self.assertNotEqual(a['artifact_id'], b['artifact_id'])


class ScenarioSetCalendar(unittest.TestCase):
    def test_signature_threads_calendar(self):
        import inspect
        self.assertIn('calendar', inspect.signature(se.scenario_set).parameters)


if __name__ == '__main__':
    unittest.main()
