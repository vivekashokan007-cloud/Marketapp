package com.marketradar.app

import android.app.Application
import android.content.Context
import java.io.File
import java.time.LocalDate
import java.time.ZoneId
import java.util.zip.GZIPOutputStream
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

/**
 * b553 W1: fruitless cleanup and cache convergence. SYNTHETIC: deterministic clock that advances only when the
 * fake remote is read (ms per MiB is the throughput knob), real ColdHistoryStore / CloudVault / DaytimeMaintenance.
 * Phone reference (PHONE-OBSERVED, 4 Dec): verify_budget=7052 with 112 PASS_BUDGET_EXHAUSTED candidates, freed 0
 * from 14:36 to 16:39 IST; the 15 s slices timed out on ~24 MB files (timedOutSize=23,921,019 / 24,004,910 /
 * 23,905,592) and the snapshot cache (1,256,822,382 B) never lost a file while it grew.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B553ColdConvergenceTest {
    private lateinit var c: Context
    private lateinit var files: File
    private lateinit var privateRoot: File
    private val ist = ZoneId.of("Asia/Kolkata")
    private var clock = java.time.ZonedDateTime.of(LocalDate.parse("2026-12-04"), java.time.LocalTime.of(16, 39), ist).toInstant().toEpochMilli()
    private val today get() = java.time.Instant.ofEpochMilli(clock).atZone(ist).toLocalDate()
    private val objects = HashMap<String, ByteArray>()
    private val rawSize = HashMap<String, Int>()
    private var msPerMiB = 2_000L
    private val reads = HashMap<String, Int>()
    private var fail: String? = null
    private val mib = 1024 * 1024

    private val remote = object : CloudVault.Remote {
        override fun put(hash: String, bytes: ByteArray) { objects[hash] = bytes }
        override fun get(hash: String): ByteArray {
            if (fail != null) throw java.io.IOException(fail)
            val b = objects[hash] ?: throw IllegalStateException("MISSING_CHUNK")
            reads[hash] = (reads[hash] ?: 0) + 1
            clock += maxOf(1L, msPerMiB * (rawSize[hash] ?: b.size) / mib)   // throughput on raw bytes
            return b
        }
    }

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        files = File(c.filesDir, "b553w1/files").apply { deleteRecursively(); mkdirs() }
        privateRoot = File(c.filesDir, "b553w1/private").apply { deleteRecursively(); mkdirs() }
        ColdHistoryStore.spanningVerification = true
        EvaluationStore.resetForTest()
        MaintenancePriority.resetForTest()
    }
    @After fun tearDown() {
        ColdHistoryStore.spanningVerification = true
        DaytimeMaintenance.resetForTest(); MaintenanceWindow.resetForTest(); MaintenancePriority.resetForTest()
        CloudRecovery.background = { false }
    }

    /** Writes a file and returns its confirmed checkpoint entry, chunked and packed the way CloudVault stores it. */
    private fun seed(rel: String, size: Int, ageHours: Long = 24 * 20, fill: Int = rel.hashCode()): JSONObject {
        val rnd = java.util.Random(fill.toLong())
        // Compressible like the phone's JSONL (a random 4 KiB block repeated with a varying counter), so the
        // fixture's packed chunks stay small in memory while the raw sizes and hashes stay realistic.
        val block = ByteArray(4096).also { rnd.nextBytes(it) }
        val bytes = ByteArray(size) { i -> if (i % 4096 < 8) ((i / 4096).toLong() ushr (8 * (i % 4096))).toByte() else block[i % 4096] }  // every block (and so every chunk) unique
        val f = File(files, rel).apply { parentFile!!.mkdirs(); writeBytes(bytes) }
        f.setLastModified(clock - ageHours * 3600_000L)
        val chunks = JSONArray(); var off = 0
        while (off < size) {
            val n = minOf(CloudVault.CHUNK, size - off)
            val packed = java.io.ByteArrayOutputStream().also { o -> GZIPOutputStream(o).use { it.write(bytes, off, n) } }.toByteArray()
            val h = CloudVault.hash(packed); objects[h] = packed; rawSize[h] = n
            chunks.put(JSONObject().put("hash", h).put("size", n)); off += n
        }
        return JSONObject().put("size", size.toLong()).put("sha256", CloudVault.hash(bytes)).put("chunks", chunks)
    }
    private fun store(owner: String = "owner-a") = ColdHistoryStore(files, privateRoot, owner, ColdHistoryStore.Budgets(0, 0))  // phone: cache 9x over target
    private fun trim(confirmed: JSONObject, passBytes: Long, passMs: Long = DaytimeMaintenance.COLD_SLICE_MS,
                     maxEvictions: Int = DaytimeMaintenance.COLD_SLICE_EVICTIONS, allowed: () -> Boolean = { true },
                     active: (String) -> Boolean = { false }, owner: String = "owner-a"): ColdHistoryStore.Result =
        store(owner).trim(confirmed, CloudVault(remote), today, { clock }, allowed, active,
            passBytes = passBytes, passMs = passMs, maxEvictions = maxEvictions)
    private fun cachePath(d: String) = "files/evaluation_local_cache/brain_snapshots_$d.jsonl"
    private fun local(p: String) = File(files, p.removePrefix("files/"))
    private fun day(i: Int) = LocalDate.parse("2026-06-01").plusDays(i.toLong()).toString()
    private fun famBytes(prefix: String) = File(files, prefix).listFiles()?.filter { it.isFile && ColdHistoryStore.managed("files/$prefix/${it.name}") }?.sumOf { it.length() } ?: 0L

    // ------------------------------------------------------------------ fit / nothing-fits (store level)

    @Test fun completeWalkWithA7052ByteAllowanceProvesNothingFitsAndNamesTheMinimum() {
        val confirmed = JSONObject()
        for (i in 0 until 112) confirmed.put(cachePath(day(i)), seed(cachePath(day(i)).removePrefix("files/"), 300 * 1024 + i))
        val r = trim(confirmed, passBytes = 7_052)
        assertTrue(r.diagnostic(), r.walkComplete); assertTrue(r.diagnostic(), r.nothingFits)
        assertEquals(112, r.protections["PASS_BUDGET_EXHAUSTED"])
        assertEquals("smallest unit of progress: one chunk (here the smallest whole file)", 300 * 1024L, r.minRequiredBytes)
        assertEquals(0, reads.size)
        assertTrue(r.diagnostic().contains("fit=NONE:min_required=307200"))
        println("B553_W1 nothing_fits allowance=7052 candidates=112 min_required=${r.minRequiredBytes} reads=0 diag=[${r.diagnostic()}]")
    }

    @Test fun nothingFitsIsNeverClaimedForTimeYieldErrorsCapsOrTransientPins() {
        val confirmed = JSONObject()
        for (i in 0 until 6) confirmed.put(cachePath(day(i)), seed(cachePath(day(i)).removePrefix("files/"), 2 * mib))
        // time exhausted inside a verification
        msPerMiB = 30_000
        assertFalse(trim(confirmed, passBytes = 64L * mib).nothingFits)
        msPerMiB = 10
        // priority yield / window closed before the walk
        assertFalse(trim(confirmed, passBytes = 7_052, allowed = { false }).nothingFits)
        // remote error
        fail = "offline"; assertFalse(trim(confirmed, passBytes = 64L * mib).nothingFits); fail = null
        // eviction cap stops the walk early: incomplete
        val small = JSONObject(); for (i in 10 until 14) small.put(cachePath(day(i)), seed(cachePath(day(i)).removePrefix("files/"), 2_000))
        for (k in confirmed.keys()) small.put(k, confirmed.getJSONObject(k))
        val capped = trim(small, passBytes = 7_052, maxEvictions = 1)
        assertFalse(capped.diagnostic(), capped.walkComplete); assertFalse(capped.nothingFits)
        // a date pinned by a reader/writer may become eligible without any signal: no claim
        File(privateRoot, ColdHistoryStore.VERIFY_PROGRESS).delete()
        val pinned = trim(confirmed, passBytes = 7_052, active = { it == day(0) })
        assertFalse(pinned.diagnostic(), pinned.nothingFits)
    }

    // ------------------------------------------------------------------ spanning verification

    @Test fun aFileLargerThanOneSliceIsProvenAcrossSlicesAndEvictedWithoutReDownload() {
        val p = cachePath(day(1)); val e = seed(p.removePrefix("files/"), 10 * mib)  // 10 chunks, 20 s at 2 s/MiB
        val confirmed = JSONObject().put(p, e)
        val r1 = trim(confirmed, passBytes = 64L * mib)                            // 15 s slice
        assertEquals(0, r1.evictedFiles); assertTrue(local(p).exists())
        assertTrue(r1.diagnostic(), r1.partialChunks in 7..8); assertEquals(p, r1.partialPath)
        assertFalse("no reference before the proof completes", File(privateRoot, ColdHistoryStore.INDEX).exists())
        val r2 = trim(confirmed, passBytes = 64L * mib)
        assertEquals(r2.diagnostic(), 1, r2.evictedFiles); assertFalse(local(p).exists())
        assertTrue(reads.values.all { it == 1 })                                    // every chunk downloaded once
        assertTrue(store().hasReference(p))
        assertTrue(store().hydrate(p, CloudVault(remote)))                          // still restorable, byte-exact
        assertEquals(e.getString("sha256"), CloudVault.hash(local(p).readBytes()))
    }

    @Test fun interruptedVerificationResumesWhereItStoppedOnTheAllowance() {
        val p = cachePath(day(2)); val confirmed = JSONObject().put(p, seed(p.removePrefix("files/"), 5 * mib))
        msPerMiB = 10
        val r1 = trim(confirmed, passBytes = 2L * mib)
        assertEquals(2, r1.partialChunks); assertEquals(2L * mib, r1.bytesVerified)
        val r2 = trim(confirmed, passBytes = 2L * mib); assertEquals(2, r2.partialChunks)
        val r3 = trim(confirmed, passBytes = 2L * mib)
        assertEquals(r3.diagnostic(), 1, r3.evictedFiles); assertEquals(1L * mib, r3.bytesVerified)
        assertTrue(reads.values.all { it == 1 })
    }

    @Test fun aChangedFileOrAChangedEntryOrAnotherOwnerDiscardsTheProgress() {
        val p = cachePath(day(3)); var e = seed(p.removePrefix("files/"), 4 * mib)
        msPerMiB = 10
        trim(JSONObject().put(p, e), passBytes = 2L * mib)
        // changed file (new bytes, new mtime): recently modified now, and the old proof is discarded
        e = seed(p.removePrefix("files/"), 4 * mib, ageHours = 1, fill = 99)
        val changed = trim(JSONObject().put(p, e), passBytes = 64L * mib)
        assertEquals(0, changed.evictedFiles); assertTrue(changed.protections.containsKey("RECENTLY_MODIFIED"))
        assertFalse(File(privateRoot, ColdHistoryStore.VERIFY_PROGRESS).exists())
        // after the gate, a new checkpoint entry: verification starts from chunk 0 again
        local(p).setLastModified(clock - 72 * 3600_000L); reads.clear()
        trim(JSONObject().put(p, e), passBytes = 2L * mib)
        val e2 = seed(p.removePrefix("files/"), 4 * mib, fill = 7)            // entry AND bytes replaced by a newer checkpoint
        reads.clear()
        val r = trim(JSONObject().put(p, e2), passBytes = 64L * mib)
        assertEquals(r.diagnostic(), 1, r.evictedFiles); assertEquals("whole file re-proven", 4, reads.size)
        // owner-bound
        val q = cachePath(day(4)); val eq = seed(q.removePrefix("files/"), 3 * mib)
        trim(JSONObject().put(q, eq), passBytes = 1L * mib)
        assertNull(store("owner-b").readProgress())
    }

    @Test fun preservesActiveRecentPendingPaperAndUnackedCaptures() {
        val confirmed = JSONObject()
        val old = cachePath(day(5)); confirmed.put(old, seed(old.removePrefix("files/"), 3 * mib))
        val activeP = cachePath(day(6)); confirmed.put(activeP, seed(activeP.removePrefix("files/"), mib))
        val recent = cachePath(today.minusDays(1).toString()); confirmed.put(recent, seed(recent.removePrefix("files/"), mib, ageHours = 30))
        val pending = cachePath(day(7)); seed(pending.removePrefix("files/"), mib)                      // no confirmed entry
        val paper = File(files, "single_leg_v1/positions.json").apply { parentFile!!.mkdirs(); writeText("{\"open\":[\"paper-1\"]}") }
        val capture = File(files, "${BnfRawCapture.DIRECTORY}/1_x.json").apply { parentFile!!.mkdirs(); writeText("{\"pending\":true}") }
        msPerMiB = 10
        val r = trim(confirmed, passBytes = 64L * mib, active = { it == day(6) })
        assertEquals(r.diagnostic(), 1, r.evictedFiles); assertFalse(local(old).exists())
        listOf(activeP, recent, pending).forEach { assertTrue(it, local(it).exists()) }
        assertTrue(paper.exists()); assertTrue(capture.exists())
    }

    // ------------------------------------------------------------------ DaytimeMaintenance memo

    private var evictCalls = 0
    private var slices = 0
    private fun installSlice(charging: () -> Boolean = { false }, metered: () -> Boolean = { true }) {
        CloudRecovery.background = { false }
        MaintenanceWindow.conditionsReader = { MaintenanceWindow.Conditions(false, false, 60, charging = charging(), metered = metered()) }
        DaytimeMaintenance.wall = { clock }; DaytimeMaintenance.elapsed = { clock }
        DaytimeMaintenance.leaseValid = { true }
        DaytimeMaintenance.migrate = { _, _ -> EvaluationStore.Report("IDLE") }
        DaytimeMaintenance.evict = { _, confirmed, bytes, allowed ->
            evictCalls++
            ColdHistory.Attempt(store().trim(confirmed, CloudVault(remote), today, { clock }, allowed, { false },
                passBytes = bytes, passMs = DaytimeMaintenance.COLD_SLICE_MS, maxEvictions = DaytimeMaintenance.COLD_SLICE_EVICTIONS), "")
        }
        c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE).edit().clear().commit()
        spend(MaintenanceWindow.METERED_VERIFY_BYTES_PER_DAY - 7_052)   // the phone's state: 7,052 B left today
    }
    private fun spend(used: Long) = c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE).edit()
        .putString("metered_day", NightWindow.todayIst(clock)).putLong("metered_verified_bytes", used).commit()
    private fun slice(confirmed: JSONObject): DaytimeMaintenance.Slice {
        clock += MaintenanceWindow.METERED_INTERVAL_MS + 1_000; slices++
        return DaytimeMaintenance.afterPass(c, confirmed)
    }
    private fun backlog(n: Int = 40): JSONObject = JSONObject().also { j ->
        for (i in 0 until n) { val p = cachePath(day(i)); j.put(p, seed(p.removePrefix("files/"), 2 * mib + i)) } }

    @Test fun aRepeated7052BytePassSkipsTheFruitlessScanUntilSomethingRelevantChanges() {
        installSlice()
        val confirmed = backlog()
        val first = slice(confirmed)
        assertEquals(1, evictCalls); assertTrue(first.cold!!.nothingFits)
        repeat(5) { assertTrue(slice(confirmed).coldSkip.startsWith("NOTHING_FITS_UNCHANGED:min_required=1048576:allowance=7052")) }
        assertEquals("five equivalent scans avoided", 1, evictCalls)
        // Frequent unrelated writes: other checkpoint entries and today's growing snapshot file change every pass.
        repeat(3) { i ->
            confirmed.put("files/research_m0/2026-12-04/row_$i.jsonl", JSONObject().put("sha256", "a".repeat(64)).put("size", 10).put("chunks", JSONArray()))
            confirmed.put(cachePath(today.toString()), JSONObject().put("sha256", "%064d".format(i)).put("size", 100L + i).put("chunks", JSONArray()))
            assertTrue(slice(confirmed).coldSkip.startsWith("NOTHING_FITS_UNCHANGED"))
        }
        assertEquals(1, evictCalls)
        println("B553_W1 memo slices=$slices trims=$evictCalls skipped=${slices - evictCalls} (incl. 3 with unrelated writes)")
    }

    @Test fun theSkipIsInvalidatedByEveryRelevantChange() {
        installSlice()
        val confirmed = backlog(10)
        fun invalidatedBy(expect: String, change: () -> Unit) {
            // settle: earlier cases may leave a partly proven file that the first slice legitimately finishes
            var skip = ""; var tries = 0
            while (!skip.startsWith("NOTHING_FITS_UNCHANGED") && tries++ < 5) skip = slice(confirmed).coldSkip
            assertTrue("$expect setup never reached a skip: $skip", skip.startsWith("NOTHING_FITS_UNCHANGED"))
            val before = evictCalls
            change()
            val s = slice(confirmed)
            assertEquals("$expect: ${s.coldSkip}", before + 1, evictCalls)
            assertEquals(expect, c.getSharedPreferences(DaytimeMaintenance.PREFS, Context.MODE_PRIVATE).getString("nf_invalidated_by", ""))
        }
        // a newer checkpoint changes an eligible file's verified state
        invalidatedBy("ELIGIBLE_SET_CHANGED") { confirmed.put(cachePath(day(0)), seed(cachePath(day(0)).removePrefix("files/"), 2 * mib, fill = 5)) }
        // the cold index changed (a reader hydrated, or another route evicted)
        invalidatedBy("ELIGIBLE_SET_CHANGED") { File(c.noBackupFilesDir, ColdHistoryStore.INDEX).apply { parentFile!!.mkdirs(); writeText("{}") } }
        // charging / network
        var charging = false
        installSlice(charging = { charging }); slice(confirmed)
        assertTrue(slice(confirmed).coldSkip.startsWith("NOTHING_FITS_UNCHANGED"))
        charging = true; val n = evictCalls; slice(confirmed); assertEquals(n + 1, evictCalls)
        // the allowance increases (the day's metered cap no longer binds)
        installSlice(); invalidatedBy("ALLOWANCE_INCREASED") { spend(0) }
        // IST day rollover
        installSlice(); invalidatedBy("DAY_ROLLOVER") { clock += 24 * 3600_000L; spend(MaintenanceWindow.METERED_VERIFY_BYTES_PER_DAY - 7_052) }
    }

    @Test fun aTimeGatedFileReachingEligibilityAndANewSmallFileStillProgress() {
        installSlice()
        val confirmed = backlog(10)
        val young = cachePath(day(20)); confirmed.put(young, seed(young.removePrefix("files/"), 3_000, ageHours = 47))
        slice(confirmed); assertTrue(slice(confirmed).coldSkip.startsWith("NOTHING_FITS_UNCHANGED"))
        clock += 2 * 3600_000L                         // the 48 h gate has passed for the 3,000 B file
        val s = slice(confirmed)
        assertEquals(s.diagnostic(), 1, s.cold?.evictedFiles); assertFalse(local(young).exists())
        // a small file that becomes eligible through a new checkpoint entry
        val small = cachePath(day(21)); val es = seed(small.removePrefix("files/"), 2_500)
        slice(confirmed); assertTrue(slice(confirmed).coldSkip.startsWith("NOTHING_FITS_UNCHANGED"))
        confirmed.put(small, es)
        val s2 = slice(confirmed)
        assertEquals(s2.diagnostic(), 1, s2.cold?.evictedFiles); assertFalse(local(small).exists())
    }

    // ------------------------------------------------------------------ convergence measurement (before / after)

    /** Representative backlog: many smaller evaluation files and large snapshot files, all past their gates. */
    private fun mixedBacklog(): JSONObject {
        val j = JSONObject()
        for (i in 0 until 12) { val p = cachePath(day(i)); j.put(p, seed(p.removePrefix("files/"), 22 * mib + i * 370_000)) }     // ~22-26 MiB snapshots
        for (i in 0 until 20) { val p = "files/evaluation_metrics_ledger/${day(i)}.json"; j.put(p, seed(p.removePrefix("files/"), if (i % 5 == 0) 24 * mib else 300_000 + i)) }
        for (i in 0 until 30) { val p = "files/day_evaluation/teacher_research_${day(i)}.json"; j.put(p, seed(p.removePrefix("files/"), 25_000 + i)) }
        return j
    }

    private fun converge(label: String, spanning: Boolean, slicesToRun: Int, perSlice: Long): String {
        ColdHistoryStore.spanningVerification = spanning
        val confirmed = mixedBacklog()
        val cache0 = famBytes("evaluation_local_cache"); val eval0 = famBytes("evaluation_metrics_ledger") + famBytes("day_evaluation")
        var verified = 0L; var freedCache = 0L; var freedEval = 0L; var evicted = 0
        val log = StringBuilder()
        for (s in 1..slicesToRun) {
            val c0 = famBytes("evaluation_local_cache")
            val r = trim(confirmed, passBytes = perSlice)
            verified += r.bytesVerified; evicted += r.evictedFiles
            freedCache += c0 - r.cacheBytes; freedEval += r.bytesFreed - (c0 - r.cacheBytes)
            clock += MaintenanceWindow.UNMETERED_INTERVAL_MS
            if (s % 10 == 0) log.append(" s$s:cache=${r.cacheBytes},eval=${r.evalBytes}")
        }
        val cache1 = famBytes("evaluation_local_cache"); val eval1 = famBytes("evaluation_metrics_ledger") + famBytes("day_evaluation")
        return "B553_W1 converge=$label spanning=$spanning slices=$slicesToRun per_slice_allowance=$perSlice ms_per_mib=$msPerMiB " +
            "cache_b=$cache0->$cache1 eval_b=$eval0->$eval1 evicted=$evicted verified_b=$verified freed_cache_b=$freedCache freed_eval_b=$freedEval" + log
    }

    @Test fun measuredConvergenceBeforeAndAfterOnARepresentativeBacklog() {
        msPerMiB = 1_600   // ~0.64 MiB/s effective: a 24 MB file cannot be proven in one 15 s slice (phone)
        val before = converge("whole_file_per_slice", spanning = false, slicesToRun = 60, perSlice = MaintenanceWindow.SLICE_VERIFY_BYTES)
        println(before)
        setUp()
        val after = converge("spanning", spanning = true, slicesToRun = 60, perSlice = MaintenanceWindow.SLICE_VERIFY_BYTES)
        println(after)
        fun v(s: String, k: String) = Regex("$k=(\\d+)->(\\d+)").find(s)!!.groupValues.let { it[1].toLong() to it[2].toLong() }
        val (b0, b1) = v(before, "cache_b"); val (a0, a1) = v(after, "cache_b")
        assertEquals("before: the snapshot family never loses a file", b0, b1)
        assertTrue("after: the snapshot backlog shrinks", a1 < a0 / 2)
        // The phone's starved allowance: nothing fits and nothing is downloaded, before or after.
        setUp(); msPerMiB = 1_600
        val starved = converge("phone_allowance_7052", spanning = true, slicesToRun = 5, perSlice = 7_052)
        println(starved)
        assertTrue(starved, starved.contains("verified_b=0"))
    }
}
