import copy
import unittest
from datetime import datetime, timedelta
import legacy_oos_score_corrected as scorer


def snapshot(day, hour, value):
    stamp = scorer.ms.ist_to_ms(datetime.fromisoformat(day).replace(hour=hour, tzinfo=scorer.ms.IST))
    return {'session_date': day, 'status': 'OK', 't_ms': stamp, 'legs': [{'iv_raw': value}]}


def fold(day):
    return {'target_session': day, 'heldout': {f'{kind}_{tag}_{nom}': .5 for kind in ('winkler', 'coverage') for tag in ('r', 'div') for nom in (80, 90)}}


class CausalStrataTest(unittest.TestCase):
    def test_aggregate_width_verdict_is_withheld(self):
        result = scorer.standardized_error([fold('2026-12-01')])
        self.assertEqual(result['status'], 'WITHHELD_NONCOMPARABLE_VARIANCES')

    def test_expiry_is_known_at_decision_and_does_not_use_future(self):
        snaps = [{'t_ms': 10, 'expiry': '2026-12-29'}, {'t_ms': 21, 'expiry': '2027-01-25'}]
        self.assertEqual(scorer.expiry_known_at_cutoff(snaps, 20), {'2026-12-29'})
        self.assertEqual(scorer.expiry_known_at_cutoff(snaps, 9), set())
        self.assertEqual(len(scorer.expiry_known_at_cutoff(snaps, 21)), 2)

    def test_future_snapshots_do_not_affect_labels_or_thresholds(self):
        days = [(datetime(2026, 11, 1) + timedelta(days=i)).date().isoformat() for i in range(9)]
        snaps = [snapshot(d, 9, 10+i) for i, d in enumerate(days)]
        folds = [fold(days[7])]
        baseline = scorer.stratified(folds, snaps)
        contaminated = snaps + [snapshot(days[7], 10, 999), snapshot(days[8], 9, 999)]
        self.assertEqual(baseline, scorer.stratified(folds, contaminated))
        self.assertEqual(baseline['terciles']['high']['n_sessions'], 1)

    def test_missing_target_precutoff_is_not_backfilled_from_future(self):
        days = [(datetime(2026, 11, 1) + timedelta(days=i)).date().isoformat() for i in range(8)]
        snaps = [snapshot(d, 9, 10+i) for i, d in enumerate(days[:-1])] + [snapshot(days[-1], 10, 50)]
        result = scorer.stratified([fold(days[-1])], snaps)
        self.assertEqual(result['status'], 'INSUFFICIENT_CAUSAL_IV_SUPPORT')
        self.assertEqual(result['unlabelled_folds'], 1)
