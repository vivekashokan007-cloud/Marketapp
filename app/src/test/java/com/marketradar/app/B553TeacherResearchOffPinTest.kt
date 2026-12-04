package com.marketradar.app

import android.app.Application
import android.content.Context
import kotlinx.coroutines.runBlocking
import org.json.JSONArray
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
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * b553 R2 (Codex review of f36a832, item 2). SYNTHETIC, Robolectric. The teacher-research rebuild used to hold the
 * evaluation writer pin around input preparation, the Python call and persistence, and checked priority only when
 * the coroutine was launched. These tests force a poll between scheduling and worker start, and again after the
 * input copy; hold the (synthetic) Python call open and show the date stays unpinned, readers, writers and the
 * cold-cache idle gate proceed, and that stale work cannot overwrite inputs or reports that moved meanwhile.
 * Handset timing is a phone check.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B553TeacherResearchOffPinTest {
    private lateinit var c: Context
    private lateinit var bridge: NativeBridge
    private val date = "2026-12-03"
    private val prefs get() = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
    private val pythonCalls = AtomicInteger()
    private val latches = mutableListOf<CountDownLatch>()

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); MaintenancePriority.resetForTest()
        EvaluationStorageMigrator.dir(c).deleteRecursively(); EvaluationStorageMigrator.dir(c).mkdirs()
        File(c.cacheDir, "teacher_research_inputs").deleteRecursively()
        prefs.edit().clear()
            .putString("teacher_research_report_date", "2026-12-02")
            .putString("teacher_research_report", "{\"ok\":true,\"previous\":true}")
            .putString("teacher_research_report_status", "READY").commit()
        writeInputs(3)
        bridge = NativeBridge(c)
        bridge.teacherResearchPython = { d, s, o ->
            pythonCalls.incrementAndGet()
            assertTrue("inputs exist during the call", s.isFile && o.isFile)
            JSONObject().put("ok", true).put("session_date", d).put("rows", JSONArray(s.readText()).length()).toString()
        }
    }
    @After fun tearDown() { latches.forEach { it.countDown() }; EvaluationStore.resetForTest(); MaintenancePriority.resetForTest() }

    private fun latch() = CountDownLatch(1).also { latches.add(it) }
    private val snapshots get() = File(MarketMLService.evaluationSnapshotsPath(c, date))
    private val outcomes get() = File(MarketMLService.evaluationOutcomesPath(c, date))
    private val report get() = File(MarketMLService.evaluationResearchReportPath(c, date))
    private fun writeInputs(n: Int) {
        snapshots.writeText(JSONArray().also { a -> (1..n).forEach { a.put(JSONObject().put("id", "s$it").put("action", "WATCH").put("is_labelable", true)) } }.toString())
        outcomes.writeText(JSONArray().also { a -> (1..n).forEach { a.put(JSONObject().put("role", "primary").put("snapshot_id", "s$it").put("outcome_h2", "WIN")) } }.toString())
    }
    private fun temps() = File(c.cacheDir, "teacher_research_inputs").listFiles()?.toList() ?: emptyList()
    private fun schedule() = NativeBridge::class.java.getDeclaredMethod("scheduleTeacherResearchRebuild", String::class.java)
        .apply { isAccessible = true }.invoke(bridge, date)
    private fun lastKey() = NativeBridge::class.java.getDeclaredField("teacherResearchLastRebuildKey").apply { isAccessible = true }.get(null) as String
    private fun inFlight() = (NativeBridge::class.java.getDeclaredField("teacherResearchRebuildInFlight").apply { isAccessible = true }
        .get(null) as java.util.concurrent.atomic.AtomicBoolean)
    private fun admission(vararg answers: Boolean): AtomicInteger {
        val n = AtomicInteger()
        bridge.teacherResearchStartAllowed = { answers.getOrElse(n.getAndIncrement()) { answers.last() } }
        return n
    }
    private fun assertPreviousReportKept() {
        assertFalse(report.exists())
        assertEquals("{\"ok\":true,\"previous\":true}", prefs.getString("teacher_research_report", null))
        assertEquals("2026-12-02", prefs.getString("teacher_research_report_date", null))
    }

    @Test fun aPollBetweenSchedulingAndWorkerStartDefersWithNoTempsAndTheSameKeyRetries() {
        val asked = admission(true, false)
        val pending = AtomicReference<(suspend () -> Unit)?>()
        bridge.teacherResearchLaunch = { body -> pending.set(body) }
        schedule()
        assertEquals("REBUILDING", prefs.getString("teacher_research_report_status", null))
        // The poll starts here, after scheduling and before the worker runs.
        runBlocking { pending.get()!!.invoke() }
        assertEquals(2, asked.get()); assertEquals(0, pythonCalls.get())
        assertTrue("no temporary input left", temps().isEmpty())
        assertPreviousReportKept()
        assertEquals("previous status restored", "READY", prefs.getString("teacher_research_report_status", null))
        assertEquals("same key may retry", "", lastKey()); assertFalse(inFlight().get())
        assertEquals(0, EvaluationStore.pins(date))

        // Next request, poll finished: the same inputs (same key) rebuild and publish.
        admission(true)
        bridge.teacherResearchLaunch = { body -> runBlocking { body() } }
        schedule()
        assertEquals(1, pythonCalls.get()); assertTrue(report.isFile)
        assertEquals(date, prefs.getString("teacher_research_report_date", null))
        assertEquals("READY", prefs.getString("teacher_research_report_status", null))
        assertTrue(temps().isEmpty()); assertEquals(0, EvaluationStore.pins(date))
    }

    @Test fun aPollThatStartsDuringInputPreparationDefersBeforePython() {
        val asked = admission(true, true, false) // schedule, worker start, after the pinned copy
        bridge.teacherResearchLaunch = { body -> runBlocking { body() } }
        schedule()
        assertEquals(3, asked.get()); assertEquals(0, pythonCalls.get())
        assertTrue(temps().isEmpty()); assertPreviousReportKept()
        assertEquals("READY", prefs.getString("teacher_research_report_status", null))
        assertEquals("", lastKey()); assertEquals(0, EvaluationStore.pins(date))
        // Direct form of the same check.
        admission(true, false)
        assertEquals(NativeBridge.TeacherResearchRun.DEFERRED_AFTER_PREP, bridge.runTeacherResearchRebuild(date))
        assertEquals(0, pythonCalls.get()); assertTrue(temps().isEmpty())
    }

    private fun holdPython(): Pair<CountDownLatch, CountDownLatch> {
        val entered = latch(); val release = latch()
        val inner = bridge.teacherResearchPython
        bridge.teacherResearchPython = { d, s, o -> entered.countDown(); release.await(10, TimeUnit.SECONDS); inner(d, s, o) }
        return entered to release
    }
    private fun <T> timed(block: () -> T): Pair<T, Long> { val t0 = System.nanoTime(); val r = block(); return r to (System.nanoTime() - t0) / 1_000_000 }

    @Test fun whilePythonIsHeldOpenTheDateIsUnpinnedAndReadsWritesAndEvictionProceedThenStaleWorkIsRefused() {
        admission(true)
        val (entered, release) = holdPython()
        val result = AtomicReference<NativeBridge.TeacherResearchRun>()
        val worker = Thread { result.set(bridge.runTeacherResearchRebuild(date)) }.apply { start() }
        assertTrue(entered.await(10, TimeUnit.SECONDS))

        // Python is running. Before R2 the writer pin was held here for the whole call.
        assertEquals("no evaluation pin during Python", 0, EvaluationStore.pins(date))
        val (idle, idleMs) = timed { EvaluationStore.withIdleDate(date) { true } }
        assertEquals("cold-cache activation gate is free", true, idle)
        val (readRows, readMs) = timed {
            EvaluationStorageMigrator.withRead(c, date) { JSONArray(snapshots.readText()).length() }
        }
        assertEquals(3, readRows)
        val statusDir = File(c.filesDir, ResearchCollector.DIR).apply { mkdirs() }
        val (_, statusMs) = timed { ResearchStatusCache.read(statusDir) }
        val pinned = NativeBridge::class.java.getDeclaredMethod("getMLTeacherResearchReportPinned", String::class.java).apply { isAccessible = true }
        val (teacherStatus, teacherMs) = timed { JSONObject(pinned.invoke(bridge, date) as String) }
        assertFalse(teacherStatus.optBoolean("ok", true))
        // Capture keeps writing the day's evaluation rows (stand-in: an evaluation writer appends under its own pin).
        val (_, writeMs) = timed { EvaluationStorageMigrator.withWrite(c, date) { writeInputs(4) } }
        listOf(idleMs, readMs, statusMs, teacherMs, writeMs).forEach { assertTrue("bounded while Python runs: $it ms", it < 2_000) }
        assertTrue(worker.isAlive)

        release.countDown(); worker.join(10_000)
        assertEquals("inputs moved during Python: refused", NativeBridge.TeacherResearchRun.STALE_INPUT, result.get())
        assertPreviousReportKept(); assertTrue(temps().isEmpty()); assertEquals(0, EvaluationStore.pins(date))

        // Unchanged inputs now publish; the cached copy never moves back from a newer date.
        bridge.teacherResearchPython = { d, s, _ -> pythonCalls.incrementAndGet(); JSONObject().put("ok", true).put("session_date", d).put("rows", JSONArray(s.readText()).length()).toString() }
        prefs.edit().putString("teacher_research_report_date", "2026-12-04").putString("teacher_research_report", "{\"ok\":true,\"newer_day\":true}").commit()
        assertEquals(NativeBridge.TeacherResearchRun.PUBLISHED, bridge.runTeacherResearchRebuild(date))
        assertEquals(4, JSONObject(report.readText()).getInt("rows"))
        assertEquals("2026-12-04", prefs.getString("teacher_research_report_date", null))
        assertEquals("{\"ok\":true,\"newer_day\":true}", prefs.getString("teacher_research_report", null))
        System.out.println("B553_R2_HELD_PYTHON_MS idle=$idleMs read=$readMs status=$statusMs teacher=$teacherMs write=$writeMs")
    }

    @Test fun aReportPublishedByAnotherRouteDuringPythonIsNeverOverwritten() {
        admission(true)
        val (entered, release) = holdPython()
        val result = AtomicReference<NativeBridge.TeacherResearchRun>()
        val worker = Thread { result.set(bridge.runTeacherResearchRebuild(date)) }.apply { start() }
        assertTrue(entered.await(10, TimeUnit.SECONDS))
        report.writeText("{\"ok\":true,\"by\":\"evening_evaluation\"}") // e.g. the evening evaluation publishes first
        release.countDown(); worker.join(10_000)
        assertEquals(NativeBridge.TeacherResearchRun.NEWER_REPORT, result.get())
        assertEquals("{\"ok\":true,\"by\":\"evening_evaluation\"}", report.readText())
        assertTrue(temps().isEmpty())
    }
}
