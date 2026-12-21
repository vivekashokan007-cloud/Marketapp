package com.marketradar.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

/**
 * 2.6.59 source contracts for M1 (receiver NOT_EXPORTED) and H1 (poll/bridge
 * Python calls go through PyTimeout). There's no Robolectric in this project,
 * so the receiver flag is pinned at source level.
 */
class H1M1SourceContractTest {

    private fun src(name: String): String = listOf(
        File("src/main/java/com/marketradar/app/$name"),
        File("app/src/main/java/com/marketradar/app/$name")
    ).first { it.exists() }.readText()

    @Test
    fun pollReceiver_registeredNotExported_onAllApiLevels() {
        val s = src("MainActivity.kt")
        assertTrue(s.contains("ContextCompat.registerReceiver(this, pollReceiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)"))
        assertFalse(s.contains("RECEIVER_EXPORTED)"))
        assertFalse(s.contains("registerReceiver(pollReceiver, filter)"))
    }

    @Test
    fun pollTickSender_isSamePackage() {
        assertTrue(src("MarketWatchService.kt").contains("Intent(\"com.marketradar.POLL_TICK\").setPackage(packageName)"))
    }

    @Test
    fun foregroundService_rejectedCloudStartStillPromotesBeforeStopping() {
        // The phone's 27 Nov crash loop was ForegroundServiceDidNotStartInTimeException.
        // No Android runtime is available in this unit suite, so pin the ordering
        // that satisfies Android's startForegroundService contract on every path.
        val service = src("MarketWatchService.kt")
        val create = service.substringAfter("override fun onCreate() {").substringBefore("private fun getBnfStocks()")
        val start = service.substringAfter("override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {")
            .substringBefore("private fun restoreNotificationAgentState()")
        assertFalse(create.contains("Python.getInstance()"))
        assertTrue(start.indexOf("startLiveForeground(NOTIFICATION_ID") in 0 until start.indexOf("!CloudRecovery.canMonitor()"))
        assertTrue(start.indexOf("startLiveForeground(NOTIFICATION_ID") < start.indexOf("foregroundStartBackoffRemainingMs()"))
        assertTrue(service.contains("if (!selfHealAllowed || !CloudRecovery.canMonitor()) return"))
    }

    @Test
    fun pollAndBridgePythonCalls_useEffectiveTimeout_withEvidenceBasedAnalyzeLimit() {
        val mw = src("MarketWatchService.kt")
        val nb = src("NativeBridge.kt")
        // Waiting for a channel signal is cancellable. Only these two bare receives
        // may use the coroutine timer; Python work must still use PyTimeout.
        val channelWait = Regex("""withTimeoutOrNull\((15_000L|waitMs)\)\s*\{\s*bnfPositionWake\.receive\(\)\s*}""")
        assertFalse(channelWait.replace(mw, "").contains("withTimeoutOrNull"))
        assertFalse(nb.contains("withTimeoutOrNull"))
        assertTrue(mw.contains("PY_POLL_ANALYZE_TIMEOUT_MS = 90_000L"))
        // b553 W2: same key and deadline; callWithOutcome so the stage can tell TIMEOUT from BUSY.
        assertTrue(mw.contains("PyTimeout.callWithOutcome(PY_POLL_TIMEOUT_KEY, PY_POLL_ANALYZE_TIMEOUT_MS,"))
        assertTrue(mw.contains("brain_result_completed_at_ms"))
        assertTrue(mw.contains("BRAIN_ANALYZE_COMPLETE"))
        assertTrue(mw.contains("PY_SNAPSHOT_TIMEOUT_KEY = \"poll.snapshot\""))
        // b503: snapshot capture goes through the late-delivery coordinator (same 4 s wait);
        // the in-flight guard is the coordinator's registered computation slot.
        assertTrue(mw.contains("capture.coordinator.submit(frozen, PY_SNAPSHOT_TIMEOUT_MS)"))
        assertFalse(mw.contains("PyTimeout.callWithOutcome(PY_SNAPSHOT_TIMEOUT_KEY, PY_SNAPSHOT_TIMEOUT_MS)"))
        assertTrue(src("CaptureCoordinator.kt").contains("SKIPPED_INFLIGHT"))
        assertTrue(mw.contains("PY_PAPER_MENU_TIMEOUT_KEY = \"poll.paper_menu_capture\""))
        // b503: Paper enrichment has its own constant and no longer shares the capture constant.
        assertTrue(mw.contains("PyTimeout.callWithTimeout(PY_PAPER_MENU_TIMEOUT_KEY, PY_PAPER_MENU_ENRICH_TIMEOUT_MS)"))
        assertFalse(mw.contains("PyTimeout.callWithTimeout(PY_PAPER_MENU_TIMEOUT_KEY, PY_SNAPSHOT_TIMEOUT_MS)"))
        assertTrue(mw.contains("PY_PAPER_MENU_ENRICH_TIMEOUT_MS = 4_000L"))
        assertFalse(mw.contains("PyTimeout.callWithTimeout(PY_POLL_TIMEOUT_KEY, PY_SNAPSHOT_TIMEOUT_MS)"))
        assertTrue(mw.contains("PyTimeout.callWithTimeout(PY_POLL_TIMEOUT_KEY, PY_AGENT_TIMEOUT_MS)"))
        assertTrue(mw.contains("PY_SNAPSHOT_TIMEOUT_MS = 4_000L"))
        assertTrue(mw.contains("PY_AGENT_TIMEOUT_MS = 3_000L"))
        assertTrue(nb.contains("PyTimeout.callWithTimeout(\"bridge.validate_model\", PY_VALIDATE_TIMEOUT_MS)"))
        assertTrue(nb.contains("PyTimeout.callWithTimeout(\"bridge.compute_live_friction\", PY_SCORE_TIMEOUT_MS)"))
        assertTrue(nb.contains("PyTimeout.callWithTimeout(\"bridge.ml_score\", PY_SCORE_TIMEOUT_MS)"))
        assertTrue(nb.contains("PY_VALIDATE_TIMEOUT_MS = 8_000L"))
        assertTrue(nb.contains("PY_SCORE_TIMEOUT_MS = 2_500L"))
    }

    @Test
    fun postCloseLearningSites_deliberatelyUnchanged() {
        // No evidence of typical durations, so the post-close learning / eval / C3
        // timeouts are left exactly as before (see STOP_H1_M1_SHIP_2.6.59).
        // Owner decision 10 (2026-09-26): online_update + train_temporal moved to
        // runTimedMl (instrumentation only). It wraps the same withTimeoutOrNull
        // with the same 30 s / 45 s values, so no limit becomes effective.
        val ml = src("MarketMLService.kt")
        assertEquals(5, Regex("withTimeoutOrNull\\(").findAll(ml).count())
        assertEquals(2, Regex("runTimedMl\\(").findAll(ml).count())
        assertFalse(ml.contains("PyTimeout"))
        val timing = src("PostCloseMlTiming.kt")
        assertTrue(timing.contains("val done = withTimeoutOrNull(limitMs) { Box(block()) }"))
        assertFalse(timing.contains("PyTimeout.callWithTimeout"))
    }
}
