package com.marketradar.app

import org.junit.After
import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** The durable change journal: exact paths survive a new instance (a restart), consumption keeps what was
 *  appended after the snapshot, failures are reported, and anything torn or truncated degrades to
 *  "re-hash everything", never to "nothing changed". */
class ChangeJournalTest {
    @After fun tearDown() { ChangeJournal.testFailWrites = false }

    private fun journal(): Pair<File, ChangeJournal> {
        val f = File(Files.createTempDirectory("journal").toFile(), ChangeJournal.FILE)
        return f to ChangeJournal(f)
    }

    @Test fun pathsSurviveANewInstanceAndRepeatsAreNotRewritten() {
        val (f, j) = journal()
        assertTrue(j.record("files/status/tick.json")); assertTrue(j.record("prefs/market_radar.json"))
        val len = f.length()
        assertTrue(j.record("files/status/tick.json"))
        assertEquals("a path already journaled costs no append or fsync", len, f.length())
        assertTrue(f.readText().startsWith(ChangeJournal.HEADER + "\n"))
        val s = ChangeJournal(f).snapshot()
        assertEquals(setOf("files/status/tick.json", "prefs/market_radar.json"), s.paths)
        assertFalse(s.overflow)
    }

    @Test fun deferredPendingChecksDoNotStartNewCoalescingGenerations() {
        val (file, journal) = journal()
        assertFalse(journal.hasPending())
        assertTrue(journal.record("files/position.json"))
        val originalLength = file.length()
        repeat(500) {
            assertTrue(journal.hasPending())
            assertTrue(journal.record("files/position.json"))
        }
        assertEquals(originalLength, file.length())
        val snapshot = journal.snapshot()
        assertTrue(journal.record("files/position.json"))
        journal.consume(snapshot)
        assertTrue(ChangeJournal(file).hasPending())
    }

    @Test fun pendingCheckTreatsTornJournalAsPending() {
        val (file, journal) = journal()
        file.writeText(ChangeJournal.HEADER + "\nfiles/unfinished")
        assertTrue(journal.hasPending())
    }

    @Test fun aWriteFailureIsReportedNotSwallowed() {
        val (_, j) = journal()
        ChangeJournal.testFailWrites = true
        assertFalse(j.record("files/position.json"))
        ChangeJournal.testFailWrites = false
        assertTrue("recovers once storage does", j.record("files/position.json"))
        assertEquals(setOf("files/position.json"), j.snapshot().paths)
    }

    @Test fun anUnavailableLocationFailsLoudly() {
        val blocker = Files.createTempFile("not-a-dir", "").toFile() // a FILE where the directory should be
        val j = ChangeJournal(File(blocker, ChangeJournal.FILE))
        assertFalse(j.record("files/position.json"))
    }

    @Test fun consumeKeepsWhatWasAppendedAfterTheSnapshot() {
        val (f, j) = journal()
        j.record("files/a/1.json")
        val s = j.snapshot()
        j.record("files/b/2.json") // lands while the pass runs
        j.consume(s)
        val after = ChangeJournal(f).snapshot()
        assertEquals(setOf("files/b/2.json"), after.paths); assertFalse(after.overflow)
        j.record("files/a/1.json") // the mirror was reloaded: a consumed path is appended again
        assertEquals(setOf("files/a/1.json", "files/b/2.json"), ChangeJournal(f).snapshot().paths)
        j.consume(j.snapshot())
        assertFalse(f.exists()); assertTrue(j.snapshot().isEmpty)
    }

    @Test fun aSecondObservedWriteAfterSnapshotMustRemainPendingAfterConsumption() {
        val (f, j) = journal()
        assertTrue(j.record("files/position.json"))
        val uploading = j.snapshot()
        assertTrue(j.record("files/position.json")) // a second observed write to the same path, after the snapshot
        j.consume(uploading)
        assertFalse("the post-snapshot write survives consume of the snapshot", ChangeJournal(f).snapshot().isEmpty)
        assertEquals(setOf("files/position.json"), ChangeJournal(f).snapshot().paths)
    }

    @Test fun repeatedEventsAcrossSnapshotBoundariesEachSurviveTheirSnapshot() {
        val (f, j) = journal()
        j.record("files/p.json")
        repeat(3) {
            val s = j.snapshot()
            j.record("files/p.json") // written again in each generation
            j.consume(s)
            assertEquals("each generation's write survives its own consume", setOf("files/p.json"), ChangeJournal(f).snapshot().paths)
        }
        j.consume(j.snapshot())
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun withinOneGenerationARepeatIsStillCoalesced() {
        val (f, j) = journal()
        j.record("files/p.json")
        j.snapshot()
        j.record("files/p.json")
        val len = f.length()
        assertTrue(j.record("files/p.json")) // same path again, same generation
        assertEquals("no extra append within a generation", len, f.length())
    }

    @Test fun aWriteAfterAnOverflowSnapshotMustSurviveConsumption() {
        val (f, j) = journal()
        f.writeText(ChangeJournal.HEADER + "\n" + ChangeJournal.OVERFLOW + "\n") // a valid persisted overflow journal
        val uploading = j.snapshot()
        assertTrue(uploading.overflow)
        assertTrue(j.record("files/position.json")) // a write observed after the overflow snapshot
        j.consume(uploading)
        val after = ChangeJournal(f).snapshot()
        assertFalse("the post-overflow-snapshot write is not lost", after.isEmpty)
        assertEquals(setOf("files/position.json"), after.paths)
    }

    @Test fun realSizeLimitOverflowThenAPostSnapshotWriteSurvives() {
        val (f, j) = journal()
        var i = 0
        while (f.length() < ChangeJournal.MAX_BYTES) j.record("files/dir/file_%07d.json".format(i++))
        assertTrue(j.record("files/dir/trip.json")) // appends the OVERFLOW marker through the public path
        val uploading = j.snapshot()
        assertTrue(uploading.overflow)
        assertTrue(j.record("files/position.json")) // after the overflow snapshot; file is still at the bound
        j.consume(uploading)
        val after = ChangeJournal(f).snapshot()
        assertFalse("something survives beyond the consumed overflow boundary", after.isEmpty)
        assertTrue("still re-hash-everything until it is itself consumed", after.overflow)
    }

    @Test fun overflowDoesNotLeakCleanAcrossRepeatedSnapshotAndConsume() {
        val (f, j) = journal()
        f.writeText(ChangeJournal.HEADER + "\n" + ChangeJournal.OVERFLOW + "\n")
        // Only the first generation carries the seeded marker; after it is consumed the later
        // generations are ordinary. Each generation's write must survive its own consume.
        repeat(3) {
            val s = j.snapshot()
            if (it == 0) assertTrue("the seeded marker is in the first generation", s.overflow)
            j.record("files/p_$it.json")
            j.consume(s)
            assertEquals(setOf("files/p_$it.json"), ChangeJournal(f).snapshot().paths)
        }
        j.consume(j.snapshot())
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun aTornFinalLineMeansReHashEverything() {
        val (f, j) = journal()
        j.record("files/a/1.json")
        f.appendText("files/b/par") // cut short mid-append
        val s = j.snapshot()
        assertTrue(s.overflow)
        assertTrue("the complete lines are still reported", "files/a/1.json" in s.paths)
    }

    @Test fun aMissingOrDamagedHeaderMeansReHashEverything() {
        val (f, j) = journal()
        f.writeText("files/a/1.json\n") // no header: truncated from the front or foreign
        assertTrue(j.snapshot().overflow)
        f.writeText("#mr.change_journ") // truncated inside the header
        assertTrue(ChangeJournal(f).snapshot().overflow)
        f.writeText(ChangeJournal.HEADER + "\n../escape\n") // a line that is not a valid path
        assertTrue(ChangeJournal(f).snapshot().overflow)
    }

    @Test fun anEmptyFileIsEmpty() {
        val (f, j) = journal()
        f.parentFile.mkdirs(); f.writeBytes(ByteArray(0))
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun invalidPathsAreNotRecorded() {
        val (_, j) = journal()
        j.record("../etc/passwd"); j.record("files/a\nfiles/b")
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun theSizeBoundBecomesASingleOverflowMarker() {
        val (f, j) = journal()
        var i = 0
        while (f.length() < ChangeJournal.MAX_BYTES) assertTrue(j.record("files/dir/file_%06d.json".format(i++)))
        val atLimit = f.length()
        repeat(1000) { assertTrue(j.record("files/more/x_$it.json")) }
        assertTrue(f.length() <= atLimit + ChangeJournal.OVERFLOW.length + 1)
        val s = j.snapshot()
        assertTrue(s.overflow)
        j.consume(s)
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun concurrentAppendsAreAllRecorded() {
        val (f, j) = journal()
        val threads = (0 until 8).map { t -> Thread { repeat(200) { assertTrue(j.record("files/t$t/p_$it.json")) } } }
        threads.forEach { it.start() }; threads.forEach { it.join() }
        val s = ChangeJournal(f).snapshot()
        assertFalse(s.overflow)
        assertEquals(1600, s.paths.size)
    }

    @Test fun anEmptySnapshotConsumesNothing() {
        val (f, j) = journal()
        val s = j.snapshot()
        j.record("files/a/1.json")
        j.consume(s)
        assertEquals(setOf("files/a/1.json"), ChangeJournal(f).snapshot().paths)
    }
}
