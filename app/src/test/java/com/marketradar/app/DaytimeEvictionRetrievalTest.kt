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
import java.io.IOException
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * 1 Dec 2026, end to end with the REAL CloudRecovery.runPass, DaytimeMaintenance, EvaluationStore
 * migrator and ColdHistory store against an in-memory owner/device/revision server:
 *
 *   during market hours on a weekday, on battery, with nobody charging the phone overnight,
 *   old evaluation history is compressed, checkpointed, proved remote and evicted in bounded slices,
 *
 * and then every normal read path gets the exact original bytes back, a writer to an evicted date
 * never loses history, and an outage / corrupt object / missing object is an explicit error, never
 * empty history. Working data (positions, Paper state, pending captures, today's session) is never
 * touched.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class DaytimeEvictionRetrievalTest {
    private lateinit var c: Context
    private val zone: ZoneId = ZoneId.of("Asia/Kolkata")
    // Anchored to the real clock: the migrator stamps a fresh .gz with the filesystem's real mtime, and the
    // eviction gate's "unchanged for 48 h" is judged against this clock, so the two must agree.
    private val wall = AtomicLong(System.currentTimeMillis())
    private val mono = AtomicLong(50_000_000L)
    private lateinit var cloud: Cloud
    private val todayDate: LocalDate = Instant.ofEpochMilli(wall.get()).atZone(zone).toLocalDate()
    private val today = todayDate.toString()
    private val oldDates = listOf(21L, 19L, 18L).map { todayDate.minusDays(it).toString() }
    private val originals = HashMap<String, ByteArray>()

    inner class Cloud : CloudRecovery.Remote {
        val objects = ConcurrentHashMap<String, ByteArray>()
        @Volatile var revision = 0L; @Volatile var manifest: String? = null; @Volatile var device: String? = null
        @Volatile var down = false
        val gets = AtomicInteger()
        override var renewLease: (() -> Unit)? = null
        override fun uid() = "owner-test"
        private fun row() = JSONObject().put("revision", revision).put("manifest_sha256", manifest ?: JSONObject.NULL)
            .put("device_id", device ?: JSONObject.NULL).put("committed_at", Instant.ofEpochMilli(wall.get()).toString())
        override fun head(): JSONObject? = if (manifest == null && revision == 0L) null else row()
        @Synchronized override fun rpc(name: String, body: JSONObject): JSONObject {
            if (body.getLong("p_expected") != revision) error("CLOUD_REVISION_CONFLICT")
            if (name == "mr_cloud_commit") { manifest = body.getString("p_manifest"); revision++ }
            device = body.getString("p_device")
            return row().put("lease_until", Instant.ofEpochMilli(wall.get() + 120_000).toString())
                .put("server_now", Instant.ofEpochMilli(wall.get()).toString())
                .put("_lease_deadline_elapsed", mono.get() + 115_000)
        }
        override fun put(hash: String, bytes: ByteArray) { if (down) throw IOException("offline"); objects.putIfAbsent(hash, bytes) }
        override fun get(hash: String): ByteArray {
            if (down) throw IOException("offline")
            gets.incrementAndGet()
            return objects[hash] ?: error("CLOUD_HTTP_404")
        }
    }

    private fun f(rel: String) = File(c.filesDir, rel)
    private fun seed(rel: String, bytes: ByteArray, ageHours: Long = 96) = f(rel).apply {
        parentFile!!.mkdirs(); writeBytes(bytes); setLastModified(wall.get() - ageHours * 3_600_000L)
        originals["files/$rel"] = bytes
    }
    private fun json(seed: Int, rows: Int) = ("[" + (0 until rows).joinToString(",") {
        "{\"id\":$it,\"s\":$seed,\"p\":\"${"q".repeat(40)}$it\"}" } + "]").toByteArray()

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        cloud = Cloud()
        CloudRecovery.remoteFactory = { cloud }
        CloudRecovery.signedIn = { true }
        CloudRecovery.elapsed = { mono.get() }
        CloudRecovery.wallClock = { wall.get() }
        CloudRecovery.background = { false }
        CloudRecovery.legacySideEffects = false
        CloudRecovery.fileObservers = false
        CloudRecovery.resetProcessForTest()
        MaintenancePriority.resetForTest()
        MaintenancePriority.wallClock = { wall.get() }; MaintenancePriority.monoClock = { mono.get() }
        // On battery (60 %), on mobile data: the conservative daytime settings.
        MaintenanceWindow.conditionsReader = { MaintenanceWindow.Conditions(false, false, 60, charging = false, metered = true) }
        DaytimeMaintenance.wall = { wall.get() }; DaytimeMaintenance.elapsed = { mono.get() }
        ColdHistory.wall = { wall.get() }
        ColdHistory.budgets = ColdHistoryStore.Budgets(evaluation = 0L, cache = 0L) // every managed byte is over target
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        CloudArchive.install(c.filesDir, c.noBackupFilesDir)
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.noBackupFilesDir.listFiles()?.forEach { it.deleteRecursively() }
        listOf("cloud_vault_v1", DaytimeMaintenance.PREFS, "cold_history_status").forEach {
            c.getSharedPreferences(it, Context.MODE_PRIVATE).edit().clear().commit() }

        // Old evaluation history, plain (as written by the evaluator) - compressed by the DAYTIME route.
        for ((i, d) in oldDates.withIndex()) for (fam in listOf("snapshots", "outcomes", "chain_filtered_v3"))
            seed("day_evaluation/${fam}_$d.json", json(i * 10 + fam.length, 400))
        for ((i, d) in oldDates.withIndex()) seed("day_evaluation/teacher_research_$d.json", json(100 + i, 50))
        for ((i, d) in oldDates.withIndex()) seed("evaluation_local_cache/brain_snapshots_$d.jsonl",
            (0 until 30).joinToString("\n", postfix = "\n") { "{\"id\":\"$d-$it\",\"v\":${i * 1000 + it}}" }.toByteArray())
        // Working data that must never be touched.
        seed("single_leg_v1/positions.json", """{"open":[{"id":"paper-1","qty":30,"exit_plan":"t+2"}]}""".toByteArray(), 1)
        seed("evaluation_local_cache/brain_snapshots_$today.jsonl", "{\"id\":\"live-1\"}\n".toByteArray(), 0)
        seed("${BnfRawCapture.DIRECTORY}/1_00000000-0000-0000-0000-000000000001.json", "{\"pending\":true}".toByteArray(), 0)
        c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit().putString("open_trades", "[{\"id\":\"paper-1\"}]").commit()
        assertTrue(CloudRecovery.saveWeb(c, """{"mr_ui":"{\"tab\":\"strategies\"}"}"""))
    }

    @After fun tearDown() {
        CloudRecovery.resetInventoryHooksForTest()
        CloudRecovery.legacySideEffects = true; CloudRecovery.fileObservers = true
        CloudRecovery.resetProcessForTest()
        MaintenancePriority.resetForTest(); MaintenanceWindow.resetForTest()
        DaytimeMaintenance.resetForTest(); ColdHistory.resetForTest()
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        CloudArchive.install(null); CloudArchive.resetForTest()
    }

    /** One 12-minute step: the metered-on-battery slice spacing. */
    private fun tick(seconds: Long = 720) {
        wall.addAndGet(seconds * 1000); mono.addAndGet(seconds * 1000)
        CloudRecovery.deliverMutation("files/test") // production FileObserver: writers keep writing during the day
        CloudRecovery.runPass(c, "scheduled")
    }

    /** A fresh .gz is not evictable until unchanged for 48 h, so convergence takes simulated days. */
    private fun drainUntilEvicted(maxTicks: Int = 420): Int {
        repeat(maxTicks) { i ->
            tick()
            if (oldDates.all { d -> !f("evaluation_local_cache/brain_snapshots_$d.jsonl").exists() &&
                    listOf("snapshots", "outcomes", "chain_filtered_v3").all { !f("day_evaluation/${it}_$d.json").exists() &&
                        !f("day_evaluation/${it}_$d.json.gz").exists() } &&
                    !f("day_evaluation/teacher_research_$d.json").exists() }) return i + 1
        }
        fail("not evicted within $maxTicks ticks: " + c.filesDir.walkTopDown().filter { it.isFile }.map { it.relativeTo(c.filesDir).path }.toList())
        error("unreachable")
    }

    private fun assertWorkingDataUntouched() {
        assertArrayEquals(originals.getValue("files/single_leg_v1/positions.json"), f("single_leg_v1/positions.json").readBytes())
        assertTrue(f("${BnfRawCapture.DIRECTORY}/1_00000000-0000-0000-0000-000000000001.json").exists())
        assertTrue(f("evaluation_local_cache/brain_snapshots_$today.jsonl").exists())
        assertEquals("[{\"id\":\"paper-1\"}]", c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).getString("open_trades", null))
    }

    @Test fun cachedAfterPassDoesNoCleanupAndActiveUseStillRuns() {
        val migrations = AtomicInteger()
        val evictions = AtomicInteger()
        DaytimeMaintenance.leaseValid = { true }
        DaytimeMaintenance.migrate = { _, _ ->
            migrations.incrementAndGet()
            EvaluationStore.Report("IDLE")
        }
        DaytimeMaintenance.evict = { _, _, _, _ ->
            evictions.incrementAndGet()
            error("verification fixture")
        }
        CloudRecovery.background = { true }
        val cached = DaytimeMaintenance.afterPass(c, JSONObject())
        assertFalse(cached.ran)
        assertEquals("CACHED_PROCESS", cached.blockedBy)
        assertEquals(0, migrations.get())
        assertEquals(0, evictions.get())
        assertEquals(0L, c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE)
            .getLong("last_slice_wall", 0L))

        CloudRecovery.background = { false }
        val active = DaytimeMaintenance.afterPass(c, JSONObject())
        assertTrue(active.ran)
        assertEquals(1, migrations.get())
        assertEquals(1, evictions.get())
    }

    @Test fun cleanupYieldsWhenTheProcessBecomesCached() {
        val migrations = AtomicInteger()
        val evictions = AtomicInteger()
        DaytimeMaintenance.leaseValid = { true }
        DaytimeMaintenance.migrate = { _, pause ->
            migrations.incrementAndGet()
            CloudRecovery.background = { true }
            assertEquals("CACHED_PROCESS", pause())
            EvaluationStore.Report("PROGRESS")
        }
        DaytimeMaintenance.evict = { _, _, _, _ ->
            evictions.incrementAndGet()
            error("cached eviction must be deferred")
        }
        val slice = DaytimeMaintenance.afterPass(c, JSONObject())
        assertTrue(slice.ran)
        assertEquals(1, migrations.get())
        assertEquals(0, evictions.get())
        assertEquals("YIELD", slice.coldSkip)
    }

    @Test fun oldHistoryConvergesOnBatteryWithoutOvernightChargingAndEveryEntryPointReadsItBack() {
        val ticks = drainUntilEvicted()
        val status = c.getSharedPreferences("cold_history_status", Context.MODE_PRIVATE)
        println("R3_MEASURE scenario=daytime_drain ticks=$ticks simulated_hours=${ticks * 12 / 60} freed=${status.getLong("total_freed_bytes", 0)} " +
            "metered_verified=${c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE).getLong("metered_verified_bytes", 0)}")
        assertWorkingDataUntouched()
        assertTrue(CloudRecovery.canMonitor())

        // (1) Review/evaluation reader: readBrainSnapshots hydrates the evicted file and returns every row.
        val d0 = oldDates[0]
        val rows = EvaluationLocalCache.readBrainSnapshots(c, d0)
        assertEquals(30, rows.length())
        assertArrayEquals(originals.getValue("files/evaluation_local_cache/brain_snapshots_$d0.jsonl"),
            f("evaluation_local_cache/brain_snapshots_$d0.jsonl").readBytes())
        // (2) Streaming reader on another evicted date.
        val d1 = oldDates[1]
        var streamed = 0
        EvaluationLocalCache.forEachBrainSnapshot(c, d1) { streamed++ }
        assertEquals(30, streamed)
        // (3) A WRITER to an evicted date hydrates first, so appending never replaces history.
        val d2 = oldDates[2]
        assertTrue(EvaluationLocalCache.appendBrainSnapshot(c, d2, JSONObject().put("id", "$d2-late").put("v", 9)))
        val after = EvaluationLocalCache.readBrainSnapshots(c, d2)
        assertEquals(31, after.length())
        assertEquals("$d2-0", after.getJSONObject(0).getString("id"))
        // (4) Evaluation/export read pin: the evicted gz generation comes back byte-exact.
        EvaluationStorageMigrator.withRead(c, d0) {
            for (fam in listOf("snapshots", "outcomes", "chain_filtered_v3")) {
                val back = EvaluationStore.openAuthoritativeReader(f("day_evaluation/${fam}_$d0.json"))!!.use { it.readText() }
                assertEquals(String(originals.getValue("files/day_evaluation/${fam}_$d0.json")), back)
            }
        }
        // (5) Evaluation rerun write pin: history is restored to plain before the writer runs.
        EvaluationStorageMigrator.withWrite(c, d1) {
            assertArrayEquals(originals.getValue("files/day_evaluation/outcomes_$d1.json"), f("day_evaluation/outcomes_$d1.json").readBytes())
        }
        // (6) Teacher-research report, the exact call NativeBridge.getMLTeacherResearchReport makes.
        ColdHistory.ensureFile(c, "files/day_evaluation/teacher_research_$d2.json")
        assertArrayEquals(originals.getValue("files/day_evaluation/teacher_research_$d2.json"), f("day_evaluation/teacher_research_$d2.json").readBytes())
        assertWorkingDataUntouched()
    }

    @Test fun anOutageACorruptObjectOrAMissingObjectIsAnExplicitErrorNeverEmptyHistory() {
        drainUntilEvicted()
        val d = oldDates[0]
        val path = "evaluation_local_cache/brain_snapshots_$d.jsonl"
        fun refused(): String = try { EvaluationLocalCache.readBrainSnapshots(c, d); "RETURNED_ROWS" }
            catch (e: IOException) { e.message ?: "IOException" }

        cloud.down = true
        assertEquals("EVAL_STORAGE_HISTORY_UNAVAILABLE", refused())
        assertFalse("no empty or partial file stands in for history", f(path).exists())
        cloud.down = false

        // Corrupt every object that belongs to this file's chunks.
        val index = JSONObject(File(c.noBackupFilesDir, ColdHistoryStore.INDEX).readText()).getJSONObject("entries")
        val chunks = index.getJSONObject("files/$path").getJSONArray("chunks")
        val saved = HashMap<String, ByteArray>()
        for (i in 0 until chunks.length()) { val h = chunks.getJSONObject(i).getString("hash")
            saved[h] = cloud.objects.getValue(h); cloud.objects[h] = "tampered".toByteArray() }
        assertEquals("EVAL_STORAGE_HISTORY_UNAVAILABLE", refused())
        assertFalse(f(path).exists())
        assertFalse(f(path).parentFile!!.listFiles()!!.any { it.name.endsWith(".cold.tmp") })

        saved.keys.forEach { cloud.objects.remove(it) } // missing objects
        assertEquals("EVAL_STORAGE_HISTORY_UNAVAILABLE", refused())
        assertFalse(f(path).exists())

        saved.forEach { (h, b) -> cloud.objects[h] = b } // the cloud copy is restored: the reference was never lost
        assertEquals(30, EvaluationLocalCache.readBrainSnapshots(c, d).length())
        assertWorkingDataUntouched()
    }

    @Test fun meteredBatteryDownloadIsCappedPerDayAndASliceNeverRunsInsideTheStartAllowance() {
        // Within the 150 s before a poll nothing starts at all.
        MaintenancePriority.setNextPoll(wall.get() + 30_000 + 100_000)
        repeat(4) { tick(seconds = 30) } // 100, 70, 40 and 10 s before the poll: none has 150 s of headroom
        assertEquals(0L, c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE).getLong("last_slice_wall", 0L))
        MaintenancePriority.setNextPoll(null)
        // With a tiny daily cap the verification download stops at the cap, whatever the backlog.
        val k = MaintenanceWindow.Conditions(false, false, 60, charging = false, metered = true)
        val p = c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE)
        p.edit().putString("metered_day", NightWindow.todayIst(wall.get()))
            .putLong("metered_verified_bytes", MaintenanceWindow.METERED_VERIFY_BYTES_PER_DAY).commit()
        assertEquals(0L, DaytimeMaintenance.verifyBudget(c, k, wall.get()))
        // The next IST day starts a fresh budget; a charger or Wi-Fi is not metered-capped.
        assertEquals(MaintenanceWindow.SLICE_VERIFY_BYTES, DaytimeMaintenance.verifyBudget(c, k, wall.get() + 24 * 3_600_000L))
        assertEquals(MaintenanceWindow.SLICE_VERIFY_BYTES, DaytimeMaintenance.verifyBudget(c, k.copy(charging = true), wall.get()))
        assertEquals(MaintenanceWindow.SLICE_VERIFY_BYTES, DaytimeMaintenance.verifyBudget(c, k.copy(metered = false), wall.get()))
    }

    @Test fun lowBatteryThermalAndRestoreBlockSlicesButMarketHoursDoNot() {
        val base = MaintenanceWindow.Conditions(false, false, 60, charging = false, metered = false)
        assertNull("market hours are not a block any more", MaintenanceWindow.blockedReason(base))
        assertEquals("LOW_BATTERY", MaintenanceWindow.blockedReason(base.copy(batteryPct = 19)))
        assertNull(MaintenanceWindow.blockedReason(base.copy(batteryPct = 19, charging = true)))
        assertEquals("THERMAL", MaintenanceWindow.blockedReason(base.copy(thermal = true)))
        assertEquals("RESTORE_PENDING", MaintenanceWindow.blockedReason(base.copy(restorePending = true)))
        assertEquals(MaintenanceWindow.METERED_INTERVAL_MS, MaintenanceWindow.intervalMs(base.copy(metered = true)))
        assertEquals(MaintenanceWindow.UNMETERED_INTERVAL_MS, MaintenanceWindow.intervalMs(base.copy(metered = true, charging = true)))
        // And a blocked window really blocks the driver.
        MaintenanceWindow.conditionsReader = { base.copy(batteryPct = 10) }
        assertEquals("LOW_BATTERY", DaytimeMaintenance.afterPass(c, JSONObject()).blockedBy)
    }

    @Test fun aSliceThatEvictsNothingNamesWhyInsteadOfReportingBareNone() {
        // b549: the 2 Dec phone log showed cold=none on every daytime slice and could not say whether the
        // checkpoint was missing, the budget empty, the slice yielding or the trim declining.
        val base = MaintenanceWindow.Conditions(false, false, 60, charging = true, metered = false)
        MaintenanceWindow.conditionsReader = { base }
        DaytimeMaintenance.leaseValid = { true }
        wall.addAndGet(3_600_000L)
        val noManifest = DaytimeMaintenance.afterPass(c, null)
        assertTrue(noManifest.diagnostic(), noManifest.ran)
        assertEquals("NO_CONFIRMED_MANIFEST", noManifest.coldSkip)
        assertTrue(noManifest.diagnostic(), noManifest.diagnostic().endsWith("cold=none:NO_CONFIRMED_MANIFEST"))

        wall.addAndGet(3_600_000L)
        DaytimeMaintenance.evict = { _, _, _, _ -> ColdHistory.Attempt(null, "INVENTORY_GUARD_BUSY") }
        val declined = DaytimeMaintenance.afterPass(c, JSONObject())
        assertEquals("INVENTORY_GUARD_BUSY", declined.coldSkip)

        wall.addAndGet(3_600_000L)
        DaytimeMaintenance.evict = { _, _, _, _ -> ColdHistory.Attempt(null, "") }
        assertEquals("TRIM_NULL", DaytimeMaintenance.afterPass(c, JSONObject()).coldSkip)

        wall.addAndGet(3_600_000L)
        DaytimeMaintenance.evict = { _, _, _, _ -> throw IOException("boom") }
        val failed = DaytimeMaintenance.afterPass(c, JSONObject())
        assertEquals("ERROR_IOException", failed.coldSkip)
        assertFalse("the diagnostic carries a class name, never the message", failed.diagnostic().contains("boom"))
    }

    @Test fun theNightRouteAndTheDaytimeRouteNeverCompressAtTheSameTime() {
        DaytimeMaintenance.leaseValid = { true }
        DaytimeMaintenance.migrationLock.lock() // the night worker is mid-session
        val seen = java.util.concurrent.atomic.AtomicReference<String>()
        try {
            val t = Thread { seen.set(DaytimeMaintenance.afterPass(c, null).migrationOutcome) }
            t.start(); t.join(10_000)
        } finally { DaytimeMaintenance.migrationLock.unlock() }
        assertEquals("SKIPPED_NIGHT_ROUTE_RUNNING", seen.get())
    }
}
