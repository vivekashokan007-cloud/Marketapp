package com.marketradar.app
import org.junit.Assert.*
import org.junit.Test
class ByteaHexTest {
    @Test fun matchesAcrossJsonEscapeLayers(){assertTrue(ByteaHex.sameBytes("\\x1f8b00","\\\\x1F8B00"))}
    @Test fun doesNotAcceptDoubleEncodedServerPayload(){assertFalse(ByteaHex.sameBytes("\\x5c78316638623030","\\\\x1f8b00"))}
    @Test fun refusesMalformedAndNullText(){for(s in listOf("null","x00","\\x0","\\xgg","\\\\\\x00"))assertFalse(ByteaHex.sameBytes(s,s))}
    @Test fun differentPayloadNeverMatches(){assertFalse(ByteaHex.sameBytes("\\x1f8b00","\\x1f8b01"))}
    @Test fun efficientEncodingPreservesEveryByteAndTheExistingUploadRepresentation() {
        val bytes=ByteArray(256){it.toByte()}
        val hex=bytes.joinToString(""){"%02x".format(it)}
        assertEquals("\\x"+hex,ByteaHex.encode(bytes))
        assertEquals("\\\\x"+hex,"\\"+ByteaHex.encode(bytes))
    }
}
