package com.marketradar.app

import android.app.Application
import java.io.File
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZonedDateTime
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * Task D: family-split accounting in the cold path, and the shared eligibility predicate driving
 * the raw cache. The age/quiet gates themselves are unchanged and are pinned here so a later
 * change cannot relax them silently.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class RetentionAccountingTest {
    @get:Rule val tmp = TemporaryFolder()

    private lateinit var files: File
    private lateinit var privateRoot: File

    private fun store(evalCap: Long, cacheCap: Long) =
        ColdHistoryStore(files, privateRoot, "owner-a", ColdHistoryStore.Budgets(evalCap, cacheCap))

    private fun write(rel: String, size: Int): File {
        val f = File(files, rel)
        f.parentFile!!.mkdirs()
        f.writeBytes(ByteArray(size) { 'x'.code.toByte() })
        return f
    }

    private fun setUpDirs() {
        files = tmp.newFolder("files"); privateRoot = tmp.newFolder("private")
    }

    /** No confirmed checkpoint, so nothing can be evicted: this measures ACCOUNTING only. */
    private fun measure(evalCap: Long = 0L, cacheCap: Long = 0L): ColdHistoryStore.Result {
        val now = 1795999200000L
        return store(evalCap, cacheCap).trim(JSONObject(), CloudVault(NoRemote), LocalDate.now(),
            { now }, allowed = { true }, active = { false })
    }

    /** Accounting-only passes never restore: any call here is a test failure. */
    private object NoRemote : CloudVault.Remote {
        override fun put(hash: String, bytes: ByteArray) = throw AssertionError("no upload expected")
        override fun get(hash: String): ByteArray = throw AssertionError("no download expected")
    }

    // ---------------------------------------------------------------- family split

    @Test fun theEvictableCacheFamilyIsCountedSeparatelyFromItsAuxiliaryNeighbours() {
        setUpDirs()
        write("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", 4000)
        write("evaluation_local_cache/brain_snapshot_summaries_2026-11-01.jsonl", 7000)
        write("evaluation_local_cache/brain_snapshot_trim_2026-11-01.jsonl", 500)
        write("evaluation_local_cache/build3_ab_2026-11-01.jsonl", 1500)
        val r = measure()
        // Before the split this was one 13,000-byte number weighed against the 128 MiB cache
        // target, although only the 4,000-byte full snapshot could ever be evicted by this path.
        assertEquals(4000L, r.cacheBytes)
        assertEquals(9000L, r.cacheAuxBytes)
        assertTrue("auxiliary growth is still reported, not dropped", r.cacheAuxBytes > 0)
    }

    @Test fun theEvaluationFamilySplitsManagedFilesFromOtherFilesInItsDirectories() {
        setUpDirs()
        write("day_evaluation/snapshots_2026-11-01.json.gz", 1000)
        write("day_evaluation/outcomes_2026-11-01.json.gz", 2000)
        write("day_evaluation/teacher_research_2026-11-01.json", 300)
        write("day_evaluation/some_other_artifact.json", 4500)
        write("evaluation_metrics_ledger/2026-11-01.json", 700)
        val r = measure()
        assertEquals(1000L + 2000L + 300L + 700L, r.evalBytes)
        assertEquals(4500L, r.evalAuxBytes)
    }

    @Test fun anAuxiliaryFamilyOverTheTargetNoLongerForcesPermanentPendingOrProtected() {
        setUpDirs()
        write("evaluation_local_cache/brain_snapshot_summaries_2026-11-01.jsonl", 50_000)
        val r = measure(evalCap = 10_000L, cacheCap = 10_000L)
        assertEquals(0L, r.cacheBytes)
        assertEquals(50_000L, r.cacheAuxBytes)
        assertEquals("WITHIN_BUDGET", r.outcome)
        assertEquals(0, r.evictedFiles)
    }

    @Test fun theSampleTimestampIsRecordedSoACachedWalkIsNotReadAsFresh() {
        setUpDirs()
        write("evaluation_local_cache/brain_snapshots_2026-11-01.jsonl", 10)
        val r = measure()
        assertEquals(1795999200000L, r.sampledAtMs)
        assertTrue(r.diagnostic().contains("sampledAtMs=1795999200000"))
    }

    // ---------------------------------------------------------------- unchanged gates

    @Test fun protectionReasonsAreNamedAndBounded() {
        setUpDirs()
        // Recent date: fails the 3-day full-snapshot gate.
        val today = LocalDate.now()
        write("evaluation_local_cache/brain_snapshots_$today.jsonl", 20_000)
        // Old date, but the file was just written, so the 48-hour quiet gate holds it.
        write("evaluation_local_cache/brain_snapshots_2026-01-02.jsonl", 20_000)
        val now = System.currentTimeMillis()
        val r = store(0L, 0L).trim(JSONObject(), CloudVault(NoRemote), today, { now },
            allowed = { true }, active = { false })
        assertEquals(2, r.protectedFiles)
        assertEquals(setOf("AGE_GATE", "RECENTLY_MODIFIED"), r.protections.keys)
        assertTrue(r.protections.size <= ColdHistoryStore.MAX_PROTECTION_REASONS)
        assertTrue(r.diagnostic().contains("AGE_GATE:1"))
        assertTrue(r.diagnostic().contains("RECENTLY_MODIFIED:1"))
        // The diagnostic is a bounded summary, not a copy of the inventory.
        assertFalse(r.diagnostic().contains("brain_snapshots_"))
    }

    @Test fun theUnchangedAgeAndQuietGatesArePinned() {
        setUpDirs()
        val today = LocalDate.parse("2026-11-30")
        val now = ZonedDateTime.of(today, LocalTime.of(23, 0), RawCaptureEligibility.IST)
            .toInstant().toEpochMilli()
        val quiet = now - 49L * 60 * 60 * 1000
        // 2 days old full snapshot: below the 3-day gate even when quiet.
        write("evaluation_local_cache/brain_snapshots_2026-11-28.jsonl", 10).setLastModified(quiet)
        // 6 days old evaluation file: below the 7-day gate even when quiet.
        write("day_evaluation/snapshots_2026-11-24.json.gz", 10).setLastModified(quiet)
        val r = store(0L, 0L).trim(JSONObject(), CloudVault(NoRemote), today, { now },
            allowed = { true }, active = { false })
        assertEquals(2, r.protectedFiles)
        assertEquals(mapOf("AGE_GATE" to 2), r.protections)
    }

    // ---------------------------------------------------------------- shared raw gate

    private fun seedRaw(id: String, dir: File, ack: File) {
        File(dir, "$id.body.gz").writeBytes(ByteArray(2000) { 7 })
        File(dir, "$id.json").writeText(JSONObject().put("body_file", "$id.body.gz")
            .put("body_sha256", "a".repeat(64)).put("http_status", 200)
            .put("url", "marketradar://capture/coverage").toString())
        File(ack, id).writeText("verified")
    }

    private fun idAt(date: String, time: String, n: Int) =
        "${ZonedDateTime.of(LocalDate.parse(date), LocalTime.parse(time), RawCaptureEligibility.IST)
            .toInstant().toEpochMilli()}_${java.util.UUID(0, n.toLong())}"

    @Test fun rawDeletionFollowsTheSharedEligibilityPredicateAndNamesWhyItKept() {
        setUpDirs()
        val dir = tmp.newFolder(); val ack = tmp.newFolder(); val receipts = tmp.newFolder()
        val live = idAt("2026-11-27", "09:20:00", 1)       // today, market open
        val past = idAt("2026-11-26", "09:20:00", 2)       // previous session
        seedRaw(live, dir, ack); seedRaw(past, dir, ack)
        val now = ZonedDateTime.of(LocalDate.parse("2026-11-27"), LocalTime.of(11, 56),
            RawCaptureEligibility.IST).toInstant().toEpochMilli()
        val verified = mutableListOf<String>()
        val r = RawCaptureRetention.trim(dir, ack, receipts, "owner-a", { now },
            allowed = { true },
            // The proof step is what the uploader injects; record which ids reach it.
            verify = { _, id -> verified.add(id); throw IllegalStateException("NO_SERVER_IN_TEST") },
            cap = 0L)
        assertEquals("only the completed session may be proved", listOf(past), verified)
        assertEquals(0, r.files)                                   // proof failed, nothing deleted
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED.reason,
            r.protections.keys.first { it.startsWith("PROTECTED_") })
        assertEquals(1, r.protections[RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED.reason])
        assertTrue("both files survive an unproved pass", File(dir, "$live.json").exists())
        assertTrue(File(dir, "$past.json").exists())
        assertEquals(2, r.startedFiles)
        assertEquals(4000L + File(dir, "$live.json").length() + File(dir, "$past.json").length(),
            r.startedBytes)
        assertTrue(r.diagnostic().contains(RawCaptureEligibility.VERSION))
    }

    @Test fun aSatisfiedCacheTargetStillRequestsNoProof() {
        setUpDirs()
        val dir = tmp.newFolder(); val ack = tmp.newFolder(); val receipts = tmp.newFolder()
        seedRaw(idAt("2026-11-26", "09:20:00", 3), dir, ack)
        val now = ZonedDateTime.of(LocalDate.parse("2026-11-27"), LocalTime.of(23, 0),
            RawCaptureEligibility.IST).toInstant().toEpochMilli()
        var proofs = 0
        val r = RawCaptureRetention.trim(dir, ack, receipts, "owner-a", { now },
            allowed = { true }, verify = { _, _ -> proofs++ }, cap = Long.MAX_VALUE)
        assertEquals(0, proofs)
        assertEquals(0, r.files)
        assertEquals(mapOf("WITHIN_CACHE_TARGET" to 1), r.protections)
    }
}
