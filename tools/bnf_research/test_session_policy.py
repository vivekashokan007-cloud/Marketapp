"""Regression checks for replay chronology and per-policy reservations."""
import unittest
from unittest.mock import patch

from session_policy import Portfolio, evaluate_session, checked_schedule


class SessionReplay(unittest.TestCase):
    def test_accrual_uses_each_policys_own_close_and_releases_only_at_that_time(self):
        def point(cutoff, admission):
            return dict(cutoff_ms=cutoff, admission_ms=admission, external_risk_at_cutoff=5,
                        external_risk_at_admission=5, external_reserved_at_cutoff=10,
                        external_reserved_at_admission=10)

        data = dict(start_ms=1, end_ms=20, coverage='SYNTHETIC',
                    account=dict(balance_rupees=100, as_of_ms=0, opening_positions=[]), budgets={},
                    policies=[dict(arm='control', priority='single_leg_first', monitor=policy)
                              for policy in ('installed', 'barriers')],
                    opportunities=[point(1, 2), point(4, 5), point(7, 8), point(11, 12)],
                    monitor_ms=[3, 6, 9, 15, 19], installed_artifacts=[dict(installed_ms=0, artifacts={'f':1})],
                    rate=.06, rate_provenance='synthetic')

        fake_state = dict(identity=dict(expiry='x', strike=1, option_type='CE'), status='OK')
        caps = []
        admissions = []

        def price(*args, cutoff_ms, budgets, decision_sink, **kwargs):
            free = budgets['available_capital_rupees']
            caps.append((cutoff_ms, free))
            chosen = dict(candidate_id='TEST') if free >= (15 if cutoff_ms == 7 else 70) else None
            decision_sink['control','single_leg_first'] = 'test_decision'
            return dict(choices=dict(control=dict(single_leg_first=chosen)))

        def replay(policy, decision, case, *args):
            admission = case['admission_ms']
            admissions.append((policy, admission, case['admission_open_worst_case_rupees']))
            closes = 3 if admission == 2 and policy == 'installed' else 9 if admission < 8 else 15
            reservation, risk = (15, 12) if admission == 8 else (70, 55)
            return dict(status='CLOSED', admission=dict(admitted_ms=admission, reserved_rupees=reservation, worst_case_rupees=risk),
                        close=dict(closed_ms=closes, net_rupees=5))

        with patch('session_policy.states_at', return_value={'t':fake_state}), patch(
            'session_policy.compare', side_effect=price), patch('session_policy.replay_position', side_effect=replay):
            report = evaluate_session(data, [], None)

        installed, barriers = report['policies']
        self.assertEqual([row['status'] for row in installed['entries']], ['ADMITTED', 'ADMITTED', 'ADMITTED', 'ADMITTED'])
        self.assertEqual([row['status'] for row in barriers['entries']], ['ADMITTED', 'WAIT', 'ADMITTED', 'ADMITTED'])
        self.assertIn((4, 20), caps)
        self.assertIn((4, 95), caps)
        self.assertEqual([p['realized_net_rupees'] for p in report['policies']], [20, 15])
        self.assertEqual(admissions, [('installed',2,5), ('barriers',2,5), ('installed',5,5),
                                      ('installed',8,60), ('barriers',8,60), ('installed',12,17), ('barriers',12,17)])
        self.assertEqual([p['peak_concurrent'] for p in report['policies']], [2, 2])

    def test_open_and_quote_gap_leave_complete_net_unknown(self):
        portfolio = Portfolio()
        portfolio.add(dict(status='INCOMPLETE_OBSERVATIONS', admission=dict(
            admitted_ms=10, reserved_rupees=50, worst_case_rupees=44), missing_ms=[14]))
        portfolio.add(dict(status='CLOSED', admission=dict(admitted_ms=12, reserved_rupees=60, worst_case_rupees=55),
                           close=dict(closed_ms=16,net_rupees=-5)))
        self.assertEqual(portfolio.overview(15)[1]['status'], 'OPEN')
        self.assertEqual(portfolio.overview(16)[1]['status'], 'CLOSED')
        report = portfolio.summary(20)
        self.assertEqual(report['peak_reserved_rupees'], 110)
        self.assertEqual(report['peak_concurrent'], 2)
        self.assertEqual(report['open_at_end'], 1)
        self.assertEqual(report['realized_net_rupees'], -5)
        self.assertIsNone(report['complete_net_rupees'])

    def test_decision_before_session_is_rejected(self):
        data = dict(start_ms=10, end_ms=30,
                    account=dict(as_of_ms=0, opening_positions=[]),
                    opportunities=[dict(cutoff_ms=9, admission_ms=11)], monitor_ms=[20])
        with self.assertRaises(ValueError):
            checked_schedule(data)
