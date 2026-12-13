"""AUD-CP1 (1A/1B): transport-stable sealing, the v2 bundle, per-horizon overnight accounting and artifact reuse.

The fixture bundle is the producer's REAL output (real legacy panel, session 2026-12-04, expiry 2026-12-29). Its artifacts
contain integral floats (e.g. strikes 64300.0), which is exactly what org.json / jsonb round trips rewrite."""
import copy
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from bnf_cp2_testlib import T0, payload_equivalent  # noqa: E402
from bnf_device_fixture import write_device_files  # noqa: E402
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_paper_entry_v1 as entry  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import bnf_scenario_engine_v1 as se  # noqa: E402
from test_bnf_paper_cycle_v1 import settings  # noqa: E402

FIX = os.path.join(HERE, "fixtures", "bnf_artifact_bundle")
V2 = os.path.join(FIX, "bundle_20261204_v2_real_fit.json")
V1 = os.path.join(FIX, "bundle_20261204_real_fit.json")
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
PANEL = os.path.join(REPO, "research", "bnf_legacy_panel_20261205")


def load(p):
    with open(p) as fh:
        return json.load(fh)


def orgjson_rewrite(x):
    """What org.json / a jsonb round trip does to numbers: an integral double is written as an integer."""
    if isinstance(x, float) and x.is_integer() and abs(x) < 2 ** 53:
        return int(x)
    if isinstance(x, dict):
        return {k: orgjson_rewrite(v) for k, v in x.items()}
    if isinstance(x, list):
        return [orgjson_rewrite(v) for v in x]
    return x


def count_integral_floats(x):
    if isinstance(x, float):
        return 1 if x.is_integer() else 0
    if isinstance(x, dict):
        return sum(count_integral_floats(v) for v in x.values())
    if isinstance(x, list):
        return sum(count_integral_floats(v) for v in x)
    return 0


class Seal(unittest.TestCase):
    def test_v2_seal_ignores_integral_float_representation_but_not_substance(self):
        a = {"x": 64500.0, "y": [0.0, 1.5], "t": 1796373331000, "ok": True}
        b = {"x": 64500, "y": [0, 1.5], "t": 1796373331000, "ok": True}
        self.assertEqual(se.canon_hash_v2(a), se.canon_hash_v2(b))
        self.assertNotEqual(se.canon_hash(a), se.canon_hash(b))                    # the v1 defect, reproduced
        self.assertNotEqual(se.canon_hash_v2(a), se.canon_hash_v2(dict(a, x=64500.5)))
        self.assertNotEqual(se.canon_hash_v2({"ok": True}), se.canon_hash_v2({"ok": 1}))   # booleans stay booleans

    def test_exact_integers_and_large_values_are_not_routed_through_float(self):
        big = 2 ** 62 + 1
        self.assertEqual(se.normalize_v2(big), big)
        self.assertNotEqual(se.canon_hash_v2({"t": big}), se.canon_hash_v2({"t": big - 1}))
        self.assertIsInstance(se.normalize_v2(float(2 ** 60)), float)               # at/above 2**53 a float stays a float
        self.assertEqual(se.normalize_v2(3.0), 3)
        for bad in (math.nan, math.inf, -math.inf):
            with self.assertRaises(fc.EvidenceError):
                se.canon_hash_v2({"v": bad})

    def test_v1_artifacts_still_verify_exactly_and_v2_artifacts_survive_the_rewrite(self):
        v1 = load(V1)["artifacts"]["2026-12-29"]["60m"]
        v2 = json.loads(load(V2)["payload"])["artifacts"]["2026-12-29"]["60m"]
        open_ms = ms.ist_to_ms(datetime(2026, 12, 4, 9, 15, tzinfo=ms.IST))
        se.validate_artifact(v1, cutoff_ms=open_ms, horizon_name="60m")
        se.validate_artifact(v2, cutoff_ms=open_ms, horizon_name="60m")
        self.assertEqual(v2["seal_version"], 2)
        self.assertGreater(count_integral_floats(v2), 0)                           # the real artifact HAS integral floats
        se.validate_artifact(orgjson_rewrite(v2), cutoff_ms=open_ms, horizon_name="60m")        # nested seal survives
        with self.assertRaises(fc.EvidenceError):                                  # legacy seal does not (defect C)
            se.validate_artifact(orgjson_rewrite(v1), cutoff_ms=open_ms, horizon_name="60m")
        changed = copy.deepcopy(v2)
        changed["draws"][0][0] += 0.001
        with self.assertRaises(fc.EvidenceError):
            se.validate_artifact(changed, cutoff_ms=open_ms, horizon_name="60m")                 # substance still caught

    def test_unknown_seal_version_is_refused(self):
        v2 = json.loads(load(V2)["payload"])["artifacts"]["2026-12-29"]["60m"]
        v2["seal_version"] = 9
        with self.assertRaises(fc.EvidenceError):
            se.validate_artifact(v2, cutoff_ms=ms.ist_to_ms(datetime(2026, 12, 4, 9, 15, tzinfo=ms.IST)), horizon_name="60m")


class BundleV2(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bundle2_")
        write_device_files(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def install(self, b, now=T0):
        return json.loads(entry.install_artifact_bundle_json(self.root, json.dumps(b), now))

    def test_real_v2_bundle_installs_with_identity_metadata(self):
        out = self.install(load(V2))
        self.assertEqual((len(out["installed"]), out["rejected"]), (8, {}))
        doc = load(os.path.join(self.root, "bnf_artifacts_v1", "2026-12-04.json"))
        self.assertEqual(doc["meta"]["bundle_format"], "bnf_artifact_bundle_v2")
        self.assertEqual(doc["meta"]["payload_sha256"], load(V2)["payload_sha256"])
        self.assertIsNotNone(doc["meta"]["training_cutoff_ms"]["max"])

    def test_outer_object_rewrite_cannot_change_the_payload(self):
        """Android's path: parse the outer object, re-serialise with org.json number rules. The raw payload string is intact."""
        rewritten = orgjson_rewrite(load(V2))
        self.assertEqual(rewritten["payload"], load(V2)["payload"])
        out = self.install(rewritten)
        self.assertEqual(len(out["installed"]), 8)

    def test_legacy_object_bundle_does_not_survive_the_android_rewrite(self):
        out = self.install(orgjson_rewrite(load(V1)))
        self.assertEqual(out.get("error"), "BUNDLE_HASH_MISMATCH")                  # defect C reproduced on the real bundle
        self.assertEqual(self.install(load(V1))["installed"].__len__(), 8)           # intact bytes still install (legacy readable)

    def test_a_changed_value_is_rejected_at_every_layer(self):
        b = load(V2)
        b["payload"] = b["payload"].replace('"draws":[[', '"draws":[[9,', 1)
        self.assertEqual(self.install(b).get("error"), "BUNDLE_HASH_MISMATCH")      # outer payload hash
        b2 = load(V2)
        pay = json.loads(b2["payload"])
        pay["artifacts"]["2026-12-29"]["60m"]["draws"][0][0] += 0.001
        b2["payload"] = json.dumps(pay, sort_keys=True, separators=(",", ":"))
        b2["payload_sha256"] = hashlib.sha256(b2["payload"].encode()).hexdigest()   # attacker re-hashes the outer layer
        out = self.install(b2)
        self.assertIn("2026-12-29/60m", out["rejected"])                            # nested artifact seal still refuses it
        self.assertEqual(len(out["installed"]), 7)

    def test_payload_reserialised_with_int_floats_fails_the_outer_hash_but_artifacts_stay_valid(self):
        b = load(V2)
        pay = orgjson_rewrite(json.loads(b["payload"]))
        b["payload"] = json.dumps(pay, sort_keys=True, separators=(",", ":"))       # an intermediary that parses the payload
        self.assertEqual(self.install(b).get("error"), "BUNDLE_HASH_MISMATCH")
        b["payload_sha256"] = hashlib.sha256(b["payload"].encode()).hexdigest()
        self.assertEqual(len(self.install(b)["installed"]), 8)                      # seals are robust even then

    def test_producer_output_is_reproducible_and_multi_expiry(self):
        out = os.path.join(self.root, "regen.json")
        cmd = [sys.executable, "-I", os.path.join(REPO, "tools", "bnf_artifact_producer.py"),
               os.path.join(PANEL, "raw_v2"), out, "--session", "2026-12-04", "--expiry", "2026-12-29",
               "--overnight-json", os.path.join(PANEL, "out_v2", "overnight_f1.json"), "--produced-ms", "1796540000000"]   # AFTER the measurement's available_from_ms (2026-12-06 05:05:40Z): the producer refuses an earlier replay (the committed v2 fixture itself carries produced_ms 1796350000000, two days BEFORE the estimate existed -- it is a fixture, not a decision)
        subprocess.run(cmd, check=True, capture_output=True, cwd=PANEL)
        # Same host, same inputs: byte-identical on a second run. Against the COMMITTED fixture (produced on another host) the
        # payload is equivalent to a numeric tolerance -- last-bit libm differences between hosts change digests, which is why the
        # system transports the produced bytes rather than relying on re-derivation.
        out2 = os.path.join(self.root, "regen2.json")
        subprocess.run(cmd[:4] + [out2] + cmd[5:], check=True, capture_output=True, cwd=PANEL)
        self.assertEqual(load(out)["payload_sha256"], load(out2)["payload_sha256"])
        actual = json.loads(load(out)["payload"])
        reference = json.loads(load(V2)["payload"])
        # The old fixture used the measured short-leg share as a full-day share.
        # Compare every unaffected field, and independently check the corrected variance weights.
        for expiry, horizons in actual["artifacts"].items():
            for horizon, artifact in horizons.items():
                if horizon.startswith("sessions_"):
                    self.assertAlmostEqual(artifact["overnight_boundary_ratio"], 8196.104917711955 / 22500.0)
                    expected = reference["artifacts"][expiry][horizon]
                    for key in ("overnight_boundary_ratio", "overnight_variance_share", "artifact_sha256"):
                        if key in artifact:
                            expected[key] = artifact[key]
        self.assertEqual(payload_equivalent(actual, reference), [])
        # repeatable --expiry: a second expiry is fitted independently and reported (no support -> named reasons)
        subprocess.run(cmd + ["--expiry", "2027-01-27"], check=True, capture_output=True, cwd=PANEL)
        b = load(out)
        self.assertEqual(b["expiries"], ["2026-12-29", "2027-01-27"])
        self.assertIn("2027-01-27", b["fit_report"])


class OvernightAccounting(unittest.TestCase):
    S = 0.6465                                                               # the F1 daily overnight share (research estimate)

    def test_each_horizon_gets_its_own_overnight_share(self):
        r = se.boundary_ratio_from_daily_share(self.S)
        # Horizon A: entry 09:45, exit 09:45 two sessions later: 2 boundaries, 2 x 375 trading minutes.
        a = se.overnight_share_for_horizon(r, 2, 2 * 375.0)
        # Horizon B: entry 14:05 on day 0, exit 09:45 on day 1: 1 boundary, 85 + 30 = 115 trading minutes.
        b = se.overnight_share_for_horizon(r, 1, 115.0)
        self.assertAlmostEqual(a, self.S, places=12)                          # clock-aligned horizons reproduce the daily share
        self.assertAlmostEqual(b, 0.8564, places=3)                           # same overnight gap, far fewer intraday minutes
        self.assertGreater(b - self.S, 0.2)                                   # reusing the single daily share misallocates >20 points

    def test_path_weights_follow_boundaries_and_minutes(self):
        r = se.boundary_ratio_from_daily_share(self.S)
        t0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, tzinfo=ms.IST))
        t1 = ms.ist_to_ms(datetime(2026, 12, 7, 9, 45, tzinfo=ms.IST))       # Friday 14:05 -> Monday 09:45: ONE gap
        ident = se.horizon_identity("sessions_1")
        ticks = se._tick_times(t0, t1, ident, None)
        gaps = [i for i, (_, g) in enumerate(ticks) if g]
        self.assertEqual(len(gaps), 1)
        w = se._variance_weights(t0, ticks, ident, None, r)
        self.assertAlmostEqual(math.fsum(w), 1.0, places=12)
        self.assertAlmostEqual(w[gaps[0]], se.overnight_share_for_horizon(r, 1, 85 + 30), places=12)
        legacy = se._variance_weights(t0, ticks, ident, self.S)               # one borrowed share for every horizon
        self.assertAlmostEqual(legacy[gaps[0]], self.S, places=12)
        self.assertGreater(w[gaps[0]] - legacy[gaps[0]], 0.2)
        # three boundaries over a longer hold: the gap total follows n, not a fixed share
        t2 = ms.ist_to_ms(datetime(2026, 12, 9, 15, 15, tzinfo=ms.IST))
        ticks3 = se._tick_times(t0, t2, se.horizon_identity("sessions_3"), None)
        w3 = se._variance_weights(t0, ticks3, se.horizon_identity("sessions_3"), None, r)
        gap_total = math.fsum(w3[i] for i, (_, g) in enumerate(ticks3) if g)
        self.assertEqual(sum(1 for _, g in ticks3 if g), 3)
        self.assertAlmostEqual(gap_total, se.overnight_share_for_horizon(r, 3, 85 + 2 * 375 + 360), places=12)
        self.assertNotAlmostEqual(gap_total, self.S, places=2)

    def test_artifacts_declare_the_ratio_and_the_scenario_set_carries_it(self):
        art = json.loads(load(V2)["payload"])["artifacts"]["2026-12-29"]["sessions_2"]
        daily = load(os.path.join(PANEL, "out_v2", "overnight_f1.json"))["overnight_variance_share"]["r"]
        self.assertAlmostEqual(art["overnight_boundary_ratio"], se.boundary_ratio_from_daily_share(daily), places=12)
        self.assertEqual(art["fit_context"]["horizon"], "sessions_2")
        self.assertAlmostEqual(art["overnight_variance_share"], daily, places=9)         # aligned horizon == measured daily share


class Reuse(unittest.TestCase):
    """An older artifact keeps its own identity; a new date label cannot create evidence."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="reuse_")
        write_device_files(self.root)
        entry.install_artifact_bundle_json(self.root, json.dumps(load(V2)), T0)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_reuse_inside_the_fitted_dte_window_exposes_original_identity(self):
        arts, why, meta = entry.load_artifacts_with_meta(self.root, "2026-12-07")
        self.assertIsNone(why)
        self.assertEqual(meta["own"], [])
        r = next(x for x in meta["reused"] if x["horizon"] == "60m")
        self.assertEqual((r["fit_session"], r["age_sessions"], r["fit_target_dte"], r["today_dte"]), ("2026-12-04", 1, 25, 22))
        self.assertEqual(r["artifact_id"], arts["2026-12-29"]["60m"]["artifact_id"])           # identity preserved, not re-minted
        self.assertEqual(arts["2026-12-29"]["60m"]["session_date"], "2026-12-04")             # the label is NOT rewritten
        self.assertIsNotNone(r["model_cutoff_ms"])

    def test_today_is_missing_even_when_reuse_is_available(self):
        self.assertTrue(entry.artifacts_installed(self.root, "2026-12-04"))
        self.assertFalse(entry.artifacts_installed(self.root, "2026-12-07"))
        now = ms.ist_to_ms(datetime(2026, 12, 7, 9, 15, tzinfo=ms.IST))
        proof = json.loads(entry.install_artifact_bundle_json(
            self.root, json.dumps(load(V2)), now, "2026-12-07"))
        self.assertEqual(proof["error"], "BUNDLE_SESSION_MISMATCH")
        self.assertFalse(entry.artifacts_installed(self.root, "2026-12-07"))
        _, error, meta = entry.load_artifacts_with_meta(self.root, "2026-12-07")
        self.assertIsNone(error)
        self.assertTrue(meta["reused"])

    def test_reuse_is_refused_outside_the_fitted_window_with_a_specific_reason(self):
        arts, why, meta = entry.load_artifacts_with_meta(self.root, "2026-12-14")               # DTE 15: outside 25 +/- 5
        self.assertEqual(arts, {})
        self.assertIn("REUSE_REFUSED:REUSE_DTE_OUTSIDE_FIT_WINDOW", why)
        self.assertTrue(any("today=15,fit=25,half=5" in v for v in meta["refused"].values()))

    def test_legacy_artifacts_without_fit_context_are_never_reused(self):
        root = tempfile.mkdtemp(prefix="reuse_legacy_")
        try:
            entry.install_artifact_bundle_json(root, json.dumps(load(V1)), T0)
            arts, why, meta = entry.load_artifacts_with_meta(root, "2026-12-07")
            self.assertEqual(arts, {})
            self.assertIn("REUSE_UNSUPPORTED_NO_FIT_CONTEXT", why)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_card_names_the_reused_artifact_and_the_open_position_does_not_depend_on_it(self):
        mon = ms.ist_to_ms(datetime(2026, 12, 7, 10, 0, tzinfo=ms.IST))
        card = entry.poll(self.root, settings(), mon)["card"]
        fa = card["inputs"]["forecast_artifacts"]
        self.assertTrue(fa["reused"] and fa["reused"][0]["fit_session"] == "2026-12-04")
        # a session with NO usable forecast: new entries WAIT with a named reason, and nothing about the card hides it
        card2 = entry.poll(self.root, settings(), ms.ist_to_ms(datetime(2026, 12, 14, 10, 0, tzinfo=ms.IST)))["card"]
        self.assertEqual(card2["inputs"]["forecast_artifacts"]["status"], "MISSING")
        self.assertIn("REUSE_REFUSED", card2["inputs"]["forecast_artifacts"]["reason"])


if __name__ == "__main__":
    unittest.main()
