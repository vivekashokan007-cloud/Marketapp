import json,tempfile,unittest
from bnf_cp2_testlib import T0
import bnf_rolling_projection_v1 as projection
from test_bnf_rolling_projection_v1 import packet
from bnf_held_projection_view_v1 import held_view

class HeldView(unittest.TestCase):
    def test_exact_held_keys_and_no_joint_fabrication(self):
        with tempfile.TemporaryDirectory() as root:
            p=packet()
            projection.install(root,json.dumps(p),T0,p["session"])
            c=dict(instrument_key="NSE_FO|1001",strike=64000,option_type="CE",side="LONG")
            pos=dict(status="OPEN",expiry=p["expiry"],legs=[c])
            a=held_view(root,pos,p["session"],T0)
            self.assertEqual(a["legs"][0]["premium_quantiles"],[1,2,3])
            self.assertEqual(a["action_authority"],"NONE")
            pos["legs"].append(dict(c,instrument_key="NSE_FO|1002",option_type="PE",side="SHORT"))
            self.assertEqual(held_view(root,pos,p["session"],T0)["position_value_status"],"JOINT_SPREAD_VALUE_NOT_INFERRED")
            pos["legs"][1]["instrument_key"]="NSE_FO|9999"
            self.assertEqual(held_view(root,pos,p["session"],T0)["status"],"HELD_CONTRACT_NOT_COVERED")
    def test_stale_expiry_and_closed(self):
        with tempfile.TemporaryDirectory() as root:
            p=packet();projection.install(root,json.dumps(p),T0,p["session"])
            pos=dict(status="OPEN",expiry="2026-12-22",legs=[])
            self.assertEqual(held_view(root,pos,p["session"],T0)["status"],"EXPIRY_NOT_COVERED")
            self.assertEqual(held_view(root,pos,p["session"],T0+300000)["status"],"REFRESH_DUE")
            self.assertEqual(held_view(root,dict(pos,status="CLOSED"),p["session"],T0)["status"],"NOT_OPEN")
