import copy
import json
import os
from datetime import datetime
from pathlib import Path
import unittest

import bnf_scenario_engine_v1 as engine
import bnf_premium_forecaster_v1 as forecast
import bnf_market_state_v1 as market
import ev_v12_calendar as calendar
from scenario_identity_join import join_source_identities


class ScenarioIdentityJoinTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = Path(os.environ.get('BNF_REPO_ROOT', Path(__file__).resolve().parents[2])) / 'app/src/main/python/tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json'
        bundle = json.loads(fixture.read_text())
        cls.art = bundle['artifacts']['2026-12-29']['60m']
        cls.now = market.ist_to_ms(datetime(2026, 12, 4, 9, 45, tzinfo=market.IST))
        h = dict(forecast.projection_horizons(cls.now, '2026-12-29', calendar.DEFAULT_CALENDAR)['60m'], name='60m')
        cls.scenarios = engine.scenario_set(cls.art, cutoff_ms=cls.now, horizon=h, calendar=calendar.DEFAULT_CALENDAR)

    def test_identity_aligns_with_every_sealed_draw(self):
        out = join_source_identities(self.art, self.scenarios, self.now)
        self.assertEqual(len(out), len(self.art['draws']))
        self.assertEqual(out['S000']['source_expiry'], self.art['draw_identity'][0]['expiry'])

    def test_rejects_tampered_artifact_or_scenario(self):
        art = copy.deepcopy(self.art); art['draw_identity'][0]['expiry'] = '2027-01-01'
        with self.assertRaises(Exception):
            join_source_identities(art, self.scenarios, self.now)
        ss = copy.deepcopy(self.scenarios); ss['scenarios'][0]['session'] = '2020-01-01'
        with self.assertRaises(Exception):
            join_source_identities(self.art, ss, self.now)

    def test_rejects_resealed_draw_mismatch(self):
        ss = copy.deepcopy(self.scenarios); ss['scenarios'][0]['r'] += 0.1
        ss['scenario_set_id'] = engine.canon_hash({k: v for k, v in ss.items() if k != 'scenario_set_id'})
        with self.assertRaisesRegex(ValueError, 'DRAW_IDENTITY_MISMATCH'):
            join_source_identities(self.art, ss, self.now)

    def test_rejects_resealed_invalid_or_noncausal_identity(self):
        changes = [
            {'expiry': 'not-a-date'},
            {'instrument_key': ''},
            {'t1_ms': self.art['model_cutoff_ms'] + 1},
            {'t0_ms': self.art['draw_identity'][0]['t1_ms']},
            {'t1_session_date': '2020-01-01'},
        ]
        for change in changes:
            with self.subTest(change=change):
                art = copy.deepcopy(self.art)
                art['draw_identity'][0].update(change)
                art['artifact_id'] = engine.artifact_seal(art)
                h = dict(forecast.projection_horizons(self.now, '2026-12-29', calendar.DEFAULT_CALENDAR)['60m'], name='60m')
                ss = engine.scenario_set(art, cutoff_ms=self.now, horizon=h, calendar=calendar.DEFAULT_CALENDAR)
                with self.assertRaisesRegex(ValueError, 'SOURCE_IDENTITY_INVALID'):
                    join_source_identities(art, ss, self.now)


if __name__ == '__main__':
    unittest.main()
