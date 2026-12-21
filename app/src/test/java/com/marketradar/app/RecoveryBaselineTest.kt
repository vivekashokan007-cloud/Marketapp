package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** The durable baseline: survives restart, two-phase with the cloud commit, and any doubt costs a
 *  re-hash rather than a wrong reuse. */
class RecoveryBaselineTest {
    private fun dir(): File = Files.createTempDirectory("baseline").toFile()
    private val m1 = "a".repeat(64)
    private val m2 = "b".repeat(64)
    private val m3 = "c".repeat(64)
    private fun snap(manifest: String, vararg paths: String) = RecoveryBaseline.Snapshot("owner", "device", manifest,
        paths.associateWith { RecoveryBaseline.Entry("f:10:${it.length}:k", "d".repeat(64), 10L) })

    @Test fun currentSurvivesANewInstanceAndMatchesItsHead() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a", "prefs/market_radar.json"))
        val again = RecoveryBaseline(d).resolve("owner", "device", m1)
        assertNotNull(again)
        assertEquals(setOf("files/a", "prefs/market_radar.json"), again!!.entries.keys)
    }

    @Test fun aLostCommitResponseIsPromotedWhenTheHeadProvesTheCommit() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        RecoveryBaseline(d).writePending(snap(m2, "files/a", "files/b"))
        // The server committed m2; the response never arrived.
        val r = RecoveryBaseline(d).resolve("owner", "device", m2)
        assertEquals(m2, r!!.manifestSha256)
        assertFalse(File(d, RecoveryBaseline.PENDING).exists())
        assertEquals(m2, RecoveryBaseline(d).load("owner", "device")!!.manifestSha256)
    }

    @Test fun aCommitThatNeverLandedKeepsTheOldBaselineForTheOldHead() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        RecoveryBaseline(d).writePending(snap(m2, "files/a", "files/b"))
        assertEquals(m1, RecoveryBaseline(d).resolve("owner", "device", m1)!!.manifestSha256)
    }

    @Test fun anotherDevicesHeadDiscardsBothFilesAndForcesAFullRehash() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        RecoveryBaseline(d).writePending(snap(m2, "files/a"))
        assertNull(RecoveryBaseline(d).resolve("owner", "device", m3))
        assertFalse(File(d, RecoveryBaseline.FILE).exists())
        assertFalse(File(d, RecoveryBaseline.PENDING).exists())
    }

    @Test fun otherOwnerOtherDeviceOrNoHeadNeverReuse() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        assertNull(RecoveryBaseline(d).load("someone-else", "device"))
        assertNull(RecoveryBaseline(d).load("owner", "another-phone"))
        assertNull(RecoveryBaseline(d).resolve("owner", "device", "")) // fresh install: no head manifest
    }

    @Test fun aCorruptOrTamperedFileIsIgnoredNotTrusted() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        val f = File(d, RecoveryBaseline.FILE)
        // Change one recorded hash without updating content_sha256.
        f.writeText(f.readText().replace("d".repeat(64), "e".repeat(64)))
        assertNull(RecoveryBaseline(d).load("owner", "device"))
        f.writeText("{not json")
        assertNull(RecoveryBaseline(d).load("owner", "device"))
    }

    @Test fun anUnsafePathInTheFileIsRefused() {
        val d = dir()
        RecoveryBaseline(d).writeCurrent(snap(m1, "files/a"))
        val f = File(d, RecoveryBaseline.FILE)
        f.writeText(f.readText().replace("\"files/a\"", "\"../files/a\""))
        assertNull(RecoveryBaseline(d).load("owner", "device"))
    }

    @Test fun writeRequiresAFullIdentity() {
        val d = dir()
        try { RecoveryBaseline(d).writeCurrent(snap("not-a-hash", "files/a")); fail() }
        catch (e: IllegalArgumentException) { assertEquals("BASELINE_IDENTITY_REQUIRED", e.message) }
    }

    @Test fun twelveThousandEntriesRoundTripWithinTheSizeLimit() {
        val d = dir()
        val many = (0 until 12_500).map { "files/premium_capture/2026-11-%02d/row_%05d.json".format(it % 28 + 1, it) }
        val s = RecoveryBaseline.Snapshot("owner", "device", m1,
            many.associateWith { RecoveryBaseline.Entry("f:1234:1796000000000000000:(dev=10305,ino=$it)", "0123456789abcdef".repeat(4), 1234L) })
        val t0 = System.nanoTime()
        RecoveryBaseline(d).writeCurrent(s)
        val bytes = File(d, RecoveryBaseline.FILE).length()
        val back = RecoveryBaseline(d).load("owner", "device")!!
        val ms = (System.nanoTime() - t0) / 1_000_000
        assertEquals(12_500, back.entries.size)
        assertTrue("bytes=$bytes", bytes < RecoveryBaseline.MAX_BYTES)
        println("R3_MEASURE scenario=baseline_12500 file_bytes=$bytes write_plus_load_ms=$ms (host JVM, not phone)")
    }
}
