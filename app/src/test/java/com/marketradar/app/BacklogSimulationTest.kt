package com.marketradar.app

import android.app.Application
import android.content.Context
import org.json.JSONObject
import org.junit.After
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/**
 * SEPARATELY INVOKED realistic backlog simulation (1 Dec 2026). Skipped unless MR_BACKLOG_SIM=1.
 *
 * The SAME file runs against the baseline commit (control) and the corrected source, on identical inputs,
 * so the comparison is measured rather than modelled. It touches only seams that exist in both versions;
 * anything newer is reached by reflection.
 *
 * Inventory: the phone's 30 Nov portable layout, file count 1:1 (12,496 portable files: 11,260 premium
 * capture rows, 591 day_evaluation, 115 evaluation_local_cache, 30 metrics, ...). Large evaluation files are
 * scaled to [SCALE] of their phone size so the control's whole-inventory hashing fits a host run; per-byte
 * costs scale linearly and the per-file costs are exact. Shared prefs carry a 4 MiB JSON value (phone: 14.46 MB).
 *
 * Day: 09:15-15:30 IST in 30 s ticks with writers every tick (premium rows, position status, a brain
 * snapshot append and a prefs change at each 5-min poll), polls every 5 min, and a process restart every
 * 40 min (the phone was killed every 17-80 min). Then two quiet evening hours.
 *
 * Writes SIM_RESULT lines and, when MR_BACKLOG_SIM_OUT is set, a JSON summary to that path.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BacklogSimulationTest {
    companion object { const val SCALE = 0.1 }
    private lateinit var c: Context
    private val zone = ZoneId.of("Asia/Kolkata")
    private val day = LocalDate.of(2026, 12, 2)
    private val wall = AtomicLong(day.atTime(9, 14, 30).atZone(zone).toInstant().toEpochMilli())
    private val mono = AtomicLong(100_000_000L)
    private lateinit var cloud: DiskCloud
    private lateinit var objectsDir: File

    inner class DiskCloud : CloudRecovery.Remote {
        @Volatile var revision = 0L; @Volatile var manifest: String? = null; @Volatile var device: String? = null
        val commits = AtomicInteger(); val claims = AtomicInteger(); val puts = AtomicLong(); val putBytes = AtomicLong()
        val getBytes = AtomicLong()
        override var renewLease: (() -> Unit)? = null
        override fun uid() = "owner-sim"
        private fun row() = JSONObject().put("revision", revision).put("manifest_sha256", manifest ?: JSONObject.NULL)
            .put("device_id", device ?: JSONObject.NULL).put("committed_at", Instant.ofEpochMilli(wall.get()).toString())
        override fun head(): JSONObject? = if (manifest == null && revision == 0L) null else row()
        @Synchronized override fun rpc(name: String, body: JSONObject): JSONObject {
            if (body.getLong("p_expected") != revision) error("CLOUD_REVISION_CONFLICT")
            if (name == "mr_cloud_commit") { manifest = body.getString("p_manifest"); revision++; commits.incrementAndGet() } else claims.incrementAndGet()
            device = body.getString("p_device")
            return row().put("lease_until", Instant.ofEpochMilli(wall.get() + 120_000).toString())
                .put("server_now", Instant.ofEpochMilli(wall.get()).toString()).put("_lease_deadline_elapsed", mono.get() + 115_000)
        }
        override fun put(hash: String, bytes: ByteArray) {
            val f = File(objectsDir, hash)
            if (!f.exists()) { f.writeBytes(bytes); puts.incrementAndGet(); putBytes.addAndGet(bytes.size.toLong()) }
        }
        override fun get(hash: String): ByteArray = File(objectsDir, hash).readBytes().also { getBytes.addAndGet(it.size.toLong()) }
    }

    private fun f(rel: String) = File(c.filesDir, rel)
    private fun DiskCloudGet(hash: String): ByteArray = File(objectsDir, hash).readBytes()
    private val rnd = java.util.Random(20261201)
    private fun write(rel: String, size: Int, ageHours: Long = 72) = f(rel).apply {
        parentFile!!.mkdirs(); writeBytes(ByteArray(size).also { rnd.nextBytes(it) }); setLastModified(wall.get() - ageHours * 3_600_000L)
    }
    private fun scaled(bytes: Long) = maxOf(1, (bytes * SCALE).toInt())

    private fun seedPhoneLayout() {
        // evaluation_local_cache: 29 full snapshot files (1.149 GB), 29 summaries (117.7 MB), 29 build3_ab (17.6 MB), 28 trim.
        for (i in 0 until 29) {
            val d = day.minusDays(30L - i)
            write("evaluation_local_cache/brain_snapshots_$d.jsonl", scaled(1_149_097_912L / 29))
            write("evaluation_local_cache/brain_snapshot_summaries_$d.jsonl", scaled(117_671_476L / 29))
            write("evaluation_local_cache/build3_ab_$d.jsonl", scaled(17_599_276L / 29))
            if (i < 28) write("evaluation_local_cache/brain_snapshot_trim_$d.jsonl", 314)
        }
        // day_evaluation: 107 snapshots.gz, 4 plain, 105 outcomes.gz, 5 plain, 162 + 105 chain_filtered_v3, 101 teacher, 2 other.
        fun spread(prefix: String, suffix: String, n: Int, total: Long) = (0 until n).forEach {
            write("day_evaluation/${prefix}${day.minusDays(200L - it)}$suffix", scaled(total / n)) }
        spread("snapshots_", ".json.gz", 107, 844_189_524L); spread("snapshots_", ".json", 4, 113_979_267L)
        spread("outcomes_", ".json.gz", 105, 82_861_328L); spread("outcomes_", ".json", 5, 58_790_834L)
        spread("chain_filtered_v3_", ".json", 162, 14_108_032L); spread("chain_filtered_v3_", ".json.gz", 105, 7_351_882L)
        spread("teacher_research_", ".json", 101, 1_565_497L)
        write("day_evaluation/other_a.json", 4418); write("day_evaluation/other_b.json", 4418)
        for (i in 0 until 30) write("evaluation_metrics_ledger/${day.minusDays(40L - i)}.json", scaled(225_326_707L / 30))
        for (i in 0 until 4) write("canonical_eval_export/export_$i.json", scaled(23_844_392L / 4))
        // Many small files, at full size: the per-file costs the phone actually pays.
        for (i in 0 until 11_260) write("premium_capture/${day.minusDays((i % 20).toLong())}/row_%05d.json".format(i), 1_571)
        for (i in 0 until 38) write("paper_decision_menus/menu_$i.json", 325_716)
        for (i in 0 until 8) write("brain_results/result_$i.json", 793_780)
        for (i in 0 until 21) write("learning_ledger_v1/ledger_$i.json", 229_329)
        for (i in 0 until 242) write("research_m0/m0_$i.json", 5_903)
        for (i in 0 until 51) write("evaluation_run_ledger/run_$i.json", 5_512)
        for (i in 0 until 10) write("single_leg_v1/leg_$i.json", 93_576)
        f("single_leg_v1/positions.json").writeText("""{"open":[{"id":"paper-1","qty":30}]}""")
        c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit()
            .putString("open_trades", "[{\"id\":\"paper-1\"}]")
            .putString("closed_trades_ledger", "[" + (0 until 30_000).joinToString(",") { "{\"id\":$it,\"pnl\":${it % 97}}" } + "]")
            .commit()
        CloudRecovery.saveWeb(c, """{"mr_ui":"{\"tab\":\"strategies\"}"}""")
    }

    private fun setStatic(cls: String, field: String, value: Any?) = runCatching {
        val k = Class.forName("com.marketradar.app.$cls"); val inst = k.getField("INSTANCE").get(null)
        k.getDeclaredField(field).apply { isAccessible = true }.set(inst, value)
    }
    private fun invokeStatic(cls: String, method: String, vararg args: Any?): Any? = runCatching {
        val k = Class.forName("com.marketradar.app.$cls"); val inst = k.getField("INSTANCE").get(null)
        // Kotlin `internal` members compile to name$module (e.g. resetProcessForTest$app_debug).
        k.declaredMethods.first { (it.name == method || it.name.startsWith("$method$")) && it.parameterCount == args.size }.apply { isAccessible = true }.invoke(inst, *args)
    }.onFailure { if (corrected && method != "diagnostic") throw AssertionError("harness could not call $cls.$method", it) }.getOrNull()
    private val corrected = runCatching { Class.forName("com.marketradar.app.MaintenancePriority") }.isSuccess

    /** What a new process starts with. The corrected build also clears its newer per-process fields. */
    private fun resetProcess() {
        @Suppress("UNCHECKED_CAST")
        (CloudRecovery::class.java.getDeclaredField("observers").apply { isAccessible = true }.get(CloudRecovery)
            as MutableMap<String, android.os.FileObserver>).let { m -> m.values.forEach { it.stopWatching() }; m.clear() }
        for ((n, v) in listOf("ready" to false, "webVerified" to false, "legacyStarted" to false))
            CloudRecovery::class.java.getDeclaredField(n).apply { isAccessible = true }.setBoolean(CloudRecovery, v)
        CloudRecovery::class.java.getDeclaredField("leaseUntil").apply { isAccessible = true }.setLong(CloudRecovery, 0L)
        CloudRecovery::class.java.getDeclaredField("verifiedBaseline").apply { isAccessible = true }.set(CloudRecovery, null)
        CloudRecovery::class.java.getDeclaredField("state").apply { isAccessible = true }.set(CloudRecovery, "APP_SIGN_IN_REQUIRED")
        invokeStatic("CloudRecovery", "resetProcessForTest")
    }

    @Before fun setUp() {
        assumeTrue("set MR_BACKLOG_SIM=1 to run the backlog simulation", System.getenv("MR_BACKLOG_SIM") == "1")
        c = RuntimeEnvironment.getApplication()
        objectsDir = File(System.getenv("MR_BACKLOG_SIM_OBJECTS") ?: System.getProperty("java.io.tmpdir"), "mr_sim_objects_" + System.nanoTime()).apply { mkdirs() }
        cloud = DiskCloud()
        CloudRecovery.remoteFactory = { cloud }
        CloudRecovery.signedIn = { true }
        CloudRecovery.elapsed = { mono.get() }
        CloudRecovery.wallClock = { wall.get() }
        CloudRecovery.background = { false }
        CloudRecovery.legacySideEffects = false
        CloudRecovery.fileObservers = false
        // Writers run in real milliseconds while the simulated day runs in 30 s ticks: without this pin every
        // simulated restart would treat all recently written files as racily clean (a host artefact; on the
        // phone writes and restarts are minutes apart). The racy rule has its own tests.
        setStatic("CloudRecovery", "fsClock", { maxOf(System.currentTimeMillis(), wall.get()) + 3_600_000 })
        setStatic("DaytimeMaintenance", "enabled", false) // the control has no daytime cleanup: compare the checkpoint alone
        invokeStatic("MaintenancePriority", "resetForTest")
        setStatic("MaintenancePriority", "wallClock", { wall.get() })
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        CloudArchive.install(c.filesDir, c.noBackupFilesDir)
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.noBackupFilesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit().clear().commit()
        resetProcess()
    }

    @After fun tearDown() {
        if (System.getenv("MR_BACKLOG_SIM") != "1") return
        objectsDir.deleteRecursively()
        CloudRecovery.legacySideEffects = true; CloudRecovery.fileObservers = true
        setStatic("DaytimeMaintenance", "enabled", true)
        invokeStatic("MaintenancePriority", "resetForTest")
        CloudArchive.install(null); CloudArchive.resetForTest()
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
    }

    class Phase(val name: String) {
        var ticks = 0; var full = 0; var skip = 0; var defer = 0; var priorityDefer = 0
        var bytesHashed = 0L; var filesHashed = 0L; var walks = 0; var passNs = 0L; var maxPassNs = 0L
        var reusedBaseline = 0L; var unstable = 0L; var auditBytes = 0L; var auditRead = 0L; var racy = 0L; var readErrors = 0L
        fun json() = JSONObject().put("phase", name).put("ticks", ticks).put("full", full).put("skip", skip).put("defer", defer)
            .put("priority_defer", priorityDefer).put("bytes_hashed", bytesHashed).put("files_hashed", filesHashed)
            .put("inventory_walks", walks).put("run_pass_cpu_ms", passNs / 1_000_000).put("max_pass_ms", maxPassNs / 1_000_000)
            .put("files_reused_baseline", reusedBaseline).put("unstable_files", unstable).put("audit_bytes", auditBytes)
            .put("audit_bytes_read", auditRead).put("racy_rehash", racy).put("read_errors", readErrors)
    }

    private val walks = AtomicInteger()
    private fun pass(phase: Phase, trigger: String = "scheduled") {
        val w0 = walks.get()
        val t0 = System.nanoTime()
        CloudRecovery.runPass(c, trigger)
        val dt = System.nanoTime() - t0
        val p = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("last_pass")
        phase.ticks++; phase.passNs += dt; phase.maxPassNs = maxOf(phase.maxPassNs, dt)
        when (p.getString("mode")) { "FULL" -> phase.full++; "SKIP" -> phase.skip++; else -> phase.defer++ }
        if (p.optString("budget") == "DEFER_PRIORITY_WINDOW") phase.priorityDefer++
        phase.bytesHashed += p.getLong("bytes_hashed"); phase.filesHashed += p.getLong("files_hashed")
        phase.reusedBaseline += p.optLong("files_reused_baseline", 0); phase.unstable += p.optLong("unstable_files", 0)
        p.optString("scrub").takeIf { it.isNotBlank() }?.let { s -> Regex("bytes=(\\d+)").find(s)?.let { phase.auditBytes += it.groupValues[1].toLong() }
            Regex("read=(\\d+)").find(s)?.let { phase.auditRead += it.groupValues[1].toLong() } }
        phase.racy += p.optLong("racy_rehash", 0); phase.readErrors += p.optLong("read_errors", 0)
        phase.walks += walks.get() - w0
    }
    private fun advance(seconds: Long) { wall.addAndGet(seconds * 1000); mono.addAndGet(seconds * 1000) }
    private fun nextPollAt(): Long {
        val z = Instant.ofEpochMilli(wall.get()).atZone(zone)
        val minutes = z.hour * 60 + z.minute
        val next = ((minutes - 555) / 5 + 1) * 5 + 555
        return z.toLocalDate().atStartOfDay(zone).plusMinutes(next.toLong()).plusSeconds(5).toInstant().toEpochMilli()
    }

    @Test fun phoneLayoutTradingDayWithRestartsThenQuietEvening() {
        val tSeed = System.nanoTime()
        seedPhoneLayout()
        val seedMs = (System.nanoTime() - tSeed) / 1_000_000
        val inventoryFiles = c.filesDir.walkTopDown().count { it.isFile }
        val inventoryBytes = c.filesDir.walkTopDown().filter { it.isFile }.sumOf { it.length() }
        CloudRecovery.testBeforeInventory = { walks.incrementAndGet() }

        val initial = Phase("initial_backup"); pass(initial, "worker")
        val session = Phase("session_0915_1530")
        val evening = Phase("quiet_evening_2h")
        val rnd2 = java.util.Random(7)
        var premium = 0
        // Mid-operation polls (Codex R1): a poll starts INSIDE a running hash/audit read; while the pass is
        // parked a reader takes the guard's write side (cold-history hydration) and a writer changes the Paper
        // position. Corrected build only: the control has no priority mechanism. Same inputs otherwise.
        val ep = object { var armed = false; var token = -1L; var fired = 0; var waits = 0; var episodeWaits = 0
            var guardFree = 0; var mutated = 0; var claimsBefore = 0; var leaseRenewedWhileParked = 0; var firedWithoutPark = 0 }
        if (corrected) {
            setStatic("CloudRecovery", "testReadFault", { _: String ->
                if (ep.armed && ep.token == -1L) { ep.token = invokeStatic("MaintenancePriority", "enter", "poll") as Long; ep.fired++
                    ep.episodeWaits = 0; ep.claimsBefore = cloud.claims.get() }
                false })
            setStatic("MaintenancePriority", "waiter", { ms: Long ->
                if (ep.token >= 0) {
                    ep.waits++
                    if (ep.episodeWaits++ == 0) {
                        val w = EvaluationStore.inventoryGuard.writeLock(); if (w.tryLock()) { ep.guardFree++; w.unlock() }
                        f("single_leg_v1/positions.json").writeText("""{"open":[{"id":"paper-1","qty":30,"mark":"parked-${ep.fired}"}]}""")
                        CloudRecovery.deliverMutation("files/single_leg_v1/positions.json"); ep.mutated++
                    }
                    wall.addAndGet(1_500); mono.addAndGet(1_500) // simulated time while parked
                    if (ep.episodeWaits >= 30) { // the poll ran ~45 simulated seconds: longer than the 30 s lease-renewal step
                        if (cloud.claims.get() > ep.claimsBefore) ep.leaseRenewedWhileParked++
                        invokeStatic("MaintenancePriority", "exit", ep.token); ep.token = -1L; ep.armed = false
                    }
                } else Thread.sleep(minOf(ms, 20L))
                Unit })
        }
        for (tick in 1..750) {
            advance(30)
            if (tick % 80 == 0) resetProcess() // killed and restarted every 40 min
            if (corrected && tick % 120 == 37) ep.armed = true
            if (tick == 200) { // one large file mid-session (24 MiB): block-level hashing, priority checks inside it
                write("day_evaluation/snapshots_$day.json", 24 * 1024 * 1024, 0); CloudRecovery.deliverMutation("files/day_evaluation/snapshots_$day.json") }
            // Writers: what a trading day produces between passes.
            repeat(1 + rnd2.nextInt(2)) { write("premium_capture/$day/live_%05d.json".format(premium++), 1_571, 0) }
            f("single_leg_v1/positions.json").writeText("""{"open":[{"id":"paper-1","qty":30,"mark":${tick}}]}""")
            val isPoll = tick % 10 == 0
            if (isPoll) {
                f("evaluation_local_cache/brain_snapshots_$day.jsonl").apply { parentFile!!.mkdirs() }.appendText("x".repeat(40_000) + "\n")
                c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit().putLong("last_poll", wall.get()).commit()
            }
            CloudRecovery.deliverMutation("files/sim")
            // The poll occupies priority for ~20 s of this tick; maintenance learns the next slot time.
            val token = if (isPoll) invokeStatic("MaintenancePriority", "enter", "poll") else null
            invokeStatic("MaintenancePriority", "setNextPoll", nextPollAt())
            pass(session)
            if (token != null) invokeStatic("MaintenancePriority", "exit", token)
            if (ep.token >= 0) { ep.firedWithoutPark++; invokeStatic("MaintenancePriority", "exit", ep.token); ep.token = -1L; ep.armed = false }
        }
        invokeStatic("MaintenancePriority", "setNextPoll", null)
        for (tick in 1..240) { advance(30); if (tick % 120 == 0) resetProcess(); pass(evening) }

        val variant = if (corrected) "corrected" else "control"
        val stats = runCatching { invokeStatic("MaintenancePriority", "diagnostic") as String? }.getOrNull() ?: "n/a"
        val summary = JSONObject().put("variant", variant).put("scale_large_files", SCALE)
            .put("inventory_files", inventoryFiles).put("inventory_bytes", inventoryBytes).put("seed_ms", seedMs)
            .put("phases", org.json.JSONArray().put(initial.json()).put(session.json()).put(evening.json()))
            .put("cloud", JSONObject().put("commits", cloud.commits.get()).put("claims", cloud.claims.get())
                .put("objects_put", cloud.puts.get()).put("bytes_put", cloud.putBytes.get()).put("bytes_get", cloud.getBytes.get()))
            .put("priority", stats)
            .put("mid_operation_polls", JSONObject().put("episodes_fired", ep.fired).put("park_waits", ep.waits)
                .put("guard_free_while_parked", ep.guardFree).put("writes_while_parked", ep.mutated)
                .put("lease_renewed_while_parked", ep.leaseRenewedWhileParked).put("fired_without_park", ep.firedWithoutPark))
            .put("integrity_audit", JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").optJSONObject("integrity_audit") ?: JSONObject.NULL)
            .put("change_journal", JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").optJSONObject("change_journal") ?: JSONObject.NULL)
            .put("paper_position_final", f("single_leg_v1/positions.json").readText())
            .put("paper_position_backed_up", run {
                val m = cloud.manifest?.let { JSONObject(String(DiskCloudGet(it))) }
                m?.getJSONObject("entries")?.optJSONObject("files/single_leg_v1/positions.json")?.optString("sha256") ==
                    CloudVault.hash(f("single_leg_v1/positions.json").readBytes()) })
            .put("final_state", JSONObject(CloudRecovery.status(c)).getString("state"))
            .put("paper_position_intact", f("single_leg_v1/positions.json").readText().contains("paper-1"))
        println("SIM_RESULT " + summary.toString())
        System.getenv("MR_BACKLOG_SIM_OUT")?.let { File(it).apply { parentFile?.mkdirs() }.writeText(summary.toString(2)) }
        CloudRecovery.resetInventoryHooksForTest()
    }
}
