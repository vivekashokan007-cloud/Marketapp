package com.marketradar.app
import org.junit.Assert.*
import org.junit.Test
class ByteaHexTest {
    @Test fun matchesAcrossJsonEscapeLayers(){assertTrue(ByteaHex.sameBytes("\\x1f8b00","\\\\x1F8B00"))}
    @Test fun doesNotAcceptDoubleEncodedServerPayload(){assertFalse(ByteaHex.sameBytes("\\x5c78316638623030","\\\\x1f8b00"))}
    @Test fun refusesMalformedAndNullText(){for(s in listOf("null","x00","\\x0","\\xgg","\\\\\\x00"))assertFalse(ByteaHex.sameBytes(s,s))}
    @Test fun differentPayloadNeverMatches(){assertFalse(ByteaHex.sameBytes("\\x1f8b00","\\x1f8b01"))}
    @Test fun efficientEncodingPreservesEveryByteInCanonicalPostgresHex() {
        val bytes=ByteArray(256){it.toByte()}
        val hex=bytes.joinToString(""){"%02x".format(it)}
        assertEquals("\\x"+hex,ByteaHex.encode(bytes))
        // Exactly one backslash. The second one made PostgreSQL read the value in ESCAPE format
        // (0x5c plus the literal ASCII hex) and reject the insert; see
        // CaptureByteaSerializationTest and tools/storage_capture_bytea_boundary_test.sql.
        assertEquals(1,ByteaHex.encode(bytes).takeWhile{it=='\\'}.length)
    }
}
