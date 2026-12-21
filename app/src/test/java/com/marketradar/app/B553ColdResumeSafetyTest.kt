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
 * b553 R3 (Codex review of f36a832, item 3): cold verification resume must fail safe and keep making progress.
 * Harness copied from B553ColdConvergenceTest (b553 W1). SYNTHETIC: deterministic clock that advances only when the
 * fake remote is read (ms per MiB is the throughput knob), real ColdHistoryStore / CloudVault / DaytimeMaintenance.
 * Phone reference (PHONE-OBSERVED, 4 Dec): verify_budget=7052 with 112 PASS_BUDGET_EXHAUSTED candidates, freed 0
 * from 14:36 to 16:39 IST; the 15 s slices timed out on ~24 MB files (timedOutSize=23,921,019 / 24,004,910 /
 * 23,905,592) and the snapshot cache (1,256,822,382 B) never lost a file while it grew.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class B553ColdResumeSafetyTest {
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
        files = File(c.filesDir, "b553r3/files").apply { deleteRecursively(); mkdirs() }
        privateRoot = File(c.filesDir, "b553r3/private").apply { deleteRecursively(); mkdirs() }
        ColdHistoryStore.spanningVerification = true
        EvaluationStore.resetForTest()
        MaintenancePriority.resetForTest()
    }
    @After fun tearDown() {
        ColdHistoryStore.hashLocal = { EvaluationStore.sha256Plain(it) }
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

    private val progressFile get() = File(privateRoot, ColdHistoryStore.VERIFY_PROGRESS)
    private var hashes = 0
    private val hashMs = mutableListOf<Long>()
    private fun countingHash(onHash: (Int) -> Unit = {}) {
        ColdHistoryStore.hashLocal = { f ->
            hashes++; val t0 = System.nanoTime(); val h = EvaluationStore.sha256Plain(f)
            hashMs.add((System.nanoTime() - t0) / 1_000_000); onHash(hashes); h
        }
    }
    /** The v2 seal, recomputed independently from the documented field order (so a test can forge a VALID seal). */
    private fun seal(d: JSONObject): String = CloudVault.hash(listOf(d.getString("schema"), d.getString("owner"), d.getString("path"),
        d.getString("sha256"), d.getLong("size"), d.getString("chunks_hash"), d.getLong("local_size"), d.getLong("local_mtime"),
        d.getInt("verified_chunks")).joinToString("\n").toByteArray(Charsets.UTF_8))

    // ------------------------------------------------------------------ corrupted progress fails safe

    @Test fun anAlteredCountWithAnUnavailableRemoteChunkNeverDeletesTheLocalFile() {
        val p = cachePath(day(1)); val confirmed = JSONObject().put(p, seed(p.removePrefix("files/"), 5 * mib))
        msPerMiB = 10
        val r1 = trim(confirmed, passBytes = 2L * mib)
        assertEquals(2, r1.partialChunks)
        val rec = JSONObject(progressFile.readText())
        assertEquals(ColdHistoryStore.VERIFY_SCHEMA, rec.getString("schema")); assertEquals(seal(rec), rec.getString("seal"))
        val sha = CloudVault.hash(local(p).readBytes())

        // (a) accidental corruption: the count changes, the seal does not. Remote now unavailable.
        progressFile.writeText(JSONObject(rec.toString()).put("verified_chunks", 5).toString())
        fail = "remote unavailable"
        val ra = trim(confirmed, passBytes = 64L * mib)
        assertTrue(ra.diagnostic(), local(p).exists()); assertEquals(0, ra.evictedFiles)
        assertEquals(sha, CloudVault.hash(local(p).readBytes()))
        assertTrue(ra.diagnostic(), ra.verifyProgressRejected && ra.diagnostic().contains("verify_progress=REJECTED"))
        assertEquals(1, ra.protections["VERIFICATION_FAILED"])
        assertFalse("rejected record dropped", progressFile.exists())

        // (b) an impossible count under a VALID seal (more chunks than the entry has) is rejected, never clamped.
        fail = null; trim(confirmed, passBytes = 2L * mib)
        val rec2 = JSONObject(progressFile.readText()).put("verified_chunks", 999)
        progressFile.writeText(rec2.put("seal", seal(rec2)).toString())
        fail = "remote unavailable"
        val rb = trim(confirmed, passBytes = 64L * mib)
        assertTrue(rb.diagnostic(), local(p).exists()); assertEquals(0, rb.evictedFiles)
        assertTrue(rb.verifyProgressRejected); assertEquals(1, rb.protections["VERIFICATION_FAILED"])

        // (c) a v1 record (the f36a832 format, no seal) is not trusted either.
        fail = null; trim(confirmed, passBytes = 2L * mib)
        val v1 = JSONObject(progressFile.readText()).put("schema", "mr.cold_history.verify.v1").put("verified_chunks", 5); v1.remove("seal")
        progressFile.writeText(v1.toString())
        fail = "remote unavailable"
        val rc = trim(confirmed, passBytes = 64L * mib)
        assertTrue(local(p).exists()); assertEquals(0, rc.evictedFiles)

        // With the remote back, the file is proven from chunk 0 and then evicted.
        fail = null; reads.clear()
        val rd = trim(confirmed, passBytes = 64L * mib)
        assertEquals(rd.diagnostic(), 1, rd.evictedFiles); assertEquals("all chunks re-read", 5, reads.size)
    }

    // ------------------------------------------------------------------ completed proof survives a transient deferral

    @Test fun aDeadlineCrossedInsideTheFinalHashKeepsTheProofThenALaterSliceEvictsWithZeroDownloadsAndRestores() {
        val p = cachePath(day(2)); val entry = seed(p.removePrefix("files/"), 4 * mib); val confirmed = JSONObject().put(p, entry)
        msPerMiB = 10
        // Slice 1: verify all 4 chunks; the boundary hash (2nd full hash) takes past the 15 s slice deadline.
        countingHash { n -> if (n == 2) clock += DaytimeMaintenance.COLD_SLICE_MS }
        val r1 = trim(confirmed, passBytes = 64L * mib)
        assertEquals(r1.diagnostic(), 0, r1.evictedFiles); assertTrue(local(p).exists())
        assertEquals(1, r1.protections["DELETE_DEFERRED_PROOF_KEPT"]); assertEquals(2, hashes); assertEquals(4, reads.size)
        val rec = JSONObject(progressFile.readText()); assertEquals(4, rec.getInt("verified_chunks"))

        // Slice 2: zero downloads, ONE full-file hash (the delete boundary), evicted.
        val readsBefore = reads.values.sum(); hashes = 0; countingHash()
        val r2 = trim(confirmed, passBytes = 7_052)       // even the phone's exhausted allowance is enough: nothing to download
        assertEquals(r2.diagnostic(), 1, r2.evictedFiles); assertFalse(local(p).exists())
        assertEquals("zero repeat downloads", readsBefore, reads.values.sum()); assertEquals(1, hashes)
        assertFalse(progressFile.exists())

        // Restoration from the remote reference gives back the identical bytes.
        assertTrue(store().hydrate(p, CloudVault(remote)))
        assertEquals(entry.getString("sha256"), CloudVault.hash(local(p).readBytes()))
    }

    @Test fun aPinnedDateAtTheDeleteBoundaryKeepsTheProofButAMutationInvalidatesIt() {
        val p = cachePath(day(3)); val confirmed = JSONObject().put(p, seed(p.removePrefix("files/"), 3 * mib))
        val d = day(3)
        msPerMiB = 10
        // A reader pins the date exactly at the delete boundary (after the gates): transient.
        val r1 = store().trim(confirmed, CloudVault(remote), today, { clock }, { true }, { false },
            beforeDelete = { EvaluationStore.beginRead(d) }, passBytes = 64L * mib, passMs = DaytimeMaintenance.COLD_SLICE_MS)
        EvaluationStore.endRead(d)
        assertEquals(r1.diagnostic(), 1, r1.protections["DELETE_DEFERRED_PROOF_KEPT"]); assertTrue(local(p).exists())
        assertEquals(3, JSONObject(progressFile.readText()).getInt("verified_chunks"))
        val readsAfterProof = reads.values.sum()

        // Same size, same mtime, different bytes (a mutation the size/mtime binding cannot see): the boundary hash
        // catches it, the proof is invalidated and the file is kept.
        val f = local(p); val mtime = f.lastModified(); val b = f.readBytes(); b[b.size / 2] = (b[b.size / 2] + 1).toByte()
        f.writeBytes(b); f.setLastModified(mtime)
        countingHash()
        val r2 = trim(confirmed, passBytes = 64L * mib)
        assertEquals(r2.diagnostic(), 0, r2.evictedFiles); assertTrue(f.exists())
        assertEquals(1, r2.protections["CHANGED_OR_UNSAFE_AT_DELETE_BOUNDARY"]); assertFalse(progressFile.exists())
        assertEquals(readsAfterProof, reads.values.sum())
        // Next slice: the pre-check sees the mismatch; nothing downloaded, nothing deleted.
        val r3 = trim(confirmed, passBytes = 64L * mib)
        assertEquals(1, r3.protections["LOCAL_BYTES_DIFFER_FROM_CHECKPOINT"]); assertTrue(f.exists())
    }

    @Test fun whenTwoFullHashesExceedTheSliceTheProofIsKeptAndOneHashFinalizesOnTheNextSlice() {
        // Fake clock: each full-file hash costs 9 s of the 15 s slice (a slow handset on a large file). Before R3 the
        // pre-check + boundary pair (18 s) could never fit, progress was cleared at the boundary and every slice
        // re-downloaded the file: no convergence. Now the completed proof survives and finalization is one hash.
        val p = cachePath(day(5)); val confirmed = JSONObject().put(p, seed(p.removePrefix("files/"), 4 * mib))
        msPerMiB = 10
        countingHash { _ -> clock += 9_000 }
        val slices = mutableListOf<String>()
        var evictedOn = -1
        for (slice in 1..6) {
            val r = trim(confirmed, passBytes = 64L * mib)
            slices.add("slice$slice:evicted=${r.evictedFiles},hashes=$hashes,reads=${reads.values.sum()}")
            if (r.evictedFiles == 1) { evictedOn = slice; break }
        }
        println("B553_R3_SLOW_HASH_CONVERGENCE ${slices.joinToString(" ")}")
        assertEquals(slices.toString(), 2, evictedOn)
        assertEquals("each chunk downloaded once", 4, reads.values.sum()); assertEquals(3, hashes)
    }

    // ------------------------------------------------------------------ measurement (box JVM, real hashing)

    @Test fun measureFullFileHashesAndFinalizationAgainstTheRealSliceBudget() {
        val sizeMiB = 32
        val p = cachePath(day(4)); val confirmed = JSONObject().put(p, seed(p.removePrefix("files/"), sizeMiB * mib))
        msPerMiB = 0
        countingHash()
        val t0 = System.nanoTime()
        val r1 = trim(confirmed, passBytes = 64L * mib)       // verify + pre-check hash + boundary hash + delete
        val slice1Ms = (System.nanoTime() - t0) / 1_000_000
        assertEquals(r1.diagnostic(), 1, r1.evictedFiles); assertEquals(2, hashes)
        val perHash = hashMs.toList()
        val mibPerS = sizeMiB * 1000.0 / perHash.average()
        val projMax = (ColdHistoryStore.MAX_FILE / mib) * 1000.0 / mibPerS
        println("B553_R3_HASH_MEASURE file_MiB=$sizeMiB hash_ms=${perHash.joinToString("/")} MiB_per_s=${"%.0f".format(mibPerS)} " +
            "slice_wall_ms=$slice1Ms slice_budget_ms=${DaytimeMaintenance.COLD_SLICE_MS} " +
            "projected_MAX_FILE_128MiB: two_hashes_ms=${"%.0f".format(2 * projMax)} finalize_one_hash_ms=${"%.0f".format(projMax)}")
    }
}
