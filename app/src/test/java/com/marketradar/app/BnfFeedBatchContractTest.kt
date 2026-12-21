package com.marketradar.app

import android.app.Application
import com.google.protobuf.util.JsonFormat
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3
import java.io.ByteArrayOutputStream
import java.util.Base64
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * R1-B regressions, plus replay against the three REAL stored v1 batches Codex supplied
 * (`app/src/test/resources/ws_fixtures/real_ws_fixtures_20261130.json`, 229 data frames).
 *
 * Each contract case below passes on b7a065f, where the reader accepted an unknown schema that
 * carried `decoded`, decoded v2 with absent provenance, never checked `raw_sha256`, and turned a
 * missing or wrong-typed `frames` into an empty batch.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BnfFeedBatchContractTest {

    private fun frame(key: String, ltp: Double, ts: Long): ByteArray {
        val market = MarketDataFeedV3.MarketFullFeed.newBuilder()
            .setLtpc(MarketDataFeedV3.LTPC.newBuilder().setLtp(ltp).setLtt(ts))
            .setIv(0.17).setOi(1234.0)
        return MarketDataFeedV3.FeedResponse.newBuilder()
            .setType(MarketDataFeedV3.Type.live_feed).setCurrentTs(ts + 1)
            .putFeeds(key, MarketDataFeedV3.Feed.newBuilder()
                .setFullFeed(MarketDataFeedV3.FullFeed.newBuilder().setMarketFF(market)).build())
            .build().toByteArray()
    }

    private fun v2(frames: JSONArray, descriptor: String? = BnfFeedBatch.PROTO_DESCRIPTOR_SHA256) =
        JSONObject().put("schema", BnfFeedBatch.SCHEMA_V2).put("frames", frames)
            .put("capture_process_uuid", "11111111-1111-4111-8111-111111111111")
            .put("batch_ordinal", 1)
            .put("decoder", JSONObject().put("feed", BnfFeedBatch.FEED)
                .put("decoded_persisted", false)
                .also { d -> descriptor?.let { d.put("proto_descriptor_sha256", it) } })

    private fun failure(block: () -> Any?): String? = runCatching(block).exceptionOrNull()?.message

    // ---------------------------------------------------------------- 1. schema checked first

    @Test fun anUnknownSchemaIsRefusedEvenWhenTheRowCarriesDecoded() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|1", 1.0, 1L), 1L)   // v1 shape, has `decoded`
        assertTrue(row.has("decoded"))
        val body = JSONObject().put("schema", "upstox_v9_frames").put("frames", JSONArray().put(row))
        assertEquals("BNF_FEED_BATCH_SCHEMA_UNKNOWN", failure { BnfFeedBatch.decoded(body, row) })
        assertEquals("BNF_FEED_BATCH_SCHEMA_UNKNOWN", failure { BnfFeedBatch.frames(body) })
    }

    // ---------------------------------------------------------------- 2. provenance required

    @Test fun v2WithAbsentOrBlankProvenanceIsRefusedRatherThanDecodedThroughThisBuild() {
        val raw = frame("NSE_FO|2", 2.0, 2L)
        val row = BnfFeedDecoder.frame(raw, 2L, persistDecoded = false)
        assertEquals("BNF_FEED_DECODER_PROVENANCE_MISSING",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row), descriptor = null), row) })
        assertEquals("BNF_FEED_DECODER_PROVENANCE_MISSING",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row), descriptor = ""), row) })
    }

    @Test fun v2WithAWrongDescriptorIsRefused() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|3", 3.0, 3L), 3L, persistDecoded = false)
        assertEquals("BNF_FEED_DECODER_SCHEMA_MISMATCH",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row), "0".repeat(64)), row) })
    }

    @Test fun v2WithTheExactCurrentDescriptorDecodes() {
        val raw = frame("NSE_FO|4", 4.5, 4L)
        val row = BnfFeedDecoder.frame(raw, 4L, persistDecoded = false)
        val decoded = BnfFeedBatch.decoded(v2(JSONArray().put(row)), row)!!
        assertEquals(JSONObject(JsonFormat.printer().preservingProtoFieldNames()
            .print(MarketDataFeedV3.FeedResponse.parseFrom(raw))).toString(), decoded.toString())
    }

    // ---------------------------------------------------------------- 3. raw bytes verified

    @Test fun aChangedButStillParseableFrameIsRefusedAgainstItsRecordedHash() {
        val original = frame("NSE_FO|5", 5.0, 5L)
        val tampered = frame("NSE_FO|5", 999.0, 5L)          // different, and perfectly parseable
        val row = BnfFeedDecoder.frame(original, 5L, persistDecoded = false)
        row.put("raw_protobuf_base64", Base64.getEncoder().encodeToString(tampered))
        assertEquals("BNF_FEED_FRAME_HASH_MISMATCH",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row)), row) })
        // The unverified accessor still returns the bytes, so evidence is never destroyed.
        assertArrayEquals(tampered, BnfFeedBatch.rawBytes(row))
    }

    @Test fun aMissingRecordedHashIsRefusedOnTheDecodePath() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|6", 6.0, 6L), 6L, persistDecoded = false)
        row.remove("raw_sha256")
        assertEquals("BNF_FEED_FRAME_HASH_MISSING",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row)), row) })
    }

    @Test fun invalidBase64IsCorruptionNotAnAbsentFrame() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|7", 7.0, 7L), 7L, persistDecoded = false)
        row.put("raw_protobuf_base64", "!!!not base64!!!")
        assertEquals("BNF_FEED_FRAME_BASE64_INVALID", failure { BnfFeedBatch.rawBytes(row) })
    }

    // ---------------------------------------------------------------- 4. frames structure

    @Test fun aMissingOrWrongTypedFrameListIsCorruptionNotAnEmptyBatch() {
        assertEquals("BNF_FEED_BATCH_FRAMES_MISSING",
            failure { BnfFeedBatch.frames(JSONObject().put("schema", BnfFeedBatch.SCHEMA_V1)) })
        assertEquals("BNF_FEED_BATCH_FRAMES_NOT_AN_ARRAY", failure {
            BnfFeedBatch.frames(JSONObject().put("schema", BnfFeedBatch.SCHEMA_V1)
                .put("frames", "truncated"))
        })
    }

    @Test fun aDeliberatelyEmptyOrEventOnlyBatchStaysValid() {
        assertEquals(0, BnfFeedBatch.frames(v2(JSONArray())).length())
        val event = JSONObject().put("receipt_ms", 1).put("connection_state", "CONNECTED")
            .put("subscribed_keys", JSONArray(listOf("NSE_FO|1"))).put("mode", "full")
            .put("capture_generation", 2).put("frame_ordinal", 1)
        val body = v2(JSONArray().put(event))
        assertEquals(1, BnfFeedBatch.frames(body).length())
        assertNull(BnfFeedBatch.decoded(body, event))
        assertEquals(mapOf(2L to listOf("NSE_FO|1")), BnfFeedBatch.subscriptionsByGeneration(body))
    }

    @Test fun aRecordedDecodeFailureIsNotCorruptionAndKeepsItsBytes() {
        val raw = byteArrayOf(0x12, 0x7f)
        val row = BnfFeedDecoder.frame(raw, 8L, persistDecoded = false)
        assertEquals(BnfFeedDecoder.DECODE_FAILED, row.getString("decode_status"))
        assertNull(BnfFeedBatch.decoded(v2(JSONArray().put(row)), row))
        assertArrayEquals(raw, BnfFeedBatch.rawBytes(row, verify = true))
    }

    // ------------------------------------------- R2-1: the persisted shortcut is v1-only

    @Test fun v2WithAPersistedDecodedObjectAndBrokenProvenanceIsRefusedNotReturned() {
        // Codex's decisive case: before R2 this returned the untrusted object outright.
        val row = BnfFeedDecoder.frame(frame("NSE_FO|20", 20.0, 20L), 20L, persistDecoded = false)
        row.put("decoded", JSONObject().put("untrusted", true))
        for (descriptor in listOf(null, "", "0".repeat(64))) {
            val body = v2(JSONArray().put(row), descriptor)
            assertEquals("descriptor=$descriptor",
                "BNF_FEED_V2_UNEXPECTED_PERSISTED_DECODE",
                failure { BnfFeedBatch.decoded(body, row) })
        }
    }

    @Test fun v2WithAPersistedDecodedObjectAndATamperedFrameIsRefusedNotReturned() {
        // Valid descriptor, altered bytes, stale hash, and a planted decoded object.
        val original = frame("NSE_FO|21", 21.0, 21L)
        val tampered = frame("NSE_FO|21", 4242.0, 21L)
        val row = BnfFeedDecoder.frame(original, 21L, persistDecoded = false)
        row.put("raw_protobuf_base64", Base64.getEncoder().encodeToString(tampered))
        row.put("decoded", JSONObject().put("untrusted", true))
        val thrown = failure { BnfFeedBatch.decoded(v2(JSONArray().put(row)), row) }
        assertEquals("BNF_FEED_V2_UNEXPECTED_PERSISTED_DECODE", thrown)
        // And with the planted object removed, the hash check is what catches it.
        row.remove("decoded")
        assertEquals("BNF_FEED_FRAME_HASH_MISMATCH",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row)), row) })
    }

    @Test fun v2ClaimingDecodedIsPersistedIsRefusedRatherThanShortCircuitedToNull() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|22", 22.0, 22L), 22L, persistDecoded = false)
        val body = v2(JSONArray().put(row))
        body.getJSONObject("decoder").put("decoded_persisted", true)
        assertEquals("BNF_FEED_V2_CONTRADICTORY_PROVENANCE",
            failure { BnfFeedBatch.decoded(body, row) })
    }

    @Test fun aV2FrameClaimingDecodedWithoutItsBytesIsRefusedNotTreatedAsAbsent() {
        val row = BnfFeedDecoder.frame(frame("NSE_FO|23", 23.0, 23L), 23L, persistDecoded = false)
        row.remove("raw_protobuf_base64")
        assertEquals(BnfFeedDecoder.DECODED, row.getString("decode_status"))
        assertEquals("BNF_FEED_FRAME_RAW_BYTES_MISSING",
            failure { BnfFeedBatch.decoded(v2(JSONArray().put(row)), row) })
    }

    @Test fun eventAndRecordedDecodeFailureStayDistinctFromStructuralCorruption() {
        // An event row: still a plain null, never a refusal.
        val event = JSONObject().put("receipt_ms", 1).put("connection_state", "DISCONNECTED")
            .put("subscribed_keys", JSONArray()).put("capture_generation", 1).put("frame_ordinal", 1)
        assertNull(BnfFeedBatch.decoded(v2(JSONArray().put(event)), event))
        // A malformed vendor frame the decoder genuinely could not parse: also a plain null.
        val bad = BnfFeedDecoder.frame(byteArrayOf(0x12, 0x7f), 2L, persistDecoded = false)
        assertNull(BnfFeedBatch.decoded(v2(JSONArray().put(bad)), bad))
        // Neither is confused with the refusals above.
        val planted = BnfFeedDecoder.frame(frame("NSE_FO|24", 24.0, 24L), 3L, persistDecoded = false)
            .put("decoded", JSONObject())
        assertNotNull(failure { BnfFeedBatch.decoded(v2(JSONArray().put(planted)), planted) })
    }

    // ---------------------------------------------------------------- legacy v1 untouched

    @Test fun aValidV1RecordIsReadExactlyAndNeedsNoProvenance() {
        val raw = frame("NSE_FO|9", 9.0, 9L)
        val row = BnfFeedDecoder.frame(raw, 9L)
        val body = JSONObject().put("schema", BnfFeedBatch.SCHEMA_V1).put("frames", JSONArray().put(row))
        assertFalse("v1 carries no decoder block", body.has("decoder"))
        assertSame(row.getJSONObject("decoded"), BnfFeedBatch.decoded(body, row))
        // Even a v1 row whose hash was never recorded still reads, because v1 never promised one.
        row.remove("raw_sha256")
        assertNotNull(BnfFeedBatch.decoded(body, row))
    }

    // ---------------------------------------------------------------- real stored fixtures

    private fun realBatches(): List<JSONObject> {
        val text = javaClass.classLoader!!
            .getResourceAsStream("ws_fixtures/real_ws_fixtures_20261130.json")!!
            .readBytes().toString(Charsets.UTF_8)
        val rows = JSONArray(text)
        return (0 until rows.length()).map { rows.getJSONObject(it) }
    }

    private fun gunzip(hex: String): ByteArray {
        val gz = ByteArray(hex.length / 2) { hex.substring(it * 2, it * 2 + 2).toInt(16).toByte() }
        return GZIPInputStream(gz.inputStream()).use { it.readBytes() }
    }

    @Test fun theRealStoredFixturesMatchTheirRecordedLengthsAndHashes() {
        val batches = realBatches()
        assertEquals(3, batches.size)
        var frames = 0
        for (b in batches) {
            val hex = b.getString("packed_hex")
            assertEquals(b.getInt("stored_bytes"), hex.length / 2)
            val raw = gunzip(hex)
            assertEquals(b.getInt("original_bytes"), raw.size)
            assertEquals(b.getString("original_sha256"), CloudVault.hash(raw))
            val body = JSONObject(raw.toString(Charsets.UTF_8))
            assertEquals(1, BnfFeedBatch.version(body))
            frames += BnfFeedBatch.frames(body).length()
        }
        assertEquals("the 229 frames Codex measured", 229, frames)
    }

    @Test fun everyRealFrameDecodesIdenticallyThroughV1AndOnDemandV2() {
        var checked = 0
        for (b in realBatches()) {
            val body = JSONObject(gunzip(b.getString("packed_hex")).toString(Charsets.UTF_8))
            val rows = BnfFeedBatch.frames(body)
            for (i in 0 until rows.length()) {
                val v1Row = rows.getJSONObject(i)
                if (BnfFeedBatch.isEvent(v1Row)) continue
                val raw = BnfFeedBatch.rawBytes(v1Row, verify = true)!!   // hash checked
                // Rebuild the same frame the way v2 stores it, then decode on demand.
                val v2Row = BnfFeedDecoder.frame(raw, v1Row.getLong("receipt_ms"), persistDecoded = false)
                assertFalse(v2Row.has("decoded"))
                assertEquals(v1Row.getString("raw_sha256"), v2Row.getString("raw_sha256"))
                val persisted = BnfFeedBatch.decoded(body, v1Row)
                val recomputed = BnfFeedBatch.decoded(v2(JSONArray().put(v2Row)), v2Row)
                assertEquals("frame $i of ${b.getString("capture_id")}",
                    persisted?.toString(), recomputed?.toString())
                checked++
            }
        }
        assertEquals(229, checked)
    }

    @Test fun realRepresentationSavingIsMeasuredAndReportedNotAsserted() {
        var v1Json = 0L; var v2Json = 0L; var v1Gz = 0L; var v2Gz = 0L; var frames = 0
        val lines = StringBuilder()
        for (b in realBatches()) {
            val original = gunzip(b.getString("packed_hex"))
            val body = JSONObject(original.toString(Charsets.UTF_8))
            val rows = BnfFeedBatch.frames(body)
            val v2Frames = JSONArray()
            for (i in 0 until rows.length()) {
                val row = rows.getJSONObject(i)
                if (BnfFeedBatch.isEvent(row)) { v2Frames.put(row); continue }
                val raw = BnfFeedBatch.rawBytes(row, verify = true)!!
                v2Frames.put(BnfFeedDecoder.frame(raw, row.getLong("receipt_ms"), persistDecoded = false)
                    .put("capture_generation", 1).put("frame_ordinal", v2Frames.length() + 1L))
                frames++
            }
            val v2Bytes = v2(v2Frames).toString().toByteArray()
            val a = original.size.toLong(); val c = v2Bytes.size.toLong()
            val ag = b.getInt("stored_bytes").toLong(); val cg = gzipSize(v2Bytes)
            v1Json += a; v2Json += c; v1Gz += ag; v2Gz += cg
            lines.append("${b.getString("capture_id")} v1_json=$a v2_json=$c v1_gzip=$ag v2_gzip=$cg\n")
        }
        assertEquals(229, frames)
        assertTrue("v2 must not be larger", v2Gz < v1Gz && v2Json < v1Json)
        java.io.File("build/outputs/bnf_frame_representation_real.txt").apply {
            parentFile?.mkdirs()
            writeText(lines.toString() +
                "TOTAL frames=$frames\n" +
                "v1_json_bytes=$v1Json\nv2_json_bytes=$v2Json\n" +
                "v1_gzip_bytes=$v1Gz\nv2_gzip_bytes=$v2Gz\n" +
                "json_reduction_pct=${"%.2f".format(100.0 * (v1Json - v2Json) / v1Json)}\n" +
                "gzip_reduction_pct=${"%.2f".format(100.0 * (v1Gz - v2Gz) / v1Gz)}\n" +
                "fixture=real_ws_fixtures_20261130 (3 stored batches, 229 frames)\n")
        }
    }

    private fun gzipSize(bytes: ByteArray): Long = ByteArrayOutputStream().also { out ->
        GZIPOutputStream(out).use { it.write(bytes) }
    }.size().toLong()
}
