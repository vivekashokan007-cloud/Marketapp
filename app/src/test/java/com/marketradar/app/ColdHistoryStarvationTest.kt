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
 * R1 documented a head-of-line failure here: one over-budget candidate stopped the pass, and
 * oldest-first ordering put it back at the front on every later pass, so an affordable candidate
 * behind it was never reached. **R2 corrects that** — the budget case is a named outcome and
 * rotates the next pass past the offending candidate. `withoutTheRotationTheSameCandidateIsRetried…`
 * keeps the old behaviour reproducible as the control.
 *
 * What remains, and is reported rather than solved: a file that cannot complete verification
 * inside one checked budget is still never evicted (it no longer blocks anything else); corruption,
 * auth and network failures still stop a pass; and the checked budget is not a hard wall-clock
 * cancellation of a blocking remote request. Nothing here promises full backlog drainage.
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

    /**
     * Latency is PER CHUNK HASH (R2-2), not one uniform delay: that is what makes "a slow
     * candidate and a separately affordable one" a real fixture rather than an assumption.
     */
    private class SlowRemote(
        private val chunks: MutableMap<String, ByteArray>,
        private val msByHash: Map<String, Long>,
        private val defaultMs: Long,
        private val advance: (Long) -> Unit
    ) : CloudVault.Remote {
        var reads = 0
        val readsByHash = mutableMapOf<String, Int>()
        override fun put(hash: String, bytes: ByteArray) { chunks[hash] = bytes }
        override fun get(hash: String): ByteArray {
            reads++; readsByHash[hash] = (readsByHash[hash] ?: 0) + 1
            advance(msByHash[hash] ?: defaultMs)
            return chunks[hash] ?: throw IllegalStateException("MISSING_CHUNK")
        }
    }

    /** The one chunk hash a seeded file restores from, so latency can be set per candidate. */
    private fun chunkOf(entry: JSONObject): String =
        entry.getJSONArray("chunks").getJSONObject(0).getString("hash")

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
        val remote = SlowRemote(store, emptyMap(), 10) { clock += it }
        val r = run(confirmed, remote, today)
        assertEquals(1, r.evictedFiles)
        assertEquals(0, r.errors)
        assertEquals("WITHIN_BUDGET", r.outcome)
    }

    // ---------------------------------------------------------------- fair rotation (R2-2)

    private fun seedPair(): Pair<JSONObject, JSONObject> {
        val a = seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", ByteArray(4096) { 1 })
        val b = seed("evaluation_local_cache/brain_snapshots_2026-11-02.jsonl", ByteArray(2048) { 2 })
        return a to b
    }
    private val pathA = "files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl"
    private val pathB = "files/evaluation_local_cache/brain_snapshots_2026-11-02.jsonl"
    private fun localA() = File(files, "evaluation_local_cache/brain_snapshots_2026-11-01.jsonl")
    private fun localB() = File(files, "evaluation_local_cache/brain_snapshots_2026-11-02.jsonl")
    private val today: LocalDate = LocalDate.parse("2026-11-30")

    /** A is unaffordable per chunk hash; B is comfortably affordable. */
    private fun pairRemote(a: JSONObject, b: JSONObject) = SlowRemote(
        store, mapOf(chunkOf(a) to 25_000L, chunkOf(b) to 200L), 200L) { clock += it }

    @Test fun anOverBudgetCandidateIsNamedDistinctlyAndStillStopsItsOwnPass() {
        setUpDirs()
        val (a, b) = seedPair()
        val confirmed = JSONObject().put(pathA, a).put(pathB, b)
        val r = run(confirmed, pairRemote(a, b), today)
        // The budget is pass-global, so this pass ends here -- that part is unchanged.
        assertEquals(0, r.evictedFiles)
        // But the reason is now distinct from corruption, auth and the ordinary gates...
        assertTrue(r.protections.containsKey("OVER_WORK_BUDGET"))
        assertFalse(r.protections.containsKey("VERIFICATION_FAILED"))
        assertFalse(r.systemicFailure)
        // ...and the next pass is told where to resume.
        assertEquals(pathA, r.timedOutOnPath)
        assertTrue(r.diagnostic().contains("timedOutOn=$pathA"))
        // Codex b549 review: measure the liveness gap. The log now says how big the unaffordable file is.
        assertEquals(a.getLong("size"), r.timedOutSizeBytes)
        assertTrue(r.diagnostic(), r.diagnostic().contains("timedOutSize=${a.getLong("size")}"))
    }

    @Test fun aLaterAffordableCandidateIsReachedAcrossBoundedRepeatedPasses() {
        setUpDirs()
        val (a, b) = seedPair()
        val confirmed = JSONObject().put(pathA, a).put(pathB, b)
        val remote = pairRemote(a, b)
        var evicted = 0
        repeat(4) { evicted += run(confirmed, remote, today).evictedFiles }

        // B is eventually verified and evicted...
        assertFalse("the affordable candidate must be reached", localB().exists())
        // b553: ...and A, whose one chunk cannot be proven inside one checked budget, is no longer stranded: the
        // chunk proven in pass 1 is kept as identity-bound progress and pass 2 deletes A after the boundary
        // re-hash, WITHOUT downloading it again. (Before b553 A was never evicted; see the control below.)
        assertEquals(2, evicted)
        assertFalse(localA().exists())
        assertEquals("A's proof spanned slices; it was downloaded once", 1, remote.readsByHash[chunkOf(a)])
        val index = JSONObject(File(privateRoot, ColdHistoryStore.INDEX).readText())
            .getJSONObject("entries")
        assertTrue(index.has(pathB))
        assertTrue("A gains its durable reference only after its proof completed", index.has(pathA))
    }

    @Test fun withoutTheRotationTheSameCandidateIsRetriedForEverAndBIsNeverReached() {
        // Emulates the pre-R2 implementation exactly: identical code path, scheduling metadata
        // discarded between passes. This is the progress test the old behaviour fails.
        setUpDirs()
        val (a, b) = seedPair()
        val confirmed = JSONObject().put(pathA, a).put(pathB, b)
        val remote = pairRemote(a, b)
        ColdHistoryStore.spanningVerification = false   // b553: the control is the whole-file-per-slice path
        try { repeat(4) {
            run(confirmed, remote, today)
            File(privateRoot, ColdHistoryStore.CURSOR).delete()
        } } finally { ColdHistoryStore.spanningVerification = true }
        assertEquals(4, remote.readsByHash[chunkOf(a)])
        assertNull("B is never even attempted", remote.readsByHash[chunkOf(b)])
        assertTrue(localA().exists())
        assertTrue(localB().exists())
    }

    @Test fun theCursorIsSchedulingMetadataAndCarriesNoVerificationEvidence() {
        setUpDirs()
        val (a, b) = seedPair()
        run(JSONObject().put(pathA, a).put(pathB, b), pairRemote(a, b), today)
        val doc = JSONObject(File(privateRoot, ColdHistoryStore.CURSOR).readText())
        assertEquals(ColdHistoryStore.CURSOR_SCHEMA, doc.getString("schema"))
        assertEquals("owner-a", doc.getString("owner"))
        assertEquals(pathA, doc.getString("after"))
        assertEquals("only schema, owner and a path", 3, doc.length())
        val text = doc.toString()
        assertFalse(text.contains(a.getString("sha256")))
        assertFalse(text.contains("size"))
        assertFalse(text.contains("chunks"))
    }

    @Test fun aCursorFromAnotherAccountIsIgnoredRatherThanInherited() {
        setUpDirs()
        val (a, b) = seedPair()
        File(privateRoot, ColdHistoryStore.CURSOR).writeText(JSONObject()
            .put("schema", ColdHistoryStore.CURSOR_SCHEMA)
            .put("owner", "someone-else").put("after", pathA).toString())
        val remote = pairRemote(a, b)
        // Starts from the beginning, so the slow candidate is attempted first again.
        run(JSONObject().put(pathA, a).put(pathB, b), remote, today)
        assertEquals(1, remote.readsByHash[chunkOf(a)])
        assertNull(remote.readsByHash[chunkOf(b)])
    }

    @Test fun aCursorNamingAVanishedOrUnmanagedPathStartsFromTheBeginning() {
        setUpDirs()
        val (a, b) = seedPair()
        for (after in listOf(
            "files/evaluation_local_cache/brain_snapshots_2020-01-01.jsonl",  // vanished
            "files/not_a_managed_family/whatever.json"                        // unmanaged
        )) {
            // b553: this checks cursor semantics only; drop the previous iteration's spanning progress for A.
            File(privateRoot, ColdHistoryStore.VERIFY_PROGRESS).delete()
            File(privateRoot, ColdHistoryStore.CURSOR).writeText(JSONObject()
                .put("schema", ColdHistoryStore.CURSOR_SCHEMA)
                .put("owner", "owner-a").put("after", after).toString())
            val remote = pairRemote(a, b)
            run(JSONObject().put(pathA, a).put(pathB, b), remote, today)
            assertEquals(after, 1, remote.readsByHash[chunkOf(a)])
        }
    }

    @Test fun aCleanPassClearsTheCursorSoTheRotationCannotDrift() {
        setUpDirs()
        val (a, b) = seedPair()
        val confirmed = JSONObject().put(pathA, a).put(pathB, b)
        run(confirmed, pairRemote(a, b), today)
        assertTrue(File(privateRoot, ColdHistoryStore.CURSOR).exists())
        // Everything affordable now: the pass completes without timing out.
        val fast = SlowRemote(store, emptyMap(), 50L) { clock += it }
        val r = run(confirmed, fast, today)
        assertNull(r.timedOutOnPath)
        assertFalse(File(privateRoot, ColdHistoryStore.CURSOR).exists())
    }

    @Test fun aSystemicFailureStopsThePassAndDoesNotRotate() {
        // A missing chunk stands for corruption / auth / network: fairness is not permission to
        // keep scanning the whole inventory while the account cannot read anything.
        setUpDirs()
        val (a, b) = seedPair()
        store.remove(chunkOf(a))
        val remote = SlowRemote(store, emptyMap(), 10L) { clock += it }
        val r = run(JSONObject().put(pathA, a).put(pathB, b), remote, today)
        assertEquals(1, r.errors)
        assertTrue(r.systemicFailure)
        assertTrue(r.protections.containsKey("VERIFICATION_FAILED"))
        assertNull(r.timedOutOnPath)
        assertFalse(File(privateRoot, ColdHistoryStore.CURSOR).exists())
        assertNull("the pass must stop, not scan on", remote.readsByHash[chunkOf(b)])
        assertTrue(localA().exists()); assertTrue(localB().exists())
    }

    @Test fun rotationIsAPureRoundRobinOverTheSameOrdering() {
        setUpDirs()
        val store0 = ColdHistoryStore(files, privateRoot, "owner-a")
        val items = listOf("a", "b", "c", "d")
        assertEquals(listOf("c", "d", "a", "b"), store0.rotate(items, "b") { it })
        assertEquals(listOf("a", "b", "c", "d"), store0.rotate(items, null) { it })
        assertEquals(listOf("a", "b", "c", "d"), store0.rotate(items, "zz") { it })
        assertEquals(listOf("a", "b", "c", "d"), store0.rotate(items, "d") { it })
    }

    // ---------------------------------------------------------------- data is never at risk

    @Test fun anOverBudgetRefusalDeletesNothingAndWritesNoRemoteReference() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val path = "files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl"
        val payload = ByteArray(4096) { 3 }
        val confirmed = JSONObject().put(path,
            seed("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", payload))
        val remote = SlowRemote(store, emptyMap(), 25_000) { clock += it }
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
        val remote = SlowRemote(store, emptyMap(), 1) { clock += it }
        val r = run(confirmed, remote, today)
        assertEquals(0, r.evictedFiles)
        assertEquals(0, remote.reads)   // refused before any download
        assertTrue(r.protections.containsKey("LOCAL_BYTES_DIFFER_FROM_CHECKPOINT"))
        assertTrue(File(files, rel).exists())
    }
}
