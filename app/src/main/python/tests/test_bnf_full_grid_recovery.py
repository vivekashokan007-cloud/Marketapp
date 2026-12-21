"""Regression: large authorized originals must not collapse into six slots,
and independent cloud arrival must survive label construction. Synthetic data.
"""
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from test_bnf_raw_training_panel_v1 import OWNER, row, body, decoded
from bnf_cp2_testlib import T0, C
import bnf_raw_training_panel_v1 as raw
import bnf_scenario_engine_v1 as se
import bnf_premium_forecaster_v1 as fc
sys.path.insert(0, str(Path(__file__).resolve().parents[5] / 'tools'))
import bnf_verified_publisher_input as adapter
import bnf_artifact_job as job
import bnf_artifact_producer as producer
import bnf_market_state_v1 as market
from datetime import date, datetime, timedelta


class FullGridRecovery(TestCase):
    def test_whole_dates_release_panel_memory_and_keep_global_ids(self):
        a = row(1, day='2026-12-17')
        b = row(2, day='2026-12-18')
        with patch.object(raw, 'MAX_PAIRS', 3):
            with self.assertRaisesRegex(raw.Refused, 'PANEL_PAIR_LIMIT'):
                raw.read_panel([a,b], owner=OWNER, cutoff='2026-12-19T00:00:00Z')
            panels = list(raw.read_session_panels([a,b], owner=OWNER, cutoff='2026-12-19T00:00:00Z'))
            self.assertEqual([len(x[1]) for x in panels], [1,1])
            with self.assertRaisesRegex(raw.Refused, 'CAPTURE_ID_DUPLICATE'):
                list(raw.read_session_panels([a,dict(b,capture_id=a['capture_id'])], owner=OWNER, cutoff='2026-12-19T00:00:00Z'))
            with self.assertRaisesRegex(raw.Refused, 'NOT_DATE_ORDERED'):
                list(raw.read_session_panels([b,a], owner=OWNER, cutoff='2026-12-19T00:00:00Z'))
            with self.assertRaisesRegex(raw.Refused, 'RECEIPT_LIMIT'):
                list(raw.read_session_panels([a,b], owner=OWNER, cutoff='2026-12-19T00:00:00Z', max_receipts=1))

    def test_regular_grid_includes_opening_and_separates_late(self):
        clocks = ['09:15:00','09:20:00','09:30:00','09:45:00','14:55:00','15:35:00']
        values = [dict(row(i+1,start=t,receive=t,seen=t+'.000001'),first_seen_authority=raw.SERVER_CLOCK_MARKER)
                  for i,t in enumerate(clocks)]
        values = [body(v, dict(decoded(v), synthetic_poll=i)) for i,v in enumerate(values)]
        rows, report = adapter.prepare(values, owner=OWNER, session='2026-12-21', cutoff='2026-12-20T00:00:00Z',full_regular_grid=True)
        self.assertEqual(len(rows), 5)
        self.assertEqual(report['grid'],'FULL_REGULAR_5_MINUTE')
        self.assertEqual(report['refusals']['LATE_REQUIRES_SYNCHRONIZED_FUTURES_SEAL'],1)
        self.assertEqual(report['observed_group_coverage'][0]['slot_count'],6)
        self.assertTrue(all(r['db_arrival_ms']==r['poll_ms']+1 for r in rows))
        self.assertEqual(1,len(adapter.prepare(values,owner=OWNER,session='2026-12-21',cutoff='2026-12-20T00:00:00Z')[0]))

    def test_raw_labels_are_known_only_after_both_arrivals(self):
        t1 = T0+3600_000
        a = dict(instrument_key='NSE_FO|1',session_date='2026-12-04',expiry='2026-12-29',t_ms=T0,forward=64000.,iv=.2,
                 strike=64500.,option_type='CE',expiry_regime='MONTHLY',iv_unit=se.IV_UNIT,snapshot_id='a')
        b = dict(a,t_ms=t1,forward=64100.,iv=.21,snapshot_id='b')
        raw_rows = [dict(snapshot_id=o['snapshot_id'],expiry=o['expiry'],poll_ms=o['t_ms'],
                         db_arrival_ms=t1+delta,receipt_sha256='a'*64) for o,delta in [(a,1000),(b,2000)]]
        job.bind_raw_availability([a,b],raw_rows)
        pairs = se.m2_pairs_from_observations([a,b],horizon_name='60m',calendar=C)
        self.assertEqual(pairs[0]['label_available_ms'],t1+2000)
        with self.assertRaisesRegex(fc.EvidenceError,'KNOWN_AT_INVALID'):
            se.m2_pairs_from_observations([a,dict(b,known_at_ms=t1-1)],horizon_name='60m',calendar=C)
        with self.assertRaisesRegex(ValueError,'PROVENANCE_MISMATCH'):
            job.bind_raw_availability([dict(b,expiry='2027-01-25')],raw_rows)

    def test_no_trusted_originals_no_fit_or_publisher(self):
        from datetime import datetime
        now = int(datetime.fromisoformat('2026-12-20T08:45:00+05:30').timestamp()*1000)
        out = job.run(None,now_ms=now,session='2026-12-21',expiries=['2026-12-29'],lookback_days=60,
                      daily_overnight_share=.5,publish=False,verified_raw_input=([row(1)],OWNER))
        self.assertEqual('NO_VERIFIED_PANEL_ROWS',out['status'])
        self.assertFalse(out['published'])

    def test_research_fit_requires_fifteen_distinct_mature_dates(self):
        days=list(C.sessions(date(2026,11,27),date(2026,12,18)))
        self.assertEqual(len(days),16)
        observations=[]
        for i,day in enumerate(days):
            t=market.ist_to_ms(datetime.fromisoformat(day.isoformat()+'T10:00:00+05:30'))
            for j in range(4):
                start=dict(instrument_key='NSE_FO|'+str(100+j),expiry='2026-12-29',session_date=day.isoformat(),
                    strike=64200.+j*100.,option_type='CE',expiry_regime='MONTHLY',iv_unit=se.IV_UNIT,
                    dte_days=(date(2026,12,29)-day).days,t_ms=t,forward=64000.+i*10,iv=.2,known_at_ms=t+1000)
                observations.extend([start,dict(start,t_ms=t+3600000,known_at_ms=t+3601000,forward=start['forward']+50+i,iv=.21)])
        cutoff=producer.session_open_ms('2026-12-21')
        # First 14 dates cannot satisfy the research criterion, although the
        # historical incumbent's five-session engineering threshold can fit.
        common=dict(session='2026-12-21',expiry='2026-12-29',overnight_ratio=.5,dte_half=40,k=64,cutoff=cutoff)
        small=[o for o in observations if o['session_date']<days[14].isoformat()]
        _,r=producer.fit_one_expiry(small,min_sessions=15,**common)
        self.assertIn('M2_SESSIONS_BELOW_MIN:14<15',r['60m']['reasons'])
        _,r=producer.fit_one_expiry(observations,min_sessions=15,**common)
        self.assertEqual(r['60m']['status'],'OK')
        self.assertEqual(r['60m']['n_independent_sessions'],16)
        # Same market marks, but two latest outcome dates weren't yet known.
        delayed=[dict(o,known_at_ms=cutoff+1) if o['session_date']>=days[14].isoformat() else o for o in observations]
        _,r=producer.fit_one_expiry(delayed,min_sessions=15,**common)
        self.assertIn('M2_SESSIONS_BELOW_MIN:14<15',r['60m']['reasons'])
