import os
import re
import unittest


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", ".."))
SERVICE_PATH = os.path.join(
    ROOT,
    "app",
    "src",
    "main",
    "java",
    "com",
    "marketradar",
    "app",
    "MarketWatchService.kt",
)
_APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "java", "com", "marketradar", "app")
ENGINE_PATH = os.path.join(_APP_DIR, "CaptureEngine.kt")
CONTRACTS_PATH = os.path.join(_APP_DIR, "CaptureContracts.kt")
RUNTIME_PATH = os.path.join(_APP_DIR, "CaptureRuntime.kt")
SUPABASE_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "SupabaseClient.kt"
)
ML_SERVICE_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "MarketMLService.kt"
)
LOCAL_CACHE_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "EvaluationLocalCache.kt"
)
MAIN_ACTIVITY_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "MainActivity.kt"
)
NATIVE_BRIDGE_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "NativeBridge.kt"
)
POSITION_TICK_SERVICE_PATH = os.path.join(
    ROOT, "app", "src", "main", "java", "com", "marketradar", "app", "PositionTickService.kt"
)
APP_BUILD_PATH = os.path.join(ROOT, "app", "build.gradle.kts")
BRAIN_PATH = os.path.join(ROOT, "app", "src", "main", "python", "brain.py")


class AndroidPollFeatureContractTests(unittest.TestCase):
    def test_gap_sigma_is_not_daily_sigma_in_points(self):
        with open(SERVICE_PATH, "r", encoding="utf-8") as handle:
            source = handle.read()

        self.assertNotIn('poll.put("gap_sigma", dailySigma)', source)
        self.assertIn('poll.put("daily_sigma", dailySigma)', source)
        self.assertIn('poll.put("gap_sigma", poll.opt("gapSigma"))', source)
        self.assertIn('if (bnfDay.previousClose != null && bnfOpen > 0) overnightGapSigma else JSONObject.NULL', source)
        self.assertIn('((bnfOpen - bnfPrevClose) / bnfPrevClose)', source)

    def test_supply_quality_history_is_prior_session_and_shadow_only(self):
        with open(SERVICE_PATH, "r", encoding="utf-8") as handle:
            service = handle.read()
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()
        with open(ML_SERVICE_PATH, "r", encoding="utf-8") as handle:
            ml_service = handle.read()

        self.assertIn("getPc2SupplyQualityHistory(today)", service)
        self.assertIn('ctxObj.put("pc2SupplyQualityHistory", supplyQualityHistory)', service)
        self.assertIn("session_date=lt.$targetDate&index_key=neq.MARKET", supabase)
        self.assertIn("snapshot_pc2_supply_quality_shadow", ml_service)
        self.assertIn("sample_candidates", ml_service)
        self.assertIn("directionalGenerationShadow", ml_service)

    def test_experimental_outcome_roles_cannot_abort_teacher_persistence(self):
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()

        self.assertIn('if (role != "primary" && role != "secondary") continue', supabase)
        self.assertIn('if (role == "rejected") continue', supabase)
        self.assertIn('row.put("role", role)', supabase)

    def test_daily_percentile_history_preserves_variable_provenance_and_is_verified(self):
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()

        self.assertIn('put("daily::$name", ordered)', supabase)
        self.assertIn('dayObj.put("pct_${variableName}_population_scope", populationScope)', supabase)
        self.assertIn('dayObj.put("pct_${variableName}_population_version", calibrationVersion)', supabase)
        self.assertIn('&session_date=eq.$sessionDate&history_source=eq.live', supabase)
        self.assertNotIn('&session_date=eq.$sessionDate&poll_ts=not.is.null&history_source=eq.live', supabase)

    def test_c3_history_seed_accepts_only_clean_provenance_verified_rows(self):
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()

        self.assertIn('&source_quality=eq.PRE_T_CLEAN', supabase)
        self.assertIn('&source_quality=eq.DAILY_CALIBRATION_UNION_VERIFIED', supabase)
        self.assertIn('fun isVerifiedC3SeedRow(row: JSONObject)', supabase)
        self.assertIn('PC2_CALIBRATION_POPULATION_VERSION', supabase)

    def test_c3_existing_id_verification_is_complete_and_deterministically_ordered(self):
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()

        self.assertIn('&order=id.asc&limit=$pageSize&offset=$offset', supabase)
        self.assertIn('while (true)', supabase)
        self.assertNotIn('for (page in 0 until 10)', supabase)

    def test_brain_snapshot_persistence_is_compact_and_canonical(self):
        with open(SERVICE_PATH, "r", encoding="utf-8") as handle:
            service = handle.read()
        with open(SUPABASE_PATH, "r", encoding="utf-8") as handle:
            supabase = handle.read()
        with open(LOCAL_CACHE_PATH, "r", encoding="utf-8") as handle:
            cache = handle.read()

        # b503: the post-build persistence path moved verbatim into CaptureEngine.build().
        with open(ENGINE_PATH, "r", encoding="utf-8") as handle:
            engine = handle.read()
        self.assertIn("compactBrainSnapshotForPersistence(rawSnapObj)", engine)
        snapshot_persist_body = engine.split("val rawSnapObj = JSONObject(computed.value)", 1)[1]
        snapshot_persist_body = snapshot_persist_body.split("val legacy = ", 1)[0]
        self.assertNotIn("rawSnapObj.toString()", snapshot_persist_body)
        with open(CONTRACTS_PATH, "r", encoding="utf-8") as handle:
            contracts = handle.read()
        self.assertIn('"android_compact_v1"', contracts)
        self.assertIn("req.persistenceMode", service)
        self.assertIn('listOf("ml_brain_snapshots?on_conflict=poll_ts")', supabase)
        self.assertIn('resolution=ignore-duplicates,return=minimal', supabase)
        with open(RUNTIME_PATH, "r", encoding="utf-8") as handle:
            runtime = handle.read()
        self.assertIn('BrainSnapshotOutbox.enqueuePayload(filesDir, payload)', runtime)
        self.assertNotIn('val tables = listOf("ml_brain_snapshots", "ml_poll_sequences")', supabase)
        self.assertIn('"snapshot_pc2_authority_policy"', cache)
        self.assertIn('"snapshot_pc2_authority_decisions"', cache)
        self.assertIn('"snapshot_android_compaction"', cache)
        self.assertIn('"snapshot_evaluation_legs"', cache)
        self.assertIn('"context_percentiles"', cache)
        self.assertIn('"verdict_json"', cache)
        self.assertIn('"market_forces_json"', cache)
        self.assertIn('"poll_summary_json"', cache)
        self.assertIn('"b1a_intraday_rv_json"', cache)
        self.assertIn('"b1a_rv_status"', cache)
        self.assertIn('"expiry"', cache)
        self.assertIn('"sellType"', cache)
        self.assertIn('"legs"', cache)
        self.assertIn('if (rejectedFull != null) "snapshot_rejected_candidates_full"', cache)
        self.assertIn('"snapshot_rejected_candidate_selection"', cache)
        self.assertIn("MAX_COMPACT_SNAPSHOT_BYTES", cache)
        self.assertNotIn('"contextPercentileInputs",', cache)
        append_body = cache.split("fun appendBrainSnapshot", 1)[1]
        append_body = append_body.split("fun readBrainSnapshots", 1)[0]
        self.assertIn("loadFullSnapshotIndex(file)", append_body)
        self.assertNotIn("loadSnapshotState(file)", append_body)
        self.assertNotIn("snapshot.toString()", append_body)
        self.assertIn("rewriteFullSnapshotFile", cache)
        persistence_compactor = cache.split("private fun compactBrainSnapshot(snapshot: JSONObject)", 1)[1]
        persistence_compactor = persistence_compactor.split("fun compactBrainSnapshotForPersistence", 1)[0]
        self.assertNotIn('"brain_version"', persistence_compactor)
        self.assertNotIn('"app_version"', persistence_compactor)
        self.assertNotIn('"pre_alignment_action"', persistence_compactor)

    def test_pc2_telemetry_does_not_depend_on_snapshot_save(self):
        # b503: every channel is frozen into the durable bundle first, then checkpointed independently;
        # the legacy PC2 rows are built from the frozen snapshot regardless of the snapshot upload, and the
        # drains run independently (a snapshot failure never gates the legacy, compact or generated drains).
        with open(SERVICE_PATH, "r", encoding="utf-8") as handle:
            service = handle.read()
        with open(ENGINE_PATH, "r", encoding="utf-8") as handle:
            engine = handle.read()
        bundle = engine.index("journal.writeBundle(")
        fan_out = engine.index("fanOut(req.attemptId")
        self.assertLess(bundle, fan_out)
        # b503 R3: the legacy cohort is frozen from the ORIGINAL snapshot, before destructive compaction.
        legacy = engine.index("val legacy = runCatching { Pc2LegacyAuthorityRows.build(rawSnapObj) }")
        self.assertLess(legacy, engine.index("EvaluationLocalCache.compactBrainSnapshotForPersistence(rawSnapObj)"))
        self.assertIn('"legacy" -> { channels.enqueueLegacy(', engine)
        drains = service.split("private fun launchCaptureDrains()", 1)[1].split("private fun drainBrainSnapshotOutbox", 1)[0]
        self.assertLess(drains.index("drainBrainSnapshotOutbox()"), drains.index("runCatching { CaptureRuntime.drainLegacy() }"))
        self.assertIn("runCatching { drainGeneratedCandidateOutbox() }", drains)
        self.assertIn('"app_version"', engine)
        self.assertIn('"brain_version"', engine)

    def test_webview_recreation_is_diagnosable_and_recovers(self):
        with open(MAIN_ACTIVITY_PATH, "r", encoding="utf-8") as handle:
            activity = handle.read()

        self.assertIn("onRenderProcessGone", activity)
        self.assertIn("WEBVIEW_RENDERER_GONE", activity)
        self.assertIn("removeView(deadView)", activity)
        self.assertIn("ACTIVITY_CREATE", activity)
        self.assertIn("ACTIVITY_DESTROY", activity)
        self.assertIn("if (!webStateRestored)", activity)

    def test_post_close_local_snapshot_fallback_is_streamed(self):
        with open(ML_SERVICE_PATH, "r", encoding="utf-8") as handle:
            ml_service = handle.read()
        with open(LOCAL_CACHE_PATH, "r", encoding="utf-8") as handle:
            cache = handle.read()

        prepare_body = ml_service.split("private suspend fun ensureEvaluationInputFiles", 1)[1]
        prepare_body = prepare_body.split("private fun updateEvaluationProgress", 1)[0]
        self.assertIn("streamBrainSnapshotsToJsonArrayFile", prepare_body)
        self.assertNotIn("readBrainSnapshots", prepare_body)
        self.assertIn("val snapshotCount = preparedSnapshotCount", prepare_body)

        c3_body = ml_service.split("private suspend fun runC3PercentileFinalization", 1)[1]
        c3_body = c3_body.split("private fun updateC3FinalizationState", 1)[0]
        self.assertIn("forEachBrainSnapshot", c3_body)
        self.assertNotIn("readBrainSnapshots", c3_body)

        self.assertIn("fun forEachBrainSnapshot", cache)
        self.assertIn("fun streamBrainSnapshotsToJsonArrayFile", cache)

    def test_teacher_report_outcomes_are_streamed_and_four_leg_trade_fields_are_read(self):
        with open(NATIVE_BRIDGE_PATH, "r", encoding="utf-8") as handle:
            native_bridge = handle.read()
        with open(POSITION_TICK_SERVICE_PATH, "r", encoding="utf-8") as handle:
            position_tick_service = handle.read()

        # b553 R2: the local rebuild's input copy moved to copyTeacherResearchInputsPinned (pinned, bounded);
        # the region up to the remote route covers the copy, the unpinned Python call and publication.
        rebuild_body = native_bridge.split("private fun copyTeacherResearchInputsPinned", 1)[1]
        rebuild_body = rebuild_body.split("private fun rebuildTeacherResearchReportFromRemoteIfPossible", 1)[0]
        self.assertIn("buildTeacherResearchOutcomePayload(outcomesFile)", rebuild_body)
        self.assertNotIn("compactTeacherResearchOutcomePayload(readJsonArrayFile(outcomesFile))", rebuild_body)
        self.assertIn("streamJsonArrayFile(file)", native_bridge)
        self.assertIn("teacher research outcome payload compacted (streamed)", native_bridge)

        self.assertIn('"sell_instrument_key2", "sellInstrumentKey2"', position_tick_service)
        self.assertIn('"buy_instrument_key2", "buyInstrumentKey2"', position_tick_service)
        self.assertIn('"sell_strike2", "sellStrike2"', position_tick_service)
        self.assertIn('"buy_strike2", "buyStrike2"', position_tick_service)

    def test_android_and_brain_release_versions_remain_aligned(self):
        with open(APP_BUILD_PATH, "r", encoding="utf-8") as handle:
            build_file = handle.read()
        with open(BRAIN_PATH, "r", encoding="utf-8") as handle:
            brain = handle.read()

        android_version = re.search(r'versionName\s*=\s*"([^"]+)"', build_file)
        brain_version = re.search(r'^BRAIN_VERSION\s*=\s*"([^"]+)"', brain, re.MULTILINE)
        self.assertIsNotNone(android_version)
        self.assertIsNotNone(brain_version)
        self.assertEqual(android_version.group(1), brain_version.group(1))


if __name__ == "__main__":
    unittest.main()
