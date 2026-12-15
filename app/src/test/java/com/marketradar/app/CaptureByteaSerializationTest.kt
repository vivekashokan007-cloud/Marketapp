package com.marketradar.app

import android.app.Application
import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * The capture insert row must carry the CANONICAL PostgreSQL hex representation of the gzip
 * payload. A matching-the-old-Kotlin-output assertion cannot see the defect that took the live
 * table to HTTP 400, because both the correct and the broken value are ordinary strings. What
 * separates them is the bytea input function, so these tests carry the JSON string through the
 * same stages the wire does: org.json serialization, parse, then bytea parsing.
 *
 * `tools/storage_capture_bytea_boundary_test.sql` runs the same cases against real PostgreSQL
 * 16, including the live legacy-compat trigger and owner RLS.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class CaptureByteaSerializationTest {
    @get:Rule val tmp = TemporaryFolder()

    private val raw = """{"status":"success","data":{"pcr":0.87}}""".toByteArray()
    private val url = "marketradar://capture/coverage"

    /** One captured response on disk; returns its metadata file and the stored gzip bytes. */
    private fun capture(body: ByteArray? = raw, status: Int = 200): Pair<File, ByteArray?> {
        val root = tmp.newFolder()
        assertTrue(BnfRawCapture.record(root, url, 1764000000000L, 1764000000500L, status, body))
        val dir = File(root, BnfRawCapture.DIRECTORY)
        val meta = dir.listFiles { f -> f.name.endsWith(".json") }!!.single()
        val gz = JSONObject(meta.readText()).optString("body_file")
            .takeUnless { it.isBlank() || it == "null" }?.let { File(dir, it).readBytes() }
        return meta to gz
    }

    private fun row(meta: File) =
        BnfSourceUploader.captureRow(meta, meta.name.removeSuffix(".json"), OWNER)

    // ------------------------------------------------------------------ representation

    @Test fun dailyHistoricalResponseRetainsOriginalBytesAndDatedSourceIdentity() {
        val body = """{"status":"success","data":{"candles":[["2026-12-14T00:00:00+05:30",63800,64000,63200,63500,0,0]]}}""".toByteArray()
        val target = "https://api.upstox.com/v3/historical-candle/NSE_INDEX%7CNifty%20Bank/days/1/2026-12-14/2026-12-14"
        val root = tmp.newFolder()
        val id = BnfRawCapture.recordWithId(root, target, 1764000000000L, 1764000000500L, 200, body)!!
        val dir = File(root, BnfRawCapture.DIRECTORY)
        val built = row(File(dir, "$id.json"))
        assertEquals("/v3/historical-candle", built.getString("endpoint"))
        assertEquals("NSE_INDEX|Nifty Bank", built.getString("instrument_key"))
        assertEquals("2026-12-14", built.getJSONObject("request_params").getString("from_date"))
        assertEquals(id, built.getString("capture_id"))
        assertEquals(CloudVault.hash(body), built.getString("original_sha256"))
        val stored = byteain(built.getString("original_body"))
        assertArrayEquals(body, java.util.zip.GZIPInputStream(stored.inputStream()).use { it.readBytes() })
    }

    @Test fun insertRowCarriesCanonicalHexWithASingleBackslash() {
        val (meta, gz) = capture()
        val body = row(meta).getString("original_body")
        assertEquals(ByteaHex.encode(gz!!), body)
        assertTrue(body.startsWith("\\x"))
        assertFalse("the extra backslash is the defect", body.startsWith("\\\\"))
        assertEquals(gz.size * 2 + 2, body.length)
    }

    @Test fun serializedJsonEscapesExactlyOneBackslashAndParsesBackToIt() {
        val (meta, gz) = capture()
        val built = row(meta)
        val wire = built.toString()
        // org.json writes the lone backslash as the two characters \\ -- byte-identical to what
        // PostgreSQL's jsonb produces for the same text, which the SQL harness relies on.
        assertTrue(wire.contains("\"original_body\":\"\\\\x1f8b08"))
        assertEquals(built.getString("original_body"),
            JSONObject(wire).getString("original_body"))
        assertEquals(ByteaHex.encode(gz!!), JSONObject(wire).getString("original_body"))
    }

    // ------------------------------------------------------------------ bytea boundary

    @Test fun byteaParsingOfTheCanonicalValueReturnsTheExactGzipBytes() {
        val (meta, gz) = capture()
        val built = JSONObject(row(meta).toString())
        val stored = byteain(built.getString("original_body"))
        assertArrayEquals(gz, stored)
        // mr_live_capture_compressed_limit / mr_market_capture_body_length_check
        assertEquals(built.getInt("stored_bytes"), stored.size)
        assertEquals(0x1f, stored[0].toInt() and 255)
        assertEquals(0x8b, stored[1].toInt() and 255)
        assertEquals(0x08, stored[2].toInt() and 255)
    }

    @Test fun theRemovedExtraBackslashWouldStoreEscapeFormatBytesAndFailTheLengthCheck() {
        val (meta, gz) = capture()
        val built = row(meta)
        val preFix = "\\" + built.getString("original_body")   // the representation removed here
        val stored = byteain(JSONObject(JSONObject().put("b", preFix).toString()).getString("b"))
        assertEquals(0x5c, stored[0].toInt() and 255)
        assertEquals(gz!!.size * 2 + 2, stored.size)
        assertNotEquals(built.getInt("stored_bytes"), stored.size)
        assertFalse(stored.contentEquals(gz))
    }

    // ------------------------------------------------------------------ preserved fields

    @Test fun identityAndPayloadMetadataAreUnchanged() {
        val (meta, gz) = capture()
        val id = meta.name.removeSuffix(".json")
        val built = row(meta)
        assertEquals(id, built.getString("capture_id"))
        assertEquals(OWNER, built.getString("owner_id"))
        assertEquals("RECEIVED", built.getString("result"))
        assertEquals(200, built.getInt("http_status"))
        assertEquals("gzip", built.getString("body_encoding"))
        assertEquals(raw.size, built.getInt("original_bytes"))
        assertEquals(CloudVault.hash(raw), built.getString("original_sha256"))
        assertEquals(gz!!.size, built.getInt("stored_bytes"))
        assertEquals("1764000000000", id.substringBefore('_'))
        assertEquals("2025-11-24T16:00:00Z", built.getString("request_started_at"))
        assertEquals("2025-11-24T16:00:00.500Z", built.getString("response_received_at"))
        assertEquals("2025-11-24", built.getString("session_date"))
        assertEquals(url, built.getJSONObject("notes").getString("url"))
    }

    @Test fun aNetworkErrorCaptureStaysNullBodiedAndIdentityEncoded() {
        val (meta, gz) = capture(body = null, status = 0)
        assertNull(gz)
        val built = row(meta)
        assertTrue(built.isNull("original_body"))
        assertTrue(built.isNull("original_sha256"))
        assertTrue(built.isNull("stored_bytes"))
        assertEquals("identity", built.getString("body_encoding"))
        assertEquals("NETWORK_ERROR", built.getString("result"))
    }

    @Test fun aStatus200CaptureWithNoStoredBodyIsRecordedAsInvalidBody() {
        val (meta, _) = capture(body = null, status = 200)
        val built = row(meta)
        assertEquals("INVALID_BODY", built.getString("result"))
        assertTrue(built.isNull("original_body"))
    }

    @Test fun aTamperedGzipBodyIsRefusedBeforeAnyRowIsBuilt() {
        val (meta, _) = capture()
        val dir = meta.parentFile!!
        val gz = File(dir, meta.name.removeSuffix(".json") + ".body.gz")
        gz.writeBytes(gz.readBytes().also { it[it.size - 1] = (it[it.size - 1] + 1).toByte() })
        val failure = runCatching { row(meta) }.exceptionOrNull()
        assertNotNull(failure)
        assertTrue(failure is IllegalArgumentException || failure is java.util.zip.ZipException)
    }

    private companion object {
        const val OWNER = "11111111-1111-4111-8111-111111111111"

        /**
         * PostgreSQL's `byteain`: a leading `\x` selects hex format, anything else is escape
         * format where `\\` is one 0x5c byte, `\nnn` is an octal byte and every other character
         * is literal. Reproduced here so the JVM test can assert the stored bytes directly.
         */
        fun byteain(value: String): ByteArray {
            if (value.startsWith("\\x")) {
                val hex = value.substring(2)
                require(hex.length % 2 == 0) { "invalid hexadecimal data: odd number of digits" }
                return ByteArray(hex.length / 2) {
                    hex.substring(it * 2, it * 2 + 2).toInt(16).toByte()
                }
            }
            val out = java.io.ByteArrayOutputStream()
            var i = 0
            while (i < value.length) {
                val c = value[i]
                if (c != '\\') { out.write(c.code); i++; continue }
                when {
                    i + 1 < value.length && value[i + 1] == '\\' -> { out.write(0x5c); i += 2 }
                    i + 3 < value.length && value.substring(i + 1, i + 4).all { it in '0'..'7' } -> {
                        out.write(value.substring(i + 1, i + 4).toInt(8)); i += 4
                    }
                    else -> throw IllegalArgumentException("invalid input syntax for type bytea")
                }
            }
            return out.toByteArray()
        }
    }
}
