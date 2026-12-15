"""Invented prices and tokens. No private captures in source control."""
from copy import deepcopy
import unittest

import expiry_memory as em
import memory_coverage
from context_weights import aligned_point
from test_continuous_context import ms, cap

TOKEN = 'NSE_FO|123'
EXP = '2026-12-29'
FRIDAY = '2026-12-11T15:25:07'
OPEN = '2026-12-14T09:15:06'
CUTOFF = '2026-12-14T09:15:12'


def chain(iso, px=100, iv=20):
    c = cap(iso, 200)
    opt = dict(instrument_key=TOKEN, market_data=dict(bid_price=px-1, ask_price=px+1, oi=100),
               option_greeks=dict(iv=iv, delta=-.5, gamma=.002, theta=-7, vega=2))
    row = dict(underlying_key=em.market.INDEX_KEY, expiry=EXP, strike_price=64000,
               put_options=opt, underlying_spot_price=63900, pcr=.8)
    c.update(endpoint=em.CHAIN, contract_expiry=EXP, body=dict(status='success', data=[row]))
    return c


def run_at(rows, when=CUTOFF, start='2026-12-11'):
    return em.build(rows, key=TOKEN, expiry=EXP, strike=64000, side='PE',
                    start=start, cutoff_ms=ms(when))


class ExpiryMemoryTest(unittest.TestCase):
    def test_denominator_keeps_missing_side_and_uneven_history(self):
        q = memory_coverage.coverage([chain(OPEN)], start='2026-12-11',
                                     expiry=EXP, cutoff_ms=ms(CUTOFF))
        self.assertEqual(q['counts']['CE'], dict(sampled_strikes=1, missing_token=1))
        self.assertEqual(q['counts']['PE']['all_sessions_observed'], 0)
        self.assertEqual(q['counts']['PE']['current_iv'], 1)
        with self.assertRaises(ValueError):
            memory_coverage.coverage([], start='2026-12-11', expiry=EXP, cutoff_ms=ms(CUTOFF))

    def test_first_seconds_no_minimum_wait_and_no_leakage(self):
        past, now, future = chain(FRIDAY), chain(OPEN, 120, 18), chain('2026-12-14T09:16:06', 1)
        r = run_at([future, now, past])
        self.assertEqual(r, run_at([past, now]))
        self.assertEqual(r['sessions_observed'], 2)
        self.assertEqual(r['change_from_previous_session']['mid'], 20)
        self.assertEqual(r['change_from_previous_session']['iv_percent'], -2)
        self.assertFalse(r['execution_evidence'] or r['live_authority'])
        self.assertIsNone(em.research_point(r))
        self.assertEqual(run_at([past, now], '2026-12-14T09:15:05')['sessions'][-1]['status'], 'NO_CHAIN')

    def test_context_arriving_after_chain_is_not_backdated(self):
        c = cap('2026-12-14T09:15:20', 64000)
        vix = dict(c['body']['data']['I'], instrument_token=em.VIX, last_price=15)
        c['body']['data']['V'] = vix
        rows = [chain(OPEN), c]
        self.assertEqual(run_at(rows), run_at(rows[:1]))
        now = run_at(rows, '2026-12-14T09:15:21')['sessions'][-1]['values']
        self.assertEqual((now['india_vix'], now['index_spot']), (15, 64000))
        vix.update(timestamp=ms('2026-12-14T09:15:22'))
        now = run_at(rows, '2026-12-14T09:15:21')['sessions'][-1]['values']
        self.assertIsNone(now['india_vix'])

    def test_identity_changes_and_duplicate_rows(self):
        c = chain(OPEN)
        for attr, wrong in [('expiry', '2026-12-22'), ('strike_price', 64100), ('underlying_key', 'OTHER')]:
            bad = deepcopy(c)
            bad['body']['data'][0][attr] = wrong
            with self.assertRaises(ValueError):
                run_at([bad])
        with self.assertRaises(ValueError):
            run_at([c, deepcopy(c)])
        other = dict(c, contract_expiry='2026-12-22')
        self.assertEqual(run_at([other])['sessions_observed'], 0)
        c['body']['data'] *= 2
        with self.assertRaises(ValueError):
            run_at([c])

    def test_latest_missing_does_not_silently_reuse_old_contract(self):
        c = chain('2026-12-14T09:15:10')
        c['body']['data'].clear()
        self.assertEqual(run_at([chain(OPEN), c])['sessions'][-1]['status'], 'NO_EXACT_CONTRACT')
        wrong = chain(OPEN)
        wrong['body']['data'][0]['put_options']['instrument_key'] = 'NSE_FO|321'
        with self.assertRaises(ValueError):
            run_at([wrong])

    def test_absence_requires_same_day_master_covering_the_expiry(self):
        c = chain(OPEN)
        c['body']['data'].clear()
        master = dict(chain('2026-12-14T09:15:04'), endpoint='/v2/option/contract')
        master['body']['data'] = [dict(underlying_key=em.market.INDEX_KEY, expiry=EXP,
                                       instrument_key='NSE_FO|9', strike_price=69000, instrument_type='CE')]
        s = run_at([master, c])['sessions'][-1]
        self.assertEqual(s['status'], 'ABSENT_FROM_SAMPLED_MASTER_AND_CHAIN')
        self.assertIsNone(s['values'])
        master['body']['data'][0]['expiry'] = '2026-12-22'
        self.assertEqual(run_at([master, c])['sessions'][-1]['status'], 'NO_EXACT_CONTRACT')

    def test_stale_and_missing_and_closed(self):
        records = [chain('2026-12-10T15:25:07'), chain(OPEN)]
        r = run_at(records, start='2026-12-10')
        self.assertIsNone(r['change_from_previous_session']['mid'])
        self.assertEqual(r['change_from_window_start']['mid'], 0)
        for cutoff in ['2026-12-14T09:16:37', '2026-12-14T15:31:00']:
            s = run_at(records+[chain(FRIDAY)], cutoff)
            self.assertEqual(s['sessions'][-1]['status'], 'HISTORICAL_ONLY')
            self.assertIsNone(s['change_from_previous_session']['mid'])
        for cutoff in ['2026-12-13T11:15:00', '2026-12-30T11:15:00']:
            with self.assertRaises(ValueError):
                run_at(records, cutoff)

    def test_zero_iv_missing_greeks_and_crossed_quotes(self):
        c = chain(OPEN, iv=0)
        c['body']['data'][0]['put_options']['market_data']['ask_price'] = 98
        vals = run_at([c])['sessions'][-1]['values']
        for k in ['iv_percent', 'delta', 'vega', 'gamma', 'theta', 'mid', 'spread']:
            self.assertIsNone(vals[k])
        self.assertEqual(vals['oi'], 100)

    def test_invalid_master_or_provenance(self):
        for change in [dict(sha256='a'*63), dict(request_started_ms=ms(CUTOFF))]:
            with self.assertRaises(ValueError):
                run_at([dict(chain(OPEN), **change)])
        m = dict(chain(FRIDAY), endpoint='/v2/option/contract')
        with self.assertRaises(ValueError):
            run_at([m, chain(OPEN)])

    def test_research_point_requires_confirmed_both_days_and_matching_future(self):
        r = run_at([chain(FRIDAY), chain(OPEN, iv=19)])
        for s in r['sessions']:
            x = s['values']
            x.update(option_master=x['chain'], context=x['chain'], future_master=x['chain'],
                     future_mid=64000, future_key='NSE_FO|888')
        p = em.research_point(r)
        self.assertEqual(aligned_point(p, dict(instrument_key=TOKEN, t0_ms=ms(CUTOFF))), [0., -1., 0.])
        x['future_key'] = 'NSE_FO|889'
        self.assertIsNone(em.research_point(r))
