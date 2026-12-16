import copy,json,tempfile,time,unittest
from datetime import datetime
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[5]/"tools"))
import bnf_research_publisher as pub
import bnf_rolling_projection_v1 as projection
from test_bnf_rolling_projection_v1 import packet,reseal
from bnf_cp2_testlib import T0

class FakeRest:
    def __init__(self):
        self.packet=None;self.calls=0;self.fail=False
    def _req(self,method,path,body):
        assert path=="rpc/bnf_publish_research_projection_v1"
        self.calls+=1
        p=body["p_packet"]
        status="PUBLISHED" if self.packet!=p else "ALREADY_PUBLISHED"
        if self.packet and p["issued_ms"]<self.packet["issued_ms"]:
            status="SUPERSEDED"
        else:self.packet=copy.deepcopy(p)
        if self.fail:
            self.fail=False
            raise TimeoutError("simulated lost response after commit")
        return dict(status=status,sha256=self.packet["sha256"])
    def get(self,path):return [dict(value=self.packet)]

class PublishTest(unittest.TestCase):
    def test_dry_run_replay_and_ambiguous_commit(self):
        p=reseal(dict(packet(),issue_basis="CURRENT_ISSUANCE"))
        with tempfile.TemporaryDirectory() as root:
            r=FakeRest()
            self.assertEqual(pub.publish(r,p,root,T0)["status"],"DRY_RUN")
            self.assertEqual(r.calls,0)
            with self.assertRaises(ValueError):
                pub.publish(r,reseal(dict(p,issue_basis="HISTORICAL_ASOF_REPLAY")),root,T0,enabled=True)
            r.fail=True
            with self.assertRaises(TimeoutError):pub.publish(r,p,root,T0,enabled=True)
            self.assertEqual(pub.publish(r,p,root,T0,enabled=True)["status"],"VERIFIED_READBACK")
            self.assertEqual(len(list(Path(root).rglob("*.json"))),1)
    def test_stale_and_newer_readback(self):
        p=reseal(dict(packet(),issue_basis="CURRENT_ISSUANCE"))
        q=reseal(dict(packet(T0+10000,T0+9000),issue_basis="CURRENT_ISSUANCE"))
        with tempfile.TemporaryDirectory() as root:
            r=FakeRest();pub.publish(r,q,root,T0+10001,enabled=True)
            self.assertEqual(pub.publish(r,p,root,T0+10001,enabled=True)["status"],"SUPERSEDED")
            with self.assertRaises(ValueError):pub.publish(r,p,root,T0+180000,enabled=True)
