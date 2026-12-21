from test_bnf_decision_plan_v1 import synthetic_monitor
import copy
import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch
import test_bnf_decision_plan_v1 as fixture
import bnf_decision_plan_v1 as dp
import session_evidence_v1 as evidence

class ClosedArchive(fixture.Plan):
    def closed(self):
        pid=self.admit()['plan_id']
        now=fixture.T0+60000
        synthetic_monitor(self.d,pid,now_ms=now,leg_quotes=fixture.quotes_at(self.enter,now),fee_fn=fixture.FEE)
        dp.close(self.d,pid,close_id='closed-archive',now_ms=now+1000,leg_quotes=fixture.quotes_at(self.enter,now),fee_fn=fixture.FEE,trigger='EXIT_MANUAL')
        return pid,now+1000

    def test_unconfirmed_close_stays_inline_and_confirmed_archive_is_lossless(self):
        with patch.object(dp,'CLOSED_ARCHIVE_MIN_BYTES',1):
            pid,now=self.closed()
            with open(os.path.join(self.d,dp.DOC)) as stream: self.assertNotIn('archive_ref',json.load(stream)['plans'][0])
            dp.record_close_confirmation(self.d,pid,'CONFIRMED','server',now+1000)
            full=dp.get_plan(self.d,pid)
            with open(os.path.join(self.d,dp.DOC)) as stream: ref=json.load(stream)['plans'][0]
            self.assertIn('archive_ref',ref)
            self.assertEqual(dp.plan_overview(self.d)[0],dp._overview(full))
            self.assertEqual(dp.recover(self.d,now_ms=now+2000)['open'],[])
            self.assertEqual(dp.open_worst_case_rupees(self.d),0)
            self.assertEqual(dp.admit(self.d,self.enter,now_ms=fixture.T0+1000,admission_quotes=fixture.quotes_at(self.enter,fixture.T0),fee_fn=fixture.FEE,external_open_risk_rupees=0)['status'],'ALREADY_ADMITTED')
            part=evidence._bnf_lifecycle_part(self.root,fixture.ms.ms_to_ist(now).date().isoformat())
            self.assertEqual(part['plans'][0]['close']['close_id'],'closed-archive')
            with tempfile.TemporaryDirectory() as root:
                restored=os.path.join(root,dp.STATE_DIR_NAME);shutil.copytree(self.d,restored)
                self.assertEqual(dp.get_plan(restored,pid),full)
                self.assertEqual(dp.expand_closed_archives(restored),1)
                with open(os.path.join(restored,dp.DOC)) as stream: self.assertEqual(json.load(stream)['plans'][0],full)

    def test_corrupt_archived_bytes_do_not_reenter_capital_or_hide_valid_history(self):
        with patch.object(dp,'CLOSED_ARCHIVE_MIN_BYTES',1):
            pid,now=self.closed();dp.record_close_confirmation(self.d,pid,'CONFIRMED','server',now+1000)
            with open(os.path.join(self.d,dp.DOC)) as stream: ref=json.load(stream)['plans'][0]
            path=os.path.join(self.d,'closed',ref['archive_ref']['sha256']+'.json')
            with open(path,'ab') as stream:stream.write(b'bad')
            self.assertEqual(dp.open_worst_case_rupees(self.d),0)
            with self.assertRaisesRegex(dp.PlanError,'CLOSED_ARCHIVE_HASH_MISMATCH'):dp.get_plan(self.d,pid)
            with self.assertRaisesRegex(dp.PlanError,'CLOSED_ARCHIVE_HASH_MISMATCH'):dp.expand_closed_archives(self.d)
            with open(os.path.join(self.d,dp.DOC)) as stream:self.assertIn('archive_ref',json.load(stream)['plans'][0])
            part=evidence._bnf_lifecycle_part(self.root,fixture.ms.ms_to_ist(now).date().isoformat())
            self.assertEqual(part['plan_store'],'PARTIAL')

    def test_archive_write_failure_retains_original_complete_store(self):
        pid,now=self.closed()
        with open(os.path.join(self.d,dp.DOC),'rb') as stream:original=stream.read()
        original_write=dp._atomic_write
        def blocked(path,raw):
            if os.path.basename(os.path.dirname(path))=='closed':raise OSError('synthetic disk failure')
            return original_write(path,raw)
        with patch.object(dp,'CLOSED_ARCHIVE_MIN_BYTES',1),patch.object(dp,'_atomic_write',side_effect=blocked):
            with self.assertRaises(OSError):dp.record_close_confirmation(self.d,pid,'CONFIRMED','server',now+1000)
        with open(os.path.join(self.d,dp.DOC),'rb') as stream:self.assertEqual(stream.read(),original)

    def test_artifact_replacement_alone_does_not_bypass_two_tick_confirmation(self):
        pid=self.admit()['plan_id'];now=fixture.T0+300000
        thesis=self.enter['exit_contract']['thesis']
        stats=dict(basis=dp.CONTINUATION_BASIS,mean=-0.01,p10_var10=-100,artifact_id='old',horizon_identity={'name':'60m'},forward=thesis['entry_forward']-thesis['direction_sign']*500)
        first=synthetic_monitor(self.d,pid,now_ms=now,leg_quotes=fixture.quotes_at(self.enter,now),fee_fn=fixture.FEE,remaining_stats=stats)
        self.assertEqual(first['action'],'HOLD')
        stats.update(artifact_id='new',mean=-10000.0)
        second=synthetic_monitor(self.d,pid,now_ms=now+300000,leg_quotes=fixture.quotes_at(self.enter,now+300000),fee_fn=fixture.FEE,remaining_stats=stats)
        self.assertEqual(second['action'],'HOLD')
        third=synthetic_monitor(self.d,pid,now_ms=now+600000,leg_quotes=fixture.quotes_at(self.enter,now+600000),fee_fn=fixture.FEE,remaining_stats=stats)
        self.assertEqual(third['trigger'],'EXIT_THESIS_INVALIDATED')
