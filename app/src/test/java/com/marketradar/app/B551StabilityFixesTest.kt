package com.marketradar.app

import android.app.Application
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File

/**
 * Targeted stability regressions ported cleanly onto b551 (`c356c2c`).
 * Preserves b551's MLDisplayCache and fractional P&L behavior intact.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B551StabilityFixesTest {
    private fun src(name: String): String = listOf(
        File("src/main/java/com/marketradar/app/$name"),
        File("app/src/main/java/com/marketradar/app/$name")
    ).first { it.isFile }.readText()

    @Test fun backgroundRecoveryAndUploaderAreThrottledInCachedMode() {
        val cr = src("CloudRecovery.kt")
        assertTrue(cr.contains("BG_SCHEDULED_INTERVAL_MS"))
        val scheduledLoop = cr.substringAfter("observeFiles(c)").substringBefore("val work = PeriodicWorkRequestBuilder")
        assertTrue("scheduled recovery loop must check background()", scheduledLoop.contains("background()"))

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
}
