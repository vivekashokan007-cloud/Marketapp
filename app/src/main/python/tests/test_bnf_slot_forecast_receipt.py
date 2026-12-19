"""Production cycle bridge, receipt instrumentation and restart dedup.
Controlled fixture, no live trades/quotes or APK."""
import json, unittest
from unittest.mock import patch
from test_bnf_paper_entry_v1 import PollEntry, T0, good_settings, receipt
import bnf_paper_entry_v1 as entry

class ForecastReceipt(unittest.TestCase):
    def setUp(self):
        self.fixture=PollEntry("test_controlled_eligible_decision_from_device_captures")
        self.fixture.setUp();self.addCleanup(self.fixture.tearDown)
        self.root=self.fixture.root
        self.q=receipt(self.root)
        self.settings=json.dumps(good_settings(auto_admit_paper_entries=False))
        self.start=T0//300_000*300_000
        self.end=self.start+300_000

    def call(self,now,start=None,end=None,q=None):
        with patch("time.time_ns",return_value=now*1_000_000):
            return json.loads(entry.cycle_live_json(self.root,self.settings,now,q or self.q,
                self.start if start is None else start,self.end if end is None else end))

    def test_actual_pricing_receipt_and_durable_same_slot_recovery(self):
        first=self.call(T0)
        ev=first["forecast_evidence"]
        self.assertGreater(ev["projected"],0)
        self.assertEqual(ev["projected"],first["counts"]["premium_projections"])
        self.assertEqual(ev["projected"],sum(sum(h.values()) for h in ev["by_expiry_horizon"].values()))
        self.assertEqual(ev["origin_ms"],T0)
        self.assertEqual(ev["completed_ms"],T0)
        self.assertEqual(ev["status"],"GENERATED")
        # New cutoff after a killed Kotlin dispatcher, same native slot.
        again=self.call(T0+10_000)
        self.assertTrue(again["replayed"]);self.assertEqual(again["events"],[])
        self.assertEqual(first["decision_id"],again["decision_id"])
        self.assertEqual(first["forecast_evidence"],again["forecast_evidence"])
        self.assertEqual(self.call(self.end)["status"],"ORIGIN_OUTSIDE_DISPATCH_SLOT")

    def test_failure_not_terminal_and_fresh_recovery(self):
        first=self.call(T0-1,q=json.dumps({"status":"CAPTURE_TIMEOUT"}))
        self.assertEqual(first["forecast_evidence"]["projected"],0)
        self.assertEqual(first["forecast_evidence"]["status"],"REFUSED")
        self.assertNotEqual(first["card"]["evaluation"]["status"],"EVALUATED")
        second=self.call(T0)
        self.assertGreater(second["forecast_evidence"]["projected"],0)
        self.assertFalse(second.get("replayed",False))
