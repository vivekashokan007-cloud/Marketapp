import math
import unittest
from bnf_action_selector_v1 import rank_eligible


def row(kind, score, eligible=True, horizon='sessions_3'):
    return dict(kind=kind,score=score,eligible=eligible,candidate_id=kind,horizon=horizon)


class PreferenceTests(unittest.TestCase):
    def test_single_leg_preference_across_horizons_and_control_preserved(self):
        rows=[row('BULL_CALL',10),row('LONG_CE',2,horizon='60m'),row('LONG_PE',3)]
        self.assertEqual(rank_eligible(rows)[0]['kind'],'BULL_CALL')
        self.assertEqual(rank_eligible(rows,single_leg_first=True)[0]['kind'],'LONG_PE')
        self.assertEqual(rows[0]['kind'],'BULL_CALL')

    def test_rejected_single_never_displaces_eligible_hedge(self):
        rows=[row('LONG_CE',100,False),row('BEAR_CALL',1)]
        self.assertEqual(rank_eligible(rows,single_leg_first=True)[0]['kind'],'BEAR_CALL')
        self.assertEqual(rank_eligible([row('LONG_PE',100,False)],single_leg_first=True),[])

    def test_invalid_eligible_score_cannot_win(self):
        for score in (math.nan,math.inf,True,None):
            with self.assertRaisesRegex(ValueError,'ELIGIBLE_SCORE_INVALID'):
                rank_eligible([row('LONG_CE',score)],single_leg_first=True)
