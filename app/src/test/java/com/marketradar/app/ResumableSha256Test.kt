package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.security.MessageDigest

class ResumableSha256Test {
    private fun ref(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }

    @Test fun matchesThePlatformDigestAcrossBlockBoundaries() {
        val rnd = java.util.Random(11)
        for (n in listOf(0, 1, 55, 56, 63, 64, 65, 119, 120, 127, 128, 1000, 65_537, 1_048_577)) {
            val b = ByteArray(n).also { rnd.nextBytes(it) }
            val s = ResumableSha256(); s.update(b)
            assertEquals("n=$n", ref(b), s.hex())
        }
        assertEquals("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", ResumableSha256().hex())
        assertEquals("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            ResumableSha256().apply { update("abc".toByteArray()) }.hex())
    }

    @Test fun stateSurvivesExportAndImportAtAnyOffset() {
        val rnd = java.util.Random(5)
        val b = ByteArray(300_001).also { rnd.nextBytes(it) }
        for (cut in listOf(0, 1, 63, 64, 100, 4096, 299_999)) {
            val first = ResumableSha256(); first.update(b, 0, cut)
            val resumed = ResumableSha256.importState(first.exportState())!!
            assertEquals(cut.toLong(), resumed.bytesProcessed)
            resumed.update(b, cut, b.size - cut)
            assertEquals("cut=$cut", ref(b), resumed.hex())
        }
    }

    @Test fun malformedStateIsRejected() {
        assertNull(ResumableSha256.importState("nope"))
        assertNull(ResumableSha256.importState(ResumableSha256.STATE_PREFIX + "00:1:"))
        val s = ResumableSha256().apply { update(ByteArray(10)) }.exportState()
        assertNull(ResumableSha256.importState(s.dropLast(2))) // tail length no longer matches the count
    }
}
