package com.marketradar.app

import android.app.Application
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * Targeted stability regressions ported cleanly onto b551 (`c356c2c`).
 * Preserves b551's MLDisplayCache and fractional P&L behavior intact.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B551StabilityFixesTest {
    private val held = ArrayList<CountDownLatch>()

    @Before fun setUp() {
        BridgeAsyncCache.resetForTest()
        BridgeAsyncCache.runner = { Thread(it).apply { isDaemon = true; start() } }
    }

    @After fun tearDown() {
        held.forEach { it.countDown() }
        BridgeAsyncCache.resetForTest()
    }

    private fun src(name: String): String = listOf(
        File("src/main/java/com/marketradar/app/$name"),
        File("app/src/main/java/com/marketradar/app/$name")
    ).first { it.isFile }.readText().replace("\r\n", "\n")

    private fun await(ms: Long = 5_000, cond: () -> Boolean): Boolean {
        val end = System.currentTimeMillis() + ms
        while (!cond() && System.currentTimeMillis() < end) Thread.sleep(10)
        return cond()
    }

    @Test fun backgroundRecoveryAndUploaderAreThrottledInCachedMode() {
        val cr = src("CloudRecovery.kt")
        assertTrue(cr.contains("if (deferCachedMaintenance(c, stats)) return"))
        val scheduledLoop = cr.substringAfter("observeFiles(c)").substringBefore("val work = PeriodicWorkRequestBuilder")
        assertTrue("scheduled recovery loop must check background()", !scheduledLoop.contains("return@scheduleWithFixedDelay"))

        val uploader = src("BnfSourceUploader.kt")
        val uploaderLoop = uploader.substringAfter("fun start(").substringBefore("private var lastRetentionMs")
        assertTrue("uploader start loop must throttle in background", uploaderLoop.contains("CloudRecovery.background()"))
        val drainBody = uploader.substringAfter("internal fun drain(").substringBefore("private fun uploadAndVerify(")
        assertTrue("RAW_CACHE_TRIM must skip full dir scan while cached in background", drainBody.contains("!CloudRecovery.background()"))
        assertTrue("drain should pre-index acknowledgements before sorting pending", drainBody.contains("val ackSet = acknowledgements.list()?.toHashSet()"))
        // Keep b551's CAPTURE_ACK_RENAME_FAILED and regex intact
        assertTrue(drainBody.contains("CAPTURE_ACK_RENAME_FAILED"))
        assertTrue(drainBody.contains("(?:SOURCE_)?CAPTURE_[A-Z0-9_]+"))
    }

    @Test fun marketMlServiceStreamsResearchInputsCommitsLabelsEarlyAndHandlesFgsTimeout() {
        val ml = src("MarketMLService.kt")
        assertTrue("MarketMLService must handle Android 14/15 FGS timeout", ml.contains("override fun onTimeout(startId: Int, fgsType: Int)"))
        assertTrue(
            "buildSnapshotLabelableMap must skip non-essential fields via JsonReader.skipValue()",
            ml.substringAfter("fun buildSnapshotLabelableMap(").substringBefore("private data class EvaluationIdentityManifest")
                .contains("reader.skipValue()")
        )
        assertTrue(
            "teacher research snapshot bridge must stream directly to disk",
            ml.substringAfter("fun buildTeacherResearchReport(").substringBefore("val reportRaw = try")
                .contains("streamTeacherResearchSnapshotFile(")
        )
        val evalSection = ml.substringAfter("updateRunStage(\n                \"outcome_persistence\",\n                \"verified\",")
            .substringBefore("val reportingSummary =")
        assertFalse(
            "verified outcomes must remain eligible for continuation",
            evalSection.contains("putString(\"evaluation_done_date\", sessionDate)")
        )
    }

    @Test fun bridgeAsyncCacheAndNativeBridgeKeepNonMlAndMlDisplayCachesNonBlocking() {
        val started = CountDownLatch(1)
        val gate = CountDownLatch(1).also { held.add(it) }
        val calls = AtomicInteger(0)
        var wallMs = 1_000_000L
        BridgeAsyncCache.wall = { wallMs }

        val fetcher = {
            calls.incrementAndGet()
            started.countDown()
            gate.await(5, TimeUnit.SECONDS)
            "[{\"id\":77}]"
        }

        val t0 = System.nanoTime()
        val first = BridgeAsyncCache.read("closed_trades:200", "[]", fetcher = fetcher)
        val elapsedMs = (System.nanoTime() - t0) / 1_000_000
        assertTrue("expected non-blocking read, took ${elapsedMs}ms", elapsedMs < 250)
        assertEquals("[]", first)
        assertTrue(started.await(2, TimeUnit.SECONDS))
        assertEquals("[]", BridgeAsyncCache.read("closed_trades:200", "[]", fetcher = fetcher))
        assertEquals(1, calls.get())

        gate.countDown()
        assertTrue(await { BridgeAsyncCache.read("closed_trades:200", "[]", fetcher = fetcher) == "[{\"id\":77}]" })

        BridgeAsyncCache.invalidatePrefix("closed_trades:")
        wallMs += 20_000L
        assertEquals("[]", BridgeAsyncCache.read("closed_trades:200", "[]") { "[{\"id\":88}]" })
        assertTrue(await { BridgeAsyncCache.read("closed_trades:200", "[]") { "[{\"id\":88}]" } == "[{\"id\":88}]" })

        val nb = src("NativeBridge.kt")
        for (sig in listOf("fun getClosedTrades(", "fun getConfig(", "fun getAllConfig(")) {
            val body = nb.substringAfter(sig).substringBefore("\n    @")
            assertTrue("$sig must use BridgeAsyncCache.read", body.contains("BridgeAsyncCache.read("))
        }
        // Keep b551's MLDisplayCache path intact on ML getters
        for (sig in listOf("fun getMLDecisions(", "fun getMLEvaluationOutcomes(", "fun getMLEvaluationLaneSummary(", "fun getApprovedBranchProposals(")) {
            val decl = nb.substringAfter(sig).substringBefore("\n\n")
            assertTrue("$sig must preserve b551 MLDisplayCache delegation", decl.contains("mlDisplayData("))
        }
    }

    @Test fun failedRefreshRetainsLastVerifiedRows() {
        BridgeAsyncCache.runner = { it.run() }
        var now = 1_000_000L
        BridgeAsyncCache.wall = { now }
        BridgeAsyncCache.read("closed_trades:200", "[]") { "[{\"id\":77}]" }
        now += 90_000L
        assertEquals("[{\"id\":77}]", BridgeAsyncCache.read("closed_trades:200", "[]") { null })
        assertEquals("[{\"id\":77}]", BridgeAsyncCache.read("closed_trades:200", "[]") { error("offline") })
    }

    @Test fun storageEvictionManifestHashesCaptureDiagnosticsAndRetiredElephant() {
        assertEquals(24, DaytimeMaintenance.COLD_SLICE_EVICTIONS)
        val cr = src("CloudRecovery.kt")
        assertTrue(
            "coldTrimEntries should be populated before SKIP/DEFER exits",
            cr.indexOf("coldTrimEntries = oldManifest.optJSONObject(\"entries\")") < cr.indexOf("val priorBudget = budgetHistory(c)")
        )
        assertTrue("commit comparison uses the disk index without materializing hashes", cr.contains("!entries.sameHashes(oldEntries)"))

        val uploader = src("BnfSourceUploader.kt")
        assertFalse(
            "uploadAndVerify must preserve CAPTURE_* cause instead of masking as SOURCE_CAPTURE_PENDING_READBACK",
            uploader.contains("SOURCE_CAPTURE_PENDING_READBACK")
        )
        // The new batch transport, called by SupabaseClient, owns HTTP/exception classification.
        assertTrue(src("SupabaseClient.kt").contains("BnfRawUploadTransport(captureDeliveryClient)"))
        val transport = src("BnfRawUploadTransport.kt")
        assertTrue(transport.contains("CAPTURE_NETWORK_TIMEOUT"))
        assertTrue(transport.contains("CAPTURE_SSL_ERROR"))
        assertTrue(transport.contains("CAPTURE_READBACK_MISMATCH"))
        assertTrue(uploader.contains("val reason = result.reason"))

        // b553 W0: Elephant is retired; its circuit breaker went with the dispatch (B553ElephantRetirementTest).
        val mws = src("MarketWatchService.kt")
        assertFalse(mws.contains("handoffElephantObserveOnly("))
        assertFalse(mws.contains("ELEPHANT_CIRCUIT_OPEN"))
    }
}
