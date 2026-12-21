package com.marketradar.app

import com.marketradar.app.util.LogBuffer
import com.marketradar.app.util.LogcatCaptureService
import java.io.File
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

/**
 * b553 W3. PHONE-OBSERVED (4 Dec 2026, IST, capture mode LOGCAT): ACTIVITY_CREATE seq=3 at 16:40:54.716 and again at
 * 16:41:01.090 with no ACTIVITY_DESTROY between. The four MainActivity lines of the second group are exact repeats
 * 6,303-6,374 ms after their originals, contain only LogcatCaptureService filter tags (no WebViewJS), and every
 * UI_HEALTH probe before and after names the same document (doc=sq1b9v, pageNow continuous from ~16:40:54.8).
 * The second group is a late logcat re-ingestion beyond the 6 s dedupe window, not a second Activity.
 */
class B553LifecycleRecordTest {
    private val zone = ZoneId.systemDefault()
    private val fmt = DateTimeFormatter.ofPattern("MM-dd HH:mm:ss.SSS")
    private fun stamp(ms: Long) = java.time.Instant.ofEpochMilli(ms).atZone(zone).format(fmt)
    private fun line(ms: Long, tag: String, msg: String) = "${stamp(ms)} I/$tag( 16171): $msg"
    private fun count(msg: String) = LogBuffer.snapshot("ALL").count { it.message == msg }

    @Before fun setUp() { LogBuffer.clear(); LogcatCaptureService.resetForTest() }
    @After fun tearDown() { LogBuffer.clear(); LogcatCaptureService.resetForTest() }

    @Test fun aLateLogcatPollNoLongerReAddsLifecycleLinesAsNewEvents() {
        val create = "ACTIVITY_CREATE: restored=true kind=SAME_PROCESS_UI_RECREATION seq=3 taskId=11917 pid=16171"
        val state = "WEBVIEW_STATE: restored=true url=https://example.invalid/"
        val t0 = System.currentTimeMillis()
        LogBuffer.add('I', "MainActivity", create, mirrorToLogcat = false)
        LogBuffer.add('I', "MainActivity", state, mirrorToLogcat = false)
        Thread.sleep(6_400)   // the phone's lag: 6.30-6.37 s, past wasRecentlySeen's 6,000 ms
        val now = System.currentTimeMillis()

        // Control: the pre-b553 rule alone (no parsable logcat time) re-adds both lines; this is the phone's duplicate.
        val legacy = listOf("garbage-stamp I/MainActivity( 16171): $create")
        assertFalse(LogBuffer.wasRecentlySeen('I', "MainActivity", create))

        LogcatCaptureService.ingest(listOf(
            line(t0, "MainActivity", create),
            line(t0, "MainActivity", state),
            line(t0 + 10, "NativeBridge", "setApiToken: commit=true"),            // only ever logged to logcat: ingested once
            line(t0 + 5_000, "MainActivity", state),                               // a genuine repeat 5 s later: kept
        ), now)
        assertEquals("original only", 1, count(create))
        assertEquals("original + genuine repeat", 2, count(state))
        assertEquals(1, count("setApiToken: commit=true"))
        LogcatCaptureService.ingest(legacy, now)   // unparsable stamp: the line does not match the logcat pattern at all
        assertEquals(1, count(create))
    }

    @Test fun logcatTimesParseInTheDeviceZoneAcrossTheYearBoundary() {
        val ist = ZoneId.of("Asia/Kolkata")
        val now = ZonedDateTime.of(2026, 12, 4, 16, 41, 1, 90_000_000, ist).toInstant().toEpochMilli()
        assertEquals(ZonedDateTime.of(2026, 12, 4, 16, 40, 54, 716_000_000, ist).toInstant().toEpochMilli(),
            LogcatCaptureService.logcatTimeMs("12-04 16:40:54.716", now, ist))
        val jan = ZonedDateTime.of(2027, 1, 1, 0, 0, 5, 0, ist).toInstant().toEpochMilli()
        assertEquals(ZonedDateTime.of(2026, 12, 31, 23, 59, 59, 0, ist).toInstant().toEpochMilli(),
            LogcatCaptureService.logcatTimeMs("12-31 23:59:59.000", jan, ist))
        assertNull(LogcatCaptureService.logcatTimeMs("not a time", now, ist))
    }

    @Test fun createRecordsCarryAnIdentityThatSurvivesIntoTheRecreation() {
        val a = LifecycleDiagnostics.newCreateId(); val b = LifecycleDiagnostics.newCreateId()
        assertNotEquals(a, b); assertEquals(10, a.length)
        val rec = LifecycleDiagnostics.createIdentity(160919845, b, a, "android.intent.action.MAIN", 0x10000000, false, true)
        assertEquals("instance=160919845 createId=$b prevCreateId=$a intent=MAIN/0x10000000 openTab=false taskRoot=true", rec)
        assertTrue(LifecycleDiagnostics.createIdentity(1, a, null, null, 0, true, false).contains("prevCreateId=none intent=none/0x0 openTab=true"))
        // wiring: saved into the Bundle, read back on create, and named by every lifecycle and UI_HEALTH line
        val ma = File("src/main/java/com/marketradar/app/MainActivity.kt").readText()
        assertTrue(ma.contains("outState.putString(LifecycleDiagnostics.SAVED_CREATE_ID, createId)"))
        assertTrue(ma.contains("savedInstanceState?.getString(LifecycleDiagnostics.SAVED_CREATE_ID)"))
        for (p in listOf("ACTIVITY_SAVE_STATE: createId=", "ACTIVITY_PAUSE: createId=", "ACTIVITY_RESUME: createId=",
                "ACTIVITY_STOP: createId=", "createId=\$createId changingConfig", "WEBVIEW_STATE: createId=", "seq=\$seq act=\$createId"))
            assertTrue(p, ma.contains(p))
        // restore behaviour unchanged: the launch intent is still not re-applied on a recreation
        assertTrue(ma.contains("if (savedInstanceState == null) handleIntent(intent)"))
        assertTrue(ma.contains("val webStateRestored = savedInstanceState != null &&"))
        assertTrue(ma.contains("savedInstanceState.getBoolean(\"trusted_pwa_web_state_v1\", false)"))
        assertTrue(ma.contains("webView.restoreState(savedInstanceState) != null"))
    }
}
