"""R6 (SYNTHETIC): brain.py follows the single generation rule for day_evaluation JSON.

Plain is authoritative whenever it exists (mtime never decides); the activated gzip
generation is read only when the plain is absent; explicit '.gz' opens exactly that file.
Multi-member gzip (the R6 sliced migrator output) is read losslessly.
"""
import gzip
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _multi_member_gzip(path, data, slice_bytes=4096):
    with open(path, 'wb') as out:
        for i in range(0, len(data), slice_bytes):
            out.write(gzip.compress(data[i:i + slice_bytes]))


class EvaluationJsonGzipR6Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import brain
        cls.brain = brain

    def _rows(self, n, tag):
        return [{"id": i + 1, "tag": tag, "payload": "x" * (40 + i % 7)} for i in range(n)]

    def test_newer_plain_beside_older_gzip_wins_regardless_of_mtime(self):
        with tempfile.TemporaryDirectory() as raw:
            plain = os.path.join(raw, "snapshots_2026-11-10.json")
            with gzip.open(plain + ".gz", "wt", encoding="utf-8") as fh:
                json.dump(self._rows(30, "OLD"), fh)
            with open(plain, "w", encoding="utf-8") as fh:
                json.dump(self._rows(12, "NEW"), fh)
            future = time.time() + 3600
            os.utime(plain + ".gz", (future, future))  # gz newer by mtime: irrelevant
            got = list(self.brain._iter_json_array_file(plain))
            self.assertEqual(12, len(got))
            self.assertTrue(all(r["tag"] == "NEW" for r in got))
            self.assertEqual(12, self.brain._count_json_array_file(plain))
            self.assertEqual("NEW", self.brain._load_json_file(plain, default=None)[0]["tag"])

    def test_cold_multi_member_gzip_generation_reads_when_plain_absent(self):
        rows = self._rows(400, "COLD")
        data = json.dumps(rows).encode("utf-8")
        with tempfile.TemporaryDirectory() as raw:
            plain = os.path.join(raw, "outcomes_2026-11-10.json")
            _multi_member_gzip(plain + ".gz", data)
            self.assertFalse(os.path.exists(plain))
            self.assertEqual(rows, list(self.brain._iter_json_array_file(plain)))
            self.assertEqual(400, self.brain._count_json_array_file(plain))
            self.assertEqual(rows, self.brain._load_json_file(plain, default=None))
            self.assertEqual(rows[5:9], self.brain._json_array_slice(plain, 5, 9))

    def test_explicit_gz_path_opens_exactly_that_file(self):
        with tempfile.TemporaryDirectory() as raw:
            plain = os.path.join(raw, "chain_filtered_v3_2026-11-10.json")
            with open(plain, "w", encoding="utf-8") as fh:
                json.dump(self._rows(3, "PLAIN"), fh)
            with gzip.open(plain + ".gz", "wt", encoding="utf-8") as fh:
                json.dump(self._rows(5, "GZ"), fh)
            self.assertEqual(5, len(list(self.brain._iter_json_array_file(plain + ".gz"))))
            self.assertEqual(3, len(list(self.brain._iter_json_array_file(plain))))

    def test_missing_both_still_raises_like_before(self):
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaises(FileNotFoundError):
                list(self.brain._iter_json_array_file(os.path.join(raw, "snapshots_2026-11-10.json")))

    def test_evaluation_job_prepare_counts_through_the_rule(self):
        prepare = self.brain.evaluation_job_prepare
        with tempfile.TemporaryDirectory() as raw:
            snaps = os.path.join(raw, "snapshots_2026-11-10.json")
            chain = os.path.join(raw, "chain_filtered_v3_2026-11-10.json")
            _multi_member_gzip(snaps + ".gz", json.dumps(self._rows(9, "S")).encode())
            with open(chain, "w", encoding="utf-8") as fh:
                json.dump([], fh)
            out = json.loads(prepare("r6-test", snaps, chain))
            self.assertTrue(out.get("ok"), out)
            self.assertEqual(9, out["snapshot_count"])
            self.assertEqual(0, out["chain_row_count"])


if __name__ == "__main__":
    unittest.main()
