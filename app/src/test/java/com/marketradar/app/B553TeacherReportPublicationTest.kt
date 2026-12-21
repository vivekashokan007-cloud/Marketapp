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
import java.util.concurrent.atomic.AtomicReference

/**
 * b553 R4 (Codex follow-up on 4097ced). SYNTHETIC, Robolectric. Both production publication paths:
 * - REBUILD: NativeBridge.runTeacherResearchRebuild / scheduleTeacherResearchRebuild (Python stubbed by the R2 seam);
 * - EVENING: TeacherResearchPublication.publish(..., Source.EVENING), the call MarketMLService.buildTeacherResearchReport
 *   now makes after its Python step (source contract below; the evening Python step needs Chaquopy).
 * Each writer is forced into the final check-to-rename interval with the beforeReplace hook.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B553TeacherReportPublicationTest {
    private lateinit var c: Context
    private val date = "2026-12-03"
    private val prefs get() = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
    private val latches = mutableListOf<CountDownLatch>()
    private val pubLog = java.util.Collections.synchronizedList(mutableListOf<String>())

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); MaintenancePriority.resetForTest()
        EvaluationStorageMigrator.dir(c).deleteRecursively(); EvaluationStorageMigrator.dir(c).mkdirs()
        prefs.edit().clear().commit()
        TeacherResearchPublication.beforeReplace = { _, _ -> }
        TeacherResearchPublication.logger = { pubLog.add(it) }
        writeInputs()
    }
    @After fun tearDown() {
        latches.forEach { it.countDown() }
        TeacherResearchPublication.beforeReplace = { _, _ -> }
        EvaluationStore.resetForTest(); MaintenancePriority.resetForTest()
    }
    private fun latch() = CountDownLatch(1).also { latches.add(it) }
    private val report get() = File(MarketMLService.evaluationResearchReportPath(c, date))
    private fun writeInputs() {
        File(MarketMLService.evaluationSnapshotsPath(c, date)).writeText(JSONArray().put(JSONObject().put("id", "s1").put("is_labelable", true)).toString())
        File(MarketMLService.evaluationOutcomesPath(c, date)).writeText(JSONArray().put(JSONObject().put("role", "primary").put("snapshot_id", "s1")).toString())
    }
    private fun bridge(by: String) = NativeBridge(c).also { b ->
        b.teacherResearchStartAllowed = { true }
        b.teacherResearchPython = { d, _, _ -> JSONObject().put("ok", true).put("session_date", d).put("by", by).toString() }
    }
    private fun evening(by: String): TeacherResearchPublication.Result = EvaluationStore.withRead(date) {
        TeacherResearchPublication.publish(prefs, report, date, JSONObject().put("ok", true).put("session_date", date).put("by", by),
            TeacherResearchPublication.Source.EVENING)
    }
    private fun pauseAt(source: TeacherResearchPublication.Source): Pair<CountDownLatch, CountDownLatch> {
        val paused = latch(); val resume = latch()
        TeacherResearchPublication.beforeReplace = { s, _ -> if (s == source && paused.count == 1L) { paused.countDown(); resume.await(10, TimeUnit.SECONDS) } }
        return paused to resume
    }
    private fun awaitBlocked(t: Thread) {
        val deadline = System.currentTimeMillis() + 5_000
        while (t.state != Thread.State.BLOCKED && t.isAlive && System.currentTimeMillis() < deadline) Thread.sleep(5)
        assertEquals("the other writer waits on the shared publication lock", Thread.State.BLOCKED, t.state)
    }
    private fun assertEveningIsPublishedConsistently(expectBy: String) {
        val onDisk = JSONObject(report.readText())
        assertEquals(expectBy, onDisk.getString("by"))
        assertEquals("cached copy == read-back file", onDisk.toString(), prefs.getString(TeacherResearchPublication.K_REPORT, null))
        assertEquals(date, prefs.getString(TeacherResearchPublication.K_DATE, null))
        assertEquals("READY", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertNull(prefs.getString(TeacherResearchPublication.K_ERROR, null))
    }

    // ------------------------------------------------------------------ Codex replay: bridge paused after its checks

    @Test fun aBridgePausedBetweenItsCheckAndRenameCannotOverwriteTheEveningReport() {
        val b = bridge("bridge-older")
        val (paused, resume) = pauseAt(TeacherResearchPublication.Source.REBUILD)
        val bridgeResult = AtomicReference<NativeBridge.TeacherResearchRun>()
        val tb = Thread { bridgeResult.set(b.runTeacherResearchRebuild(date)) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))     // bridge passed generation/content/input checks
        val eveningResult = AtomicReference<TeacherResearchPublication.Result>()
        val te = Thread { eveningResult.set(evening("evening")) }.apply { start() }
        awaitBlocked(te)                                    // before R4 the evening wrote here, unlocked
        assertFalse(report.exists())
        resume.countDown(); tb.join(10_000); te.join(10_000)
        assertEquals(NativeBridge.TeacherResearchRun.PUBLISHED, bridgeResult.get())
        assertEquals(TeacherResearchPublication.Outcome.PUBLISHED, eveningResult.get().outcome)
        assertEveningIsPublishedConsistently("evening")
        assertEquals(2L, TeacherResearchPublication.generation(prefs))
    }

    @Test fun aBridgeArrivingWhileTheEveningIsInItsCheckToRenameIntervalYieldsToIt() {
        val b = bridge("bridge-older")
        val ticket = TeacherResearchPublication.observe(prefs, report)          // rebuild derived before the evening
        val (paused, resume) = pauseAt(TeacherResearchPublication.Source.EVENING)
        val eveningResult = AtomicReference<TeacherResearchPublication.Result>()
        val te = Thread { eveningResult.set(evening("evening")) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))
        val bridgeResult = AtomicReference<NativeBridge.TeacherResearchRun>()
        val tb = Thread { bridgeResult.set(b.runTeacherResearchRebuild(date, ticket)) }.apply { start() }
        awaitBlocked(tb)
        resume.countDown(); te.join(10_000); tb.join(10_000)
        assertEquals(TeacherResearchPublication.Outcome.PUBLISHED, eveningResult.get().outcome)
        assertEquals(NativeBridge.TeacherResearchRun.NEWER_REPORT, bridgeResult.get())
        assertEveningIsPublishedConsistently("evening")
        assertTrue(pubLog.any { it.contains("source=REBUILD reason=NEWER_REPORT") })
    }

    @Test fun twoBridgeInstancesShareTheOneLockAndTheLaterOneYields() {
        val b1 = bridge("bridge-1"); val b2 = bridge("bridge-2")
        val t2Ticket = TeacherResearchPublication.observe(prefs, report)
        val (paused, resume) = pauseAt(TeacherResearchPublication.Source.REBUILD)
        val r1 = AtomicReference<NativeBridge.TeacherResearchRun>(); val r2 = AtomicReference<NativeBridge.TeacherResearchRun>()
        val t1 = Thread { r1.set(b1.runTeacherResearchRebuild(date)) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))
        val t2 = Thread { r2.set(b2.runTeacherResearchRebuild(date, t2Ticket)) }.apply { start() }
        awaitBlocked(t2)
        resume.countDown(); t1.join(10_000); t2.join(10_000)
        assertEquals(NativeBridge.TeacherResearchRun.PUBLISHED, r1.get()); assertEquals(NativeBridge.TeacherResearchRun.NEWER_REPORT, r2.get())
        assertEquals("bridge-1", JSONObject(report.readText()).getString("by"))
        assertEquals(JSONObject(report.readText()).toString(), prefs.getString(TeacherResearchPublication.K_REPORT, null))
    }

    // ------------------------------------------------------------------ Gemini B10: one owner per rebuild

    @Test fun aScheduledRebuildNeverStartsWhileADirectRebuildOwnsTheDateAndKeepsItsKey() {
        resetBridgeStatics()
        val owner = bridge("direct"); val reader = bridge("scheduled")
        val (paused, resume) = pauseAt(TeacherResearchPublication.Source.REBUILD)
        val r = AtomicReference<NativeBridge.TeacherResearchRun>()
        val t = Thread { r.set(owner.runTeacherResearchRebuild(date)) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))
        assertEquals(1, owner.teacherResearchDirectActiveForTest())
        val pending = scheduleCaptured(reader)                 // a status read asks for a rebuild mid-flight
        assertNull("no competing scheduled rebuild is launched", pending.get())
        assertTrue(pubLog.none { it.contains("source=REBUILD") && it.contains("by=scheduled") })
        resume.countDown(); t.join(10_000)
        assertEquals(NativeBridge.TeacherResearchRun.PUBLISHED, r.get())
        assertEquals(0, owner.teacherResearchDirectActiveForTest())
        assertEquals("direct", JSONObject(report.readText()).getString("by"))
        val lastKey = NativeBridge::class.java.getDeclaredField("teacherResearchLastRebuildKey").apply { isAccessible = true }.get(null)
        assertEquals("the deferred request did not consume the key", "", lastKey)
        val inFlight = NativeBridge::class.java.getDeclaredField("teacherResearchRebuildInFlight").apply { isAccessible = true }
            .get(null) as java.util.concurrent.atomic.AtomicBoolean
        assertFalse(inFlight.get())
    }

    @Test fun aScheduledWorkerThatStartsWhileADirectRebuildRunsDefersAtWorkerStart() {
        resetBridgeStatics()
        val owner = bridge("direct"); val other = bridge("scheduled")
        val ticket = TeacherResearchPublication.observe(prefs, report)   // the scheduled route observes before launch
        val (paused, resume) = pauseAt(TeacherResearchPublication.Source.REBUILD)
        val t = Thread { owner.runTeacherResearchRebuild(date) }.apply { start() }
        assertTrue(paused.await(10, TimeUnit.SECONDS))
        assertEquals(NativeBridge.TeacherResearchRun.DEFERRED_AT_START, other.runTeacherResearchRebuild(date, ticket, sched = true))
        assertTrue("the direct owner is still paused, so the deferral did not wait for it", t.isAlive)
        resume.countDown(); t.join(10_000)
        assertEquals("direct", JSONObject(report.readText()).getString("by"))
    }

    // ------------------------------------------------------------------ same-length replacement

    @Test fun aSameLengthSameMtimeReplacementIsDetectedByGenerationAndContentNotSizeOrMtime() {
        // Existing report A; a rebuild begins from it.
        evening("AAAAAA")
        val b = bridge("bridge-older")
        val ticket = TeacherResearchPublication.observe(prefs, report)
        val lenA = report.length(); val mtimeA = report.lastModified()
        // (1) Evening republishes a same-length report, mtime forced back: the generation refuses the rebuild.
        evening("BBBBBB"); report.setLastModified(mtimeA)
        assertEquals(lenA, report.length()); assertEquals(mtimeA, report.lastModified())
        assertEquals(NativeBridge.TeacherResearchRun.NEWER_REPORT, b.runTeacherResearchRebuild(date, ticket))
        assertEveningIsPublishedConsistently("BBBBBB")
        // (2) Content changed out of band with the SAME generation, length and mtime: the content hash refuses it.
        val ticket2 = TeacherResearchPublication.observe(prefs, report)
        val mtimeB = report.lastModified()
        report.writeText(report.readText().replace("BBBBBB", "CCCCCC")); report.setLastModified(mtimeB)
        assertEquals(NativeBridge.TeacherResearchRun.NEWER_REPORT, b.runTeacherResearchRebuild(date, ticket2))
        assertEquals("CCCCCC", JSONObject(report.readText()).getString("by"))
    }

    // ------------------------------------------------------------------ status / error ownership

    private fun scheduleCaptured(b: NativeBridge): AtomicReference<(suspend () -> Unit)?> {
        val pending = AtomicReference<(suspend () -> Unit)?>()
        b.teacherResearchLaunch = { body -> pending.set(body) }
        NativeBridge::class.java.getDeclaredMethod("scheduleTeacherResearchRebuild", String::class.java)
            .apply { isAccessible = true }.invoke(b, date)
        return pending
    }
    private fun resetBridgeStatics() {
        NativeBridge::class.java.getDeclaredField("teacherResearchLastRebuildKey").apply { isAccessible = true }.set(null, "")
        (NativeBridge::class.java.getDeclaredField("teacherResearchRebuildInFlight").apply { isAccessible = true }
            .get(null) as java.util.concurrent.atomic.AtomicBoolean).set(false)
    }

    @Test fun aLateRebuildCannotRollBackStatusOrErrorAfterTheEveningPublishes() {
        prefs.edit().putString(TeacherResearchPublication.K_STATUS, "FAILED").putString(TeacherResearchPublication.K_ERROR, "OLD_ERROR").commit()
        // (a) deferred at worker start
        resetBridgeStatics()
        val b = bridge("bridge-older")
        var pending = scheduleCaptured(b)
        assertEquals("REBUILDING", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        evening("evening-1")
        b.teacherResearchStartAllowed = { false }
        runBlocking { pending.get()!!.invoke() }
        assertEveningIsPublishedConsistently("evening-1")
        assertTrue(pubLog.any { it.contains("action=restore reason=NOT_OWNER") })
        // (b) Python ran, publication refused as NEWER_REPORT
        resetBridgeStatics(); b.teacherResearchStartAllowed = { true }
        prefs.edit().putString(TeacherResearchPublication.K_STATUS, "FAILED").putString(TeacherResearchPublication.K_ERROR, "OLD_ERROR").commit()
        pending = scheduleCaptured(b)
        evening("evening-2")
        runBlocking { pending.get()!!.invoke() }
        assertEveningIsPublishedConsistently("evening-2")
        // (c) rebuild fails (no inputs) after the evening published: no FAILED over READY
        resetBridgeStatics()
        pending = scheduleCaptured(b)
        evening("evening-3")
        File(MarketMLService.evaluationOutcomesPath(c, date)).delete()
        runBlocking { pending.get()!!.invoke() }
        assertEveningIsPublishedConsistently("evening-3")
        assertTrue(pubLog.any { it.contains("action=fail reason=NOT_OWNER") })
        // (d) a lifecycle status write (PENDING) during the attempt is not rolled back either
        writeInputs(); resetBridgeStatics(); b.teacherResearchStartAllowed = { true }
        pending = scheduleCaptured(b)
        b.teacherResearchStartAllowed = { false }                            // the worker is deferred at its start
        TeacherResearchPublication.setStatus(prefs, "PENDING", null)
        runBlocking { pending.get()!!.invoke() }
        assertEquals("PENDING", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        // (e) with nothing else written, a deferral still hands the prior status back (R2 behaviour kept)
        resetBridgeStatics()
        prefs.edit().putString(TeacherResearchPublication.K_STATUS, "FAILED").putString(TeacherResearchPublication.K_ERROR, "OLD_ERROR").commit()
        b.teacherResearchStartAllowed = { true }
        pending = scheduleCaptured(b)
        b.teacherResearchStartAllowed = { false }
        runBlocking { pending.get()!!.invoke() }
        assertEquals("FAILED", prefs.getString(TeacherResearchPublication.K_STATUS, null))
        assertEquals("OLD_ERROR", prefs.getString(TeacherResearchPublication.K_ERROR, null))
    }

    // ------------------------------------------------------------------ source and manifest contracts

    private fun src(name: String) = File("src/main/java/com/marketradar/app/$name").readText()

    @Test fun everyWriterGoesThroughTheSharedOperationAndThereIsOneProcess() {
        val keys = Regex("""\.(putString|remove)\("teacher_research_report(_status|_error|_date)?"""")
        File("src/main/java/com/marketradar/app").walkTopDown().filter { it.isFile && it.name.endsWith(".kt") }.forEach { f ->
            if (f.name != "TeacherResearchPublication.kt") assertFalse("${f.name} writes teacher-report keys directly", keys.containsMatchIn(f.readText()))
        }
        val ml = src("MarketMLService.kt")
        val build = ml.substring(ml.indexOf("private fun buildTeacherResearchReport("), ml.indexOf("private fun maybeAggregateWeek("))
        assertTrue(build.contains("TeacherResearchPublication.publish(prefs, File(outputPath), sessionDate, report,"))
        assertTrue(build.contains("TeacherResearchPublication.Source.EVENING"))
        assertFalse(build.contains("writeText("))
        val nb = src("NativeBridge.kt")
        assertTrue(nb.contains("TeacherResearchPublication.Source.REBUILD"))
        assertFalse(nb.contains("teacherResearchPublishLock"))
        assertFalse(nb.contains("outFile.writeText"))
        val manifest = File("src/main/AndroidManifest.xml").readText()
        assertFalse("no second process: every writer shares one lock and one prefs instance", manifest.contains("android:process"))
    }
}
