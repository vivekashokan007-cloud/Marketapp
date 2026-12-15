import copy
from datetime import datetime
import math
import unittest

import bnf_market_state_v1 as market
import continuous_context as cc
import direction_surface as ds
from continuous_policy_score import score_registered_continuous,SUPPLEMENT_SHA256,DEC_REGISTRY_SHA256
from prospective_policy_score import read_direction,score_registered_december
from test_direction_surface import fixture, EXP, T0, C, state, SYNTHETIC_BUDGETS


def ms(iso):
    return market.ist_to_ms(datetime.fromisoformat(iso+'+05:30'))


def cap(iso, price, *, opening=100., reference=99., skew=0):
    t=ms(iso); day=iso[:10]
    row=dict(instrument_token=market.INDEX_KEY,last_price=price,
             timestamp=market.ms_to_ist(t-1000+skew).isoformat(),
             last_trade_time=str(t-2000),
             ohlc=dict(open=opening,ts=ms(day+'T00:00:00')),net_change=price-reference)
    return dict(capture_id=iso,endpoint='/v3/market-quote/quotes',receipt_ms=t,
                request_started_ms=t-1500,sha256='a'*64,body=dict(status='success',data={'I':row}))


class ContinuityTests(unittest.TestCase):
    def test_monday_open_uses_friday_no_wait_and_gap_separate(self):
        # Synthetic Sunday closure, first five seconds after open.
        t=ms('2026-12-14T09:15:05')
        caps=[cap('2026-12-11T14:30:05',98.),cap('2026-12-11T15:30:00',99.01),
              cap('2026-12-14T09:15:05',100.5)]
        out=cc.context(caps,t)
        self.assertEqual(out['regime'],'CLOSURE_CROSSING')
        self.assertEqual(out['previous_ms'],ms('2026-12-11T14:30:05'))
        self.assertAlmostEqual(out['overnight_gap_log_return'],math.log(100/99))
        self.assertAlmostEqual(out['active_log_return'],math.log(99/98)+math.log(100.5/100))
        self.assertAlmostEqual(out['total_log_return'],math.log(100.5/98))
        self.assertAlmostEqual(out['proxy_minus_broker_reference'],.01)
        self.assertIsNone(ds.spot_context(caps,t))

    def test_first_hour_boundary_and_late_freeze(self):
        early=cap('2026-12-14T10:15:00',102.)
        c=cc.context([early],ms('2026-12-14T10:15:00'))
        self.assertEqual(c['anchor_kind'],'BROKER_REPORTED_OPEN_AVAILABLE_AT_CUTOFF')
        self.assertAlmostEqual(c['total_log_return'],math.log(102/100))
        self.assertIsNone(c['overnight_gap_log_return'])
        late=[cap('2026-12-14T14:30:00',103.),cap('2026-12-14T15:30:00',104.),
              cap('2026-12-14T15:34:59',200.)]
        c=cc.context(late,ms('2026-12-14T15:35:00'))
        self.assertEqual(c['regime'],'POST_CASH_CLOSE_FROZEN')
        self.assertEqual(c['current']['spot'],104.)
        self.assertEqual(c['cash_context_age_ms'],300000)
        self.assertAlmostEqual(c['total_log_return'],math.log(104/103))

    def test_holiday_crossing_and_invalid_clocks(self):
        t=ms('2026-12-28T09:40:00')
        caps=[cap('2026-12-24T14:55:00',98.),cap('2026-12-28T09:40:00',100.)]
        c=cc.context(caps,t)
        self.assertEqual(c['previous_ms'],ms('2026-12-24T14:55:00'))
        self.assertIsNone(c['prior_close_proxy'])
        self.assertIsNone(cc.context(caps[1:],t))
        bad=copy.deepcopy(caps);bad[1]['body']['data']['I']['net_change']=None
        self.assertIsNone(cc.context(bad,t))
        bad=copy.deepcopy(caps);bad[1]['body']['data']['I']['last_trade_time']=str(t-86400000)
        self.assertIsNone(cc.context(bad,t))
        bad=copy.deepcopy(caps);bad[1]['receipt_ms']=t+1
        self.assertIsNone(cc.context(bad,t))
        bad=copy.deepcopy(caps);bad[1]['body']['data']['I']['timestamp']=market.ms_to_ist(t+1).isoformat()
        self.assertIsNone(cc.context(bad,t))
        self.assertIsNone(cc.context(caps,ms('2027-01-04T09:40:00')))
        self.assertIsNone(cc.context(caps,ms('2026-12-25T09:40:00')))

    def test_small_source_clock_discrepancy_only_when_both_available(self):
        caps=[cap('2026-12-14T12:00:00',100.),cap('2026-12-14T13:00:00',101.,skew=1012)]
        t=ms('2026-12-14T13:00:00')
        self.assertIsNone(cc.context(caps,t))
        c=cc.context(caps,t+12)
        self.assertEqual(c['current']['feed_minus_receipt_ms'],12)
        bad=copy.deepcopy(caps);bad[1]['body']['data']['I']['timestamp']=market.ms_to_ist(t+5001).isoformat()
        self.assertIsNone(cc.context(bad,t+5001))

    def test_explicit_v2_full_menu_and_native_v1_seal_separation(self):
        a,b,h,c=fixture()
        for x in [c,*h.values()]:
            x.update(version=cc.VERSION,regime='CLOSURE_CROSSING',
                     active_direction=x['direction'],gap_direction=1)
        states={(EXP,k,cp):state(k,cp,keep_snapshot=True) for k in (64500.,64700.) for cp in ('CE','PE')}
        out=ds.compare(states,{EXP:{'60m':a}},[],cutoff_ms=T0,calendar=C,
                       budgets=SYNTHETIC_BUDGETS,open_risk=0.,
                       context_provider=lambda _,t:c if t==T0 else h.get(t),
                       context_match=cc.matches,version=cc.VERSION)
        for result in out['arms'].values():
            self.assertEqual(result['status'],'ENTER')
            self.assertEqual(result['candidate_count'],result['expected_candidate_count'])
            rec=result['record']
            ds.verify(rec,cc.VERSION+'.decision')
            ds.private_replay_decision(rec,version=cc.VERSION)
            with self.assertRaises(ValueError):
                ds.private_replay_decision(rec)
        self.assertFalse(cc.matches(dict(c,gap_direction=-1),c))
        self.assertFalse(cc.matches(dict(c,regime='IN_SESSION'),c))

    def test_v2_registered_denominator_and_wrong_scope(self):
        t=ms('2026-12-16T09:20:00')
        receipt=dict(registered_ms=t-86400000,manifest_sha256=DEC_REGISTRY_SHA256,
                     supplement_sha256=SUPPLEMENT_SHA256,source_ref='SYNTHETIC_ONLY')
        doc=dict(as_of_ms=t+1,continuous_publication_receipt=receipt,reports=[
            dict(cutoff_ms=t,continuous_direction_report=dict(cutoff_ms=t,scope='OFFLINE_DIRECTION_SURFACE_V1_NOT_LIVE'))])
        r=score_registered_continuous(doc)['continuous_challengers']
        self.assertEqual(r['registered'],88)
        self.assertEqual(r['matched'],0)
        self.assertEqual(r['exclusions'],{'CONTINUOUS_REPORT_MISSING_OR_MISMATCHED':1,
                                          'OPPORTUNITY_NOT_YET_MATURE':87})
        self.assertEqual(r['window_coverage']['OPENING']['registered'],22)
        doc['continuous_publication_receipt']['registered_ms']=t
        with self.assertRaisesRegex(ValueError,'INVALID_CONTINUOUS'):
            score_registered_continuous(doc)

    def test_capture_aligned_stratum_fixed_clock_never_replaces_primary(self):
        t=ms('2026-12-16T09:20:00')
        receipt=dict(registered_ms=t-86400000,manifest_sha256=DEC_REGISTRY_SHA256,
                     supplement_sha256=SUPPLEMENT_SHA256,source_ref='SYNTHETIC_ONLY')
        doc=dict(as_of_ms=t+45_001,continuous_publication_receipt=receipt,reports=[
            dict(cutoff_ms=t+45_000,continuous_direction_report=dict(cutoff_ms=t+45_000,scope=cc.SCOPE,
                entries=[dict(admission_ms=t+75_000)]))])
        r=score_registered_continuous(doc,stratum='CAPTURE_ALIGNED_45S')
        self.assertEqual(r['offset_ms'],45_000)
        self.assertEqual(r['continuous_challengers']['registered'],88)
        self.assertEqual(r['continuous_challengers']['matched'],0)
        with self.assertRaisesRegex(ValueError,'UNREGISTERED_OR_DUPLICATE'):
            score_registered_continuous(doc)
        doc['reports'][0]['continuous_direction_report']['entries'][0]['admission_ms']=t+30_000
        with self.assertRaisesRegex(ValueError,'REGISTERED_CLOCK_MISMATCH'):
            score_registered_continuous(doc,stratum='CAPTURE_ALIGNED_45S')
        doc['reports']=[]
        doc['continuous_publication_receipt']['registered_ms']=t+1
        with self.assertRaisesRegex(ValueError,'INVALID_CONTINUOUS'):
            score_registered_continuous(doc,stratum='CAPTURE_ALIGNED_45S')


if __name__=='__main__':
    unittest.main()
