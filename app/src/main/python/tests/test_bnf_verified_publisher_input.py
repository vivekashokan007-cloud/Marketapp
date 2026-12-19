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
