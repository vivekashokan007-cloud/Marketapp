package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** The durable change journal: exact paths survive a new instance (a restart), consumption keeps what was
 *  appended after the snapshot, a torn final line is ignored, and the size bound degrades to "re-hash all". */
class ChangeJournalTest {
    private fun journal(): Pair<File, ChangeJournal> {
        val f = File(Files.createTempDirectory("journal").toFile(), ChangeJournal.FILE)
        return f to ChangeJournal(f)
    }

    @Test fun pathsSurviveANewInstance() {
        val (f, j) = journal()
        j.record("files/status/tick.json"); j.record("prefs/market_radar.json"); j.record("files/status/tick.json")
        val s = ChangeJournal(f).snapshot()
        assertEquals(setOf("files/status/tick.json", "prefs/market_radar.json"), s.paths)
        assertFalse(s.overflow)
    }

    @Test fun consumeKeepsWhatWasAppendedAfterTheSnapshot() {
        val (f, j) = journal()
        j.record("files/a/1.json")
        val s = j.snapshot()
        j.record("files/b/2.json") // lands while the pass runs
        j.consume(s)
        assertEquals(setOf("files/b/2.json"), ChangeJournal(f).snapshot().paths)
        j.consume(j.snapshot())
        assertFalse(f.exists())
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun aTornFinalLineIsIgnored() {
        val (f, j) = journal()
        j.record("files/a/1.json")
        f.appendText("files/b/par") // crash mid-append
        assertEquals(setOf("files/a/1.json"), j.snapshot().paths)
    }

    @Test fun invalidPathsAreNotRecorded() {
        val (_, j) = journal()
        j.record("../etc/passwd"); j.record("files/a\nfiles/b")
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun theSizeBoundBecomesASingleOverflowMarker() {
        val (f, j) = journal()
        var i = 0
        while (f.length() < ChangeJournal.MAX_BYTES) j.record("files/dir/file_%06d.json".format(i++))
        repeat(1000) { j.record("files/more/x_$it.json") }
        assertTrue(f.length() < ChangeJournal.MAX_BYTES + 64)
        val s = j.snapshot()
        assertTrue(s.overflow)
        j.consume(s)
        assertTrue(j.snapshot().isEmpty)
    }

    @Test fun anEmptyJournalConsumesNothing() {
        val (f, j) = journal()
        val s = j.snapshot()
        j.record("files/a/1.json")
        j.consume(s)
        assertEquals(setOf("files/a/1.json"), ChangeJournal(f).snapshot().paths)
    }
}
