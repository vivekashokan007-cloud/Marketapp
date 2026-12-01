package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.concurrent.atomic.AtomicLong

/** The resumable integrity audit: bounded slices, durable cursor, fair under continuous writes, and it
 *  only ever REPORTS a silent rewrite; it never uploads, commits or deletes. */
class RecoveryScrubTest {
    private val wall = AtomicLong(1_796_000_000_000L)
    private val mono = AtomicLong(0L)
    private fun dir(): File = Files.createTempDirectory("scrub").toFile()
    private fun baseline(n: Int, size: Long = 1_000_000L) = (0 until n).associate {
        "files/f_%03d".format(it) to RecoveryBaseline.Entry("sig$it", "%064x".format(it), size) }

    private fun slice(s: RecoveryScrub, base: Map<String, RecoveryBaseline.Entry>, bytes: Long,
                      sig: (String) -> String? = { p -> base[p]!!.sig }, hash: (String) -> String = { p -> base[p]!!.sha256 },
                      checkpoint: () -> Boolean = { true }) =
        s.slice(base, { wall.get() }, { mono.get() }, sig, hash, checkpoint, sliceBytes = bytes)

    @Test fun aCycleIsSpreadOverBoundedSlicesAndResumesFromTheDurableCursor() {
        val d = dir(); val base = baseline(100)
        val seen = HashSet<String>()
        var slices = 0
        var cycleDone = false
        while (!cycleDone && slices < 50) {
            // A NEW instance each slice: the cursor is on disk, as across a process restart.
            val r = slice(RecoveryScrub(d, "owner"), base, bytes = 10_000_000L,
                hash = { p -> seen += p; base[p]!!.sha256 })
            assertTrue(r.bytesVerified <= 10_000_000L)
            slices++; cycleDone = r.cycleCompleted
        }
        assertTrue(cycleDone)
        assertEquals(10, slices)
        assertEquals(base.keys, seen) // every entry exactly covered
        assertEquals(1L, RecoveryScrub(d, "owner").cursor().cyclesCompleted)
        assertNull(RecoveryScrub(d, "owner").cursor().after) // next cycle starts at the beginning
    }

    @Test fun aSilentRewriteIsReportedOnlyWhenTheSignatureStillMatches() {
        val d = dir(); val base = baseline(5)
        val r = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE,
            hash = { p -> if (p == "files/f_002") "f".repeat(64) else base[p]!!.sha256 })
        assertEquals(listOf("files/f_002"), r.mismatched)
        assertEquals(1L, RecoveryScrub(d, "owner").cursor().mismatches)
    }

    @Test fun aFileChangedSinceTheBaselineIsAPendingChangeNotAnAuditFinding() {
        val d = dir(); val base = baseline(5)
        val r = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE,
            sig = { p -> if (p == "files/f_001") "new-sig" else base[p]!!.sig },
            hash = { p -> if (p == "files/f_001") "f".repeat(64) else base[p]!!.sha256 })
        assertTrue(r.mismatched.isEmpty())
        assertEquals(1, r.skippedChanged)
    }

    @Test fun aWriteDuringTheHashIsNotReportedAsCorruption() {
        val d = dir(); val base = baseline(3)
        var hashing = false
        val r = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE,
            sig = { p -> if (p == "files/f_001" && hashing) "moved-on" else base[p]!!.sig },
            hash = { p -> hashing = true; (if (p == "files/f_001") "f".repeat(64) else base[p]!!.sha256).also { if (p != "files/f_001") hashing = false } })
        assertTrue(r.mismatched.isEmpty())
    }

    @Test fun aPriorityYieldStopsTheSliceAndTheNextOneContinuesWhereItStopped() {
        val d = dir(); val base = baseline(10)
        var allowed = 3
        val first = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE, checkpoint = { allowed-- > 0 })
        assertEquals("PRIORITY_YIELD", first.stoppedBy)
        assertEquals(3, first.filesVerified)
        val second = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE)
        assertEquals(7, second.filesVerified)
        assertTrue(second.cycleCompleted)
    }

    @Test fun theTimeBudgetBoundsASlice() {
        val d = dir(); val base = baseline(10)
        val r = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE,
            hash = { p -> mono.addAndGet(2_000); base[p]!!.sha256 })
        assertEquals("SLICE_TIME", r.stoppedBy)
        assertEquals(3, r.filesVerified) // 0, 2 s, 4 s started; the fourth would start at 6 s > 5 s
    }

    @Test fun remoteOnlyHistoryIsNotAuditedLocally() {
        val d = dir()
        val base = mapOf("files/day_evaluation/x.json.gz" to RecoveryBaseline.Entry(RecoveryBaseline.REMOTE + "a".repeat(64), "a".repeat(64), 5))
        val r = slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE, hash = { error("must not read a remote-only entry") })
        assertEquals(0, r.filesVerified)
        assertTrue(r.cycleCompleted)
    }

    @Test fun anotherOwnersCursorIsNeverInherited() {
        val d = dir(); val base = baseline(10)
        var allowed = 4
        slice(RecoveryScrub(d, "owner"), base, bytes = Long.MAX_VALUE, checkpoint = { allowed-- > 0 })
        assertNull(RecoveryScrub(d, "other-account").cursor().after)
    }

    @Test fun sliceSizeTargetsASixHourCycleWithinItsClamps() {
        // Phone, 30 Nov: 2,722,528,447 portable bytes -> about 38 MB per five-minute slice.
        val phone = RecoveryScrub.sliceBytesFor(2_722_528_447L)
        assertTrue("phone slice=$phone", phone in 37_000_000L..39_000_000L)
        assertEquals(RecoveryScrub.MIN_SLICE_BYTES, RecoveryScrub.sliceBytesFor(10_000_000L))
        assertEquals(RecoveryScrub.SLICE_BYTES, RecoveryScrub.sliceBytesFor(50L * 1024 * 1024 * 1024))
        val slicesPerCycle = RecoveryScrub.TARGET_CYCLE_MS / RecoveryScrub.SLICE_INTERVAL_MS
        assertTrue(phone * slicesPerCycle >= 2_722_528_447L)
    }
}
