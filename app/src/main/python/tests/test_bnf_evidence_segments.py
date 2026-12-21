import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bnf_poll_evidence_v1 as journal
import cloud_archive_v1 as archive
import session_evidence_v1 as export


class Segments(unittest.TestCase):
    def test_reassemble_staged_and_remote_bytes(self):
        day='2026-12-15'
        with tempfile.TemporaryDirectory() as root, patch.object(journal,'MAX_BYTES',2800):
            archive.install(root)
            self.addCleanup(archive.install,None)
            for i in range(14):
                journal.record(root,day,i,{'why':['a'*250],'state':'WAIT'},{'elapsed_ms':70},captures=[])
            live=json.loads((Path(root)/'bnf_poll_evidence_v1'/f'{day}.json').read_text())
            self.assertTrue(live['segments'])
            files=list((Path(root)/archive.DIRECTORY).glob('*.bin'))
            originals = [file.read_text() for file in files]
            snapshots = [json.loads(original) for original in originals]
            local,_=export.build(root,day,require_exact=True)
            part=local['parts']['bnf_poll_evidence']
            self.assertEqual([r['as_of_ms'] for r in part['records']],list(range(14)))
            for f in files:
                f.unlink()
            missing,_=export.build(root,day,require_exact=True)
            self.assertIsNone(missing['parts']['bnf_poll_evidence'])
            self.assertEqual(missing['manifest']['status'], 'PARTIAL_BNF_EVIDENCE')
            restored,_=export.build(root,day,require_exact=True,archive_snapshots=snapshots)
            self.assertEqual(restored['parts']['bnf_poll_evidence'],part)
            self.assertEqual(export.merge_poll_archives(day,snapshots+[live,live]),part)
            import brain
            bridged = json.loads(brain.session_evidence_bundle(
                root, day, None, '{"bnf_poll_archive_status":"VERIFIED"}', True, json.dumps(originals)))
            self.assertEqual(bridged['parts']['bnf_poll_evidence'], part)
            self.assertEqual(bridged['manifest']['bnf_poll_archive_status'], 'VERIFIED')
            self.assertEqual(bridged['manifest']['parts']['bnf_poll_evidence']['sha256'], export._sha(part))

    def test_over_cap_summary_preserves_staged_and_live_evidence(self):
        day = '2026-12-15'
        with tempfile.TemporaryDirectory() as root, patch.object(journal, 'MAX_BYTES', 2800):
            archive.install(root)
            self.addCleanup(archive.install, None)
            for i in range(24):
                journal.record(root, day, i, {'why': ['a' * 270], 'state': 'WAIT'}, {}, captures=[])
            full, _ = export.build(root, day, require_exact=True)
            paths = list((Path(root) / archive.DIRECTORY).glob('*.bin'))
            self.assertGreater(len(paths), 1)
            before = {path: path.read_bytes() for path in paths}
            with patch.object(export, 'MAX_BUNDLE_BYTES', 3200):
                partial, raw = export.build(root, day, require_exact=True)
            self.assertLessEqual(len(raw), 3200)
            self.assertEqual(partial['manifest']['status'], 'PARTIAL_BNF_EVIDENCE')
            self.assertEqual(partial['manifest']['parts']['bnf_poll_evidence']['status'], 'TRUNCATED')
            self.assertEqual(partial['parts']['bnf_poll_evidence']['original_record_count'], 24)
            self.assertEqual(partial['parts']['bnf_poll_evidence']['original_sha256'],
                             full['manifest']['parts']['bnf_poll_evidence']['sha256'])
            self.assertEqual({path: path.read_bytes() for path in paths}, before)
