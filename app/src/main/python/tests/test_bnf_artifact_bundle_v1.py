"""Checkpoint N1: the dated forecast artifact, from its producer to a normal installation.

producer: tools/bnf_artifact_producer.py (REAL legacy panel in research/bnf_legacy_panel_20261205/raw_v2)
  -> bundle JSON (hashed) -> phone: entry.install_artifact_bundle_json (re-verifies hash, causality, seals)
  -> filesDir/bnf_artifacts_v1/<session>.json -> entry.poll/cycle.
The fixture bundle is the producer's REAL output for session 2026-12-04, expiry 2026-12-29."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from bnf_cp2_testlib import T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
from test_bnf_paper_cycle_v1 import settings  # noqa: E402

BUNDLE = os.path.join(HERE, "fixtures", "bnf_artifact_bundle", "bundle_20261204_real_fit.json")
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
PANEL = os.path.join(REPO, "research", "bnf_legacy_panel_20261205")
PRODUCED_MS = 1796350000000


def bundle():
    with open(BUNDLE) as fh:
        return json.load(fh)


class Install(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bundle_")
        write_device_files(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def install(self, b, now=T0):
        return json.loads(entry.install_artifact_bundle_json(self.root, json.dumps(b), now))

    def test_real_bundle_installs_and_drives_the_card_with_a_binding_reason(self):
        out = self.install(bundle())
        self.assertEqual(out["rejected"], {})
        self.assertEqual(len(out["installed"]), 8)
        self.assertTrue(entry.artifacts_installed(self.root, "2026-12-04"))
        card = entry.poll(self.root, settings(), T0)["card"]
        # With the REAL fitted artifacts the honest answer on 4 Dec 14:05 is WAIT, and the card names why.
        self.assertEqual(card["action"], "WAIT")
        self.assertEqual(card["inputs"]["forecast_artifacts"]["status"], "OK")
        self.assertIn(card["binding_reason"]["code"], {"LCB_NOT_POSITIVE", "MARGIN_EVIDENCE_MISSING"})
        reasons = " ".join(card["why"])
        self.assertIn("LCB_NOT_POSITIVE", reasons)

    def test_tampered_bundle_installs_nothing(self):
        b = bundle()
        b["artifacts"]["2026-12-29"]["60m"]["draws"][0][0] += 0.001
        out = self.install(b)
        self.assertEqual(out["error"], "BUNDLE_HASH_MISMATCH")
        self.assertFalse(entry.artifacts_installed(self.root, "2026-12-04"))

    def test_resealed_but_modified_artifact_is_rejected_individually(self):
        b = bundle()
        art = b["artifacts"]["2026-12-29"]["60m"]
        art["draws"][0][0] += 0.001                                                    # content changed, seal not updated
        b["artifacts_sha256"] = __import__("hashlib").sha256(
            json.dumps(b["artifacts"], sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        out = self.install(b)
        self.assertIn("2026-12-29/60m", out["rejected"])
        self.assertEqual(len(out["installed"]), 7)

    def test_future_dated_or_past_session_bundles_are_refused(self):
        b = bundle()
        b["produced_ms"] = T0 + 1
        self.assertEqual(self.install(b)["error"], "BUNDLE_PRODUCED_IN_THE_FUTURE_OR_UNDATED")
        self.assertEqual(self.install(bundle(), now=T0 + 3 * 86_400_000)["error"], "BUNDLE_SESSION_IN_THE_PAST")
        self.assertEqual(self.install({"format": "x"})["error"], "BUNDLE_FORMAT_UNSUPPORTED")

    def test_producer_is_reproducible_from_the_real_panel(self):
        out = os.path.join(self.root, "regen.json")
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "tools", "bnf_artifact_producer.py"),
                        os.path.join(PANEL, "raw_v2"), out, "--session", "2026-12-04", "--expiry", "2026-12-29",
                        "--overnight-json", os.path.join(PANEL, "out_v2", "overnight_f1.json"),
                        "--produced-ms", str(PRODUCED_MS)], check=True, capture_output=True, cwd=PANEL)
        with open(out) as fh:
            regen = json.load(fh)
        self.assertEqual(regen["artifacts_sha256"], bundle()["artifacts_sha256"])


if __name__ == "__main__":
    unittest.main()
