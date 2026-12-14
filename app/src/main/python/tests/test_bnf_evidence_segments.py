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
            snapshots=[json.loads(f.read_bytes()) for f in files]
            local,_=export.build(root,day,require_exact=True)
            part=local['parts']['bnf_poll_evidence']
            self.assertEqual([r['as_of_ms'] for r in part['records']],list(range(14)))
            for f in files:
                f.unlink()
            missing,_=export.build(root,day,require_exact=True)
            self.assertIsNone(missing['parts']['bnf_poll_evidence'])
            restored,_=export.build(root,day,require_exact=True,archive_snapshots=snapshots)
            self.assertEqual(restored['parts']['bnf_poll_evidence'],part)
            self.assertEqual(export.merge_poll_archives(day,snapshots+[live,live]),part)
