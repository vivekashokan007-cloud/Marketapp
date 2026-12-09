import sys
import unittest
from unittest.mock import patch
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ev_v12_calendar as cal
import bnf_scenario_engine_v1 as scenarios
import score_outcome_bounds as bounds
import challenger_compare as comparison
import legacy_oos_score as scorer


def stamp(day, hour, minute):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=cal.IST).timestamp() * 1000)


class OutcomeBoundsTest(unittest.TestCase):
    def test_exit_rejects_same_strike_wrong_contract_and_uses_exit_date(self):
        ent = {'legs': [{'option_type': 'CE', 'strike': 57000, 'qty': 1,
                         'instrument_key': 'exact'}], 'net_debit_points': 100,
               'entry_fee_rupees': 2}
        wrong = {'option_type': 'CE', 'strike': 57000, 'instrument_key': 'different',
                 'bid': 105, 'ask': 106}
        self.assertEqual(comparison.realised_exit(ent, [wrong], 30, '2026-12-08'), (None, 'missing_exit'))
        exact = dict(wrong, instrument_key='exact')
        with patch.object(comparison.fees, 'one_side_fee', return_value=3) as fee:
            result, status = comparison.realised_exit(ent, [wrong, exact], 30, '2026-12-08')
        self.assertEqual(status, 'executable_quote')
        self.assertEqual(result['after_cost_rupees'], 145)
        self.assertEqual(fee.call_args.args[-1], '2026-12-08')

    def test_iv_strata_ignore_future_snapshots_and_use_only_earlier_sessions(self):
        from datetime import timedelta
        from datetime import date
        start = date(2026, 11, 1)
        def snap(day, hour, iv):
            dt = datetime(day.year, day.month, day.day, hour, 0, tzinfo=cal.IST)
            return {'status': 'OK', 'session_date': day.isoformat(),
                    't_ms': int(dt.timestamp() * 1000), 'legs': [{'iv_raw': iv}]}
        snapshots = [snap(start + timedelta(days=i), 9, i + 1) for i in range(7)]
        target = (start + timedelta(days=6)).isoformat()
        heldout = {f'{metric}_{tag}_{level}': 0.5 for tag in ('r', 'div')
                   for metric in ('winkler', 'coverage') for level in (80, 90)}
        folds = [{'target_session': target, 'heldout': heldout}]
        base = scorer.stratified(folds, snapshots)
        future = snapshots + [snap(start + timedelta(days=6), 10, 1000),
                              snap(start + timedelta(days=7), 9, 1000)]
        self.assertEqual(base, scorer.stratified(folds, future))
        self.assertEqual(base['terciles']['high']['sessions'], [target])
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
