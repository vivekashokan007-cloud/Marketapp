package com.marketradar.app

import android.app.Application
import java.io.File
import java.time.LocalDate
import java.util.zip.GZIPOutputStream
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * Task D.8 — what the 20-second verification budget actually does under a slow remote.
 *
 * Deterministic: a fake clock that only advances when the remote is read, so "slow" is exact and
 * no wall-clock timing is involved. No network and no handset.
 *
 * These tests DOCUMENT current behaviour; they are not a redesign. The head-of-line finding below
 * is reported as a remaining limitation, not fixed in R1.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class ColdHistoryStarvationTest {
    @get:Rule val tmp = TemporaryFolder()

    private lateinit var files: File
    private lateinit var privateRoot: File
    // A plausible epoch: the file-age gates compare against this same clock.
    private var clock = java.time.ZonedDateTime.of(
        java.time.LocalDate.parse("2026-11-30"), java.time.LocalTime.of(23, 0),
        java.time.ZoneId.of("Asia/Kolkata")).toInstant().toEpochMilli()

    /** Each chunk read costs [msPerChunk] of the budget. */
    private class SlowRemote(
        private val chunks: MutableMap<String, ByteArray>,
        private val msPerChunk: Long,
        private val advance: (Long) -> Unit
    ) : CloudVault.Remote {
        var reads = 0
        override fun put(hash: String, bytes: ByteArray) { chunks[hash] = bytes }
        override fun get(hash: String): ByteArray {
            reads++; advance(msPerChunk)
            return chunks[hash] ?: throw IllegalStateException("MISSING_CHUNK")
        }
    }

    private val store = mutableMapOf<String, ByteArray>()

    private fun seed(rel: String, bytes: ByteArray): JSONObject {
        val f = File(files, rel).apply { parentFile!!.mkdirs(); writeBytes(bytes) }
        // One chunk, packed the way CloudVault stores them.
        val packed = java.io.ByteArrayOutputStream().also { out ->
            GZIPOutputStream(out).use { it.write(bytes) }
        }.toByteArray()
        val hash = CloudVault.hash(packed)
        store[hash] = packed
        f.setLastModified(clock - 72L * 60 * 60 * 1000)
        return JSONObject()
            .put("size", bytes.size.toLong())
            .put("sha256", CloudVault.hash(bytes))
            .put("chunks", JSONArray().put(JSONObject().put("hash", hash).put("size", bytes.size)))
    }

    private fun setUpDirs() {
        files = tmp.newFolder("files"); privateRoot = tmp.newFolder("private"); store.clear()
    }

    private fun run(confirmed: JSONObject, remote: SlowRemote, today: LocalDate) =
        ColdHistoryStore(files, privateRoot, "owner-a", ColdHistoryStore.Budgets(0, 0))
            .trim(confirmed, CloudVault(remote), today, { clock },
                allowed = { true }, active = { false })

    // ---------------------------------------------------------------- within budget

    @Test fun aFastRemoteEvictsAndTheBudgetIsNotTheConstraint() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val confirmed = JSONObject()
        confirmed.put("files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl",
            seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", ByteArray(2048) { 7 }))
        val remote = SlowRemote(store, msPerChunk = 10) { clock += it }
        val r = run(confirmed, remote, today)
        assertEquals(1, r.evictedFiles)
        assertEquals(0, r.errors)
        assertEquals("WITHIN_BUDGET", r.outcome)
    }

    // ---------------------------------------------------------------- the starvation case

    @Test fun oneCandidateSlowerThanTheBudgetBlocksEveryLaterFileInTheSamePass() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val confirmed = JSONObject()
        // Oldest date first in the pass order, so this one is always attempted first.
        confirmed.put("files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl",
            seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", ByteArray(4096) { 1 }))
        confirmed.put("files/evaluation_local_cache/brain_snapshots_2026-11-02.jsonl",
            seed("evaluation_local_cache/brain_snapshots_2026-11-02.jsonl", ByteArray(2048) { 2 }))
        // A single chunk read that consumes more than the whole 20-second budget.
        val remote = SlowRemote(store, msPerChunk = 25_000) { clock += it }

        val r = run(confirmed, remote, today)

        // The slow candidate makes NO progress...
        assertEquals(0, r.evictedFiles)
        assertEquals(1, r.errors)
        // ...and the pass stops, so the second file is never attempted at all.
        assertEquals(1, remote.reads)
        assertTrue(File(files, "evaluation_local_cache/brain_snapshots_2026-11-01.jsonl").exists())
        assertTrue("head-of-line: the later, affordable file is still local",
            File(files, "evaluation_local_cache/brain_snapshots_2026-11-02.jsonl").exists())
        assertEquals("PENDING_OR_PROTECTED", r.outcome)
    }

    @Test fun repeatedPassesRetryTheSameCandidateAndNeverReachTheOthers() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val confirmed = JSONObject()
        confirmed.put("files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl",
            seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", ByteArray(4096) { 1 }))
        confirmed.put("files/evaluation_local_cache/brain_snapshots_2026-11-02.jsonl",
            seed("evaluation_local_cache/brain_snapshots_2026-11-02.jsonl", ByteArray(2048) { 2 }))
        val remote = SlowRemote(store, msPerChunk = 25_000) { clock += it }
        repeat(5) { run(confirmed, remote, today) }
        // Five passes, five attempts at the SAME file, zero evictions anywhere.
        assertEquals(5, remote.reads)
        assertTrue(File(files, "evaluation_local_cache/brain_snapshots_2026-11-02.jsonl").exists())
    }

    // ---------------------------------------------------------------- data is never at risk

    @Test fun anOverBudgetRefusalDeletesNothingAndWritesNoRemoteReference() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val path = "files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl"
        val payload = ByteArray(4096) { 3 }
        val confirmed = JSONObject().put(path,
            seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", payload))
        val remote = SlowRemote(store, msPerChunk = 25_000) { clock += it }
        run(confirmed, remote, today)
        val local = File(files, "evaluation_local_cache/brain_snapshots_2026-11-01.jsonl")
        assertTrue(local.exists())
        assertArrayEquals(payload, local.readBytes())
        // No index entry was written, so no later pass can believe it is remote-only.
        val index = File(privateRoot, ColdHistoryStore.INDEX)
        assertFalse("no remote reference may be recorded for an unverified file", index.exists())
    }

    @Test fun theFinalIntegrityCheckIsStillWhatAuthorisesDeletion() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val rel = "evaluation_local_cache/brain_snapshots_2026-11-01.jsonl"
        val entry = seed(rel, ByteArray(2048) { 9 })
        // A confirmed entry whose recorded hash does not match the local bytes must not evict,
        // however fast the remote is.
        entry.put("sha256", "0".repeat(64))
        val confirmed = JSONObject().put("files/$rel", entry)
        val remote = SlowRemote(store, msPerChunk = 1) { clock += it }
        val r = run(confirmed, remote, today)
        assertEquals(0, r.evictedFiles)
        assertEquals(0, remote.reads)   // refused before any download
        assertTrue(r.protections.containsKey("LOCAL_BYTES_DIFFER_FROM_CHECKPOINT"))
        assertTrue(File(files, rel).exists())
    }
}
