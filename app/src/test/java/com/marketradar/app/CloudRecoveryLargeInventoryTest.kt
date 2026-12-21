package com.marketradar.app

import android.app.Application
import android.content.Context
import org.json.JSONObject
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
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.attribute.BasicFileAttributes
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong

/** 27 Nov R2 (Codex R1 "Tests and phone acceptance required"): the REAL CloudRecovery.runPass, end to end, against an
 * in-memory owner/device/revision server, on a representative inventory (1,224 files, ~21 MiB here; the phone has
 * 11,926 files / ~14.2 GiB, costs scale linearly with bytes). Measures bytes hashed and FULL-pass frequency per
 * scenario instead of gate strings. SYNTHETIC: wall/elapsed clocks are simulated; 1 tick = the 30 s scheduler. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class CloudRecoveryLargeInventoryTest {
    private lateinit var c: Context
    private val wall = AtomicLong(1_795_770_000_000L) // 27 Nov 2026 ~16:00 IST
    private val mono = AtomicLong(10_000_000L)
    private var bg = false
    private lateinit var cloud: FakeCloud
    private var inventoryBytes = 0L

    /** Owner/device/revision semantics of mr_cloud_claim / mr_cloud_commit (lease 120 s), content-addressed objects. */
    inner class FakeCloud : CloudRecovery.Remote {
        val objects = ConcurrentHashMap<String, ByteArray>()
        @Volatile var revision = 0L; @Volatile var manifest: String? = null; @Volatile var device: String? = null
        @Volatile var leaseUntilWall = 0L
        var afterCommit: (() -> Unit)? = null
        val claims = AtomicInteger(); val commits = AtomicInteger(); val failPuts = AtomicInteger()
        /** Server applies the commit, then the response is lost on the way back. */
        @Volatile var loseNextCommitResponse = false
        /** Runs inside put(): a writer acting while an upload is in flight. */
        @Volatile var onPut: (() -> Unit)? = null
        override var renewLease: (() -> Unit)? = null
        override fun uid() = "owner-test"
        private fun row() = JSONObject().put("revision", revision).put("manifest_sha256", manifest ?: JSONObject.NULL)
            .put("device_id", device ?: JSONObject.NULL).put("committed_at", Instant.ofEpochMilli(wall.get()).toString())
        override fun head(): JSONObject? = if (manifest == null && revision == 0L) null else row()
        @Synchronized override fun rpc(name: String, body: JSONObject): JSONObject {
            val dev = body.getString("p_device")
            if (device != null && device != dev && leaseUntilWall > wall.get()) error("OTHER_DEVICE_ACTIVE")
            if (body.getLong("p_expected") != revision) error("CLOUD_REVISION_CONFLICT")
            when (name) {
                "mr_cloud_claim" -> claims.incrementAndGet()
                "mr_cloud_commit" -> {
                    manifest = body.getString("p_manifest"); revision++; commits.incrementAndGet(); afterCommit?.invoke()
                    if (loseNextCommitResponse) { loseNextCommitResponse = false; device = dev
                        leaseUntilWall = wall.get() + 120_000; throw java.io.IOException("commit response lost") }
                }
                else -> error("UNKNOWN_RPC")
            }
            device = dev; leaseUntilWall = wall.get() + 120_000
            return row().put("lease_until", Instant.ofEpochMilli(leaseUntilWall).toString())
                .put("server_now", Instant.ofEpochMilli(wall.get()).toString())
                .put("_lease_deadline_elapsed", mono.get() + 115_000)
        }
        override fun put(hash: String, bytes: ByteArray) {
            renewLease?.invoke()
            if (failPuts.get() > 0 && failPuts.decrementAndGet() >= 0) throw java.io.IOException("simulated network drop")
            onPut?.invoke()
            require(CloudVault.hash(bytes) == hash); objects.putIfAbsent(hash, bytes)
        }
        val gets = AtomicInteger()
        @Volatile var onGet: ((String) -> Unit)? = null
        override fun get(hash: String): ByteArray {
            gets.incrementAndGet()
            onGet?.invoke(hash)
            return objects[hash] ?: error("CLOUD_HTTP_404")
        }
    }

    private fun field(name: String) = CloudRecovery::class.java.getDeclaredField(name).apply { isAccessible = true }
    @Suppress("UNCHECKED_CAST")
    private fun stopObservers() { // a killed process's inotify watches die with it; events from earlier tests must not leak in
        (field("observers").get(CloudRecovery) as MutableMap<String, android.os.FileObserver>).let { m -> m.values.forEach { it.stopWatching() }; m.clear() }
    }
    private fun resetProcess() { // what a new process starts with
        stopObservers()
        field("ready").setBoolean(CloudRecovery, false); field("webVerified").setBoolean(CloudRecovery, false)
        field("leaseUntil").setLong(CloudRecovery, 0L); field("verifiedBaseline").set(CloudRecovery, null)
        field("state").set(CloudRecovery, "APP_SIGN_IN_REQUIRED"); field("legacyStarted").setBoolean(CloudRecovery, false)
        CloudRecovery.resetProcessForTest() // durable baseline / cooldown survive on disk, exactly as across a real restart
    }

    private val originals = listOf(CloudRecovery.remoteFactory, CloudRecovery.signedIn, CloudRecovery.elapsed,
        CloudRecovery.wallClock, CloudRecovery.background, CloudRecovery.signedInOwner)

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        cloud = FakeCloud()
        CloudRecovery.remoteFactory = { cloud }
        CloudRecovery.signedIn = { true }
        CloudRecovery.signedInOwner = { "owner-test" }
        CloudRecovery.elapsed = { mono.get() }
        CloudRecovery.wallClock = { wall.get() }
        CloudRecovery.background = { bg }
        CloudRecovery.legacySideEffects = false
        MaintenancePriority.resetForTest()
        MaintenancePriority.wallClock = { wall.get() }; MaintenancePriority.monoClock = { mono.get() }
        // These tests exercise the recovery pass in isolation; daytime cleanup has its own end-to-end test.
        DaytimeMaintenance.enabled = false
        EvaluationStore.resetForTest()
        EvaluationNightScheduler.resetForTest()
        CloudRecovery.fileObservers = false // see CloudRecovery.fileObservers; detection then relies on signatures only
        // Files here are written moments before they are hashed; keep the racily-clean rule out of the way
        // except in the test that exercises it.
        CloudRecovery.fsClock = { System.currentTimeMillis() + 60_000 }
        ChangeJournal.testFailWrites = false
        CloudArchive.install(c.filesDir, c.noBackupFilesDir)
        resetProcess()
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.noBackupFilesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit().clear().commit()
        // Representative inventory: many small research rows plus multi-chunk files, Paper state, a pending raw capture.
        val rnd = java.util.Random(7)
        fun text(n: Int) = ByteArray(n) { (32 + rnd.nextInt(90)).toByte() }
        for (i in 0 until 1_200) File(c.filesDir, "research_m0/2026-11-%02d/row_%04d.jsonl".format(i % 27 + 1, i)).apply { parentFile!!.mkdirs(); writeBytes(text(8 * 1024)) }
        for (i in 0 until 22) File(c.filesDir, "evaluation_local_cache/brain_snapshots_2026-11-%02d.jsonl".format(i + 1)).apply { parentFile!!.mkdirs(); writeBytes(text(512 * 1024)) }
        File(c.filesDir, "single_leg_v1/positions.json").apply { parentFile!!.mkdirs(); writeText("""{"open":[{"id":"paper-1","qty":30}]}""") }
        File(c.filesDir, "status/tick.json").apply { parentFile!!.mkdirs(); writeText("{\"n\":0}") }
        File(c.filesDir, "${BnfRawCapture.DIRECTORY}/1_00000000-0000-0000-0000-000000000001.json").apply { parentFile!!.mkdirs(); writeText("{\"pending\":true}") }
        c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit().putString("open_trades", "[{\"id\":\"paper-1\"}]").commit()
        assertTrue(CloudRecovery.saveWeb(c, """{"mr_ui":"{\"tab\":\"strategies\"}"}"""))
        inventoryBytes = c.filesDir.walkTopDown().filter { it.isFile && !it.path.contains(BnfRawCapture.DIRECTORY) }.sumOf { it.length() }
    }

    @After fun tearDown() {
        @Suppress("UNCHECKED_CAST") run {
            CloudRecovery.remoteFactory = originals[0] as (Context) -> CloudRecovery.Remote
            CloudRecovery.signedIn = originals[1] as (Context) -> Boolean
            CloudRecovery.elapsed = originals[2] as () -> Long
            CloudRecovery.wallClock = originals[3] as () -> Long
            CloudRecovery.background = originals[4] as () -> Boolean
            CloudRecovery.signedInOwner = originals[5] as (Context) -> String?
        }
        CloudRecovery.resetInventoryHooksForTest()
        CloudRecovery.auditSliceBytes = null
        CloudRecovery.testReadFault = null
        CloudRecovery.fsClock = { System.currentTimeMillis() }
        ChangeJournal.testFailWrites = false
        MaintenancePriority.resetForTest()
        DaytimeMaintenance.resetForTest()
        EvaluationStore.resetForTest()
        EvaluationNightScheduler.resetForTest()
        CloudRecovery.legacySideEffects = true
        CloudRecovery.fileObservers = true
        CloudArchive.install(null)
        CloudArchive.resetForTest()
        resetProcess()
    }

    data class Pass(val mode: String, val hashed: Long, val budget: String, val gate: String, val outcome: String, val confirmed: Boolean)
    private fun lastPass(): Pass = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("last_pass").let {
        Pass(it.getString("mode"), it.getLong("bytes_hashed"), it.optString("budget"), it.optString("gate_reason"), it.getString("outcome"), it.getBoolean("commit_confirmed")) }
    private fun tick(trigger: String = "scheduled", seconds: Long = 30, mutate: Boolean = false): Pass {
        wall.addAndGet(seconds * 1000); mono.addAndGet(seconds * 1000)
        if (mutate) { File(c.filesDir, "status/tick.json").writeText("{\"n\":${wall.get()}}"); CloudRecovery.deliverMutation("files/status") }
        CloudRecovery.runPass(c, trigger)
        return lastPass()
    }
    private fun initialBackup(): Pass = tick("worker").also {
        assertEquals("$it ${CloudRecovery.status(c)}", "FULL", it.mode); assertTrue("$it ${CloudRecovery.status(c)}", it.confirmed)
        assertTrue("monitor ready after verified checkpoint", CloudRecovery.canMonitor())
        assertEquals("VERIFIED_CHECKPOINT", JSONObject(CloudRecovery.status(c)).getString("state"))
    }
    @Test fun backgroundScheduledTicksReuseHealthyLeaseButWorkersStillClaim() {
        initialBackup()
        bg = true
        val before = cloud.claims.get()
        val first = tick("scheduled", seconds = 30)
        assertEquals("DEFER_UNTIL_ACTIVE_USE", first.budget)
        assertEquals(before, cloud.claims.get())
        assertTrue(CloudRecovery.canMonitor())
        tick("worker", seconds = 1)
        assertEquals(before + 1, cloud.claims.get())
        tick("scheduled", seconds = 90)
        assertEquals(before + 2, cloud.claims.get())
        assertTrue(CloudRecovery.canMonitor())
    }
    @Test fun cleanDeferralRemainsARecheckUntilAWriteIsObserved() {
        initialBackup()
        bg = true
        tick("scheduled", seconds = 30)
        assertEquals("RECHECK_DEFERRED", JSONObject(CloudRecovery.status(c)).getString("state"))
        bg = false
        tick("scheduled", seconds = 30)
        assertEquals("VERIFIED_CHECKPOINT", JSONObject(CloudRecovery.status(c)).getString("state"))
        tick("scheduled", seconds = 30, mutate = true)
        assertEquals("LOCAL_CHANGES_PENDING_UPLOAD", JSONObject(CloudRecovery.status(c)).getString("state"))
    }
    @Test fun scheduledTickRechecksOwnershipWhenLocalSignedInOwnerChanges() {
        initialBackup()
        bg = true
        val before = cloud.claims.get()
        CloudRecovery.signedInOwner = { "different-owner" }
        tick("scheduled", seconds = 30)
        assertEquals("owner uncertainty must not bypass the server check", before + 1, cloud.claims.get())
    }
    @Test fun scheduledTickDoesNotSkipClaimWhenRestoreMarkerAppears() {
        initialBackup()
        bg = true
        val before = cloud.claims.get()
        val marker = File(c.noBackupFilesDir, "cloud_restore_pending").apply { writeText("pending") }
        tick("scheduled", seconds = 30)
        assertEquals("a pending restore must follow normal ownership checks", before + 1, cloud.claims.get())
        assertTrue(marker.exists())
    }
    @Test fun scheduledTickDoesNotSkipClaimWhenWebCaptureIsMarkedFailed() {
        initialBackup()
        bg = true
        val before = cloud.claims.get()
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit()
            .putBoolean("web_capture_failed", true).commit()
        tick("scheduled", seconds = 30)
        assertEquals(before + 1, cloud.claims.get())
        assertEquals("WEB_STATE_CAPTURE_FAILED", JSONObject(CloudRecovery.status(c)).getString("state"))
    }
    @Test fun verifiedManifestCacheCannotBeReusedForAnotherOwner() {
        val writer = CloudVault(cloud)
        val entry = writer.store("owner one".byteInputStream())
        val hash = writer.publishShardedManifest(JSONObject().put("files/position.json", entry), BuildConfig.VERSION_CODE)
        val method = CloudRecovery::class.java.getDeclaredMethod("cachedManifest", Context::class.java, CloudVault::class.java,
            String::class.java, String::class.java).apply { isAccessible = true }
        method.invoke(CloudRecovery, c, CloudVault(cloud), "owner-one", hash)
        val other = CloudVaultTest.Memory()
        other.objects[hash] = cloud.objects.getValue(hash).copyOf() // root exists; shard does not
        assertThrows(java.lang.reflect.InvocationTargetException::class.java) {
            method.invoke(CloudRecovery, c, CloudVault(other), "owner-two", hash)
        }
    }
    @Test fun competingDeviceFailsBeforeReadingCheckpointObjects() {
        initialBackup()
        resetProcess()
        cloud.device = "competing-device"
        cloud.leaseUntilWall = wall.get() + 120_000
        val reads = cloud.gets.get()
        val revision = cloud.revision
        tick("request", seconds = 1)
        assertEquals(reads, cloud.gets.get())
        assertEquals(revision, cloud.revision)
        assertTrue(CloudRecovery.status(c).contains("OTHER_DEVICE_ACTIVE"))
    }
    @Test fun freshDeviceRestoresLiveShardedStateAndCanRetrieveArchivedSession() {
        initialBackup()
        val vault = CloudVault(cloud)
        val old = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE)
        val all = old.getJSONObject("entries")
        val session = "2026-12-10"
        val data = """{"schema":"bnf_poll_evidence_v1","session":"2026-12-10","records":[],"omitted":0}""".toByteArray()
        val prefix = CloudVault.hash("bnf_poll_evidence_v1/$session.json".toByteArray()).take(16)
        val archivePath = "files/${CloudArchive.DIRECTORY}/${prefix}_${CloudVault.hash(data)}.bin"
        all.put(archivePath, vault.store(data.inputStream()))
        cloud.manifest = vault.publishShardedManifest(all, BuildConfig.VERSION_CODE)
        cloud.revision++

        // A different installation has no local app files or previous recovery identity.
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit().clear().commit()
        c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit().clear().commit()
        c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).edit().clear().commit()
        resetProcess()
        c.noBackupFilesDir.listFiles()?.forEach { it.deleteRecursively() }
        tick("worker", seconds = 900)

        assertTrue("Paper position was restored", File(c.filesDir, "single_leg_v1/positions.json").readText().contains("paper-1"))
        assertFalse("archived body was not downloaded to live storage",
            File(c.filesDir, "${CloudArchive.DIRECTORY}/${archivePath.substringAfterLast('/')}").exists())
        val commitsBeforeNewWrite = cloud.commits.get()
        tick("worker", seconds = 900, mutate = true)
        assertTrue("new device changes must produce a checkpoint", cloud.commits.get() > commitsBeforeNewWrite)
        assertEquals("a v2 head must not silently revert to v1", CloudVault.SHARDED_FORMAT,
            vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getInt("format"))
        val snapshots = BnfPollArchive.readFromManifest(vault, cloud.manifest!!, BuildConfig.VERSION_CODE, session, c.cacheDir)
        assertEquals(session, JSONObject(snapshots.getString(0)).getString("session"))
        val archiveRemote = CloudRecovery.archiveRemoteFactory
        try {
            CloudRecovery.archiveRemoteFactory = { _, _ -> cloud }
            val reads = cloud.gets.get()
            val fromVerifiedIndex = CloudRecovery.readBnfPollArchive(c, session)
            assertEquals(snapshots.toString(), fromVerifiedIndex.toString())
            assertEquals("warm lookup reads only the session payload", 1, cloud.gets.get() - reads)
        } finally {
            CloudRecovery.archiveRemoteFactory = archiveRemote
        }
    }
    @Test fun guardedLegacyHeadCandidatePreservesNewerDataAndRejectsStaleRevision() {
        initialBackup()
        val vault = CloudVault(cloud)
        val before = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val newer = "newer-paper-data".toByteArray()
        before.put("files/single_leg_v1/positions.json", vault.store(newer.inputStream()))
        val v2 = vault.publishShardedManifest(before, BuildConfig.VERSION_CODE)
        val device = cloud.device!!
        cloud.rpc("mr_cloud_commit", JSONObject().put("p_device", device).put("p_expected", cloud.revision)
            .put("p_manifest", v2))
        val expected = cloud.revision
        val candidate = vault.publishLegacyRollbackCandidate(v2, BuildConfig.VERSION_CODE, 559)
        assertThrows(IllegalStateException::class.java) {
            cloud.rpc("mr_cloud_commit", JSONObject().put("p_device", device).put("p_expected", expected - 1)
                .put("p_manifest", candidate))
        }
        assertEquals(v2, cloud.manifest)
        cloud.rpc("mr_cloud_commit", JSONObject().put("p_device", device).put("p_expected", expected)
            .put("p_manifest", candidate))
        val oldRemote = object : CloudVaultB559.Remote {
            override fun put(hash: String, bytes: ByteArray) = cloud.put(hash, bytes)
            override fun get(hash: String): ByteArray = cloud.get(hash)
        }
        val old = CloudVaultB559(oldRemote)
        val entries = old.manifest(cloud.manifest!!, 559).getJSONObject("entries")
        val restored = java.io.ByteArrayOutputStream()
        old.restore(entries.getJSONObject("files/single_leg_v1/positions.json"), restored)
        assertArrayEquals(newer, restored.toByteArray())
    }

    @Test fun oversizedCheckpointRestoresAndPublishesWithoutHydratingArchive() {
        if (System.getProperty("batch1.phoneHeap") == "true")
            assertTrue(Runtime.getRuntime().maxMemory() <= 256L * 1024 * 1024)
        File(c.filesDir, "research_m0").deleteRecursively()
        File(c.filesDir, "evaluation_local_cache").deleteRecursively()
        val today = java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata"))
        val liveFixtures = mapOf(
            "bnf_paper_plans_v1/decisions.json" to """{"decisions":[{"id":"decision-1"}]}""",
            "bnf_paper_settings/settings.json" to """{"max_trade_rupees":25000}""",
            "bnf_poll_evidence_v1/$today.json" to """{"schema":"bnf_poll_evidence_v1","session":"$today","records":[]}""",
            "bnf_artifacts_v1/forecast.json" to """{"version":1,"coefficients":[1.25]}""",
            "poll_history/graph.json" to """{"bank_nifty":[61000,61100]}"""
        )
        liveFixtures.forEach { (path, data) ->
            File(c.filesDir, path).apply { parentFile!!.mkdirs(); writeText(data) }
        }
        c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).edit()
            .putString("closed_trades", """[{"id":"paper-closed-1"}]""")
            .putString("morning_input", """{"reference":61000}""").putString("evening_close", """{"spot":61100}""").commit()
        initialBackup()
        val vault = CloudVault(cloud)
        val latestLive = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val position = "files/single_leg_v1/positions.json"
        val trade = latestLive.getJSONObject(position)
        val settings = latestLive.getJSONObject("prefs/market_radar.json")
        val session = "2026-12-10"
        val data = """{"schema":"bnf_poll_evidence_v1","session":"$session","records":[]}""".toByteArray()
        val sourcePrefix = CloudVault.hash("bnf_poll_evidence_v1/$session.json".toByteArray()).take(16)
        val archiveDirectory = "files/${CloudArchive.DIRECTORY}/"
        val archive = archiveDirectory + sourcePrefix + "_" + CloudVault.hash(data) + ".bin"
        val otherPrefix = if (sourcePrefix.startsWith('0')) '1' else '0'
        val archived = JSONObject(vault.store("retained historical evidence".byteInputStream()).toString())
            .put("fixture_padding", "a".repeat(180))
        val extraRows = 102_401
        val largeHead = RecoveryManifestWorkspace.open(c.cacheDir).use { work ->
            work.first().edit().use { draft ->
                JsonCheckpointEntries(latestLive).visit { path, entry -> draft.put(path, entry) }
                draft.put(archive, vault.store(data.inputStream()))
                repeat(extraRows) { row -> draft.put("$archiveDirectory${otherPrefix}untouched_$row.bin", archived) }
                draft.finish()
                vault.publishRecoveryManifest(draft.entries, BuildConfig.VERSION_CODE, CloudVault.SHARDED_FORMAT).hash
            }
        }
        val root = JSONObject(String(cloud.objects.getValue(largeHead), Charsets.UTF_8))
        val shards = root.getJSONArray("shards")
        val size = (0 until shards.length()).sumOf { cloud.objects.getValue(shards.getString(it)).size.toLong() }
        assertTrue(size > CloudVault.MAX_SHARDED_BYTES)
        assertTrue(root.getInt("entry_count") > CloudVault.MAX_SHARDED_ENTRIES)
        cloud.manifest = largeHead
        cloud.revision++
        val priorRevision = cloud.revision
        val priorObjects = cloud.objects.size
        assertThrows(IllegalArgumentException::class.java) {
            vault.publishLegacyRollbackCandidate(largeHead, BuildConfig.VERSION_CODE, 559)
        }
        assertEquals(priorObjects, cloud.objects.size)

        // Independent installation against the current head. No head rewind or archive body restore.
        c.filesDir.listFiles()?.forEach { it.deleteRecursively() }
        listOf("cloud_vault_v1", "market_radar", "cloud_web_cache_v1").forEach {
            c.getSharedPreferences(it, Context.MODE_PRIVATE).edit().clear().commit()
        }
        resetProcess()
        c.noBackupFilesDir.listFiles()?.forEach { it.deleteRecursively() }
        tick("request", seconds = 900)
        assertEquals(priorRevision, cloud.revision)
        assertEquals(largeHead, cloud.manifest)
        assertEquals(trade.getString("sha256"), CloudVault.hash(File(c.filesDir, position.removePrefix("files/")).readBytes()))
        liveFixtures.forEach { (path, data) -> assertEquals(path, data, File(c.filesDir, path).readText()) }
        val restoredPrefs = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
        assertEquals("""[{"id":"paper-1"}]""", restoredPrefs.getString("open_trades", null))
        assertEquals("""[{"id":"paper-closed-1"}]""", restoredPrefs.getString("closed_trades", null))
        assertEquals("""{"reference":61000}""", restoredPrefs.getString("morning_input", null))
        assertEquals("""{"spot":61100}""", restoredPrefs.getString("evening_close", null))
        assertEquals("""{"mr_ui":"{\"tab\":\"strategies\"}"}""", CloudRecovery.web(c))
        assertFalse(File(c.filesDir, CloudArchive.DIRECTORY).exists())

        val next = """{"open":[{"id":"paper-2","qty":30}]}"""
        File(c.filesDir, position.removePrefix("files/")).writeText(next)
        CloudRecovery.deliverMutation(position)
        assertTrue(tick("request", seconds = 900).confirmed)
        assertEquals(priorRevision + 1, cloud.revision)
        var count = 0
        var paperRecovered = false
        vault.readCheckpoint(cloud.manifest!!, BuildConfig.VERSION_CODE) { path, entry ->
            count++
            if (path == position) {
                assertEquals(CloudVault.hash(next.toByteArray()), entry.getString("sha256"))
                paperRecovered = true
            }
            if (path == "prefs/market_radar.json") assertEquals(settings.getString("sha256"), entry.getString("sha256"))
        }
        assertTrue(paperRecovered)
        assertEquals(root.getInt("entry_count"), count)
        assertEquals(session, JSONObject(BnfPollArchive.readFromManifest(vault, cloud.manifest!!, BuildConfig.VERSION_CODE, session, c.cacheDir)
            .getString(0)).getString("session"))
    }
    private fun report(name: String, passes: List<Pass>) {
        val full = passes.count { it.mode == "FULL" }
        val hashed = passes.sumOf { it.hashed }
        println("R2_MEASURE scenario=$name ticks=${passes.size} full=$full skip=${passes.count { it.mode == "SKIP" }} " +
            "defer=${passes.count { it.mode == "DEFER" }} bytes_hashed=$hashed inventory_bytes=$inventoryBytes " +
            "hashed_per_full=${if (full == 0) 0 else hashed / full} legacy_model_bytes=${passes.size.toLong() * 3 * inventoryBytes} " +
            "claims=${cloud.claims.get()} commits=${cloud.commits.get()}")
    }
    private fun assertPendingWorkIntact() {
        assertTrue(File(c.filesDir, "single_leg_v1/positions.json").readText().contains("paper-1"))
        assertTrue(File(c.filesDir, "${BnfRawCapture.DIRECTORY}/1_00000000-0000-0000-0000-000000000001.json").exists())
        assertEquals("[{\"id\":\"paper-1\"}]", c.getSharedPreferences("market_radar", Context.MODE_PRIVATE).getString("open_trades", null))
        assertEquals(1_200, File(c.filesDir, "research_m0").walkTopDown().count { it.isFile && it.name.startsWith("row_") })
    }

    /** Review correction: the cached test follows the OS's unimportant boundary (importance >= SERVICE), not CACHED only. */
    @Test fun maintenanceBackgroundMatchesTheOsUnimportantBoundary() {
        val I = android.app.ActivityManager.RunningAppProcessInfo::class.java
        fun imp(n: String) = I.getField(n).getInt(null)
        for (n in listOf("IMPORTANCE_FOREGROUND", "IMPORTANCE_FOREGROUND_SERVICE", "IMPORTANCE_VISIBLE", "IMPORTANCE_PERCEPTIBLE"))
            assertFalse("$n is important (Activity, market FGS, perceptible)", CloudRecovery.maintenanceBackground(imp(n)))
        for (n in listOf("IMPORTANCE_SERVICE", "IMPORTANCE_TOP_SLEEPING", "IMPORTANCE_CANT_SAVE_STATE", "IMPORTANCE_CACHED"))
            assertTrue("$n is unimportant to the excessive-CPU check", CloudRecovery.maintenanceBackground(imp(n)))
        assertFalse("unavailable importance never blocks active work", CloudRecovery.maintenanceBackground(-1))
    }

    /** The draft's guard keyed on IMPORTANCE_CACHED; a WorkManager job reporting IMPORTANCE_SERVICE (300) would have walked. */
    @Test fun aWorkerRunningAtServiceImportanceDefersThroughTheRealPredicate() {
        initialBackup()
        val original = CloudRecovery.processImportance
        try {
            CloudRecovery.background = { CloudRecovery.maintenanceBackground(CloudRecovery.processImportance()) }
            val walks = AtomicInteger(); CloudRecovery.testBeforeInventory = { walks.incrementAndGet() }
            val commitsBefore = cloud.commits.get()
            CloudRecovery.processImportance = { android.app.ActivityManager.RunningAppProcessInfo.IMPORTANCE_SERVICE }
            val job = tick("worker", seconds = 900, mutate = true)
            assertEquals("DEFER_UNTIL_ACTIVE_USE", job.budget); assertEquals(0, walks.get()); assertEquals(commitsBefore, cloud.commits.get())
            assertTrue("lease still renewed", CloudRecovery.canMonitor())
            assertTrue(File(c.noBackupFilesDir, ChangeJournal.FILE).readText().contains("files/status"))
            // the market foreground service (or a visible Activity) makes the process important: the pending write commits
            CloudRecovery.processImportance = { android.app.ActivityManager.RunningAppProcessInfo.IMPORTANCE_FOREGROUND_SERVICE }
            assertTrue(tick("worker", seconds = 900).confirmed)
            assertTrue(walks.get() > 0); assertEquals(commitsBefore + 1, cloud.commits.get())
            assertPendingWorkIntact()
        } finally { CloudRecovery.processImportance = original }
    }

    @Test fun cachedMaintenanceDeferralKeepsLeaseAliveAcrossTenMinutes() {
        initialBackup()
        CloudRecovery.background = { true }
        val claimsBefore = cloud.claims.get()
        val passes = (1..19).map { tick().also { assertTrue("cached lease must stay valid", CloudRecovery.canMonitor()) } }
        assertEquals("healthy cached leases avoid alternating redundant claims", 9, cloud.claims.get() - claimsBefore)
        assertTrue(passes.drop(1).all { it.mode == "DEFER" && it.hashed == 0L })
        assertPendingWorkIntact()
    }

    @Test fun unchangedInventorySkipsHashingWhileTheLeaseIsRenewedEveryTick() {
        val first = initialBackup()
        // 1 Dec 2026: the initial backup hashes the inventory ONCE; the after-upload proof is a re-stat
        // plus the vault's streamed digest, not a second whole-inventory SHA-256 (phone: 5.4 GB -> 2.7 GB).
        assertTrue("a first FULL pass hashes the inventory exactly once: ${first.hashed} vs $inventoryBytes",
            first.hashed in inventoryBytes..inventoryBytes + 64 * 1024)
        val claims0 = cloud.claims.get()
        val gets0 = cloud.gets.get()
        val passes = (1..40).map { tick().also { assertTrue(CloudRecovery.canMonitor()) } }
        report("unchanged_20min", passes)
        // The first quiet pass may load the just-committed head; later passes reuse that verified
        // owner-scoped copy. A process restart must not rely on a previous test's memory cache.
        assertTrue("cloud reads during 40 quiet passes", cloud.gets.get() - gets0 <= 1)
        assertTrue(passes.all { it.mode == "SKIP" && it.hashed == 0L })
        assertEquals(40, cloud.claims.get() - claims0) // ownership/revision re-checked and lease renewed every 30 s
        assertEquals(1, cloud.commits.get())
    }

    @Test fun tinyFileChangingEvery30sCausesAtMostOneFullPassPer5MinutesNotEveryTick() {
        initialBackup()
        val claims0 = cloud.claims.get()
        val passes = (1..60).map { tick(mutate = true).also { assertTrue("monitoring never lapses", CloudRecovery.canMonitor()) } }
        report("mutation_every_30s_foreground_30min", passes)
        val full = passes.count { it.mode == "FULL" }
        assertTrue("full=$full", full in 5..6) // legacy: 60 (one per tick)
        assertTrue(passes.filter { it.mode == "DEFER" }.all { it.hashed == 0L && it.budget.startsWith("DEFER_COOLDOWN_") })
        assertTrue(passes.sumOf { it.hashed } <= full * (2 * inventoryBytes + 64 * 1024))
        assertEquals(60, cloud.claims.get() - claims0 - full) // + one extra claim inside each committing FULL pass
        assertEquals(1 + full, cloud.commits.get())          // every FULL pass still commits the change, verified
        assertTrue(passes.filter { it.mode == "FULL" }.all { it.confirmed })
        // Maximum backup delay observed: no change waits more than one cooldown (5 min = 10 ticks) + 1 tick.
        var sinceFull = 0; var worst = 0
        passes.forEach { if (it.mode == "FULL") sinceFull = 0 else { sinceFull++; worst = maxOf(worst, sinceFull) } }
        assertTrue("worst wait $worst ticks", worst <= 10)
        assertPendingWorkIntact()
    }

    @Test fun cachedWritesSurviveWorkerTicksAndRestartUntilActiveUse() {
        initialBackup()
        bg = true
        val commitsBefore = cloud.commits.get()
        val walks = AtomicInteger()
        CloudRecovery.testBeforeInventory = { walks.incrementAndGet() }
        val passes = (1..60).map { i ->
            tick(trigger = if (i % 30 == 0) "worker" else "scheduled", mutate = true)
                .also { assertTrue(CloudRecovery.canMonitor()) }
        }
        assertTrue(passes.all { it.mode == "DEFER" && it.hashed == 0L && it.budget == "DEFER_UNTIL_ACTIVE_USE" })
        assertEquals(0, walks.get())
        assertEquals(commitsBefore, cloud.commits.get())
        val pending = File(c.noBackupFilesDir, ChangeJournal.FILE)
        assertTrue(pending.readText().contains("files/status"))
        resetProcess()
        val afterRestart = tick("worker", seconds = 900)
        assertEquals("DEFER_UNTIL_ACTIVE_USE", afterRestart.budget)
        assertEquals(0, walks.get())
        assertTrue(pending.readText().contains("files/status"))
        assertTrue("verified cache admits monitoring after the claim", CloudRecovery.canMonitor())
        assertPendingWorkIntact()

        bg = false // a visible Activity or the existing market foreground service
        val active = tick("worker", seconds = 900)
        assertTrue(active.confirmed)
        assertEquals(commitsBefore + 1, cloud.commits.get())
        assertEquals(CloudVault.hash(File(c.filesDir, "status/tick.json").readBytes()),
            manifestEntries().getJSONObject("files/status/tick.json").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun sixteenThousandFileCachedWorkerRenewsWithoutInventoryOrArchivePrune() {
        val extra = File(c.filesDir, "research_m0/large").apply { mkdirs() }
        repeat(14_800) { File(extra, "item_$it.json").writeText("{}") }
        initialBackup()
        bg = true
        val claimsBefore = cloud.claims.get()
        val commitsBefore = cloud.commits.get()
        val walks = AtomicInteger()
        val prunes = AtomicInteger()
        CloudRecovery.testBeforeInventory = { walks.incrementAndGet() }
        CloudArchive.testDuringPrune = { prunes.incrementAndGet() }
        for (trigger in listOf("worker", "scheduled", "request", "worker")) {
            val pass = tick(trigger, seconds = 900)
            assertEquals("DEFER_UNTIL_ACTIVE_USE", pass.budget)
            assertEquals(0L, pass.hashed)
            assertTrue(CloudRecovery.canMonitor())
        }
        assertEquals(4, cloud.claims.get() - claimsBefore)
        assertEquals(commitsBefore, cloud.commits.get())
        assertEquals(0, walks.get())
        assertEquals(0, prunes.get())
        assertFalse(CloudRecovery.requestStorageWalk(c))
        assertPendingWorkIntact()
    }

    @Test fun becomingCachedDuringInventoryKeepsTheGenerationPending() {
        initialBackup()
        val commitsBefore = cloud.commits.get()
        CloudRecovery.testAfterInventoryList = { bg = true }
        val pass = tick("worker", seconds = 900, mutate = true)
        assertEquals("DEFER_UNTIL_ACTIVE_USE", pass.budget)
        assertEquals(0L, pass.hashed)
        assertEquals(commitsBefore, cloud.commits.get())
        assertTrue(File(c.noBackupFilesDir, ChangeJournal.FILE).readText().contains("files/status"))
        assertTrue(CloudRecovery.canMonitor())
        CloudRecovery.resetInventoryHooksForTest()
        bg = false
        assertTrue(tick("worker", seconds = 900).confirmed)
        assertPendingWorkIntact()
    }

    @Test fun becomingCachedDuringUploadKeepsTheOldHeadAndRetriesOnActiveUse() {
        initialBackup()
        val oldHead = cloud.manifest
        val commitsBefore = cloud.commits.get()
        cloud.onPut = { bg = true }
        val pass = tick("worker", seconds = 900, mutate = true)
        assertEquals("DEFER_UNTIL_ACTIVE_USE", pass.budget)
        assertEquals(oldHead, cloud.manifest)
        assertEquals(commitsBefore, cloud.commits.get())
        assertTrue(File(c.noBackupFilesDir, ChangeJournal.FILE).readText().contains("files/status"))
        cloud.onPut = null
        bg = false
        assertTrue(tick("worker", seconds = 900).confirmed)
        assertPendingWorkIntact()
    }

    @Test fun cachedFirstBackupDefersAndActiveUseInitializesNormally() {
        bg = true
        val walks = AtomicInteger()
        CloudRecovery.testBeforeInventory = { walks.incrementAndGet() }
        val pending = tick("worker")
        assertEquals("DEFER_UNTIL_ACTIVE_USE", pending.budget)
        assertEquals(0, walks.get())
        assertEquals(0, cloud.commits.get())
        assertFalse(CloudRecovery.canMonitor())
        bg = false
        initialBackup()
        assertTrue(walks.get() > 0)
        assertPendingWorkIntact()
    }

    @Test fun cachedWorkerStillDetectsAnotherDeviceBeforeMaintenanceDeferral() {
        initialBackup()
        bg = true
        cloud.device = "other-device"
        cloud.leaseUntilWall = wall.get() + 3_600_000
        val commitsBefore = cloud.commits.get()
        val pass = tick("worker")
        assertTrue(pass.outcome.contains("OTHER_DEVICE_ACTIVE"))
        assertFalse(CloudRecovery.canMonitor())
        assertEquals(commitsBefore, cloud.commits.get())
        assertPendingWorkIntact()
    }

    @Test fun failedUploadIsRetriedAfterTheCooldownWithoutLosingPendingWork() {
        initialBackup()
        repeat(9) { tick() } // quiet until the cooldown after the initial backup has elapsed
        val commits0 = cloud.commits.get()
        File(c.filesDir, "research_m0/new_batch.jsonl").writeText("x".repeat(300_000))
        cloud.failPuts.set(1)
        val failed = tick(mutate = true)
        assertEquals("FULL", failed.mode); assertFalse(failed.confirmed)
        assertEquals(commits0, cloud.commits.get())             // no partial checkpoint
        assertTrue(JSONObject(CloudRecovery.status(c)).getString("state").startsWith("PENDING_OR_BLOCKED"))
        val retries = (1..12).map { tick() }
        report("failure_then_retry", listOf(failed) + retries)
        val firstRetry = retries.indexOfFirst { it.mode == "FULL" }
        assertTrue("retry waits for the cooldown, got tick ${firstRetry + 1}", firstRetry + 1 >= 10)
        assertTrue(retries[firstRetry].confirmed)
        assertEquals(commits0 + 1, cloud.commits.get())
        assertTrue(File(c.filesDir, "research_m0/new_batch.jsonl").exists())
        assertPendingWorkIntact()
    }

    @Test fun processRestartDoesNotRestartTheCooldownAndMonitoringResumesWithoutHashing() {
        initialBackup()
        tick(mutate = true) // within cooldown => deferred
        resetProcess()       // process killed (e.g. EXCESSIVE_RESOURCE_USAGE) and restarted
        val first = tick()
        assertEquals("DEFER", first.mode); assertEquals(0L, first.hashed)
        // 1 Dec 2026: the verified baseline is DURABLE, so a restart no longer starts at NO_VERIFIED_BASELINE.
        assertNotEquals("NO_VERIFIED_BASELINE", first.gate)
        // Not re-walked since the restart: reported as pending, never left at the initial sign-in label.
        assertEquals("LOCAL_CHANGES_PENDING_UPLOAD", JSONObject(CloudRecovery.status(c)).getString("state"))
        assertTrue("same-phone verified checkpoint resumes monitoring", CloudRecovery.canMonitor())
        val later = (1..9).map { tick() }
        report("restart_inside_cooldown", listOf(first) + later)
        assertEquals(1, later.count { it.mode == "FULL" })
        // ...and the FULL after the restart hashes only the changed file, not the whole inventory.
        val full = later.first { it.mode == "FULL" }
        assertTrue("hashed=${full.hashed} inventory=$inventoryBytes", full.hashed in 1 until 64 * 1024)
        assertTrue(full.confirmed)
        assertPendingWorkIntact()
    }

    /**
     * Replaces "scrubRunsAtMostOncePerSixHours": the six-hour whole-inventory re-hash is gone. The
     * integrity audit re-verifies the durable baseline in bounded slices instead, and completes full
     * cycles during ordinary operation without ever turning into a FULL checkpoint pass.
     */
    @Test fun integrityAuditReverifiesTheBaselineInBoundedSlicesWithoutFullPasses() {
        initialBackup()
        CloudRecovery.auditSliceBytes = 4L * 1024 * 1024 // ~21 MiB inventory -> several slices per cycle
        val slices = ArrayList<JSONObject>()
        val passes = (1..42).map { tick(seconds = 600).also { // 7 h in 10-minute ticks
            lastPassJson().optString("scrub").takeIf { s -> s.isNotBlank() }?.let { s ->
                slices += JSONObject().also { o -> s.split(',').forEach { kv -> o.put(kv.substringBefore('='), kv.substringAfter('=')) } } }
        } }
        report("unchanged_7h_audit", passes)
        assertEquals(0, passes.count { it.mode == "FULL" })
        assertTrue(passes.all { it.hashed == 0L }) // checkpoint hashing: none; the audit is accounted separately
        assertTrue("slices=${slices.size}", slices.size >= 30)
        // Each slice is bounded: its byte budget plus at most one file (the largest is 512 KiB).
        assertTrue(slices.all { it.getString("bytes").toLong() <= 4L * 1024 * 1024 + 512 * 1024 })
        val cycles = slices.last().getString("cycles").toLong()
        assertTrue("cycles=$cycles", cycles >= 4)
        assertTrue(slices.all { it.getString("mismatch") == "0" })
        println("R3_MEASURE scenario=audit_7h slices=${slices.size} cycles=$cycles bytes_per_slice_max=" +
            slices.maxOf { it.getString("bytes").toLong() } + " inventory_bytes=$inventoryBytes")
    }

    /** The residual gap of a stat signature: an in-place rewrite keeping size, mtime and file key that the
     *  observer also missed. The audit finds it within one cycle and the next pass uploads the new bytes. */
    @Test fun silentSameSignatureRewriteIsFoundByTheAuditAndThenUploaded() {
        initialBackup()
        CloudRecovery.auditSliceBytes = 64L * 1024 * 1024
        val file = File(c.filesDir, "single_leg_v1/positions.json")
        val original = file.readBytes()
        val updated = original.copyOf().also { it[it.size - 2] = 'X'.code.toByte() }
        rewriteKeepingSignature(file, updated) // NO deliverMutation: the observer missed it
        val passes = (1..30).map { tick(seconds = 120) }
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("audit must surface the silent rewrite and a later pass must upload it",
            CloudVault.hash(updated), entries.getJSONObject("files/single_leg_v1/positions.json").getString("sha256"))
        assertTrue(passes.any { it.mode == "FULL" && it.confirmed })
        file.writeBytes(original)
    }

    /** Codex R1 finding R1, end to end: an unreadable file is never reported as verified, does not block
     *  the rest of the checkpoint, keeps its previous verified cloud copy, and recovers when readable. */
    @Test fun anUnreadableFileIsNeverVerifiedStaysPendingAndRecoversWhenReadable() {
        initialBackup()
        CloudRecovery.auditSliceBytes = 64L * 1024 * 1024
        val victim = "files/single_leg_v1/positions.json"
        val before = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries").getJSONObject(victim).getString("sha256")
        CloudRecovery.testReadFault = { it == victim }
        val faulted = (1..20).map { tick(seconds = 120) }
        val audit = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("integrity_audit")
        assertTrue("unresolved=$audit", audit.getInt("unresolved_read_errors") >= 1)
        val cleanBefore = audit.getLong("clean_cycles")
        assertNotEquals("an unreadable file is not a verified checkpoint", "VERIFIED_CHECKPOINT",
            JSONObject(CloudRecovery.status(c)).getString("state"))
        // Another change still checkpoints while the victim stays unreadable.
        File(c.filesDir, "status/tick.json").writeText("{\"n\":\"during-fault\"}"); CloudRecovery.deliverMutation("files/status/tick.json")
        (1..12).forEach { tick(seconds = 120) }
        val mid = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("previous verified copy kept", before, mid.getJSONObject(victim).getString("sha256"))
        assertEquals(CloudVault.hash(File(c.filesDir, "status/tick.json").readBytes()), mid.getJSONObject("files/status/tick.json").getString("sha256"))
        CloudRecovery.testReadFault = null
        val healed = (1..40).map { tick(seconds = 120) }
        report("unreadable_then_recovered", faulted + healed)
        val after = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("integrity_audit")
        assertEquals(0, after.getInt("unresolved_read_errors"))
        assertTrue("a clean cycle only after recovery: $after", after.getLong("clean_cycles") > cleanBefore)
        assertEquals("VERIFIED_CHECKPOINT", JSONObject(CloudRecovery.status(c)).getString("state"))
        assertPendingWorkIntact()
    }

    @Test fun deferredPassesStillDetectAnotherDeviceAndStopMonitoringWithoutCommitting() {
        initialBackup()
        tick(mutate = true) // deferred
        // Another phone claimed and committed (same verified manifest object, next revision) and holds the lease.
        cloud.revision += 1; cloud.device = "other-phone"; cloud.leaseUntilWall = wall.get() + 300_000
        val commits0 = cloud.commits.get()
        val p = tick(mutate = true)
        assertFalse(CloudRecovery.canMonitor())
        assertEquals(commits0, cloud.commits.get())
        assertTrue(p.outcome, p.outcome.contains("CONFLICT") || p.outcome.contains("OTHER_DEVICE"))
        assertPendingWorkIntact()
    }

    @Test fun archivedFilesArePrunedOnlyAfterAConfirmedCheckpointThatStillReferencesThem() {
        initialBackup()
        val dir = File(c.filesDir, CloudArchive.DIRECTORY).apply { mkdirs() }
        File(dir, "a_1.bin").writeText("archived-history")
        File(dir, "a_1.json").writeText("{\"source_path\":\"x\"}")
        CloudRecovery.deliverMutation("files/${CloudArchive.DIRECTORY}") // the outbox write is observed
        (1..10).forEach { tick() } // reach the end of the cooldown
        assertFalse(File(dir, "a_1.bin").exists())
        val manifest = JSONObject(String(cloud.objects.getValue(cloud.manifest!!)))
        assertTrue(manifest.getJSONObject("entries").has("files/${CloudArchive.DIRECTORY}/a_1.bin")) // remote reference kept
        val commitsAfterPrune = cloud.commits.get()
        // The post-prune baseline is the remaining signature: an unchanged inventory does not scan again,
        // and a later FULL (none here) would republish the same archive references, not an A/B flip.
        val after = (1..30).map { tick() }
        report("archive_prune", after)
        assertEquals(0, after.count { it.mode == "FULL" })
        assertTrue(after.all { it.mode == "SKIP" && it.hashed == 0L })
        assertEquals(commitsAfterPrune, cloud.commits.get())
        assertTrue(JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
            .has("files/${CloudArchive.DIRECTORY}/a_1.bin"))
        assertPendingWorkIntact()
    }

    @Test fun interruptedPruneResumesWithoutAFullScanAndKeepsRemoteReferences() {
        initialBackup()
        val dir = File(c.filesDir, CloudArchive.DIRECTORY).apply { mkdirs() }
        File(dir, "a_1.bin").writeText("archived-history")
        File(dir, "a_1.json").writeText("{\"source_path\":\"x\"}")
        CloudRecovery.deliverMutation("files/${CloudArchive.DIRECTORY}") // the outbox write is observed
        (1..10).forEach { tick() }
        assertFalse(File(dir, "a_1.bin").exists())
        // Simulate a crash after only one of the two acknowledged files was removed.
        File(dir, "a_1.bin").writeText("archived-history")
        val commits0 = cloud.commits.get()
        val p = tick()
        assertEquals(0L, p.hashed)
        assertFalse(File(dir, "a_1.bin").exists())
        assertEquals(commits0, cloud.commits.get())
        val later = (1..10).map { tick() }
        report("interrupted_prune_resume", listOf(p) + later)
        assertTrue(later.all { it.mode == "SKIP" && it.hashed == 0L })
        assertTrue(JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
            .has("files/${CloudArchive.DIRECTORY}/a_1.bin"))
        assertPendingWorkIntact()
    }

    @Test fun persistentWebCaptureFailureDoesNotRescanEveryTickAndRecoversWhenTheFlagClears() {
        initialBackup()
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit().putBoolean("web_capture_failed", true).commit()
        val first = tick()
        assertEquals("FULL", first.mode) // one immediate attempt after the prerequisite appears
        val rest = (1..9).map { tick() }
        report("persistent_web_capture_failed", listOf(first) + rest)
        assertTrue(rest.all { it.mode == "DEFER" && it.hashed == 0L && it.budget.startsWith("DEFER_COOLDOWN_") })
        assertPendingWorkIntact()
        // After the cooldown a single bounded retry is allowed, then backoff resumes.
        val retryWindow = (1..10).map { tick() }
        assertEquals(1, retryWindow.count { it.mode == "FULL" })
        assertEquals("FULL", retryWindow.first().mode)
        assertTrue(retryWindow.drop(1).all { it.mode == "DEFER" && it.hashed == 0L })
        c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).edit().putBoolean("web_capture_failed", false).commit()
        val recovered = tick(mutate = true)
        assertEquals("FULL", recovered.mode)
        assertTrue(recovered.confirmed)
        assertPendingWorkIntact()
    }

    @Test fun storageWalkRunsOffTheRecoveryMonitorAndReportsIncompleteWalks() {
        initialBackup()
        val many = File(c.filesDir, "many").apply { mkdirs() }
        for (i in 0 until 5_000) File(many, "f$i").writeText("x")
        val started = System.nanoTime()
        assertTrue(CloudRecovery.requestStorageWalk(c))
        val passes = (1..3).map { tick() } // runPass is not blocked by the walk
        val returnedMs = (System.nanoTime() - started) / 1_000_000
        var storage: JSONObject? = null
        repeat(200) { if (storage == null) { Thread.sleep(50); storage = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").optJSONObject("storage") } }
        assertNotNull(storage)
        val files = storage!!.getJSONObject("files")
        assertFalse(files.getBoolean("incomplete")); assertEquals(0, files.getInt("failures"))
        assertTrue(files.getLong("elapsed_ms") < RecoveryDiagnostics.WALK_BUDGET_MS)
        println("R2_MEASURE scenario=storage_walk files=${files.getLong("files")} walk_ms=${files.getLong("elapsed_ms")} passes_meanwhile=${passes.size} returned_ms=$returnedMs")
        assertTrue(CloudRecovery.canMonitor())
    }

    @Test fun logsTabExportCarriesABoundedDiagnosticSnapshotAndAFreshStorageBreakdown() {
        // Previous workloads can leave storage output from a different simulated process and
        // monotonic epoch. Establish a fresh fixture without changing production throttling.
        CloudRecovery.resetStorageDiagnosticsForTest()
        initialBackup()
        tick(mutate = true) // a deferred pass, so the snapshot shows the budget decision
        CloudRecovery.resetStorageDiagnosticsForTest()
        com.marketradar.app.util.LogBuffer.clear()
        fun lines(prefix: String) = com.marketradar.app.util.LogBuffer.snapshot(null).filter { it.tag == "CloudRecovery" && it.message.startsWith(prefix) }
        val before = lines("RECOVERY_DIAG_SNAPSHOT").size
        CloudRecovery.exportDiagnostics(c)            // what NativeBridge.getLogBuffer now does first
        CloudRecovery.exportDiagnostics(c)            // a Logs-tab refresh within the minute adds nothing
        val snaps = lines("RECOVERY_DIAG_SNAPSHOT")
        assertEquals(before + 1, snaps.size)
        val json = JSONObject(snaps.first().message.removePrefix("RECOVERY_DIAG_SNAPSHOT "))
        assertEquals("mr.recovery_diag.v1", json.getString("schema"))
        assertEquals("DEFER", json.getJSONObject("last_pass").getString("mode"))
        assertTrue(snaps.first().message.length <= 12_000 + 64)
        CloudRecovery.awaitStorageDiagnosticsForTest() // STORAGE_BREAKDOWN appears before RAW_OUTBOX_STATS
        val storage = lines("STORAGE_BREAKDOWN root=files").single().message
        assertTrue(storage, storage.contains("incomplete=no") && storage.contains("research_m0="))
        assertFalse(storage.contains("row_")); assertFalse(storage.contains(c.filesDir.absolutePath))
        val raw = lines("RAW_OUTBOX_STATS").single().message
        assertTrue(raw, "pending=1" in raw.split(' ') && "metadata=1" in raw.split(' ')
            && "acknowledged=0" in raw.split(' ') && "truncated=false" in raw.split(' '))
        val actual = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics")
            .getJSONObject("storage").getJSONObject("raw_outbox")
        assertEquals(1, actual.getInt("pending")); assertEquals(1, actual.getInt("metadata_files"))
        assertEquals(0, actual.getInt("acknowledged")); assertFalse(actual.getBoolean("truncated"))
        mono.addAndGet(61_000)
        CloudRecovery.exportDiagnostics(c)
        assertEquals(before + 2, lines("RECOVERY_DIAG_SNAPSHOT").size)
        val about = CloudRecovery.aboutSummary(c)
        assertTrue(about, about.contains("Recovery: rev 1") && about.contains("last pass: DEFER") && about.contains("files dir: "))
    }

    /** Same-length rewrite with the original mtime restored: the stat signature is unchanged, so only the mutation counter is dirty. */
    private fun rewriteKeepingSignature(file: File, newBytes: ByteArray) {
        val path = file.toPath()
        val before = Files.readAttributes(path, BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
        assertEquals(before.size(), newBytes.size.toLong())
        val sig = RecoveryPassGate.fileSignature(file)
        file.writeBytes(newBytes)
        Files.setLastModifiedTime(path, before.lastModifiedTime())
        assertEquals("signature must stay the same so only the mutation signal is dirty", sig, RecoveryPassGate.fileSignature(file))
    }

    @Test fun sameLengthRewriteWithRestoredMtimeCannotSkipAndIsLaterVerified() {
        initialBackup()
        val file = File(c.filesDir, "status/tick.json")
        val original = file.readBytes()
        val updated = ByteArray(original.size) { i -> if (i == 0) (original[0] + 1).toByte() else original[i] }
        rewriteKeepingSignature(file, updated)
        CloudRecovery.deliverMutation("files/status")
        val first = tick()
        assertNotEquals(RecoveryPassGate.SKIP, first.gate)
        assertNotEquals("SKIP", first.mode)
        val later = (1..12).map { tick() }
        val confirmed = (listOf(first) + later).firstOrNull { it.mode == "FULL" && it.confirmed }
        assertNotNull(confirmed)
        report("same_length_mtime_restored", listOf(first) + later)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals(CloudVault.hash(updated), entries.getJSONObject("files/status/tick.json").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun anObservedSameSignatureRewriteIsBackedUpAfterARestartFromTheDurableJournal() {
        initialBackup()
        (1..10).forEach { tick() }
        val file = File(c.filesDir, "status/tick.json")
        val original = file.readBytes()
        val updated = ByteArray(original.size) { i -> if (i == 0) (original[0] + 3).toByte() else original[i] }
        rewriteKeepingSignature(file, updated)
        CloudRecovery.deliverMutation("files/status/tick.json") // the observer names the exact file
        assertTrue(File(c.noBackupFilesDir, ChangeJournal.FILE).isFile)
        resetProcess() // ... and the process dies before any pass ran
        val after = (1..12).map { tick() }
        report("journal_survives_restart", after)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals(CloudVault.hash(updated), entries.getJSONObject("files/status/tick.json").getString("sha256"))
        assertTrue("only the journaled file is re-hashed", after.sumOf { it.hashed } <= file.length())
        assertFalse(File(c.noBackupFilesDir, ChangeJournal.FILE).exists())
        assertPendingWorkIntact()
    }

    private fun journalStatus() = JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("change_journal")
    private fun baselineFile() = File(c.noBackupFilesDir, RecoveryBaseline.FILE)

    /** Codex R1 finding R3: a write the journal could not record must not be lost to a restart. */
    @Test fun aJournalWriteFailureSuspendsTheDurableBaselineSoARestartCannotReuseAStaleHash() {
        initialBackup()
        (1..10).forEach { tick() }
        assertTrue(baselineFile().isFile)
        val file = File(c.filesDir, "single_leg_v1/positions.json")
        val updated = file.readBytes().copyOf().also { it[it.size - 2] = 'Y'.code.toByte() }
        ChangeJournal.testFailWrites = true // storage full / unavailable
        rewriteKeepingSignature(file, updated)
        CloudRecovery.deliverMutation("files/single_leg_v1/positions.json") // observed, but cannot be recorded
        assertTrue(journalStatus().getBoolean("degraded"))
        assertFalse("the durable baseline no longer vouches for this path", baselineFile().exists())
        resetProcess() // the process dies before any pass ran
        val after = (1..12).map { tick() }
        report("journal_write_failure_restart", after)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("the unrecorded same-signature write is backed up", CloudVault.hash(updated),
            entries.getJSONObject("files/single_leg_v1/positions.json").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun inProcessTheUnrecordedPathIsForcedAndTheBaselineReturnsOnceTheJournalWorks() {
        initialBackup()
        (1..10).forEach { tick() }
        val file = File(c.filesDir, "status/tick.json")
        val updated = file.readBytes().copyOf().also { it[0] = (it[0] + 5).toByte() }
        ChangeJournal.testFailWrites = true
        rewriteKeepingSignature(file, updated)
        CloudRecovery.deliverMutation("files/status/tick.json")
        val during = (1..12).map { tick() }
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("forced from memory in this process", CloudVault.hash(updated), entries.getJSONObject("files/status/tick.json").getString("sha256"))
        assertFalse("still suspended while the journal fails", baselineFile().exists())
        ChangeJournal.testFailWrites = false
        val healed = (1..12).map { tick() }
        report("journal_failure_in_process", during + healed)
        assertFalse(journalStatus().getBoolean("degraded"))
        assertTrue("the durable baseline is written again", baselineFile().isFile)
        resetProcess()
        val restarted = (1..12).map { tick() }
        assertTrue("and reused after a restart", restarted.sumOf { it.hashed } < inventoryBytes / 10)
        assertPendingWorkIntact()
    }

    /** The asynchronous window: the write lands, the observer event dies with the process. A same-size
     *  rewrite within the same mtime tick as the hash is re-hashed after the restart (racily clean). */
    @Test fun aRacilyCleanEntryIsReHashedAfterARestart() {
        val file = File(c.filesDir, "single_leg_v1/positions.json")
        CloudRecovery.fsClock = { file.lastModified() + 500 } // hashed half a second after its last write
        initialBackup()
        CloudRecovery.fsClock = { System.currentTimeMillis() + 60_000 }
        val updated = file.readBytes().copyOf().also { it[it.size - 2] = 'Z'.code.toByte() }
        rewriteKeepingSignature(file, updated) // no deliverMutation: the event was lost
        resetProcess()
        val after = (1..12).map { tick() }
        report("racy_after_restart", after)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals(CloudVault.hash(updated), entries.getJSONObject("files/single_leg_v1/positions.json").getString("sha256"))
        // Re-hashed once, then no longer racy.
        resetProcess()
        assertEquals(0L, (1..12).map { tick() }.sumOf { it.hashed })
        assertPendingWorkIntact()
    }

    /** Codex R2-A, end to end: a second observed write to a path, landing AFTER the committing pass took
     *  its journal snapshot, must survive that pass's consume and reach the next committed head, including
     *  across a restart. The rewrite keeps the stat signature, so only the journal can catch it. */
    @Test fun aSecondWriteToACommittedPathAfterTheSnapshotReachesTheNextHead() {
        initialBackup()
        (1..10).forEach { tick() }
        val p = File(c.filesDir, "research_m0/gen.json")
        val genA = ByteArray(4096) { 'A'.code.toByte() }
        val genB = ByteArray(4096) { 'B'.code.toByte() }
        p.writeBytes(genA); CloudRecovery.deliverMutation("files/research_m0/gen.json")
        // While this pass is uploading gen A (its chunk bytes already read), the file is rewritten to gen B,
        // keeping its signature, and the second observer event is delivered — after the gate snapshot.
        var once = true
        cloud.onPut = {
            if (once) { once = false
                rewriteKeepingSignature(p, genB)
                CloudRecovery.deliverMutation("files/research_m0/gen.json")
            }
        }
        val commit = tick()
        cloud.onPut = null
        assertTrue("gen A committed", commit.confirmed)
        val a = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
            .getJSONObject("files/research_m0/gen.json").getString("sha256")
        assertEquals("the committed generation is A, the bytes that were hashed", CloudVault.hash(genA), a)
        resetProcess() // the process dies right after consuming the gen-A snapshot
        val after = (1..12).map { tick() }
        report("second_write_after_snapshot", listOf(commit) + after)
        val b = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
            .getJSONObject("files/research_m0/gen.json").getString("sha256")
        assertEquals("gen B is caught by the durable journal and reaches the next head", CloudVault.hash(genB), b)
        assertPendingWorkIntact()
    }

    /** Codex R2B-A, end to end: when the committing pass's journal snapshot is an overflow marker, a
     *  second same-signature write observed after that snapshot must still reach the next head, and an
     *  unrelated pending path committed in the same pass must be preserved. */
    @Test fun aSecondWriteUnderAnOverflowSnapshotReachesTheNextHead() {
        initialBackup()
        (1..10).forEach { tick() }
        val p = File(c.filesDir, "research_m0/gen.json")
        val genA = ByteArray(4096) { 'A'.code.toByte() }
        val genB = ByteArray(4096) { 'B'.code.toByte() }
        p.writeBytes(genA); CloudRecovery.deliverMutation("files/research_m0/gen.json")
        tick() // P committed as gen A
        (1..10).forEach { tick() } // let the cooldown from that FULL pass expire
        // An unrelated pending change, and a journal that has overflowed (re-hash everything this pass).
        val q = File(c.filesDir, "research_m0/unrelated.json").apply { writeText("Q-pending") }
        CloudRecovery.deliverMutation("files/research_m0/unrelated.json")
        File(c.noBackupFilesDir, ChangeJournal.FILE).writeText(ChangeJournal.HEADER + "\n" + ChangeJournal.OVERFLOW + "\n")
        var once = true
        cloud.onPut = {
            if (once) { once = false
                rewriteKeepingSignature(p, genB) // same-signature gen B, observed after the gate snapshot
                CloudRecovery.deliverMutation("files/research_m0/gen.json")
            }
        }
        val commit = tick()
        cloud.onPut = null
        assertTrue("the overflow pass committed", commit.confirmed)
        val mid = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("gen A is what was hashed under the overflow snapshot", CloudVault.hash(genA),
            mid.getJSONObject("files/research_m0/gen.json").getString("sha256"))
        assertEquals("the unrelated pending path is committed", CloudVault.hash("Q-pending".toByteArray()),
            mid.getJSONObject("files/research_m0/unrelated.json").getString("sha256"))
        resetProcess() // restart after consuming the overflow snapshot
        val after = (1..12).map { tick() }
        report("second_write_under_overflow", listOf(commit) + after)
        val head = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("gen B survives the overflow snapshot and reaches the next head", CloudVault.hash(genB),
            head.getJSONObject("files/research_m0/gen.json").getString("sha256"))
        assertEquals("the unrelated path is still intact", CloudVault.hash("Q-pending".toByteArray()),
            head.getJSONObject("files/research_m0/unrelated.json").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun aJournalOverflowReHashesEverythingOnceAndThenSettles() {
        initialBackup()
        (1..10).forEach { tick() }
        File(c.noBackupFilesDir, ChangeJournal.FILE).writeText(ChangeJournal.OVERFLOW + "\n")
        resetProcess()
        val after = (1..12).map { tick() }
        report("journal_overflow", after)
        assertTrue(after.sumOf { it.hashed } >= inventoryBytes)
        assertTrue(after.sumOf { it.hashed } < 2 * inventoryBytes + 1_000_000)
        assertFalse(File(c.noBackupFilesDir, ChangeJournal.FILE).exists())
        assertEquals(0L, (1..20).map { tick() }.sumOf { it.hashed })
        assertPendingWorkIntact()
    }

    @Test fun unrelatedWriteDuringPruneStaysDirty() {
        initialBackup()
        val dir = File(c.filesDir, CloudArchive.DIRECTORY).apply { mkdirs() }
        File(dir, "a_1.bin").writeText("archived-history")
        File(dir, "a_1.json").writeText("{\"source_path\":\"x\"}")
        CloudRecovery.deliverMutation("files/${CloudArchive.DIRECTORY}") // the outbox write is observed
        (1..10).forEach { tick() }
        assertFalse(File(dir, "a_1.bin").exists())
        File(dir, "a_1.bin").writeText("archived-history") // leftover, as if prune was interrupted
        val file = File(c.filesDir, "status/tick.json")
        val original = file.readBytes()
        val updated = ByteArray(original.size) { i -> if (i == 0) (original[0] + 2).toByte() else original[i] }
        CloudArchive.testDuringPrune = {
            rewriteKeepingSignature(file, updated)
            CloudRecovery.deliverMutation("files/status")
        }
        val first = tick()
        assertFalse(File(dir, "a_1.bin").exists()) // prune still finished
        assertNotEquals(RecoveryPassGate.SKIP, first.gate)
        assertNotEquals("SKIP", first.mode)
        val later = (1..12).map { tick() }
        val confirmed = (listOf(first) + later).firstOrNull { it.mode == "FULL" && it.confirmed }
        assertNotNull(confirmed)
        report("unrelated_write_during_prune", listOf(first) + later)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals(CloudVault.hash(updated), entries.getJSONObject("files/status/tick.json").getString("sha256"))
        assertTrue(entries.has("files/${CloudArchive.DIRECTORY}/a_1.bin"))
        assertPendingWorkIntact()
    }


    private fun lastPassJson(): JSONObject =
        JSONObject(CloudRecovery.status(c)).getJSONObject("diagnostics").getJSONObject("last_pass")

    private fun cacheFile(): File = File(c.filesDir, "evaluation_local_cache/brain_snapshots_2026-11-01.jsonl")

    /** Restore [victim] before each walk, then delete it after the list so every attempt races. */
    private fun keepListStatRace(victim: File, bytes: ByteArray) {
        CloudRecovery.testBeforeInventory = {
            victim.parentFile!!.mkdirs()
            if (!victim.exists()) victim.writeBytes(bytes)
        }
        CloudRecovery.testAfterInventoryList = { listed ->
            listed.firstOrNull { it.name == victim.name }?.delete()
            CloudRecovery.deliverMutation("files/race") // the delete is an observer event
        }
        CloudRecovery.deliverMutation("files/race") // the writer that races the walk also signals
    }

    /** PHONE-OBSERVED analogue: a listed file is deleted before it is statted (gate-stage NoSuchFileException). */
    @Test fun vanishedFileBetweenListAndStatDefersWithoutCommitOrHash() {
        initialBackup()
        // 1 Dec 2026: inside the post-backup cooldown no walk happens at all, so the race cannot even
        // occur there. Reach a tick that does walk; every guarantee below is unchanged.
        (1..10).forEach { tick() }
        val victim = cacheFile()
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        keepListStatRace(victim, copy)
        val p = tick()
        assertEquals("DEFER", p.mode)
        assertEquals("INVENTORY_UNSTABLE", p.gate)
        assertEquals(0L, p.hashed)
        assertFalse(p.confirmed)
        assertEquals(commits0, cloud.commits.get())
        val j = lastPassJson()
        assertEquals("signature", j.getString("error_stage"))
        assertEquals("files/evaluation_local_cache", j.getString("error_store"))
        assertEquals("NoSuchFileException", j.getString("error_class"))
        assertFalse(j.optBoolean("commit_attempted"))
        assertEquals("INVENTORY_UNSTABLE", JSONObject(CloudRecovery.status(c)).getString("state"))
        CloudRecovery.resetInventoryHooksForTest()
        victim.parentFile!!.mkdirs(); victim.writeBytes(copy)
        assertPendingWorkIntact()
    }

    /** First attempt vanishes mid-replace; the in-pass retry sees the replacement and may complete. */
    @Test fun atomicReplaceBetweenListAndStatRetriesThenCompletesWithFullContent() {
        initialBackup()
        (1..10).forEach { tick() } // cooldown after the initial FULL has elapsed
        val victim = cacheFile()
        val original = victim.readBytes()
        val replacement = ("replaced-" + "y".repeat(1024)).toByteArray()
        var lists = 0
        CloudRecovery.testAfterInventoryList = { listed ->
            lists++
            if (lists == 1) {
                val file = listed.first { it.name == victim.name }
                file.delete()
            }
        }
        CloudRecovery.testBeforeInventory = {
            if (lists >= 1 && !victim.exists()) victim.writeBytes(replacement)
        }
        val commits0 = cloud.commits.get()
        CloudRecovery.deliverMutation("files/evaluation_local_cache") // the replacing writer is observed
        val p = tick()
        CloudRecovery.resetInventoryHooksForTest()
        assertTrue("lists=$lists pass=$p", lists >= 2)
        assertEquals("FULL", p.mode)
        assertTrue("$p", p.confirmed)
        assertEquals(commits0 + 1, cloud.commits.get())
        assertTrue(p.hashed > 0L)
        assertPendingWorkIntact()
        victim.writeBytes(original)
    }

    /** EvaluationLocalCache-style prune during the gate: delete after list, never commit a mixed walk. */
    @Test fun pruneRaceDuringGateDefersAndLeavesPendingWorkIntact() {
        initialBackup()
        // 1 Dec 2026: inside the post-backup cooldown no walk happens at all, so the race cannot even
        // occur there. Reach a tick that does walk; every guarantee below is unchanged.
        (1..10).forEach { tick() }
        val victim = cacheFile()
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        keepListStatRace(victim, copy)
        val p = tick()
        assertEquals("DEFER", p.mode)
        assertEquals("INVENTORY_UNSTABLE", p.gate)
        assertEquals(0L, p.hashed)
        assertEquals(commits0, cloud.commits.get())
        CloudRecovery.resetInventoryHooksForTest()
        victim.writeBytes(copy)
        assertPendingWorkIntact()
    }

    @Test fun repeatedInventoryFailuresBackOffAndDoNotHash() {
        initialBackup()
        // 1 Dec 2026: inside the post-backup cooldown no walk happens at all, so the race cannot even
        // occur there. Reach a tick that does walk; every guarantee below is unchanged.
        (1..10).forEach { tick() }
        val victim = cacheFile()
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        keepListStatRace(victim, copy)
        val first = tick()
        assertEquals("DEFER", first.mode)
        assertEquals("INVENTORY_UNSTABLE", first.gate)
        assertEquals(0L, first.hashed)
        val rest = (1..9).map { tick() }
        report("inventory_unstable_backoff", listOf(first) + rest)
        assertTrue(rest.all { it.mode == "DEFER" && it.hashed == 0L && it.budget.startsWith("DEFER_COOLDOWN_") })
        assertTrue(rest.all { it.gate == "INVENTORY_UNSTABLE" })
        assertEquals(commits0, cloud.commits.get())
        CloudRecovery.resetInventoryHooksForTest()
        victim.parentFile!!.mkdirs(); victim.writeBytes(copy)
        assertPendingWorkIntact()
    }

    @Test fun eventualCompleteRecoveryAfterInventoryStabilizes() {
        initialBackup()
        // 1 Dec 2026: inside the post-backup cooldown no walk happens at all, so the race cannot even
        // occur there. Reach a tick that does walk; every guarantee below is unchanged.
        (1..10).forEach { tick() }
        val victim = cacheFile()
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        keepListStatRace(victim, copy)
        val first = tick()
        assertEquals("INVENTORY_UNSTABLE", first.gate)
        (1..9).forEach { tick() } // still in cooldown
        CloudRecovery.resetInventoryHooksForTest()
        victim.parentFile!!.mkdirs(); victim.writeBytes(copy)
        val later = mutableListOf<Pass>()
        var recovered: Pass? = null
        for (i in 1..16) {
            val p = tick(mutate = true)
            later += p
            if (p.mode == "FULL" && p.confirmed) { recovered = p; break }
        }
        report("inventory_unstable_recovery", later)
        assertNotNull("expected a confirmed FULL after the inventory stabilized, got $later", recovered)
        assertTrue(recovered!!.hashed > 0L)
        assertTrue(cloud.commits.get() >= commits0 + 1)
        assertPendingWorkIntact()
        assertEquals(1_200, File(c.filesDir, "research_m0").walkTopDown().count { it.isFile && it.name.startsWith("row_") })
        assertTrue(victim.exists())
        assertEquals(copy.toList(), victim.readBytes().toList())
    }

    @Test fun neverCommitsAnIncompleteInventoryWhenTheWalkKeepsRacing() {
        initialBackup()
        // 1 Dec 2026: inside the post-backup cooldown no walk happens at all, so the race cannot even
        // occur there. Reach a tick that does walk; every guarantee below is unchanged.
        (1..10).forEach { tick() }
        val victim = cacheFile()
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        keepListStatRace(victim, copy)
        val passes = (1..20).map {
            val p = tick()
            assertFalse(lastPassJson().optBoolean("commit_attempted"))
            p
        }
        report("inventory_unstable_no_commit", passes)
        assertTrue(passes.all { it.mode == "DEFER" && it.hashed == 0L && !it.confirmed })
        assertEquals(commits0, cloud.commits.get())
        CloudRecovery.resetInventoryHooksForTest()
        victim.parentFile!!.mkdirs(); victim.writeBytes(copy)
        assertPendingWorkIntact()
    }

    // ======================================================================= R6 G7
    // Real CloudRecovery.runPass + real EvaluationStore migrator: no checkpoint may commit a
    // mixed generation or a temp, activation never overlaps a pass, races back off boundedly.
    private val evalDate = "2026-11-10"
    private fun evalDir() = File(c.filesDir, "day_evaluation")
    private fun evalJournal() = EvaluationStorageMigrator.journalDir(c)
    private fun seedEvaluation(): Map<String, ByteArray> {
        val rnd = java.util.Random(11)
        return listOf("snapshots", "chain_filtered_v3", "outcomes").associate { fam ->
            val bytes = ("[" + (0 until 1500).joinToString(",") { "{\"id\":$it,\"p\":\"${(0 until 90).map { 'a' + rnd.nextInt(26) }.joinToString("")}\"}" } + "]").toByteArray()
            val f = File(evalDir(), "${fam}_$evalDate.json").apply { parentFile!!.mkdirs(); writeBytes(bytes) }
            f.setLastModified(wall.get() - 72L * 3600_000L)
            f.name to bytes
        }
    }
    private fun migrate(): EvaluationStore.Report = EvaluationStore.Migrator.runOnce(
        evalDir(), evalJournal(), "2026-11-29", { false }, clock = { System.nanoTime() / 1_000_000 }, wallClockMs = { wall.get() },
        cfg = EvaluationStore.Config(sliceBytes = 32 * 1024, minSliceBytes = 16 * 1024, lowDiskReserveBytes = 0))
    private fun manifestEntries(): JSONObject = JSONObject(String(cloud.objects[cloud.manifest]!!, Charsets.UTF_8)).getJSONObject("entries")
    private fun evalEntries() = manifestEntries().keys().asSequence().filter { it.startsWith("files/day_evaluation/") }.toSortedSet()
    private fun restoredBytes(path: String): ByteArray = java.io.ByteArrayOutputStream().also { out ->
        CloudVault(cloud).restore(manifestEntries().getJSONObject(path), out) }.toByteArray()
    private fun tickUntilConfirmedFull(max: Int = 30): Pass {
        repeat(max) { val p = tick(mutate = true); if (p.mode == "FULL" && p.confirmed) return p }
        fail("no confirmed FULL within $max ticks"); error("unreachable")
    }

    @Test fun g7_activationNeverOverlapsAFullPassAndTheGzGenerationIsCheckpointedWithoutTemps() {
        val seeded = seedEvaluation()
        initialBackup()
        assertEquals(seeded.keys.map { "files/day_evaluation/$it" }.toSortedSet(), evalEntries())
        (1..10).forEach { tick() } // past the cooldown
        val inPass = mutableListOf<EvaluationStore.Report>()
        CloudRecovery.testAfterInventoryList = { _ ->
            if (inPass.isEmpty()) {
                // Migrator on another thread while the pass holds the inventory guard (read side).
                val t = Thread { repeat(400) { val r = migrate(); inPass += r; if (r.outcome != "PROGRESS" && r.outcome != "BUDGET") return@Thread } }
                t.start(); t.join(60_000)
            }
        }
        val p = tickUntilConfirmedFull()
        CloudRecovery.resetInventoryHooksForTest()
        assertEquals("activation must defer while a pass runs: $inPass", "DEFER_CLOUD_PASS", inPass.last().outcome)
        seeded.forEach { (name, bytes) -> assertArrayEquals(bytes, File(evalDir(), name).readBytes()) }
        assertTrue("temp exists but is never portable", evalDir().listFiles()!!.any { it.name.endsWith(EvaluationStore.TMP_SUFFIX) })
        assertTrue(p.confirmed)
        assertTrue(evalEntries().none { it.endsWith(".tmp") })
        // A FULL pass while the verified temp sits on disk: still no temp in the manifest.
        tickUntilConfirmedFull()
        assertTrue(evalEntries().none { it.endsWith(".tmp") })
        // Outside any pass the migrator activates; run it to idle.
        var guard = 0
        while (guard++ < 400) { val r = migrate(); if (r.outcome == "IDLE") break }
        seeded.forEach { (name, bytes) ->
            assertFalse(File(evalDir(), name).exists())
            assertArrayEquals(bytes, EvaluationStore.openGzipExact(File(evalDir(), "$name.gz")).use { it.readBytes() })
        }
        val commits0 = cloud.commits.get()
        val full = tickUntilConfirmedFull()
        assertTrue(full.hashed > 0L)
        assertEquals(commits0 + 1, cloud.commits.get())
        val entries = evalEntries()
        println("R6_MEASURE scenario=g7_checkpoint eval_entries=$entries")
        val plainLeft = entries.filter { !it.endsWith(".gz") }
        // Either dropped from the manifest or retained only as an archived remote reference; never a live mixed pair.
        seeded.keys.forEach { name ->
            assertTrue(entries.contains("files/day_evaluation/$name.gz"))
            val gz = restoredBytes("files/day_evaluation/$name.gz")
            assertArrayEquals(seeded[name], EvaluationStore.openGzipExact(File.createTempFile("r6g", ".gz").apply { writeBytes(gz) }).use { it.readBytes() })
        }
        assertTrue("no plain generation published beside its gz: $plainLeft", plainLeft.isEmpty())
        assertPendingWorkIntact()
    }

    @Test fun g7_writerRepresentationSwitchDuringTheWalkNeverCommitsAMixedGeneration() {
        val seeded = seedEvaluation()
        var guard = 0
        while (guard++ < 400) { val r = migrate(); if (r.outcome == "IDLE") break }
        initialBackup()
        assertTrue(evalEntries().all { it.endsWith(".gz") })
        (1..10).forEach { tick() }
        // A historical rerun pins the date right after the list: gz -> plain switch mid-walk.
        var switched = 0
        CloudRecovery.testAfterInventoryList = { _ ->
            if (switched++ == 0) EvaluationStore.withWrite(evalDir(), evalJournal(), evalDate) { }
        }
        val commits0 = cloud.commits.get()
        val passes = mutableListOf<Pass>()
        for (i in 1..30) {
            val p = tick(mutate = true); passes += p
            assertFalse("never a mixed manifest", evalEntries().let { e -> e.any { it.endsWith(".gz") } && e.any { !it.endsWith(".gz") } })
            if (p.mode == "FULL" && p.confirmed && cloud.commits.get() > commits0) break
        }
        CloudRecovery.resetInventoryHooksForTest()
        report("g7_representation_switch", passes)
        val entries = evalEntries()
        assertEquals(seeded.keys.map { "files/day_evaluation/$it" }.toSortedSet(), entries)
        seeded.forEach { (name, bytes) -> assertArrayEquals(bytes, restoredBytes("files/day_evaluation/$name")) }
        assertPendingWorkIntact()
    }

    @Test fun g7_gzVanishingBetweenListAndStatBacksOffBoundedlyThenCheckpoints() {
        val seeded = seedEvaluation()
        var guard = 0
        while (guard++ < 400) { val r = migrate(); if (r.outcome == "IDLE") break }
        initialBackup()
        (1..10).forEach { tick() } // past the cooldown: the race needs a walk (1 Dec 2026)
        val victim = File(evalDir(), "outcomes_$evalDate.json.gz")
        val copy = victim.readBytes()
        val commits0 = cloud.commits.get()
        val claims0 = cloud.claims.get()
        keepListStatRace(victim, copy)
        val racing = (1..12).map { tick() }
        report("g7_gz_list_stat_race", racing)
        assertTrue(racing.all { it.mode == "DEFER" && it.hashed == 0L && !it.confirmed })
        assertEquals("INVENTORY_UNSTABLE", racing.first().gate)
        // Bounded backoff: over 12 ticks (6 min) at most one walk per >= 5 min cooldown window (+ the first).
        val attempts = racing.count { !it.budget.startsWith("DEFER_COOLDOWN_") }
        assertTrue("attempts=$attempts budgets=${racing.map { it.budget }}", attempts in 1..2)
        assertEquals(commits0, cloud.commits.get())
        assertEquals("files/day_evaluation", lastPassJson().optString("error_store").ifBlank { "files/day_evaluation" })
        assertTrue("lease/owner claim still exercised", cloud.claims.get() > claims0)
        CloudRecovery.resetInventoryHooksForTest()
        if (!victim.exists()) victim.writeBytes(copy)
        val full = tickUntilConfirmedFull()
        assertTrue(full.hashed > 0L)
        assertArrayEquals(seeded["outcomes_$evalDate.json"], EvaluationStore.openGzipExact(
            File.createTempFile("r6g", ".gz").apply { writeBytes(restoredBytes("files/day_evaluation/outcomes_$evalDate.json.gz")) }).use { it.readBytes() })
        assertPendingWorkIntact()
    }

    @Test fun g7_otherDeviceLeaseStillBlocksCommitWhileMigrationIsPending() {
        seedEvaluation()
        initialBackup()
        cloud.device = "other-device"; cloud.leaseUntilWall = wall.get() + 3_600_000L
        val commits0 = cloud.commits.get()
        val passes = (1..6).map { tick(mutate = true) }
        assertEquals(commits0, cloud.commits.get())
        assertTrue(passes.none { it.confirmed })
        var guard = 0
        while (guard++ < 400) { val r = migrate(); if (r.outcome == "IDLE") break }
        assertEquals(commits0, cloud.commits.get())
    }

    @Test fun coldHistoryStaysInConfirmedHeadAcrossLaterFullPassAndHydratesForWriter() {
        val date = "2026-10-01"
        val plain = File(c.filesDir, "day_evaluation/snapshots_$date.json")
        plain.parentFile!!.mkdirs()
        val gz = File(plain.path + ".gz")
        val original = "[{\"id\":1,\"history\":\"retained\"}]".toByteArray()
        java.util.zip.GZIPOutputStream(gz.outputStream()).use { it.write(original) }
        gz.setLastModified(wall.get() - 4 * 86400000L)
        val reportFile = File(c.filesDir,"day_evaluation/teacher_research_$date.json")
        reportFile.writeText(JSONObject().put("ok",true).put("session_date",date).put("proof","original report").toString())
        reportFile.setLastModified(wall.get() - 4 * 86400000L)
        initialBackup()
        val vault = CloudVault(cloud)
        val old = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val path = "files/day_evaluation/${gz.name}"
        val sha = old.getJSONObject(path).getString("sha256")
        val cold = ColdHistoryStore(c.filesDir, c.noBackupFilesDir, cloud.uid(), ColdHistoryStore.Budgets(0, 0))
        val r = cold.trim(old, vault, java.time.LocalDate.parse("2026-11-30"), { wall.get() }, { true }, { false })
        assertEquals(2, r.evictedFiles); assertFalse(gz.exists());assertFalse(reportFile.exists())
        CloudRecovery.deliverMutation("files/day_evaluation")
        tick("worker", seconds = 1000)
        val after = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        assertTrue("remote-only history must never drop from the next checkpoint", after.has(path))
        assertEquals(sha, after.getJSONObject(path).getString("sha256"))
        assertFalse(gz.exists())
        val bridge = NativeBridge(c)
        val readReport = NativeBridge::class.java.getDeclaredMethod("getMLTeacherResearchReportPinned",String::class.java).apply { isAccessible=true }
        val returned = EvaluationStore.withRead(date) { readReport.invoke(bridge,date) as String }
        assertEquals("original report",JSONObject(returned).getString("proof"));assertTrue(reportFile.exists())
        EvaluationStorageMigrator.withWrite(c, date) {
            assertTrue(plain.exists()); assertArrayEquals(original, plain.readBytes())
            plain.appendText(" ")
        }
        assertEquals(0, cold.remoteOnly().length())
        assertFalse(gz.exists())
        assertArrayEquals(original + byteArrayOf(32), plain.readBytes())
    }

    @Test fun currentSessionDoesNotWaitForCloudInventoryGuardWhenNothingWasEvicted() {
        val date = "2026-10-01"
        val file = File(c.filesDir, "day_evaluation/outcomes_$date.json.gz")
        file.parentFile!!.mkdirs(); file.writeText("old bytes"); file.setLastModified(wall.get() - 4 * 86400000L)
        initialBackup()
        val vault = CloudVault(cloud)
        val entries = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        ColdHistoryStore(c.filesDir,c.noBackupFilesDir,cloud.uid(),ColdHistoryStore.Budgets(0,0))
            .trim(entries,vault,java.time.LocalDate.parse("2026-11-30"),{wall.get()},{true},{false})
        val held = java.util.concurrent.CountDownLatch(1)
        val release = java.util.concurrent.CountDownLatch(1)
        val t = Thread { val guard = EvaluationStore.inventoryGuard.readLock(); guard.lock()
            try { held.countDown(); release.await(5, java.util.concurrent.TimeUnit.SECONDS) } finally { guard.unlock() } }
        t.start(); assertTrue(held.await(2,java.util.concurrent.TimeUnit.SECONDS))
        try {
            val pool = java.util.concurrent.Executors.newSingleThreadExecutor()
            try { pool.submit(java.util.concurrent.Callable { ColdHistory.ensureDate(c,"2026-11-30"); true })
                .get(2,java.util.concurrent.TimeUnit.SECONDS) } finally { pool.shutdownNow() }
        } finally { release.countDown();t.join(5000) }
    }

    // ======================================================================= 1 Dec 2026
    // Storage/CPU corrections: durable baseline, bounded quiet walks, per-file generations,
    // two-phase baseline commit, and priority parking. Each test drives the REAL runPass.

    @Test fun aWriteTheObserverMissedIsBackedUpWithinOneQuietWalkIntervalAndQuietTicksDoNotWalk() {
        initialBackup()
        (1..10).forEach { tick() } // past the cooldown
        val walksBefore = AtomicInteger()
        CloudRecovery.testBeforeInventory = { walksBefore.incrementAndGet() }
        File(c.filesDir, "research_m0/missed.jsonl").writeText("not observed") // NO deliverMutation
        val passes = (1..12).map { tick() }
        CloudRecovery.resetInventoryHooksForTest()
        report("missed_observer_write", passes)
        val first = passes.indexOfFirst { it.mode == "FULL" && it.confirmed }
        assertTrue("caught at tick ${first + 1}", first >= 0 && (first + 1) * 30_000L <= CloudRecovery.QUIET_WALK_INTERVAL_MS + 30_000L)
        // Before it, quiet ticks did not walk at all.
        assertTrue(passes.take(first).all { it.mode == "SKIP" && it.gate == "SKIP_NO_CHANGE_SIGNAL" && it.hashed == 0L })
        assertTrue("walks=${walksBefore.get()}", walksBefore.get() <= 2)
        assertTrue(JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries").has("files/research_m0/missed.jsonl"))
        assertPendingWorkIntact()
    }

    @Test fun aRestartReusesTheDurableBaselineAndHashesOnlyWhatChanged() {
        initialBackup()
        (1..10).forEach { tick() }
        File(c.filesDir, "status/tick.json").writeText("{\"n\":\"written before the process was killed\"}")
        resetProcess() // e.g. EXCESSIVE_RESOURCE_USAGE; no observer saw the write
        val p = tick()
        assertEquals("FULL", p.mode); assertTrue(p.confirmed)
        assertTrue("hashed=${p.hashed}", p.hashed in 1 until 64 * 1024) // legacy: 2 x the whole inventory
        assertTrue(lastPassJson().getLong("files_reused_baseline") >= 1_200)
        assertEquals(CloudVault.hash(File(c.filesDir, "status/tick.json").readBytes()),
            JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
                .getJSONObject("files/status/tick.json").getString("sha256"))
        // A second restart with nothing changed: one cheap walk, no hashing, no commit.
        val commits = cloud.commits.get()
        resetProcess()
        val q = tick()
        assertEquals(0L, q.hashed); assertEquals(commits, cloud.commits.get())
        assertTrue(CloudRecovery.canMonitor())
        assertPendingWorkIntact()
    }

    @Test fun aLostCommitResponseIsResolvedFromTheHeadWithoutRehashingOrRecommitting() {
        initialBackup()
        (1..10).forEach { tick() }
        File(c.filesDir, "status/tick.json").writeText("{\"n\":\"generation two\"}")
        CloudRecovery.deliverMutation("files/status")
        cloud.loseNextCommitResponse = true
        val commits0 = cloud.commits.get()
        val lost = tick()
        assertFalse(lost.confirmed)
        assertEquals("the server DID commit", commits0 + 1, cloud.commits.get())
        assertTrue(File(c.noBackupFilesDir, RecoveryBaseline.PENDING).isFile)
        resetProcess() // and the process dies before any retry
        val after = (1..12).map { tick() }
        report("lost_commit_response", listOf(lost) + after)
        assertEquals("no second commit of the same generation", commits0 + 1, cloud.commits.get())
        // The failed pass kept its journal entry (consumed only on success), so the one path the observer
        // reported is re-hashed once after the restart; it matches the promoted generation, so nothing
        // is uploaded or committed again. Nothing else is hashed.
        val statusBytes = File(c.filesDir, "status").walkTopDown().filter { it.isFile }.sumOf { it.length() }
        assertTrue("re-hashed ${after.sumOf { it.hashed }} > $statusBytes", after.sumOf { it.hashed } <= statusBytes)
        assertTrue(after.drop(1).all { it.hashed == 0L })
        assertFalse(java.io.File(c.noBackupFilesDir, ChangeJournal.FILE).exists())
        assertFalse(File(c.noBackupFilesDir, RecoveryBaseline.PENDING).exists())
        assertEquals("VERIFIED_CHECKPOINT", JSONObject(CloudRecovery.status(c)).getString("state"))
        assertTrue(CloudRecovery.canMonitor())
        assertPendingWorkIntact()
    }

    @Test fun aWriteDuringUploadStaysPendingAndTheEarlierGenerationNeverMarksItClean() {
        initialBackup()
        (1..10).forEach { tick() }
        val live = File(c.filesDir, "research_m0/live.jsonl").apply { writeText("A".repeat(200_000)) }
        CloudRecovery.deliverMutation("files/research_m0")
        var once = true
        cloud.onPut = { if (once) { once = false; live.writeText("B".repeat(200_001)); CloudRecovery.deliverMutation("files/research_m0") } }
        val p = tick()
        cloud.onPut = null
        assertEquals("FULL", p.mode)
        assertEquals(1, lastPassJson().getInt("unstable_files"))
        assertEquals("LOCAL_CHANGES_PENDING_UPLOAD", JSONObject(CloudRecovery.status(c)).getString("state"))
        val entries1 = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertFalse("a torn upload never enters a checkpoint", entries1.has("files/research_m0/live.jsonl"))
        val later = (1..12).map { tick() }
        report("write_during_upload", listOf(p) + later)
        val entries2 = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("the LATER write is what gets backed up", CloudVault.hash(live.readBytes()),
            entries2.getJSONObject("files/research_m0/live.jsonl").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun maintenanceParksForAPollReleasesTheGuardKeepsTheLeaseAndResumes() {
        initialBackup()
        (1..10).forEach { tick() }
        for (i in 0 until 8) File(c.filesDir, "research_m0/new_$i.jsonl").writeText("x".repeat(100_000 + i))
        CloudRecovery.deliverMutation("files/research_m0")
        val pollToken = java.util.concurrent.atomic.AtomicLong(-1L)
        var waits = 0
        var guardFreeWhileParked = false
        val claimsAtPark = AtomicInteger(-1)
        // The poll starts while the pass is uploading.
        cloud.onPut = { synchronized(pollToken) { if (pollToken.get() < 0) pollToken.set(MaintenancePriority.enter("poll")) } }
        MaintenancePriority.waiter = { ms ->
            if (claimsAtPark.get() < 0) claimsAtPark.set(cloud.claims.get())
            // While parked a reader can take the WRITE side of the guard (cold-history hydration).
            val w = EvaluationStore.inventoryGuard.writeLock()
            if (w.tryLock()) { guardFreeWhileParked = true; w.unlock() }
            mono.addAndGet(ms); wall.addAndGet(ms)
            if (++waits >= 45 && pollToken.get() >= 0) MaintenancePriority.exit(pollToken.get()) // poll ran ~45 s
        }
        val p = tick()
        cloud.onPut = null
        assertTrue("$p ${CloudRecovery.status(c)} ${MaintenancePriority.diagnostic()} waits=$waits", p.confirmed)
        val s = MaintenancePriority.stats()
        assertTrue("parks=${s.parks}", s.parks >= 1)
        assertTrue("parked=${s.parkedMsTotal}", s.parkedMsTotal >= 40_000)
        assertTrue("the read guard is released while parked", guardFreeWhileParked)
        assertTrue("the lease is renewed while parked", cloud.claims.get() > claimsAtPark.get())
        assertTrue(CloudRecovery.canMonitor())
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        for (i in 0 until 8) assertTrue(entries.has("files/research_m0/new_$i.jsonl"))
        println("R3_MEASURE scenario=poll_park parks=${s.parks} parked_ms=${s.parkedMsTotal} " +
            "max_yield_latency_ms=${s.maxYieldLatencyMs} longest_slice_ms=${s.longestSliceMs}")
        assertPendingWorkIntact()
    }

    /** Codex R1 finding R2, integrated: a poll that starts INSIDE a large file's hash parks the pass within one
     *  block (guard released, lease renewed), a write lands while parked, and the pass resumes and backs up the
     *  bytes as they are after the write, all in the same generation, without touching anything else. */
    @Test fun aPollInsideALargeFileHashParksWithinABlockAndAWriteWhileParkedIsHandled() {
        initialBackup()
        (1..10).forEach { tick() }
        val big = File(c.filesDir, "research_m0/big.bin").apply { writeBytes(ByteArray(12 * 1024 * 1024) { (it % 251).toByte() }) }
        CloudRecovery.deliverMutation("files/research_m0/big.bin")
        val token = java.util.concurrent.atomic.AtomicLong(-1L)
        CloudRecovery.testReadFault = { p -> // the poll starts the moment the big file is opened for hashing
            if (p == "files/research_m0/big.bin" && token.get() < 0) token.set(MaintenancePriority.enter("poll")); false }
        var parkedDuringHash = false; var guardFree = false; var waits = 0
        val claimsBefore = cloud.claims.get()
        MaintenancePriority.waiter = { ms ->
            if (!parkedDuringHash) {
                parkedDuringHash = true
                big.appendBytes(ByteArray(4096) { 9 }) // a writer runs while maintenance is parked
                CloudRecovery.deliverMutation("files/research_m0/big.bin")
            }
            val w = EvaluationStore.inventoryGuard.writeLock(); if (w.tryLock()) { guardFree = true; w.unlock() }
            mono.addAndGet(ms); wall.addAndGet(ms)
            if (++waits >= 40 && token.get() >= 0) { MaintenancePriority.exit(token.get()); token.set(Long.MAX_VALUE) }
        }
        val p = tick()
        CloudRecovery.testReadFault = null
        assertTrue("parked inside the file's hash", parkedDuringHash)
        assertTrue("guard released while parked", guardFree)
        assertTrue("lease renewed while parked", cloud.claims.get() > claimsBefore)
        assertTrue(CloudRecovery.canMonitor())
        val later = (1..12).map { tick() }
        report("poll_inside_large_hash", listOf(p) + later)
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertEquals("the bytes after the write are what is backed up", CloudVault.hash(big.readBytes()),
            entries.getJSONObject("files/research_m0/big.bin").getString("sha256"))
        assertTrue(MaintenancePriority.stats().parks >= 1)
        assertPendingWorkIntact()
    }

    /** A poll that starts during a multi-chunk upload: that file stops at the next chunk and stays pending
     *  (previous checkpoint entry kept); the poll proceeds; a later pass uploads it. */
    @Test fun aPollDuringALargeUploadStopsItAtTheNextChunkAndItStaysPending() {
        initialBackup()
        (1..10).forEach { tick() }
        val big = File(c.filesDir, "research_m0/upload.bin").apply { writeBytes(ByteArray(6 * 1024 * 1024) { (it % 241).toByte() }) }
        CloudRecovery.deliverMutation("files/research_m0/upload.bin")
        val token = java.util.concurrent.atomic.AtomicLong(-1L)
        val puts = AtomicInteger()
        var waits = 0
        MaintenancePriority.waiter = { ms -> // the poll runs ~30 s on the simulated clock
            mono.addAndGet(ms); wall.addAndGet(ms)
            if (++waits >= 30 && token.get() >= 0 && token.get() != Long.MAX_VALUE) { MaintenancePriority.exit(token.get()); token.set(Long.MAX_VALUE) }
        }
        cloud.onPut = { puts.incrementAndGet(); synchronized(token) { if (token.get() < 0) token.set(MaintenancePriority.enter("poll")) } }
        val p = tick()
        cloud.onPut = null
        assertTrue("a few chunks at most before it stopped: ${puts.get()}", puts.get() <= 3)
        assertEquals("upload.bin left pending", 1, lastPassJson().getInt("unstable_files"))
        assertFalse(JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries").has("files/research_m0/upload.bin"))
        if (token.get() != Long.MAX_VALUE) MaintenancePriority.exit(token.get())
        val later = (1..12).map { tick() }
        report("poll_during_upload", listOf(p) + later)
        assertEquals(CloudVault.hash(big.readBytes()), JSONObject(String(cloud.objects.getValue(cloud.manifest!!)))
            .getJSONObject("entries").getJSONObject("files/research_m0/upload.bin").getString("sha256"))
        assertPendingWorkIntact()
    }

    @Test fun expensiveWorkDoesNotStartWithoutHeadroomBeforeTheNextPoll() {
        initialBackup()
        (1..10).forEach { tick() }
        File(c.filesDir, "status/tick.json").writeText("{\"n\":\"pending\"}")
        CloudRecovery.deliverMutation("files/status")
        MaintenancePriority.setNextPoll(wall.get() + 30_000 + 60_000) // the next tick lands 60 s before a poll
        val blocked = tick()
        assertEquals("DEFER", blocked.mode); assertEquals("DEFER_PRIORITY_WINDOW", blocked.budget)
        assertEquals(0L, blocked.hashed)
        assertTrue("the claim still ran", CloudRecovery.canMonitor())
        MaintenancePriority.setNextPoll(wall.get() + 30_000 + 290_000) // just after that poll: headroom again
        val ran = tick()
        assertEquals("FULL", ran.mode); assertTrue(ran.confirmed)
        assertPendingWorkIntact()
    }

    @Test fun frameworkPreferencesAreNotBackedUpAndAnOldManifestCopyIsSkippedOnRestore() {
        c.getSharedPreferences("chaquopy", Context.MODE_PRIVATE).edit().putString("asset.stdlib.zip", "old-hash").commit()
        initialBackup()
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertFalse(entries.has("prefs/chaquopy.json"))
        assertTrue(entries.has("prefs/market_radar.json"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("chaquopy"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("WebViewChromiumPrefs"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("org.chromium.base.whatever"))
        assertTrue(CloudDataPolicy.portablePreferenceFile("market_radar"))
        assertTrue(CloudDataPolicy.portablePreferenceFile("ev_v12_acceptance"))
    }

    @Test fun theProfileInstallerMarkerNeverTriggersHashingOrACommit() {
        File(c.filesDir, "profileInstalled").writeBytes(ByteArray(24) { 3 })
        initialBackup()
        val entries = JSONObject(String(cloud.objects.getValue(cloud.manifest!!))).getJSONObject("entries")
        assertFalse(entries.has("files/profileInstalled"))
        (1..10).forEach { tick() }
        val commits0 = cloud.commits.get()
        File(c.filesDir, "profileInstalled").writeBytes(ByteArray(24) { 4 }) // rewritten after an update (b547)
        val after = (1..12).map { tick() }
        assertEquals(0L, after.sumOf { it.hashed })
        assertEquals(commits0, cloud.commits.get())
        assertPendingWorkIntact()
    }

    @Test fun coldMatchingWorkerResumesWithoutIndexReads() {
        initialBackup()
        CloudRecovery.resetProcessForTest()
        bg = true
        val reads = cloud.gets.get()
        tick("worker", seconds = 30)
        assertEquals(reads, cloud.gets.get())
        assertTrue(CloudRecovery.canMonitor())
    }
    @Test fun coldWorkerReportsDurablePendingWrite() {
        initialBackup()
        File(c.filesDir, "status/new.json").writeText("new local state")
        CloudRecovery.deliverMutation("files/status")
        CloudRecovery.resetProcessForTest()
        bg = true
        tick("worker", seconds = 30)
        assertEquals("LOCAL_CHANGES_PENDING_UPLOAD", JSONObject(CloudRecovery.status(c)).getString("state"))
    }
    @Test fun postCommitBackgroundStillFinalizesCheckpoint() {
        cloud.afterCommit = { bg = true }
        val pass = tick("worker")
        assertTrue(pass.confirmed)
        assertTrue(CloudRecovery.canMonitor())
        assertEquals("VERIFIED_CHECKPOINT", JSONObject(CloudRecovery.status(c)).getString("state"))
        assertFalse(ChangeJournal(File(c.noBackupFilesDir, ChangeJournal.FILE)).hasPending())
    }
    @Test fun leaseClaimCannotMasqueradeAsLostCommit() {
        initialBackup()
        val oldRev = cloud.revision
        val vault = CloudVault(cloud)
        val entries = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val newer = """{"open":[{"id":"saved-by-B"}]}""".toByteArray()
        entries.put("files/single_leg_v1/positions.json", vault.store(newer.inputStream()))
        cloud.manifest = vault.publishShardedManifest(entries, BuildConfig.VERSION_CODE)
        cloud.revision++
        cloud.device = "phone-B"
        cloud.leaseUntilWall = 0
        CloudRecovery.resetProcessForTest()
        bg = true
        tick("worker", seconds = 900)
        assertEquals(oldRev, c.getSharedPreferences("cloud_vault_v1", Context.MODE_PRIVATE).getLong("revision", 0))
        bg = false
        tick("worker", seconds = 900)
        assertEquals("must restore the newer live position", String(newer), File(c.filesDir,"single_leg_v1/positions.json").readText())
    }

    @Test fun largeIndexPayloadDoesNotHitCursorWindowLimit() {
        RecoveryManifestWorkspace.open(c.cacheDir).use { workspace ->
            val entry = JSONObject().put("sha256", "a".repeat(64)).put("size", 1)
                .put("chunks", JSONArray()).put("large_metadata", "x".repeat(300 * 1024))
            workspace.first().edit().use { editor -> editor.put("files/large.json",entry); editor.finish() }
            assertEquals(300 * 1024, workspace.first().entry("files/large.json")!!.getString("large_metadata").length)
        }
    }
    @Test fun cleanRecheckClearsResolvedError() {
        initialBackup()
        c.getSharedPreferences("cloud_vault_v1",Context.MODE_PRIVATE).edit().putString("last_error","CLOUD_HTTP_503").commit()
        tick("request", seconds = 900)
        val status = JSONObject(CloudRecovery.status(c))
        assertEquals("",status.getString("last_error"))
        assertEquals(0,status.getInt("pending_files"))
    }

    private fun prepareInterruptedRestore(): Long {
        initialBackup()
        val vault = CloudVault(cloud)
        val all = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val archive = "files/${CloudArchive.DIRECTORY}/a_1.bin"
        all.put(archive, vault.store("retained archive".byteInputStream()))
        cloud.manifest = vault.publishShardedManifest(all, BuildConfig.VERSION_CODE)
        cloud.revision++
        val full = JsonCheckpointEntries(all)
        val entries = full.live()
        val stage = File(c.noBackupFilesDir, "cloud_restore_stage")
        vault.stage(entries, stage)
        CloudRecovery.persistRestorePlan(c, stage, entries, cloud.head()!!, "owner-test", true, full)
        File(c.noBackupFilesDir, "cloud_restore_pending").writeText(stage.absolutePath)
        File(c.filesDir, "single_leg_v1/positions.json").writeText("partial activation")
        CloudRecovery.resetProcessForTest()
        return cloud.revision
    }

    @Test fun interruptedVerifiedStageCompletesOfflineBeforeSignInGate() {
        prepareInterruptedRestore()
        CloudRecovery.signedIn = { false }
        CloudRecovery.remoteFactory = { error("NETWORK_MUST_NOT_BE_REQUIRED") }
        CloudRecovery.runPass(c, "request")
        val status = JSONObject(CloudRecovery.status(c))
        assertEquals("LOCAL_PAPER_CACHE_NOT_BACKED_UP", status.getString("state"))
        assertEquals(1, status.getInt("checkpoint_archive_files"))
        assertEquals(16L, status.getLong("checkpoint_archive_bytes"))
        assertFalse(File(c.noBackupFilesDir, "cloud_restore_pending").exists())
        assertTrue(CloudRecovery.canOpen(c))
        assertFalse(CloudRecovery.canMonitor())
        assertTrue(File(c.filesDir, "single_leg_v1/positions.json").readText().contains("paper-1"))
        val prefs = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
        assertTrue(OpenTradesStore.upsert(prefs, """{"id":"offline-paper"}""").ok)
        assertTrue(OpenTradesStore.remove(prefs, "offline-paper").ok)
    }

    @Test fun interruptedRestoreChecksSpaceBeforeCreatingIndex() {
        prepareInterruptedRestore()
        val failure = assertThrows(IllegalArgumentException::class.java) {
            CloudRecovery.resumeVerifiedStage(c, usableSpace = { 0L })
        }
        assertEquals("RESTORE_NEEDS_MORE_CACHE_SPACE", failure.message)
        assertFalse(File(c.noBackupFilesDir, "cloud_restore_index").exists())
        assertTrue(File(c.noBackupFilesDir, "cloud_restore_pending").exists())
        assertFalse(CloudRecovery.canOpen(c))
    }

    @Test fun webBridgeFromBeforeRestoreCannotResaveOldState() {
        val stale = NativeBridge(c)
        assertTrue(stale.cloudSaveWeb("""{"mr_ui":"{}"}"""))
        prepareInterruptedRestore()
        CloudRecovery.signedIn = { false }
        tick("request")
        val recovered = CloudRecovery.web(c)
        assertFalse(stale.cloudSaveWeb("""{"mr_ui":"stale page"}"""))
        assertEquals(recovered, CloudRecovery.web(c))
        assertTrue(NativeBridge(c).cloudSaveWeb("""{"mr_ui":"new page"}"""))
    }

    @Test fun interruptedRestoreChecksOnlineHeadBeforeActivation() {
        val stagedRevision = prepareInterruptedRestore()
        publishOtherDevicePosition()
        tick("request", seconds = 900)
        val status = JSONObject(CloudRecovery.status(c))
        assertTrue(status.toString(), status.getLong("revision") > stagedRevision)
        assertEquals(cloud.revision, status.getLong("revision"))
        assertEquals("", status.getString("last_error"))
        assertTrue(File(c.filesDir, "single_leg_v1/positions.json").readText().contains("newer-device"))
        assertTrue(CloudRecovery.canOpen(c))
    }

    @Test fun interruptedRestoreCanContinueWhenSignedInButOffline() {
        val stagedRevision = prepareInterruptedRestore()
        CloudRecovery.remoteFactory = { throw java.io.IOException("unreachable") }
        tick("request", seconds = 900)
        val status = JSONObject(CloudRecovery.status(c))
        assertEquals("LOCAL_PAPER_CACHE_NOT_BACKED_UP", status.getString("state"))
        assertEquals(stagedRevision, status.getLong("revision"))
        assertTrue(CloudRecovery.canOpen(c))
        assertFalse(CloudRecovery.canMonitor())
    }

    private fun publishOtherDevicePosition(): String {
        val vault = CloudVault(cloud)
        val all = vault.manifest(cloud.manifest!!, BuildConfig.VERSION_CODE).getJSONObject("entries")
        val replacement = vault.store("""{"open":[{"id":"newer-device"}]}""".byteInputStream())
        all.put("files/single_leg_v1/positions.json", replacement)
        cloud.manifest = vault.publishShardedManifest(all, BuildConfig.VERSION_CODE)
        cloud.revision++
        cloud.device = "other-device"
        cloud.leaseUntilWall = 0L
        return replacement.getJSONArray("chunks").getJSONObject(0).getString("hash")
    }

    @Test fun stagedRestorePreservesTradeAcknowledgedDuringDownload() {
        initialBackup()
        val replacementChunk = publishOtherDevicePosition()
        val prefs = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
        val local = File(c.filesDir, "single_leg_v1/manual_trade.json")
        var wrote = false
        cloud.onGet = { hash ->
            if (hash == replacementChunk && !wrote) {
                wrote = true
                assertTrue(OpenTradesStore.upsert(prefs, """{"id":"new-manual-paper"}""").ok)
                CloudRecovery.deliverMutation("prefs/market_radar.json")
                // Also cover a portable file the observer did not report.
                local.writeText("""{"open":true}""")
            }
        }
        tick("request", seconds = 60)
        val pass = tick("request", seconds = 60)
        assertTrue(wrote)
        assertTrue(pass.toString(), JSONObject(CloudRecovery.status(c)).getString("state")
            .contains("LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED"))
        assertEquals("""{"open":true}""", local.readText())
        assertTrue(prefs.getString("open_trades", "")!!.contains("new-manual-paper"))
        assertFalse(File(c.noBackupFilesDir, "cloud_restore_pending").exists())
        assertTrue(CloudRecovery.canOpen(c))
    }

    @Test fun cachedAbortDoesNotCertifyAChangeDiscoveredWithoutObserver() {
        initialBackup()
        val previous = cloud.revision
        File(c.filesDir, "single_leg_v1/positions.json").writeText("""{"open":[{"id":"missed-event"}]}""")
        cloud.onPut = { bg = true }
        tick("request", seconds = 900)
        cloud.onPut = null
        bg = false
        tick("request", seconds = 30)
        assertEquals(previous, cloud.revision)
        assertEquals("LOCAL_CHANGES_PENDING_UPLOAD", JSONObject(CloudRecovery.status(c)).getString("state"))
        assertTrue(tick("request", seconds = 900).confirmed)
        assertTrue(cloud.revision > previous)
    }

    @Test fun foregroundRechecksChangesMissedWhileCached() {
        initialBackup()
        val prev = cloud.revision
        bg = true
        File(c.filesDir, "single_leg_v1/positions.json").writeText("""{"open":[{"id":"missed-while-cached"}]}""")
        tick("scheduled", seconds = 30)
        bg = false
        val result = tick("request", seconds = 30)
        assertNotEquals("SKIP_NO_CHANGE_SIGNAL", result.gate)
        val state = JSONObject(CloudRecovery.status(c)).getString("state")
        if (cloud.revision == prev) assertNotEquals("VERIFIED_CHECKPOINT", state)
        else assertTrue(result.confirmed)
    }

    @Test fun activeRestoreRefusesWritesWithoutBlockingOrdinaryOfflinePaper() {
        val prefs = c.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
        val marker = File(c.noBackupFilesDir, "cloud_restore_pending")
        marker.writeText("interrupted")
        assertFalse(OpenTradesStore.upsert(prefs, """{"id":"would-race"}""").ok)
        assertFalse(CloudRecovery.saveWeb(c, """{"mr_ui":"{}"}"""))
        assertFalse(JSONObject(CloudRecovery.status(c)).getString("state") == "WEB_STATE_CAPTURE_FAILED")
        assertTrue(marker.delete())
        RestoreWriteGate.activate(c) {
            assertFalse(OpenTradesStore.upsert(prefs, """{"id":"would-race"}""").ok)
        }
        assertTrue(OpenTradesStore.upsert(prefs, """{"id":"offline-paper"}""").ok)
    }

    @Test fun corruptedStageCannotUnlockPartialState() {
        initialBackup()
        val vault = CloudVault(cloud)
        val entries = JsonCheckpointEntries(vault.manifest(cloud.manifest!!,BuildConfig.VERSION_CODE).getJSONObject("entries")).live()
        val stage = File(c.noBackupFilesDir,"cloud_restore_stage")
        vault.stage(entries,stage)
        CloudRecovery.persistRestorePlan(c,stage,entries,cloud.head()!!,"owner-test",true)
        val marker = File(c.noBackupFilesDir,"cloud_restore_pending").apply { writeText(stage.absolutePath) }
        CloudRecovery.signedInOwner = { "different-owner" }
        val ownerError = assertThrows(IllegalArgumentException::class.java) { CloudRecovery.resumeVerifiedStage(c) }
        assertEquals("RESTORE_OWNER_MISMATCH", ownerError.message)
        CloudRecovery.signedInOwner = { "owner-test" }
        File(stage,"files/single_leg_v1/positions.json").writeText("damaged")
        assertThrows(IllegalArgumentException::class.java) { CloudRecovery.resumeVerifiedStage(c) }
        assertTrue(marker.exists())
        assertFalse(CloudRecovery.canOpen(c))
        assertTrue(File(c.filesDir,"single_leg_v1/positions.json").readText().contains("paper-1"))
        CloudRecovery.resetProcessForTest()
        CloudRecovery.runPass(c,"request")
        assertFalse("authenticated retry repairs the damaged stage",marker.exists())
        assertTrue(CloudRecovery.canOpen(c))
        assertTrue(File(c.filesDir,"single_leg_v1/positions.json").readText().contains("paper-1"))
    }
}
