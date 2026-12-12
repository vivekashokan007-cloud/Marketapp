import gzip
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from export_checkpoint import digest, export


class ExportCheckpointTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Path(folder.name) / "checkpoint.tar"
        self.objects = {}
        self.paper = "files/single_leg_v1/positions.json"
        self.prefs = "prefs/market_radar.json"
        self.archive = "files/cloud_history_outbox_v1/a012_latest.bin"
        self.originals = {self.paper: b'{"open":[{"id":"newer-1"}]}', self.prefs: b'{"capital":250000}',
                          self.archive: b'{"records":[1,2,3]}'}

    def put(self, value):
        content = value if isinstance(value, bytes) else json.dumps(value).encode()
        sha = digest(content)
        self.objects[sha] = content
        return sha

    def file_entry(self, data):
        return {"sha256": digest(data), "size": len(data),
                "chunks": [{"hash": self.put(gzip.compress(data)), "size": len(data)}]}

    def head(self, shards=True, corrupt=None):
        entries = {path: self.file_entry(value) for path, value in self.originals.items()}
        if corrupt:
            corrupt(entries)
        if shards:
            history = entries.pop(self.archive)
            refs = [self.put({"entries": entries}), self.put({"entries": {self.archive: history}})]
            root = {"format": 2, "version_code": 560, "shards": refs, "archive_buckets": [[-1, len(entries)], [10, 1]],
                    "entry_count": len(entries) + 1}
        else:
            root = {"format": 1, "version_code": 559, "entries": entries}
        return {"revision": 476, "manifest_sha256": self.put(root)}

    def write(self, head, confirm=lambda: None):
        return export(self.target, head, lambda sha, limit: self.objects[sha][:limit + 1], confirm)

    def test_current_checkpoint_exports_paper_preferences_archive_and_proof(self):
        head = self.head()
        self.assertEqual((3, sum(map(len, self.originals.values()))), self.write(head))
        with tarfile.open(self.target) as restored:
            for path, wanted in self.originals.items():
                self.assertEqual(wanted, restored.extractfile(path).read())
            root = restored.extractfile("checkpoint/root.json").read()
            self.assertEqual(head["manifest_sha256"], digest(root))
            for sha in json.loads(root)["shards"]:
                self.assertEqual(sha, digest(restored.extractfile("checkpoint/shards/" + sha).read()))
            proof = json.load(restored.extractfile("checkpoint/verified.json"))
            self.assertEqual(head["revision"], proof["revision"])

    def test_v1_still_exports_and_existing_destination_is_never_replaced(self):
        old = self.head(shards=False)
        self.write(old)
        before = self.target.read_bytes()
        with self.assertRaises(ValueError):
            self.write(self.head())
        self.assertEqual(before, self.target.read_bytes())

    def test_missing_corrupt_or_unconfirmed_source_leaves_no_export(self):
        head = self.head()
        root = json.loads(self.objects[head["manifest_sha256"]])
        missing = root["shards"][-1]
        original = self.objects.pop(missing)
        with self.assertRaises(KeyError):
            self.write(head)
        self.assertFalse(self.target.exists())
        self.objects[missing] = original + b"x"
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.write(head)
        self.assertFalse(self.target.exists())
        self.objects[missing] = original

        def changed():
            raise ValueError("head advanced")

        with self.assertRaisesRegex(ValueError, "advanced"):
            self.write(head, changed)
        self.assertFalse(self.target.exists())

    def test_unsafe_paths_and_file_digest_mismatch_fail_closed(self):
        def with_unsafe_path(entries):
            entries["files/../unrelated"] = entries[self.paper]

        with self.assertRaisesRegex(ValueError, "Unsafe checkpoint path"):
            self.write(self.head(corrupt=with_unsafe_path))
        with self.assertRaisesRegex(ValueError, "file verification failed"):
            self.write(self.head(corrupt=lambda entries: entries[self.paper].update(sha256="0" * 64)))
        self.assertFalse(self.target.exists())

    def test_expansion_is_bounded_by_the_declared_chunk_length(self):
        def invalid_expansion(entries):
            entries[self.paper]["chunks"][0]["hash"] = self.put(gzip.compress(b"x" * (2 * 1024 * 1024)))

        with self.assertRaisesRegex(ValueError, "chunk length mismatch"):
            self.write(self.head(corrupt=invalid_expansion))
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
