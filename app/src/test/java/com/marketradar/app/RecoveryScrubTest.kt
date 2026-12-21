package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.nio.file.Files
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicLong

/** The resumable integrity audit: bounded slices, durable cursor, fair under continuous writes; read
 *  errors are never verification; oversized files resume; it only REPORTS, never uploads or deletes. */
class RecoveryScrubTest {
    private val wall = AtomicLong(1_796_000_000_000L)
    private val mono = AtomicLong(0L)
    private fun dir(): File = Files.createTempDirectory("scrub").toFile()
    private fun sha(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }

    /** In-memory files with real content, so the audit really hashes. */
    private class Disk(n: Int, size: Int) {
        val bytes = LinkedHashMap<String, ByteArray>()
        init { for (i in 0 until n) bytes["files/f_%03d".format(i)] = ByteArray(size) { (i * 31 + it).toByte() } }
        val failing = HashMap<String, Int>() // path -> remaining failures (Int.MAX_VALUE = always)
        var slowPerBlockMs = 0L
        var onBlock: (() -> Unit)? = null
        fun open(path: String, mono: AtomicLong): InputStream {
            val b = bytes.getValue(path)
            val f = failing[path]
            val fail = f != null && f > 0
            if (fail) failing[path] = f!! - 1
            return object : InputStream() {
                val inner = ByteArrayInputStream(b)
                override fun read() = inner.read()
                override fun skip(n: Long) = inner.skip(n)
                override fun read(buf: ByteArray, off: Int, len: Int): Int {
                    if (fail) throw IOException("EIO") // the read itself fails, after the per-block checkpoint
                    mono.addAndGet(slowPerBlockMs); onBlock?.invoke(); return inner.read(buf, off, len)
                }
            }
        }
    }
    private fun baseline(d: Disk) = d.bytes.mapValues { (p, b) -> RecoveryBaseline.Entry("sig:$p", sha(b), b.size.toLong()) }

    private fun slice(dir: File, d: Disk, base: Map<String, RecoveryBaseline.Entry>, bytes: Long,
                      sig: (String) -> String? = { p -> base[p]?.sig }, checkpoint: () -> Boolean = { true }, ms: Long = 5_000L) =
        RecoveryScrub(dir, "owner").slice(base, { wall.get() }, { mono.get() }, sig, { d.open(it, mono) }, checkpoint,
            sliceBytes = bytes, sliceMs = ms)

    @Test fun aCycleIsSpreadOverBoundedSlicesAndResumesFromTheDurableCursor() {
        val dd = dir(); val d = Disk(100, 100_000); val base = baseline(d)
        var slices = 0; var clean = false
        while (!clean && slices < 50) {
            val r = slice(dd, d, base, bytes = 1_000_000L) // a NEW RecoveryScrub instance each slice: as across a restart
            assertTrue(r.bytesRead <= 1_000_000L + BoundedHash.BLOCK)
            slices++; clean = r.cycleCompleted
        }
        assertTrue(clean); assertEquals(10, slices)
        val k = RecoveryScrub(dd, "owner").cursor()
        assertEquals(1L, k.cyclesCompleted); assertNull(k.after)
        assertNotNull(k.auditAgeMs(wall.get()))
    }

    @Test fun aSilentRewriteIsReportedOnlyWhenTheSignatureStillMatches() {
        val dd = dir(); val d = Disk(5, 1000); val base = baseline(d)
        d.bytes["files/f_002"] = ByteArray(1000) { 7 }
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertEquals(listOf("files/f_002"), r.mismatched)
        assertEquals(1L, r.cursor.mismatches)
    }

    @Test fun aMismatchedFileMustNotCompleteACleanIntegrityCycle() {
        val dd = dir(); val d = Disk(5, 1000); val base = baseline(d)
        d.bytes["files/f_002"] = ByteArray(1000) { 7 } // silent rewrite: signature still matches the baseline
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertEquals(listOf("files/f_002"), r.mismatched)
        assertEquals(4, r.filesVerified)
        assertTrue("the sweep finished", r.sweepCompleted)
        assertFalse("but a sweep with a mismatch is not a clean cycle", r.cycleCompleted)
        assertEquals(0L, r.cursor.cyclesCompleted)
        assertNull("audit age does not advance for a sweep that left a file unverified", r.cursor.auditAgeMs(wall.get()))
        // CloudRecovery drops the mismatched path from the baseline; the next full sweep is then clean.
        val corrected = base - "files/f_002"
        var clean = false; var n = 0
        while (!clean && n < 5) { clean = slice(dd, d, corrected, bytes = Long.MAX_VALUE).cycleCompleted; n++ }
        assertTrue(clean)
        assertEquals(1L, RecoveryScrub(dd, "owner").cursor().cyclesCompleted)
        assertNotNull(RecoveryScrub(dd, "owner").cursor().auditAgeMs(wall.get()))
    }

    @Test fun aMismatchFoundEarlyBlocksTheCleanCycleEvenWhenALaterSliceCompletesTheSweep() {
        val dd = dir(); val d = Disk(10, 1000); val base = baseline(d)
        d.bytes["files/f_001"] = ByteArray(1000) { 9 } // mismatch near the start of the sweep
        var r = slice(dd, d, base, bytes = 2500) // a few files per slice
        assertTrue("found early", r.mismatched.contains("files/f_001"))
        assertFalse(r.cycleCompleted)
        var guard = 0
        while (!r.sweepCompleted && guard++ < 20) r = slice(dd, d, base, bytes = 2500)
        assertTrue(r.sweepCompleted)
        assertFalse("the completing slice still knows the sweep had a mismatch", r.cycleCompleted)
        assertEquals(0L, r.cursor.cyclesCompleted)
        assertNull(r.cursor.auditAgeMs(wall.get()))
    }

    @Test fun aFileChangedDuringReadIsSkippedNotMismatchedAndDoesNotRecordAnError() {
        val dd = dir(); val d = Disk(3, 3 * BoundedHash.BLOCK); val base = baseline(d)
        var blocks = 0; d.onBlock = { blocks++ }
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE,
            sig = { p -> if (p == "files/f_001" && blocks > 4) "moved-on" else base[p]!!.sig })
        assertTrue("not a corruption finding", r.mismatched.isEmpty())
        assertTrue("not a read error", r.readErrors.isEmpty())
        assertTrue("counted as a pending change", r.skippedChanged >= 1)
        assertEquals(0, r.unresolvedErrors)
    }

    @Test fun aFileChangedSinceTheBaselineIsAPendingChangeNotAnAuditFinding() {
        val dd = dir(); val d = Disk(5, 1000); val base = baseline(d)
        d.bytes["files/f_001"] = ByteArray(1000) { 9 }
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE, sig = { p -> if (p == "files/f_001") "new-sig" else base[p]!!.sig })
        assertTrue(r.mismatched.isEmpty()); assertEquals(1, r.skippedChanged)
    }

    @Test fun aWriteDuringTheHashIsNotReportedAsCorruption() {
        val dd = dir(); val d = Disk(3, 3 * BoundedHash.BLOCK); val base = baseline(d)
        var blocks = 0
        d.onBlock = { blocks++ }
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE,
            sig = { p -> if (p == "files/f_001" && blocks > 4) "moved-on" else base[p]!!.sig })
        assertTrue(r.mismatched.isEmpty())
    }

    // ---- R1: read errors are never verification -------------------------------------------------

    @Test fun aFailedReadIsNotCountedAsVerifiedAndBlocksACleanCycle() {
        val dd = dir(); val d = Disk(4, 100); val base = baseline(d)
        d.failing["files/f_001"] = Int.MAX_VALUE
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertEquals(listOf("files/f_001"), r.readErrors)
        assertEquals(3, r.filesVerified); assertEquals(300L, r.bytesVerified)
        assertTrue(r.sweepCompleted)
        assertFalse("a sweep with an unread file is not a clean cycle", r.cycleCompleted)
        assertEquals(0L, r.cursor.cyclesCompleted)
        assertNull(r.cursor.auditAgeMs(wall.get()))
        assertEquals(1, r.unresolvedErrors)
    }

    @Test fun aRepeatedFailureStaysUnresolvedAcrossSlicesAndRestarts() {
        val dd = dir(); val d = Disk(4, 100); val base = baseline(d)
        d.failing["files/f_002"] = Int.MAX_VALUE
        repeat(5) { wall.addAndGet(60_000); slice(dd, d, base, bytes = Long.MAX_VALUE) }
        val k = RecoveryScrub(dd, "owner").cursor() // a fresh instance: the record is durable
        val e = k.errors.getValue("files/f_002")
        assertTrue("retried every slice: ${e.attempts}", e.attempts >= 5)
        assertEquals(0L, k.cyclesCompleted)
        assertEquals("IOException", e.error)
    }

    @Test fun anErrorResolvesOnlyByALaterSuccessfulVerification() {
        val dd = dir(); val d = Disk(4, 100); val base = baseline(d)
        d.failing["files/f_003"] = 3 // fails three times, then reads
        slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertEquals(1, RecoveryScrub(dd, "owner").cursor().errors.size)
        val r2 = slice(dd, d, base, bytes = Long.MAX_VALUE) // retry fails, then the sweep fails it again
        assertEquals(1, r2.unresolvedErrors)
        val r3 = slice(dd, d, base, bytes = Long.MAX_VALUE) // retry reads OK
        assertEquals(listOf("files/f_003"), r3.resolvedErrors)
        assertEquals(0, r3.unresolvedErrors)
        // The NEXT complete sweep with no errors is the first clean cycle.
        var clean = r3.cycleCompleted
        repeat(3) { if (!clean) clean = slice(dd, d, base, bytes = Long.MAX_VALUE).cycleCompleted }
        assertTrue(clean)
        assertEquals(1L, RecoveryScrub(dd, "owner").cursor().cyclesCompleted)
    }

    @Test fun anErroredPathThatDisappearsIsResolved() {
        val dd = dir(); val d = Disk(3, 100); val base = baseline(d)
        d.failing["files/f_000"] = Int.MAX_VALUE
        slice(dd, d, base, bytes = Long.MAX_VALUE)
        val gone = base - "files/f_000"
        val r = slice(dd, d, gone, bytes = Long.MAX_VALUE, sig = { p -> gone[p]?.sig })
        assertEquals(listOf("files/f_000"), r.resolvedErrors)
    }

    @Test fun errorRetriesAreBoundedPerSliceAndRotate() {
        val dd = dir(); val d = Disk(20, 100); val base = baseline(d)
        (0 until 20).forEach { d.failing["files/f_%03d".format(it)] = Int.MAX_VALUE }
        slice(dd, d, base, bytes = Long.MAX_VALUE) // records 20 errors
        val tried = HashSet<String>()
        repeat(5) { wall.addAndGet(1000)
            var calls = 0 // one checkpoint call per file attempt: allow exactly the retries, then yield
            val r = slice(dd, d, base, bytes = Long.MAX_VALUE, checkpoint = { calls++ < RecoveryScrub.MAX_ERROR_RETRIES_PER_SLICE })
            assertEquals(RecoveryScrub.MAX_ERROR_RETRIES_PER_SLICE, r.readErrors.size)
            assertEquals("PRIORITY_YIELD", r.stoppedBy)
            assertNull("a yield before any byte leaves nothing to resume", r.cursor.partial)
            tried += r.readErrors
        }
        assertEquals("least-recently-tried first reaches every error", 20, tried.size)
    }

    // ---- R2: bounded, resumable reads ----------------------------------------------------------------

    @Test fun aFileLargerThanTheSliceIsHashedAcrossSlicesAndRestartsWithoutStarvation() {
        val dd = dir()
        val d = Disk(1, 10 * BoundedHash.BLOCK + 123); val base = baseline(d)
        var slices = 0; var r: RecoveryScrub.SliceResult
        do { r = slice(dd, d, base, bytes = 2L * BoundedHash.BLOCK); slices++
            assertTrue("slice read ${r.bytesRead}", r.bytesRead <= 2L * BoundedHash.BLOCK)
        } while (!r.cycleCompleted && slices < 20)
        assertTrue(r.cycleCompleted)
        assertEquals("ceil(10.0001 MiB / 2 MiB)", 6, slices)
        assertEquals(1, r.filesVerified + 0) // verified once, in the slice that finished it
    }

    @Test fun aSilentRewriteOfAnOversizedFileIsStillCaughtAfterResuming() {
        val dd = dir()
        val d = Disk(1, 6 * BoundedHash.BLOCK); val base = baseline(d)
        slice(dd, d, base, bytes = 2L * BoundedHash.BLOCK) // first part hashed and saved
        d.bytes["files/f_000"] = d.bytes.getValue("files/f_000").copyOf().also { it[it.size - 1] = 42 } // tail rewritten, sig kept
        var r: RecoveryScrub.SliceResult
        var n = 0
        do { r = slice(dd, d, base, bytes = 2L * BoundedHash.BLOCK); n++ } while (r.mismatched.isEmpty() && n < 10)
        assertEquals(listOf("files/f_000"), r.mismatched)
    }

    @Test fun theTimeBudgetIsCheckedBetweenBlocksOfOneFile() {
        val dd = dir(); val d = Disk(1, 20 * BoundedHash.BLOCK); val base = baseline(d)
        d.slowPerBlockMs = 1_000 // a slow read: one second per block
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE, ms = 5_000)
        assertEquals("SLICE_TIME", r.stoppedBy)
        assertTrue("stopped inside the file after ~5 blocks: ${r.bytesRead}", r.bytesRead in 5L * BoundedHash.BLOCK..7L * BoundedHash.BLOCK)
        assertNotNull(RecoveryScrub(dd, "owner").cursor().partial)
    }

    @Test fun aPriorityArrivalInsideAFileStopsAtTheNextBlockAndTheNextSliceResumes() {
        val dd = dir(); val d = Disk(1, 8 * BoundedHash.BLOCK); val base = baseline(d)
        var blocks = 0; d.onBlock = { blocks++ }
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE, checkpoint = { blocks < 3 })
        assertEquals("PRIORITY_YIELD", r.stoppedBy)
        assertEquals(3L * BoundedHash.BLOCK, r.bytesRead)
        d.onBlock = null
        val r2 = slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertTrue(r2.cycleCompleted)
        // Small file fits -> platform digest; when stopped it restarts in resumable mode from zero.
        assertTrue(r2.bytesRead >= 5L * BoundedHash.BLOCK)
    }

    @Test fun remoteOnlyHistoryIsNotAuditedLocally() {
        val dd = dir(); val d = Disk(0, 0)
        val base = mapOf("files/day_evaluation/x.json.gz" to RecoveryBaseline.Entry(RecoveryBaseline.REMOTE + "a".repeat(64), "a".repeat(64), 5))
        val r = slice(dd, d, base, bytes = Long.MAX_VALUE)
        assertEquals(0, r.filesVerified); assertTrue(r.cycleCompleted)
    }

    @Test fun anotherOwnersCursorIsNeverInherited() {
        val dd = dir(); val d = Disk(10, 100); val base = baseline(d)
        var allowed = 4
        slice(dd, d, base, bytes = Long.MAX_VALUE, checkpoint = { allowed-- > 0 })
        assertNull(RecoveryScrub(dd, "other-account").cursor().after)
        assertNull(RecoveryScrub(dd, "other-account").cursor().partial)
    }

    @Test fun sliceSizeTargetsASixHourCycleWithinItsClamps() {
        val phone = RecoveryScrub.sliceBytesFor(2_722_528_447L)
        assertTrue("phone slice=$phone", phone in 37_000_000L..39_000_000L)
        assertEquals(RecoveryScrub.MIN_SLICE_BYTES, RecoveryScrub.sliceBytesFor(10_000_000L))
        assertEquals(RecoveryScrub.SLICE_BYTES, RecoveryScrub.sliceBytesFor(50L * 1024 * 1024 * 1024))
    }
}
