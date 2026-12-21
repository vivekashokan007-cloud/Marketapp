import json
from pathlib import Path
import tempfile
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "tools"))

import bnf_research_publish_worker as worker
from test_bnf_research_publisher import FakeRest, packet, reseal, T0


class WorkerTests(unittest.TestCase):
    def test_readback_to_native_install_identity_and_restart(self):
        import bnf_rolling_projection_v1 as projection
        with tempfile.TemporaryDirectory() as root:
            root=Path(root); inbox=root/'inbox'; inbox.mkdir()
            p=reseal(dict(packet(),issue_basis='CURRENT_ISSUANCE'))
            dated=inbox/p['session']; dated.mkdir()
            (dated/'issue.json').write_text(json.dumps(p))
            (inbox/'2020-01-01').mkdir()
            (inbox/'2020-01-01'/'old.json').write_text('{')
            rest=FakeRest()
            result=worker.drain(rest,inbox,root/'state',T0,enabled=True)[0]
            received=rest.get('app_config')[0]['value']
            receipt=projection.install(str(root/'phone'),json.dumps(received),T0,p['session'])
            self.assertEqual(receipt['status'],'INSTALLED')
            view=projection.view(str(root/'phone'),p['session'],T0+1000)
            self.assertEqual(view['sha256'],result['readback_sha256'])
            self.assertEqual(view['sha256'],p['sha256'])
            self.assertEqual(projection.install(str(root/'phone'),json.dumps(received),T0+2000,p['session'])['status'],'ALREADY_INSTALLED')

    def test_lost_ack_restart_exact_retry_and_no_duplicate_write(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root); inbox = root/'inbox'; inbox.mkdir()
            p = reseal(dict(packet(), issue_basis='CURRENT_ISSUANCE'))
            (inbox/'issue.json').write_text(json.dumps(p))
            rest = FakeRest(); rest.fail = True
            self.assertEqual(worker.drain(rest,inbox,root/'state',T0,enabled=True)[0]['status'], 'UNACKNOWLEDGED')
            self.assertFalse(list((root/'state'/'receipts').glob('*.json')))
            self.assertEqual(worker.drain(rest,inbox,root/'state',T0,enabled=True)[0]['status'], 'VERIFIED_READBACK')
            calls = rest.calls
            self.assertEqual(worker.drain(rest,inbox,root/'state',T0,enabled=True)[0]['status'], 'ALREADY_ACKNOWLEDGED')
            self.assertEqual(rest.calls,calls)
            self.assertEqual(rest.packet,p)

    def test_dry_run_does_not_suppress_publication(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root); inbox=root/'inbox';inbox.mkdir()
            p=reseal(dict(packet(),issue_basis='CURRENT_ISSUANCE'))
            (inbox/'issue.json').write_text(json.dumps(p))
            rest=FakeRest()
            self.assertEqual(worker.drain(rest,inbox,root/'state',T0)[0]['status'],'DRY_RUN')
            self.assertEqual(rest.calls,0)
            self.assertEqual(worker.drain(rest,inbox,root/'state',T0,enabled=True)[0]['status'],'VERIFIED_READBACK')

    def test_bad_packet_does_not_block_next_and_replay_never_published(self):
        with tempfile.TemporaryDirectory() as root:
            root=Path(root); inbox=root/'inbox';inbox.mkdir()
            (inbox/'a.json').write_text('{')
            p=reseal(dict(packet(),issue_basis='HISTORICAL_ASOF_REPLAY'))
            (inbox/'b.json').write_text(json.dumps(p))
            rest=FakeRest()
            results=worker.drain(rest,inbox,root/'state',T0,enabled=True)
            self.assertEqual([r['status'] for r in results],['UNACKNOWLEDGED','UNACKNOWLEDGED'])
            self.assertEqual(rest.calls,0)
