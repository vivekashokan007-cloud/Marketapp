package com.marketradar.app

import android.app.Application
import android.content.Context
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * b553 R5 (Codex acceptance note on 6032a11, report display). SYNTHETIC, Robolectric.
 * The bridge display path (NativeBridge.getMLTeacherResearchReportPinned) reads the cached date+JSON as one snapshot,
 * and a read for an older date never replaces a newer cached report or touches status/error/ownership.
 * The real evening publication (TeacherResearchPublication.publish, Source.EVENING) runs concurrently; the dated
 * on-disk evening reports are checked byte-for-byte.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B553TeacherReportDisplayTest {
    private lateinit var c: Context
    private val d1 = "2026-12-02"
    private val d2 = "2026-12-03"
    private val prefs get() = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
    private val latches = mutableListOf<CountDownLatch>()
    private val pubLog = java.util.Collections.synchronizedList(mutableListOf<String>())

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); MaintenancePriority.resetForTest()
        EvaluationStorageMigrator.dir(c).deleteRecursively(); EvaluationStorageMigrator.dir(c).mkdirs()
        prefs.edit().clear().commit()
        TeacherResearchPublication.beforeReplace = { _, _ -> }
        TeacherResearchPublication.afterSnapshot = {}
        TeacherResearchPublication.logger = { pubLog.add(it) }
    }
    @After fun tearDown() {
        latches.forEach { it.countDown() }
        TeacherResearchPublication.beforeReplace = { _, _ -> }
        TeacherResearchPublication.afterSnapshot = {}
        EvaluationStore.resetForTest(); MaintenancePriority.resetForTest()
    }
    private fun latch() = CountDownLatch(1).also { latches.add(it) }
    private fun file(d: String) = File(MarketMLService.evaluationResearchReportPath(c, d))
    private fun sha(f: File) = MessageDigest.getInstance("SHA-256").digest(f.readBytes()).joinToString("") { "%02x".format(it) }
    private fun evening(d: String) = EvaluationStore.withRead(d) {
        TeacherResearchPublication.publish(prefs, file(d), d, JSONObject().put("ok", true).put("session_date", d).put("by", "evening-$d"),
            TeacherResearchPublication.Source.EVENING)
    }.also { assertEquals(TeacherResearchPublication.Outcome.PUBLISHED, it.outcome) }
    private fun display(d: String): JSONObject {
        val b = NativeBridge(c).also { it.teacherResearchStartAllowed = { false } }
        val m = NativeBridge::class.java.getDeclaredMethod("getMLTeacherResearchReportPinned", String::class.java).apply { isAccessible = true }
        return JSONObject(EvaluationStore.withRead(d) { m.invoke(b, d) as String })
    }
    private fun awaitBlocked(t: Thread) {
        val deadline = System.currentTimeMillis() + 5_000
        while (t.state != Thread.State.BLOCKED && t.isAlive && System.currentTimeMillis() < deadline) Thread.sleep(5)
        assertEquals("the display read waits on the publication lock", Thread.State.BLOCKED, t.state)
    }
    private fun assertCache(d: String) {
        assertEquals(d, prefs.getString(TeacherResearchPublication.K_DATE, null))
        val cached = JSONObject(prefs.getString(TeacherResearchPublication.K_REPORT, "{}")!!)
        assertEquals(d, cached.getString("session_date"))
        assertEquals("cache == dated file on disk", JSONObject(file(d).readText()).toString(), cached.toString())
    }

    /** The interval Codex named: a publication between the display's date read and its JSON read. */
    @Test fun aPublicationRightAfterTheDisplaySnapshotCannotPairTheOldDateWithTheNewPayload() {
        evening(d1)
        val paused = latch(); val resume = latch()
        TeacherResearchPublication.afterSnapshot = { if (paused.count == 1L) { paused.countDown(); resume.await(10, TimeUnit.SECONDS) } }
        val shown = AtomicReference<JSONObject>()
        val t = Thread { shown.set(display(d1)) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))
        evening(d2)                                                  // publishes D2 while the display is between reads
        val d2Sha = sha(file(d2))
        resume.countDown(); t.join(10_000)
        assertEquals("shown payload belongs to the requested date", d1, shown.get().getString("session_date"))
        assertEquals("evening-$d1", shown.get().getString("by"))
        assertCache(d2)
        assertEquals("READY", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertEquals("dated evening report on disk untouched", d2Sha, sha(file(d2)))
    }

    /** Codex: a cross-date read concurrent with evening publication (display blocked inside the evening's commit). */
    @Test fun aCrossDateReadConcurrentWithEveningPublicationShowsItsOwnDateAndKeepsTheNewerCache() {
        evening(d1)
        val d1Sha = sha(file(d1))
        val paused = latch(); val resume = latch()
        TeacherResearchPublication.beforeReplace = { s, _ ->
            if (s == TeacherResearchPublication.Source.EVENING && paused.count == 1L) { paused.countDown(); resume.await(10, TimeUnit.SECONDS) } }
        val te = Thread { evening(d2) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))               // evening D2 holds the lock before its replace
        val shown = AtomicReference<JSONObject>()
        val td = Thread { shown.set(display(d1)) }.apply { start() }
        awaitBlocked(td)
        resume.countDown(); te.join(10_000); td.join(10_000)
        val d2Sha = sha(file(d2))
        assertEquals(d1, shown.get().getString("session_date"))
        assertEquals("evening-$d1", shown.get().getString("by"))
        assertCache(d2)                                               // the older read did not replace the newer cache
        assertEquals("READY", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertTrue(pubLog.any { it.contains("TEACHER_RESEARCH_CACHE_KEPT: requested=$d1 cached=$d2 reason=OLDER_DATE") })
        // a same-date display after that is served from the snapshot and is the evening D2 report
        assertEquals("evening-$d2", display(d2).getString("by"))
        assertEquals("dated D2 evening report untouched", d2Sha, sha(file(d2)))
        assertEquals("dated D1 evening report untouched", d1Sha, sha(file(d1)))
    }

    @Test fun anOlderDateReadKeepsTheNewerCacheStatusErrorAndOwnership() {
        evening(d1); evening(d2)
        val shas = listOf(sha(file(d1)), sha(file(d2)))
        // (a) a newer-date failure status and error
        TeacherResearchPublication.setStatus(prefs, "FAILED", "NEWER_DATE_ERROR")
        assertEquals("evening-$d1", display(d1).getString("by"))
        assertCache(d2)
        assertEquals("FAILED", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertEquals("NEWER_DATE_ERROR", prefs.getString(TeacherResearchPublication.K_ERROR, null))
        // (b) a rebuild attempt's ownership survives an older-date display
        val attempt = TeacherResearchPublication.beginRebuild(prefs, file(d2))
        assertEquals("evening-$d1", display(d1).getString("by"))
        assertEquals("REBUILDING", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertTrue("still the owner", TeacherResearchPublication.restoreIfOwner(prefs, attempt))
        assertEquals(shas, listOf(sha(file(d1)), sha(file(d2))))
    }

    @Test fun aSameOrNewerDateReadStillFillsTheCacheAsBefore() {
        evening(d1)
        // D2 report present on disk (e.g. restored from cold history) but not cached yet
        file(d2).writeText(JSONObject().put("ok", true).put("session_date", d2).put("by", "disk-$d2").toString())
        val d2Sha = sha(file(d2))
        TeacherResearchPublication.setStatus(prefs, "PENDING", null)
        assertEquals("disk-$d2", display(d2).getString("by"))
        assertCache(d2)
        assertEquals("READY", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertEquals(d2Sha, sha(file(d2)))
    }

    @Test fun aCachedPayloadWhoseOwnSessionDateDiffersIsNeverShownForTheRequestedDate() {
        evening(d1)
        // a mispaired cache as the old split read could leave behind: date D1, payload D2
        prefs.edit().putString(TeacherResearchPublication.K_DATE, d1)
            .putString(TeacherResearchPublication.K_REPORT, JSONObject().put("ok", true).put("session_date", d2).put("by", "evening-$d2").toString()).commit()
        val shown = display(d1)
        assertEquals(d1, shown.getString("session_date"))
        assertTrue(pubLog.any { it.contains("TEACHER_RESEARCH_CACHE_REFUSED: date=$d1 payload_session_date=$d2") })
        assertCache(d1)                                               // repaired from the dated file
    }

    @Test fun theDisplayPathReadsTheCacheOnlyThroughTheSnapshot() {
        val direct = Regex("""getString\("teacher_research_report(_date)?"""")
        File("src/main/java/com/marketradar/app").walkTopDown().filter { it.isFile && it.name.endsWith(".kt") }.forEach { f ->
            if (f.name != "TeacherResearchPublication.kt") assertFalse("${f.name} reads the cached date/JSON directly", direct.containsMatchIn(f.readText()))
        }
    }
}
