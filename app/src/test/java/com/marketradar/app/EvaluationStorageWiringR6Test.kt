package com.marketradar.app

import android.app.Application
import android.content.Context
import org.json.JSONArray
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.util.zip.GZIPOutputStream

/**
 * R6 G6 caller paths on the Android side: the real NativeBridge cold-history reader, the
 * Context-level writer pin, the duty gate, and a source contract that every day_evaluation
 * consumer in the consumer map runs under the right pin. SYNTHETIC.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class EvaluationStorageWiringR6Test {
    private lateinit var c: Context
    private val date = "2026-11-10"

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        EvaluationStorageMigrator.dir(c).deleteRecursively(); EvaluationStorageMigrator.journalDir(c).deleteRecursively()
        EvaluationStorageMigrator.dir(c).mkdirs()
    }
    @After fun tearDown() { EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest() }

    private fun rows(n: Int) = JSONArray().also { a -> (1..n).forEach { a.put(org.json.JSONObject().put("id", it).put("is_labelable", true)) } }.toString().toByteArray()

    @Test fun nativeBridgeLoadsColdGzHistoryUnderAReadPinAndPrefersPlain() {
        val plain = File(MarketMLService.evaluationSnapshotsPath(c, date))
        val gz = File(plain.path + ".gz")
        GZIPOutputStream(gz.outputStream()).use { it.write(rows(7)) }
        val bridge = NativeBridge(c)
        val m = NativeBridge::class.java.getDeclaredMethod("loadLocalSavedSnapshots", String::class.java, Int::class.javaPrimitiveType)
            .apply { isAccessible = true }
        assertEquals(7, (m.invoke(bridge, date, 200) as JSONArray).length())
        assertEquals(3, (m.invoke(bridge, date, 3) as JSONArray).length())
        plain.writeBytes(rows(2)) // newer plain beside old gz: plain wins
        assertEquals(2, (m.invoke(bridge, date, 200) as JSONArray).length())
        assertEquals(0, EvaluationStore.pins(date))
    }

    @Test fun contextWriterPinRestoresGzOnlyHistoryBeforeCallerGates() {
        val plain = File(MarketMLService.evaluationOutcomesPath(c, date))
        GZIPOutputStream(File(plain.path + ".gz").outputStream()).use { it.write(rows(5)) }
        assertFalse(plain.exists())
        val seen = EvaluationStorageMigrator.withWrite(c, date) { plain.exists() to JSONArray(plain.readText()).length() }
        assertEquals(true to 5, seen)
        assertFalse(File(plain.path + ".gz").exists())
        assertEquals(0, EvaluationStore.pins(date))
        // Non-date keys bypass the store entirely (never map to a migratable file).
        assertEquals(1, EvaluationStorageMigrator.withWrite(c, "not-a-date") { 1 })
    }

    @Test fun realPathHelpersMigrateRestoreAndKeepTheCompletionMarker() {
        val snap = File(MarketMLService.evaluationSnapshotsPath(c, date))
        val chain = File(MarketMLService.evaluationChainPath(c, date))
        val outs = File(MarketMLService.evaluationOutcomesPath(c, date))
        val marker = File(MarketMLService.evaluationPrepareCompletePath(c, date))
        val teacher = File(MarketMLService.evaluationResearchReportPath(c, date))
        val old = System.currentTimeMillis() - 72L * 3600_000L
        listOf(snap to 11, chain to 4, outs to 6).forEach { (f, n) -> f.writeBytes(rows(n)); f.setLastModified(old) }
        marker.writeText("{\"snapshot_count\":11}"); teacher.writeText("{\"ok\":true}"); teacher.setLastModified(old)
        var guard = 0
        while (guard++ < 50) {
            val r = EvaluationStore.Migrator.runOnce(EvaluationStorageMigrator.dir(c), EvaluationStorageMigrator.journalDir(c), "2026-11-29", { false },
                wallClockMs = { System.currentTimeMillis() }, cfg = EvaluationStore.Config(sliceBytes = 64 * 1024, lowDiskReserveBytes = 0))
            if (r.outcome == "IDLE") break
        }
        listOf(snap, chain, outs).forEach { assertFalse(it.exists()); assertTrue(File(it.path + ".gz").isFile) }
        assertTrue("marker never migrated", marker.isFile); assertTrue("teacher never migrated", teacher.isFile)
        assertFalse(File(teacher.path + ".gz").exists())
        // ensureEvaluationInputFiles gate shape, inside the Context writer pin:
        val ok = EvaluationStorageMigrator.withWrite(c, date) {
            snap.exists() && marker.exists() && snap.length() > 0L && chain.exists() && chain.length() > 0L && outs.exists()
        }
        assertTrue(ok)
        assertEquals(11, JSONArray(snap.readText()).length()); assertEquals(6, JSONArray(outs.readText()).length())
        listOf(snap, chain, outs).forEach { assertFalse(File(it.path + ".gz").exists()) }
    }

    @Test fun r7NoDaytimeOrRecoveryPassMigrationTrigger() {
        // R7 scheduled migration ONLY into the IST night window. 1 Dec 2026: REVERSED by the owner's
        // instruction that cleanup must progress during ordinary daytime use without overnight running.
        // The night route is unchanged; a second, bounded daytime route is added. What R7 protected is kept
        // and asserted here: the recovery pass never drives the migrator itself, activation never overlaps
        // a pass (the daytime slice runs only after the pass has released its guard), and the two routes
        // never compress at the same time.
        val cr = src("CloudRecovery.kt")
        assertFalse(cr.contains("requestEvaluationMigration"))
        assertFalse(cr.contains("maybeMigrate"))
        assertFalse(cr.contains("Migrator.runOnce"))
        val w = src("EvaluationStorageMigrator.kt")
        assertFalse(w.contains("maybeMigrate")); assertFalse(w.contains("runOnce"))
        val srcDir = listOf(File("src/main/java/com/marketradar/app"), File("app/src/main/java/com/marketradar/app")).first { d -> d.exists() }
        val callers = srcDir.listFiles()!!.filter { f -> f.name.endsWith(".kt") && f.readText().contains("Migrator.runOnce(") }.map { f -> f.name }.sorted()
        assertEquals(listOf("DaytimeMaintenance.kt", "EvaluationNight.kt"), callers)
        val runPass = cr.substringAfter("@Synchronized fun runPass(").substringBefore("private const val BUDGET_END")
        assertTrue("the daytime slice runs only after the pass released the inventory guard",
            runPass.indexOf("guard.unlock()") in 0 until runPass.indexOf("DaytimeMaintenance.afterPass(c, coldTrimEntries)"))
        val dm = src("DaytimeMaintenance.kt")
        assertTrue(dm.contains("if (migrationLock.tryLock()) try {"))
        assertTrue(src("EvaluationNightScheduler.kt").contains("DaytimeMaintenance.migrationLock.lock()"))
        assertTrue(src("MarketRadarApp.kt").contains("EvaluationNightScheduler.ensureScheduled(this, \"process_start\")"))
        assertTrue(body(src("MarketMLService.kt"), "private suspend fun runDayEvaluation(").contains("EvaluationNightScheduler.noteEvaluationWrite(this@MarketMLService, sessionDate)"))
    }

    private fun src(name: String) = listOf(File("src/main/java/com/marketradar/app/$name"),
        File("app/src/main/java/com/marketradar/app/$name")).first { it.exists() }.readText()
    private fun body(text: String, signature: String): String {
        val i = text.indexOf(signature); assertTrue("missing $signature", i >= 0)
        return text.substring(i, minOf(text.length, i + 900))
    }

    @Test fun everyConsumerInTheMapRunsUnderTheRightPin() {
        val ml = src("MarketMLService.kt")
        assertTrue(body(ml, "private suspend fun runDayEvaluation(").contains("EvaluationStorageMigrator.withWrite(this@MarketMLService, sessionDate)"))
        assertTrue(body(ml, "private suspend fun runDayEvaluation(").contains("runDayEvaluationPinned(sessionDate, forceAnyway)"))
        assertTrue(body(ml, "private suspend fun maybeRunPerformanceMetricsStage(").contains("maybeRunPerformanceMetricsStagePinned(sessionDate)"))
        assertTrue(body(ml, "private suspend fun maybeRunPerformanceMetricsStage(").contains("EvaluationStorageMigrator.withWrite"))
        // ensureEvaluationInputFiles and buildTeacherResearchReport are only reachable from the pinned body.
        val pinned = ml.substring(ml.indexOf("private suspend fun runDayEvaluationPinned("))
        assertTrue(pinned.contains("ensureEvaluationInputFiles("))
        assertEquals(1, Regex("ensureEvaluationInputFiles\\(").findAll(ml).count() - 1) // definition + one call
        assertFalse(ml.contains("EvaluationJsonFile"))
        val nb = src("NativeBridge.kt")
        // b553 R2: the writer pin covers only the bounded input copy; Python and publication run outside it.
        assertTrue(body(nb, "internal fun runTeacherResearchRebuild(").contains("EvaluationStorageMigrator.withWrite(context, targetDate) { copyTeacherResearchInputsPinned(targetDate) }"))
        assertTrue(body(nb, "private fun loadLocalSavedSnapshots(").contains("EvaluationStorageMigrator.withRead(context, date)"))
        assertTrue(body(nb, "private fun loadLocalSavedSnapshots(").contains("EvaluationStore.openAuthoritativeReader(file)"))
        assertTrue(body(nb, "private fun teacherResearchRebuildKey(").contains("EvaluationStore.authoritative(snapshotsFile)"))
        assertFalse(nb.contains("EvaluationJsonFile"))
        // Exact-file stream readers (no logical resolution).
        listOf(ml, nb).forEach { t -> assertTrue(body(t, "private fun streamJsonArrayFile(").contains("file.bufferedReader().use")) }
        val cr = src("CloudRecovery.kt")
        assertTrue(body(cr, "@Synchronized fun runPass(").contains("EvaluationStore.inventoryGuard.readLock()"))
        val store = src("EvaluationStore.kt")
        assertTrue(store.contains("StandardCopyOption.ATOMIC_MOVE)"))
        assertFalse("no copy fallback", store.contains("copyTo("))
        assertTrue(EvaluationStore.TMP_SUFFIX.endsWith(".tmp") && EvaluationStore.RESTORE_SUFFIX.endsWith(".tmp"))
        assertFalse(CloudDataPolicy.portablePath("day_evaluation/snapshots_$date.json" + EvaluationStore.TMP_SUFFIX))
        assertFalse(CloudDataPolicy.portablePath("day_evaluation/snapshots_$date.json" + EvaluationStore.RESTORE_SUFFIX))
        assertTrue(CloudDataPolicy.portablePath("day_evaluation/snapshots_$date.json.gz"))
    }
}
