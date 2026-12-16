import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bnf_poll_evidence_v1 as journal
import cloud_archive_v1 as archive
import session_evidence_v1 as export
import bnf_forward_study_v1 as study


class Segments(unittest.TestCase):
    def test_completed_study_mark_survives_rollover(self):
        day = '2026-12-15'
        entry_ms = 1765773330000
        entry = {'slot': 605, 'at': entry_ms, 'context': {'future': {}},
                 'pair': {'CE': {}, 'PE': {}}, 'prediction': {'E0': {}}}
        mark = {'entry_ms': entry_ms, 'legs': {'CE': {'net': 1}, 'PE': {'net': 2}}}
        with tempfile.TemporaryDirectory() as root:
            archive.install(root)
            self.addCleanup(archive.install, None)
            path = Path(root) / 'bnf_poll_evidence_v1' / (day + '.json')
            path.parent.mkdir()
            old = {'schema': 'bnf_poll_evidence_v1', 'session': day, 'omitted': 0,
                   'records': [{'forward_study': entry}, {'forward_study': {'marks': mark}}]}
            path.write_bytes(journal._bytes(old))
            row = {'as_of_ms': entry_ms + 3600000}
            rolled = journal.roll_session(root, str(path), dict(old, records=old['records'] + [row]), row)
            anchors = [{'forward_study': s} for s in rolled['study_anchors'].values()]
            with patch.object(study, 'book', side_effect=AssertionError('duplicate mark')):
                study.sample([], anchors, entry_ms + 3600000, 665)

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
