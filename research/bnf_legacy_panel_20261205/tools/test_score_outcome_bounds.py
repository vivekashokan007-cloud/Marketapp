import sys
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ev_v12_calendar as cal
import bnf_scenario_engine_v1 as scenarios
import score_outcome_bounds as bounds


def stamp(day, hour, minute):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=cal.IST).timestamp() * 1000)


class OutcomeBoundsTest(unittest.TestCase):
    def test_calendar_dates_do_not_skip_missing_observations(self):
        self.assertEqual(bounds.outcome_dates('2026-12-04', 'sessions_2', cal.DEFAULT_CALENDAR),
                         {'2026-12-04', '2026-12-08'})
        self.assertEqual(bounds.outcome_dates('2026-12-04', 'next_session', cal.DEFAULT_CALENDAR),
                         {'2026-12-04', '2026-12-07'})
        self.assertEqual(bounds.outcome_dates('2026-12-04', '60m', cal.DEFAULT_CALENDAR), {'2026-12-04'})

    def test_decision_time_and_dated_expiry_close(self):
        p = {'expiry': '2026-12-29', 't0_ms': stamp(29, 15, 20), 't1_ms': stamp(29, 15, 30)}
        self.assertTrue(bounds.eligible_pair(p, stamp(29, 15, 20)))
        self.assertFalse(bounds.eligible_pair(p, stamp(29, 15, 21)))
        self.assertFalse(bounds.eligible_pair(dict(p, t1_ms=stamp(29, 15, 31))))
        self.assertFalse(bounds.eligible_pair(dict(p, t1_ms=p['t0_ms'])))
        self.assertFalse(bounds.eligible_pair(dict(p, expiry='invalid')))

    def test_two_session_pair_requires_exact_calendar_exit_and_post_cutoff_entry(self):
        def observation(day, hour, minute):
            return {'instrument_key': 'contract', 'expiry': '2026-12-29',
                    'session_date': '2026-12-%02d' % day, 't_ms': stamp(day, hour, minute),
                    'forward': 57000, 'iv': .2}
        observations = [observation(4, 9, 30), observation(4, 9, 45),
                        observation(8, 9, 30), observation(8, 9, 45)]
        selected_dates = bounds.outcome_dates('2026-12-04', 'sessions_2', cal.DEFAULT_CALENDAR)
        pairs = scenarios.m2_pairs_from_observations(
            [o for o in observations if o['session_date'] in selected_dates],
            horizon_name='sessions_2', calendar=cal.DEFAULT_CALENDAR)
        accepted = [p for p in pairs if p['session_date'] == '2026-12-04'
                    and bounds.eligible_pair(p, stamp(4, 9, 45))]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]['t1_session_date'], '2026-12-08')
        self.assertEqual(accepted[0]['t0_ms'], stamp(4, 9, 45))


if __name__ == '__main__':
    unittest.main()
