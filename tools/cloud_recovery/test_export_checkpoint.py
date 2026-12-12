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

    def test_hardlink_unsupported_publishes_complete_export(self):
        from unittest import mock
        import errno
        with mock.patch("export_checkpoint.os.link", side_effect=OSError(errno.EPERM, "unsupported")):
            self.write(self.head())
        with tarfile.open(self.target) as archive:
            self.assertEqual(self.originals[self.paper], archive.extractfile(self.paper).read())

    def test_silent_connection_drop_and_503_are_retried(self):
        import http.client
        from unittest import mock
        import export_checkpoint as ex
        client = ex.OwnerStorage("https://example.invalid", "public", "fake")
        ok = mock.MagicMock(status=200)
        ok.__enter__.return_value = ok
        ok.read.return_value = b"ok"
        unavailable = mock.MagicMock(status=503)
        unavailable.__enter__.return_value = unavailable
        with mock.patch.object(client.connection,"request"), mock.patch.object(client.connection,"getresponse", side_effect=[http.client.RemoteDisconnected(),unavailable,ok]), mock.patch.object(ex.time,"sleep"):
            self.assertEqual(b"ok", client.request("/",10))
        client.connection.close()

    def test_renewed_auth_must_keep_same_owner(self):
        import export_checkpoint as ex
        from unittest import mock
        client = ex.OwnerStorage("https://example.invalid", "public", "fake")
        client.owner = "11111111-1111-1111-1111-111111111111"
        def response(owner):
            r = mock.MagicMock(status=200)
            r.__enter__.return_value = r
            r.read.return_value = json.dumps({"user":{"id":owner},"access_token":"renewed","refresh_token":"rotated"}).encode()
            return r
        with mock.patch.dict(ex.os.environ,{"MARKET_RADAR_RECOVERY_REFRESH_TOKEN":"old"}), mock.patch.object(client.connection,"request"), mock.patch.object(client.connection,"getresponse",return_value=response("22222222-2222-2222-2222-222222222222")):
            with self.assertRaisesRegex(ValueError,"account changed"):
                client.refresh()
            self.assertEqual("Bearer fake",client.headers["Authorization"])
        with mock.patch.dict(ex.os.environ,{"MARKET_RADAR_RECOVERY_REFRESH_TOKEN":"old"}), mock.patch.object(client.connection,"request"), mock.patch.object(client.connection,"getresponse",return_value=response("11111111-1111-1111-1111-111111111111")):
            client.refresh()
            self.assertEqual("Bearer renewed",client.headers["Authorization"])
            self.assertEqual("rotated",ex.os.environ["MARKET_RADAR_RECOVERY_REFRESH_TOKEN"])
        client.connection.close()

    def test_login_prompts_without_password_in_arguments(self):
        import export_checkpoint as ex
        from unittest import mock
        client = ex.OwnerStorage("https://example.invalid","public","login")
        owner = "11111111-1111-1111-1111-111111111111"
        response = mock.MagicMock(status=200)
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({"user":{"id":owner},"access_token":"token","refresh_token":"refresh"}).encode()
        with mock.patch("builtins.input",return_value="owner@example.invalid"), mock.patch.object(ex.getpass,"getpass",return_value="private-password"), mock.patch.object(client.connection,"request") as request, mock.patch.object(client.connection,"getresponse",return_value=response), mock.patch.dict(ex.os.environ,{},clear=False):
            client.login()
            self.assertEqual(owner,client.owner)
            self.assertEqual("Bearer token",client.headers["Authorization"])
            self.assertEqual("POST",request.call_args.args[0])
            self.assertIn("grant_type=password",request.call_args.args[1])
        client.connection.close()

    def test_final_network_loss_keeps_verified_pinned_export(self):
        def offline():
            raise OSError("network down")
        with self.assertWarnsRegex(UserWarning, "could not be rechecked"):
            head = self.head()
            self.write(head, offline)
        with tarfile.open(self.target) as archive:
            proof = json.load(archive.extractfile("checkpoint/verified.json"))
        self.assertEqual(head["manifest_sha256"], proof["manifest_sha256"])
        self.assertTrue(proof["pinned_revision_verified"])
        self.assertFalse(proof["head_rechecked"])
        self.assertIsNone(proof["head_advanced_during_export"])

    def test_advanced_head_and_einval_link_are_recorded_without_losing_export(self):
        import errno
        from unittest import mock
        head = self.head()
        later = dict(head, revision=head["revision"] + 1)
        with mock.patch("export_checkpoint.os.link", side_effect=OSError(errno.EINVAL, "unsupported")):
            self.write(head, lambda: later)
        with tarfile.open(self.target) as archive:
            proof = json.load(archive.extractfile("checkpoint/verified.json"))
        self.assertEqual(head["revision"], proof["revision"])
        self.assertTrue(proof["head_advanced_during_export"])
        self.assertEqual(later["revision"], proof["latest_observed_revision"])

    def test_refresh_can_bind_initial_owner_and_retry_transient_outage(self):
        from unittest import mock
        import export_checkpoint as ex
        client = ex.OwnerStorage("https://example.invalid", "public", "expired")
        self.addCleanup(client.connection.close)
        uid = "11111111-1111-1111-1111-111111111111"

        def response(status, payload=None):
            result = mock.MagicMock(status=status)
            result.__enter__.return_value = result
            result.read.return_value = json.dumps(payload).encode()
            return result

        head = {"revision": 9, "manifest_sha256": "a" * 64}
        replies = [response(503) for _ in range(4)] + [
            response(401), response(503),
            response(200, {"user": {"id": uid}, "access_token": "renewed", "refresh_token": "next"}),
            response(200, {"id": uid}), response(200, [head]),
        ]
        with mock.patch.dict(ex.os.environ, {"MARKET_RADAR_RECOVERY_REFRESH_TOKEN": "initial"}), \
             mock.patch.object(client.connection, "request") as request, \
             mock.patch.object(client.connection, "getresponse", side_effect=replies), \
             mock.patch.object(ex.time, "sleep"):
            self.assertEqual(head, client.head())
        self.assertEqual(uid, client.owner)
        self.assertEqual(["GET"] * 5 + ["POST"] * 2 + ["GET"] * 2,
                         [call.args[0] for call in request.call_args_list])


if __name__ == "__main__":
    unittest.main()
