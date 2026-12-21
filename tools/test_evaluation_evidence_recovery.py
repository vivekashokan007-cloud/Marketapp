import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import evaluation_evidence_recovery as r


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'device'
        self.root.mkdir()
        self.archive = Path(self.temp.name) / 'custody.zip'
        for base in (r.QUEUE, r.QUARANTINE):
            (self.root/base).mkdir()
        self.pending = self.root/r.QUEUE/'foreign-owner.json'
        self.pending.write_bytes(b'untouched foreign evidence')
        self.bad = self.root/r.QUARANTINE/'corrupt.tmp'
        self.bad.write_bytes(b'original malformed bytes')

    def test_snapshot_verify_and_explicit_clear_preserve_foreign_pending(self):
        receipt = r.snapshot(self.root, self.archive)
        self.assertEqual(2, receipt['files'])
        with self.assertRaisesRegex(ValueError, 'EXPLICIT_CONFIRMATION'):
            r.clear_quarantine(self.root, self.archive, 'yes')
        self.assertTrue(self.bad.exists())
        result = r.clear_quarantine(self.root, self.archive, 'CLEAR_QUARANTINE:'+receipt['manifest_sha256'])
        self.assertEqual(1, result['removed'])
        self.assertEqual(b'untouched foreign evidence', self.pending.read_bytes())
        self.assertEqual(receipt, r.verify(self.archive))
        log=json.loads((self.root/'evaluation_recovery_cleanup.jsonl').read_text())
        self.assertEqual(r.sha(b'original malformed bytes'), log['sha256'])

    def test_changed_original_refuses_all_cleanup(self):
        receipt = r.snapshot(self.root, self.archive)
        self.bad.write_bytes(b'new bytes')
        with self.assertRaisesRegex(ValueError, 'ORIGINAL_CHANGED'):
            r.clear_quarantine(self.root,self.archive,'CLEAR_QUARANTINE:'+receipt['manifest_sha256'])
        self.assertTrue(self.bad.exists())
        self.assertTrue(self.pending.exists())

    def test_no_symlink_or_hardlink_export(self):
        outside=Path(self.temp.name)/'outside'
        outside.write_text('secret outside selected directory')
        link=self.root/r.QUARANTINE/'link'
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError,'SYMLINK'):
            r.snapshot(self.root,self.archive)
        link.unlink()
        import os
        os.link(outside,link)
        with self.assertRaisesRegex(ValueError,'HARDLINK'):
            r.snapshot(self.root,self.archive)
        self.assertEqual('secret outside selected directory',outside.read_text())

    def test_archive_content_tampering_and_path_traversal_refused(self):
        r.snapshot(self.root,self.archive)
        tampered=Path(self.temp.name)/'tampered.zip'
        with zipfile.ZipFile(self.archive) as src, zipfile.ZipFile(tampered,'w') as dst:
            for name in src.namelist():
                dst.writestr(name,b'changed' if name.endswith('corrupt.tmp') else src.read(name))
        with self.assertRaisesRegex(ValueError,'ARCHIVE_HASH'):
            r.verify(tampered)
        for name in ('../outside','/absolute',r.QUARANTINE+'/../../outside'):
            with self.assertRaisesRegex(ValueError,'UNSAFE_PATH'):
                r.safe_parts(name)

    def test_nested_bytes_counted_and_valid_pending_never_cleared(self):
        nested=self.root/r.QUARANTINE/'directory'/'nested'
        nested.parent.mkdir()
        nested.write_bytes(b'nested bytes')
        receipt=r.snapshot(self.root,self.archive)
        self.assertEqual(3,receipt['files'])
        result=r.clear_quarantine(self.root,self.archive,'CLEAR_QUARANTINE:'+receipt['manifest_sha256'])
        self.assertEqual(2,result['removed'])
        self.assertTrue(self.pending.exists())


if __name__ == '__main__':
    unittest.main()
