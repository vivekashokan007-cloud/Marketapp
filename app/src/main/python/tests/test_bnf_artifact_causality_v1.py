"""A forecast bundle applies only to decisions made AFTER the phone installed it (Codex review 8 Dec 2026).

A bundle published after the market opens must carry its true production and installation times and must not reach backwards: not to an earlier
decision, and not to a replay of one. Uses the REAL fitted bundle fixture and the phone's own installer."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
from bnf_cp2_testlib import SYNTHETIC_BUDGETS, T0  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_paper_restore_v1 as restore  # noqa: E402

V2 = os.path.join(HERE, "fixtures", "bnf_artifact_bundle", "bundle_20261204_v2_real_fit.json")
SESSION = "2026-12-04"


def settings():
    return {"rate": 0.0, "rate_provenance": "SYNTHETIC_ZERO_RATE", "budgets": dict(SYNTHETIC_BUDGETS), "external_open_risk_rupees": 0.0}


class ArtifactCausality(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="art_causality_")
        self.addCleanup(shutil.rmtree, self.root, True)
        write_device_files(self.root)
        restore.apply_rows(self.root, [], 1)
        with open(V2) as fh:
            self.bundle = json.load(fh)

    def install(self, now, bundle=None):
        return json.loads(entry.install_artifact_bundle_json(self.root, json.dumps(bundle or self.bundle), now))

    def test_the_installed_file_records_true_production_and_installation_times(self):
        res = self.install(T0)
        self.assertTrue(res["installed"], res)
        with open(entry.artifact_path(self.root, SESSION)) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["meta"]["produced_ms"], self.bundle["produced_ms"])
        self.assertEqual(doc["meta"]["installed_ms"], T0, "installation time = when the phone really installed it, not the session date or the production time")
        self.assertIn("installed_ms=%d" % T0, doc["provenance"])

    def test_a_bundle_never_reaches_backwards_to_an_earlier_decision(self):
        self.install(T0)                                                          # installed at 14:05:31
        arts, why, meta = entry.load_artifacts_with_meta(self.root, SESSION, now_ms=T0 - 600_000)           # a decision made 10 minutes BEFORE the install
        self.assertEqual(arts, {})
        self.assertEqual(why, "ARTIFACT_NOT_YET_INSTALLED:" + SESSION)
        self.assertEqual(meta["not_yet_installed"][0]["installed_ms"], T0)
        arts, why, meta = entry.load_artifacts_with_meta(self.root, SESSION, now_ms=T0)                      # at the install instant and after: available
        self.assertTrue(arts and why is None)
        self.assertEqual(meta["bundles"][0]["installed_ms"], T0)
        self.assertEqual(meta["bundles"][0]["produced_ms"], self.bundle["produced_ms"])
        self.assertEqual(meta["bundles"][0]["payload_sha256"], self.bundle["payload_sha256"])
        arts, why, _ = entry.load_artifacts_with_meta(self.root, SESSION, now_ms=T0 + 3_600_000)
        self.assertTrue(arts and why is None)

    def test_the_poll_card_reports_the_same_thing_and_a_replay_of_an_earlier_poll_does_not_use_the_later_bundle(self):
        self.install(T0)
        early = entry.poll(self.root, settings(), T0 - 600_000)
        fa = early["card"]["inputs"]["forecast_artifacts"]
        self.assertEqual((fa["status"], fa["reason"]), ("MISSING", "ARTIFACT_NOT_YET_INSTALLED:" + SESSION))
        late = entry.poll(self.root, settings(), T0 + 1000)
        fb = late["card"]["inputs"]["forecast_artifacts"]
        self.assertEqual(fb["status"], "OK")
        self.assertEqual(fb["bundles"][0]["installed_ms"], T0)
        self.assertEqual(fb["not_yet_installed"], [])

    def test_an_installed_bundle_is_idempotent_and_a_reinstall_updates_only_the_installation_time(self):
        self.install(T0)
        with open(entry.artifact_path(self.root, SESSION)) as fh:
            first = fh.read()
        again = self.install(T0 + 60_000)
        self.assertTrue(again["installed"])
        with open(entry.artifact_path(self.root, SESSION)) as fh:
            doc = json.load(fh)
        self.assertEqual(doc["meta"]["installed_ms"], T0 + 60_000)
        self.assertEqual(doc["meta"]["payload_sha256"], self.bundle["payload_sha256"], "the same bytes: same hash")
        self.assertEqual(json.loads(first)["artifacts"], doc["artifacts"], "the artifacts themselves are unchanged")

    def test_a_bundle_stamped_in_the_future_is_refused_at_installation(self):
        bad = dict(self.bundle, produced_ms=T0 + 3_600_000)
        res = self.install(T0, bad)
        self.assertEqual(res.get("error"), "BUNDLE_PRODUCED_IN_THE_FUTURE_OR_UNDATED")

    def test_the_installer_accepts_the_exact_bytes_the_database_returns(self):
        # the app reads the bundle through PostgREST's jsonb; the sealed payload string must survive byte-for-byte (jsonb keeps strings verbatim)
        roundtrip = json.loads(json.dumps(self.bundle))
        self.assertEqual(roundtrip["payload"], self.bundle["payload"])
        res = self.install(T0, roundtrip)
        self.assertTrue(res["installed"] and not res.get("rejected"), res)


if __name__ == "__main__":
    unittest.main()
