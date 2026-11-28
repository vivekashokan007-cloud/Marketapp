"""SYNTHETIC: brain.py streams a gzipped evaluation JSON array the same as the plain file."""
import gzip
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class EvaluationJsonGzipTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Importing brain is heavy; load only the helper by exec if needed.
        import brain
        cls.brain = brain

    def test_iter_and_count_prefer_gzip_sibling(self):
        rows = [{"id": i, "payload": "x" * 40} for i in range(30)]
        with tempfile.TemporaryDirectory() as raw:
            plain = os.path.join(raw, "snapshots_2026-11-26.json")
            with open(plain, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            with open(plain, "rb") as fh, gzip.open(plain + ".gz", "wb") as gz:
                gz.write(fh.read())
            os.remove(plain)
            got = list(self.brain._iter_json_array_file(plain))
            self.assertEqual(got, rows)
            self.assertEqual(self.brain._count_json_array_file(plain), 30)
            loaded = self.brain._load_json_file(plain, default=None)
            self.assertEqual(loaded, rows)

    def test_plain_still_reads_when_gzip_absent(self):
        rows = [{"id": 1}]
        with tempfile.TemporaryDirectory() as raw:
            plain = os.path.join(raw, "outcomes_2026-11-26.json")
            with open(plain, "w", encoding="utf-8") as fh:
                json.dump(rows, fh)
            self.assertEqual(list(self.brain._iter_json_array_file(plain)), rows)
