"""The cache is only a skip index; exact evidence is always verified."""
import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bnf_device_captures_v1 as device
import bnf_owner_scope_v1 as scope
import bnf_budget as budget
from test_bnf_max_pain_capture_v1 import at, put, body

OWNER_A = "00000000-0000-4000-8000-000000000001"
OWNER_B = "00000000-0000-4000-8000-000000000002"
NOW = at(10, 0)


def evidence(result):
    return {k: result[k] for k in ("records", "considered", "skipped")}


class CaptureIndex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.dir = Path(self.root, device.DIRECTORY)
        self.dir.mkdir()
        self.write("stale", NOW-3600000, device.QUOTE_ENDPOINT)
        self.write("future", NOW+1000, device.QUOTE_ENDPOINT)
        self.write("irrelevant", NOW, "/v2/unused")
        self.write("coverage", NOW, device.QUOTE_ENDPOINT, schema="coverage")
        self.write("quote", NOW-1000, device.QUOTE_ENDPOINT)
        self.write("z_master_bad", NOW-100, "/instrument-master", status=500)
        self.write("b_master", NOW-1234567, "/instrument-master")
        put(self.root, "z_mp_bad", "2026-12-29", NOW-100, {"data": {}})
        put(self.root, "mp_ok", "2026-12-29", NOW-1000, body("29-12-2026"))
        put(self.root, "mp_other", "2027-01-25", NOW-1000, body("25-01-2027"))
        put(self.root, "mp_unknown", "invalid", NOW-1000, body("29-12-2026"))

    def write(self, name, done, endpoint, *, schema=device.SCHEMA, status=200):
        import hashlib
        raw = b'{"status":"success","data":{}}'
        (self.dir / (name+".body.gz")).write_bytes(gzip.compress(raw))
        (self.dir / (name+".json")).write_text(json.dumps(dict(
            schema=schema, url="https://api.upstox.com"+endpoint,
            request_started_ms=done-1, request_completed_ms=done, http_status=status,
            body_file=name+".body.gz", body_sha256=hashlib.sha256(raw).hexdigest(), error=None)))

    def read(self, **kw):
        return device.read_records(self.root, NOW, **kw)

    def parity(self, **kw):
        indexed = self.read(**kw)
        slow = self.read(use_index=False, **kw)
        self.assertEqual(evidence(indexed), evidence(slow))
        return indexed

    def test_warm_cache_keeps_exact_order_and_skip_counts(self):
        cold = self.parity()
        warm = self.parity()
        self.assertEqual(evidence(cold), evidence(warm))
        self.assertGreaterEqual(warm["metadata_index"]["classification_hits"], 5)
        self.assertLess(warm["metadata_index"]["metadata_opens"], cold["metadata_index"]["metadata_opens"])
        self.assertEqual({x["meta"]["capture_id"] for x in warm["records"]}, {"quote", "b_master", "mp_ok", "mp_other"})

    def test_windows_endpoint_filters_and_cutoff_are_recomputed(self):
        self.parity()
        wide = self.parity(quote_window_ms=7200000, endpoints={device.QUOTE_ENDPOINT})
        self.assertEqual({x["meta"]["capture_id"] for x in wide["records"]}, {"stale", "quote"})
        self.assertEqual(wide["skipped"]["CAPTURE_AFTER_CUTOFF"], 1)
        self.assertEqual(evidence(device.read_records(self.root, NOW+1000)), evidence(device.read_records(self.root, NOW+1000,use_index=False)))

    def test_mutation_replacement_removal_and_fresh_file(self):
        self.parity()
        p = self.dir/"stale.json"
        old = p.stat()
        source = p.read_text()
        target = source.replace(str(NOW-3600000),str(NOW-2000))
        self.assertEqual(len(source),len(target))
        p.write_text(target)
        os.utime(p, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertNotEqual(p.stat().st_ctime_ns,old.st_ctime_ns)
        # Replace cached future metadata with a new inode and restored mtime.
        p2 = self.dir/"future.json"
        before = p2.stat()
        tmp = self.dir/"temp"
        tmp.write_text(p2.read_text().replace(str(NOW+1000),str(NOW-1000)))
        os.utime(tmp,ns=(before.st_atime_ns,before.st_mtime_ns))
        os.replace(tmp,p2)
        (self.dir/"quote.json").unlink()
        self.write("new",NOW-100,device.QUOTE_ENDPOINT)
        result = self.parity()
        ids = {x["meta"]["capture_id"] for x in result["records"]}
        self.assertTrue({"new","stale","future"}.issubset(ids))
        self.assertNotIn("quote",ids)

    def test_exact_body_validation_and_reference_fallback_after_warm(self):
        self.parity()
        self.write("a_master",NOW-1500000,"/instrument-master")
        self.parity()
        for name in ("quote","b_master","mp_ok"):
            (self.dir/(name+".body.gz")).write_bytes(gzip.compress(b"tampered"))
        result = self.parity()
        ids = {x["meta"]["capture_id"] for x in result["records"]}
        self.assertNotIn("quote", ids)
        self.assertNotIn("mp_ok", ids)
        self.assertIn("a_master", ids)
        self.assertEqual(result["skipped"]["BODY_HASH_MISMATCH"], 3)

    def test_targeted_reads_never_enumerate_or_reuse_classification(self):
        self.parity()
        with patch.object(device.os,"scandir",side_effect=AssertionError("targeted enumeration")):
            result = self.read(capture_ids=["quote","not_real","../stale"])
        self.assertEqual([x["meta"]["capture_id"] for x in result["records"]], ["quote"])
        self.assertEqual(result["metadata_index"]["classification_hits"],0)

    def test_owner_scope_and_directory_identity_force_cold_rebuild(self):
        self.assertEqual(scope.bind(self.root,OWNER_A,NOW)["status"],"BOUND")
        self.parity()
        self.assertGreater(self.parity()["metadata_index"]["classification_hits"],0)
        scope.bind(self.root,OWNER_B,NOW+1)
        self.assertEqual(self.parity()["metadata_index"]["classification_hits"],0)
        scope.bind(self.root,OWNER_A,NOW+2)
        self.assertEqual(self.parity()["metadata_index"]["classification_hits"],0)
        self.dir.rename(self.dir.with_name("old"))
        self.dir.mkdir()
        self.write("quote",NOW-100,device.QUOTE_ENDPOINT)
        self.assertEqual(self.parity()["metadata_index"]["classification_hits"],0)

    def test_budget_exhaustion_never_returns_partial_results_and_reuses_only_verified_hints(self):
        seen = 0
        def stop(stage):
            nonlocal seen
            if stage == "capture_metadata":
                seen += 1
                if seen == 9:
                    raise budget.BudgetExceeded(stage,1,1)
        with self.assertRaises(budget.BudgetExceeded):
            self.read(checkpoint=stop)
        result = self.parity()
        self.assertGreater(result["metadata_index"]["classification_hits"], 0)
        with patch.object(device,"INDEX_LIMIT",2):
            bounded = self.parity()
            self.assertLessEqual(bounded["metadata_index"]["retained"],2)


if __name__ == "__main__":
    unittest.main()
