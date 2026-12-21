"""Read-only descriptor seam: the native stream can wake but cannot authorize a fill."""
import json
import os
from unittest.mock import patch
from test_bnf_capital_close_v1 import Base,T0,settings,fixture_records,shifted_quote_records,write_device_files
import bnf_paper_entry_v1 as entry
import bnf_decision_plan_v1 as plans
import bnf_device_captures_v1 as device
import bnf_sync_outbox_v1 as outbox
import ev_v12_fees
import bnf_market_state_v1 as market

class StreamTargets(Base):
    def targets(self,t):
        with patch("time.time_ns",return_value=t*1_000_000):
            return json.loads(entry.position_monitor_stream_targets_json(self.root,t))
    def test_no_position_means_no_subscriptions_or_fee_descriptors(self):
        r=self.targets(T0)
        self.assertEqual(r["keys"],[]); self.assertEqual(r["stream_plans"],[])
        self.assertEqual(outbox.pending(self.root)["rows"],[])
    def test_exact_admitted_position_fee_affine_read_only(self):
        self.cycle(T0)
        original=self.overview()[0]
        before=plans.get_plan(entry.store_dir(self.root),original["plan_id"])
        r=self.targets(T0+1)
        self.assertEqual(r["keys"],sorted(original["instrument_keys"]))
        p=r["stream_plans"][0]
        self.assertEqual(p["plan_id"],original["plan_id"])
        self.assertEqual(p["legs"],original["legs"])
        self.assertEqual(p["planned_stop_rupees"],original["planned_stop_rupees"])
        self.assertEqual(p["planned_target_rupees"],original["planned_target_rupees"])
        for sell,buy in ((0,0),(934.35,0),(100.5,200.25),(1300,350)):
            exact=ev_v12_fees.one_side_fee(sell,buy,len(p["legs"]),p["units"],market.ms_to_ist(T0).date().isoformat())
            hint=p["fee_fixed"]+p["fee_sell_per_point"]*sell+p["fee_buy_per_point"]*buy
            self.assertAlmostEqual(exact,hint,places=9)
        self.assertEqual(plans.get_plan(entry.store_dir(self.root),original["plan_id"]),before)
    def test_closed_plan_unsubscribes(self):
        self.cycle(T0)
        plan=self.overview()[0]
        self.synth(T0,T0+75_000,points_by_key={plan["instrument_keys"][0]:600.})
        entry.request_close_json(self.root,json.dumps(settings()),plan["plan_id"],T0+75_000)
        self.assertEqual(self.overview()[0]["status"],"CLOSED")
        r=self.targets(T0+75_001)
        self.assertEqual(r["keys"],[]);self.assertEqual(r["stream_plans"],[])
    def test_fee_failure_keeps_fallback_keys(self):
        self.cycle(T0)
        with patch.object(ev_v12_fees,"prepare_one_side_fee",side_effect=ev_v12_fees.FeeUnavailable("test")):
            r=self.targets(T0+1)
        self.assertEqual(r["keys"],self.overview()[0]["instrument_keys"])
        self.assertEqual(r["stream_plans"],[])
        self.assertTrue(r["unavailable"])
    def test_stream_hint_alone_never_closes_and_empty_receipt_cannot_fill(self):
        self.cycle(T0); plan=self.overview()[0]
        self.synth(T0,T0+75_000,points_by_key={plan["instrument_keys"][0]:600.})
        descriptor=self.targets(T0+75_000)
        self.assertTrue(descriptor["stream_plans"])
        r=json.loads(entry.position_monitor_json(self.root,json.dumps(settings()),T0+75_000,"[]",json.dumps(descriptor["owner"])))
        self.assertEqual(r["capture_ids"],[])
        self.assertEqual(self.overview()[0]["status"],"OPEN")

if __name__=="__main__":
    import unittest;unittest.main()
