import copy
import sys
from pathlib import Path
import unittest
from test_bnf_raw_training_panel_v1 import OWNER, OTHER, row, body, decoded
sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "tools"))
import bnf_verified_publisher_input as v

class VerifiedInputTest(unittest.TestCase):
    def fixture(self, i=1, **kw):
        return dict(row(i, start="09:44:59", receive="09:45:00", seen="09:45:20", **kw), first_seen_authority="SERVER_CLOCK_V1")
    def prepare(self, *rows):
        return v.prepare(rows, owner=OWNER, session="2026-12-21", cutoff="2026-12-21T03:45:00Z")
    def test_rebuild_immutable_originals(self):
        a=self.fixture()
        b=self.fixture(2, expiry="2027-01-25", token=400)
        rows, report=self.prepare(a,b)
        self.assertEqual(1, len(rows))
        self.assertEqual(["2026-12-29"], report["expiries"])
        self.assertEqual(1,report["refusals"]["EXPIRY_CALENDAR_UNVERIFIED"])
        self.assertEqual(report, self.prepare(b,a)[1])
        doc=decoded(a)
        doc["data"][0]["call_options"]["market_data"]["ask_price"]=110
        changed=body(a,doc)
        self.assertNotEqual(report["manifest_sha256"], self.prepare(changed)[1]["manifest_sha256"])
    def test_unverified_and_tampered_and_foreign(self):
        a=self.fixture()
        self.assertEqual([],self.prepare(dict(a,first_seen_authority=None))[0])
        self.assertEqual([],self.prepare(dict(a,original_sha256="0"*64))[0])
        with self.assertRaisesRegex(v.raw.Refused,"OWNER_MISMATCH"):
            self.prepare(dict(a,owner_id=OTHER))
        with self.assertRaisesRegex(v.raw.Refused,"CAPTURE_ID_DUPLICATE"):
            self.prepare(a,a)
    def test_target_day_not_backfilled(self):
        a=self.fixture(day="2026-12-21")
        self.assertFalse(self.prepare(a)[0])
    def test_lookback_and_publisher_protection(self):
        a=self.fixture()
        rows,report=v.prepare([a],owner=OWNER,session="2026-12-21",start_session="2026-12-19",cutoff="2026-12-21T03:45:00Z")
        self.assertEqual(rows,[])
        self.assertEqual(report["refusals"]["BEFORE_LOOKBACK_WINDOW"],1)
        with self.assertRaisesRegex(SystemExit,"VERIFIED_RAW_INPUT_REVIEW_ONLY"):
            v.job.run(None,now_ms=0,session="2026-12-21",expiries=[],lookback_days=30,daily_overnight_share=.5,publish=True,verified_raw_input=([],OWNER))

    def test_repeat_keeps_earliest_even_if_later_marked_and_reports_priceability(self):
        a=dict(row(1), first_seen_authority=None)
        b=dict(row(2,start='09:44:59',receive='09:45:00',seen='09:45:20'),first_seen_authority=v.raw.SERVER_CLOCK_MARKER)
        c=dict(row(3,start='10:04:59',receive='10:05:00',seen='10:05:20'),first_seen_authority=v.raw.SERVER_CLOCK_MARKER)
        c=body(c,dict(decoded(c),synthetic_poll=3))
        rows, report=v.prepare([b,c,a],owner=OWNER,session='2026-12-21',cutoff='2026-12-20T00:00:00Z',full_regular_grid=True)
        self.assertEqual([c['capture_id']],[r['snapshot_id'] for r in rows])
        self.assertEqual(report['refusals']['IDENTICAL_CONTENT_REPEAT'],1)
        self.assertEqual(report['refusals']['SERVER_CLOCK_UNVERIFIED'],1)
        group=report['priceability_by_date_expiry'][0]
        self.assertEqual((3,2,1,1),(group['input_receipts'],group['priceable_regular'],group['server_marked_regular_priceable'],group['selected_priceable']))
        self.assertEqual(report,v.prepare([a,b,c],owner=OWNER,session='2026-12-21',cutoff='2026-12-20T00:00:00Z',full_regular_grid=True)[1])

    def test_diagnostic_priceability_not_calendar_or_clock_qualification(self):
        a=self.fixture()
        far=self.fixture(2,expiry='2027-06-29',token=400,count=1)
        empty=self.fixture(3,expiry='2027-09-28',token=600,count=0)
        # 1 complete pair cannot support the parity estimator; 0 pairs rejected by normalization.
        rows, report=self.prepare(a,far,empty)
        stats=report['priceability_by_expiry']
        self.assertEqual(stats['2026-12-29']['priceable_regular_distinct_dates'],1)
        self.assertEqual(stats['2027-06-29']['selected_priceable_distinct_dates'],0)
        self.assertEqual(stats['2027-09-28']['raw_rejected'],1)
        self.assertEqual(stats['2027-09-28']['priceable_regular_distinct_dates'],0)
        self.assertEqual(stats['2027-06-29']['priceable_regular_distinct_dates'],0)

    def test_same_content_on_different_dates_is_not_repeat(self):
        a=dict(row(1,day='2026-12-17'),first_seen_authority=v.raw.SERVER_CLOCK_MARKER)
        b=dict(row(2,day='2026-12-18'),first_seen_authority=v.raw.SERVER_CLOCK_MARKER)
        rows,report=v.prepare([a,b],owner=OWNER,session='2026-12-21',cutoff='2026-12-20T00:00:00Z',full_regular_grid=True)
        self.assertEqual(2,len(rows))
        self.assertNotIn('IDENTICAL_CONTENT_REPEAT',report['refusals'])
        self.assertEqual(report['priceability_by_expiry']['2026-12-29']['priceable_regular_distinct_dates'],2)
