package com.marketradar.app

import android.app.Application
import com.google.protobuf.util.JsonFormat
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.Base64
import java.util.zip.GZIPOutputStream
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

/**
 * Task C: `upstox_v3_frames_v2` may omit only the DERIVED decoded JSON. Every original Protobuf
 * byte, its order, its hash, its receipt time, the connection/subscription events and the decode
 * status must survive, v1 records must keep reading exactly as before, and the on-demand decode
 * must agree with what v1 persisted for the same bytes.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BnfFeedBatchVersionTest {
    @get:Rule val tmp = TemporaryFolder()

    private fun liveFrame(key: String, ltp: Double, ts: Long): ByteArray {
        val market = MarketDataFeedV3.MarketFullFeed.newBuilder()
            .setLtpc(MarketDataFeedV3.LTPC.newBuilder().setLtp(ltp).setLtt(ts))
            .setMarketLevel(MarketDataFeedV3.MarketLevel.newBuilder().addBidAskQuote(
                MarketDataFeedV3.Quote.newBuilder().setBidP(ltp - 1).setAskP(ltp + 1)
                    .setBidQ(30).setAskQ(60)))
            .setOptionGreeks(MarketDataFeedV3.OptionGreeks.newBuilder().setDelta(0.42))
            .setIv(0.17).setOi(12345.0)
        return MarketDataFeedV3.FeedResponse.newBuilder()
            .setType(MarketDataFeedV3.Type.live_feed).setCurrentTs(ts + 1)
            .putFeeds(key, MarketDataFeedV3.Feed.newBuilder()
                .setFullFeed(MarketDataFeedV3.FullFeed.newBuilder().setMarketFF(market)).build())
            .build().toByteArray()
    }

    /** Unknown future field 99 = 7, which no pinned descriptor can interpret. */
    private fun withUnknownField(raw: ByteArray) = raw + byteArrayOf(0x98.toByte(), 0x06, 0x07)

    private fun batch(schema: String, frames: JSONArray, decoded: Boolean): JSONObject {
        val body = JSONObject().put("schema", schema).put("frames", frames)
        if (schema == BnfFeedBatch.SCHEMA_V2) body
            .put("capture_process_uuid", "11111111-1111-4111-8111-111111111111")
            .put("batch_ordinal", 1)
            .put("decoder", JSONObject().put("feed", BnfFeedBatch.FEED)
                .put("proto_descriptor_sha256", BnfFeedBatch.PROTO_DESCRIPTOR_SHA256)
                .put("decoded_persisted", decoded))
        return body
    }

    // ---------------------------------------------------------------- v1 stays readable

    @Test fun v1RecordsKeepTheirPersistedDecodedObjectVerbatim() {
        val raw = liveFrame("NSE_FO|11", 500.0, 1795743000123)
        val row = BnfFeedDecoder.frame(raw, 1795743000789)        // default: persist decoded
        val body = batch(BnfFeedBatch.SCHEMA_V1, JSONArray().put(row), decoded = true)
        assertEquals(1, BnfFeedBatch.version(body))
        assertTrue(BnfFeedBatch.decodedIsPersisted(body))
        val decoded = BnfFeedBatch.decoded(body, row)!!
        assertSame(row.getJSONObject("decoded"), decoded)
        assertNull(BnfFeedBatch.generation(row))
        assertNull(BnfFeedBatch.frameOrdinal(row))
    }

    @Test fun v1RecordsAreNotRewrittenByReadingThem() {
        val raw = liveFrame("NSE_FO|11", 500.0, 1795743000123)
        val row = BnfFeedDecoder.frame(raw, 1L)
        val before = row.toString()
        BnfFeedBatch.decoded(batch(BnfFeedBatch.SCHEMA_V1, JSONArray().put(row), true), row)
        assertEquals(before, row.toString())
    }

    // ---------------------------------------------------------------- v2 raw round trip

    @Test fun v2KeepsEveryOriginalByteHashReceiptAndStatus() {
        val raw = withUnknownField(liveFrame("NSE_FO|22", 310.5, 1795743111222))
        val row = BnfFeedDecoder.frame(raw, 1795743111999, persistDecoded = false)
        assertFalse(row.has("decoded"))
        assertEquals(BnfFeedDecoder.DECODED, row.getString("decode_status"))
        assertEquals(1795743111999L, row.getLong("receipt_ms"))
        assertEquals(CloudVault.hash(raw), row.getString("raw_sha256"))
        assertArrayEquals(raw, Base64.getDecoder().decode(row.getString("raw_protobuf_base64")))
        assertArrayEquals(raw, BnfFeedBatch.rawBytes(row))
    }

    @Test fun onDemandDecodeOfV2EqualsWhatV1WouldHavePersisted() {
        val raw = withUnknownField(liveFrame("NSE_FO|33", 77.25, 1795743222333))
        val v1 = BnfFeedDecoder.frame(raw, 42L)
        val v2 = BnfFeedDecoder.frame(raw, 42L, persistDecoded = false)
        val body = batch(BnfFeedBatch.SCHEMA_V2, JSONArray().put(v2), decoded = false)
        val recomputed = BnfFeedBatch.decoded(body, v2)!!
        assertEquals(v1.getJSONObject("decoded").toString(), recomputed.toString())
        // And it really is the pinned decoder's own output for those bytes.
        val direct = JSONObject(JsonFormat.printer().preservingProtoFieldNames()
            .print(MarketDataFeedV3.FeedResponse.parseFrom(raw)))
        assertEquals(direct.toString(), recomputed.toString())
    }

    @Test fun unknownFieldBytesSurviveEvenThoughTheDecoderCannotNameThem() {
        val base = liveFrame("NSE_FO|44", 10.0, 1L)
        val raw = withUnknownField(base)
        val v2 = BnfFeedDecoder.frame(raw, 1L, persistDecoded = false)
        val stored = BnfFeedBatch.rawBytes(v2)!!
        assertArrayEquals(raw, stored)
        assertEquals(base.size + 3, stored.size)
        // The decoded view does not invent a name for field 99.
        val body = batch(BnfFeedBatch.SCHEMA_V2, JSONArray().put(v2), decoded = false)
        assertFalse(BnfFeedBatch.decoded(body, v2)!!.toString().contains("\"99\""))
    }

    @Test fun malformedAndEmptyFramesStayRawAndExplicitlyFailed() {
        for (raw in listOf(byteArrayOf(0x12, 0x7f), ByteArray(0))) {
            val row = BnfFeedDecoder.frame(raw, 9L, persistDecoded = false)
            assertEquals(BnfFeedDecoder.DECODE_FAILED, row.getString("decode_status"))
            assertArrayEquals(raw, BnfFeedBatch.rawBytes(row) ?: ByteArray(0))
            val body = batch(BnfFeedBatch.SCHEMA_V2, JSONArray().put(row), decoded = false)
            assertNull("a failed frame must not be presented as decoded",
                BnfFeedBatch.decoded(body, row))
        }
    }

    @Test fun aDifferentPinnedDescriptorRefusesToDecodeRatherThanGuess() {
        val raw = liveFrame("NSE_FO|55", 1.0, 1L)
        val row = BnfFeedDecoder.frame(raw, 1L, persistDecoded = false)
        val body = batch(BnfFeedBatch.SCHEMA_V2, JSONArray().put(row), decoded = false)
        body.getJSONObject("decoder").put("proto_descriptor_sha256", "0".repeat(64))
        val failure = runCatching { BnfFeedBatch.decoded(body, row) }.exceptionOrNull()
        assertTrue(failure is IllegalStateException)
        assertEquals("BNF_FEED_DECODER_SCHEMA_MISMATCH", failure!!.message)
    }

    @Test fun anUnknownSchemaIsRefusedRatherThanReadAsV1OrV2() {
        val row = BnfFeedDecoder.frame(liveFrame("NSE_FO|66", 1.0, 1L), 1L, persistDecoded = false)
        val body = JSONObject().put("schema", "upstox_v9_frames").put("frames", JSONArray().put(row))
        assertEquals(0, BnfFeedBatch.version(body))
        assertEquals("BNF_FEED_BATCH_SCHEMA_UNKNOWN",
            runCatching { BnfFeedBatch.decoded(body, row) }.exceptionOrNull()?.message)
    }

    @Test fun theDescriptorDigestComesFromTheCompiledDescriptorBytes() {
        assertEquals(
            CloudVault.hash(MarketDataFeedV3.getDescriptor().toProto().toByteArray()),
            BnfFeedBatch.PROTO_DESCRIPTOR_SHA256
        )
        assertTrue(BnfFeedBatch.PROTO_DESCRIPTOR_SHA256.matches(Regex("[0-9a-f]{64}")))
    }

    // ---------------------------------------------------------------- events and generations

    @Test fun eventOnlyBatchesCarryTheirSubscriptionPerGeneration() {
        val frames = JSONArray()
            .put(JSONObject().put("receipt_ms", 1).put("connection_state", "CONNECTED")
                .put("subscribed_keys", JSONArray(listOf("NSE_FO|1", "NSE_FO|2")))
                .put("mode", "full").put("capture_generation", 4).put("frame_ordinal", 1))
            .put(JSONObject().put("receipt_ms", 2).put("connection_state", "DISCONNECTED")
                .put("subscribed_keys", JSONArray(listOf("NSE_FO|1", "NSE_FO|2")))
                .put("mode", "full").put("capture_generation", 4).put("frame_ordinal", 2))
            .put(JSONObject().put("receipt_ms", 3).put("connection_state", "CONNECTED")
                .put("subscribed_keys", JSONArray(listOf("NSE_FO|9")))
                .put("mode", "full").put("capture_generation", 5).put("frame_ordinal", 3))
        val body = batch(BnfFeedBatch.SCHEMA_V2, frames, decoded = false)
        val subs = BnfFeedBatch.subscriptionsByGeneration(body)
        // Not one batch-level key set: each generation keeps its own subscription.
        assertEquals(listOf("NSE_FO|1", "NSE_FO|2"), subs[4L])
        assertEquals(listOf("NSE_FO|9"), subs[5L])
        for (i in 0 until frames.length()) {
            val row = frames.getJSONObject(i)
            assertTrue(BnfFeedBatch.isEvent(row))
            assertNull(BnfFeedBatch.rawBytes(row))
            assertNull(BnfFeedBatch.decoded(body, row))
        }
    }

    @Test fun mixedGenerationsAndProcessIdentityDisambiguateASequenceReset() {
        val a = BnfFeedDecoder.frame(liveFrame("NSE_FO|1", 1.0, 1L), 1L, persistDecoded = false)
            .put("capture_generation", 7).put("frame_ordinal", 11)
        val b = BnfFeedDecoder.frame(liveFrame("NSE_FO|1", 2.0, 2L), 2L, persistDecoded = false)
            .put("capture_generation", 8).put("frame_ordinal", 12)
        val body = batch(BnfFeedBatch.SCHEMA_V2, JSONArray().put(a).put(b), decoded = false)
        assertEquals(7L, BnfFeedBatch.generation(a))
        assertEquals(8L, BnfFeedBatch.generation(b))
        // Ordinals keep rising across a reconnect inside one process...
        assertEquals(11L, BnfFeedBatch.frameOrdinal(a))
        assertEquals(12L, BnfFeedBatch.frameOrdinal(b))
        // ...and the process identity is what separates a reconnect from a restart.
        assertEquals("11111111-1111-4111-8111-111111111111", BnfFeedBatch.processUuid(body))
        assertEquals(1L, body.getLong("batch_ordinal"))
    }

    // ---------------------------------------------------------------- representation size

    @Test fun omittingTheDerivedCopyShrinksTheRecordWithoutLosingAFrame() {
        val raws = (1..60).map { withUnknownField(liveFrame("NSE_FO|$it", 100.0 + it, 1795743000000L + it)) }
        val v1Frames = JSONArray(); val v2Frames = JSONArray()
        raws.forEachIndexed { i, raw ->
            v1Frames.put(BnfFeedDecoder.frame(raw, 1795743000000L + i))
            v2Frames.put(BnfFeedDecoder.frame(raw, 1795743000000L + i, persistDecoded = false)
                .put("capture_generation", 1).put("frame_ordinal", i + 1L))
        }
        val v1 = batch(BnfFeedBatch.SCHEMA_V1, v1Frames, true).toString().toByteArray()
        val v2 = batch(BnfFeedBatch.SCHEMA_V2, v2Frames, false).toString().toByteArray()
        val v1Gz = gzip(v1); val v2Gz = gzip(v2)

        // Zero original-frame loss: every raw frame is still byte-identical and in order.
        assertEquals(raws.size, v2Frames.length())
        raws.forEachIndexed { i, raw ->
            assertArrayEquals(raw, BnfFeedBatch.rawBytes(v2Frames.getJSONObject(i)))
            assertEquals(CloudVault.hash(raw), v2Frames.getJSONObject(i).getString("raw_sha256"))
        }
        assertTrue("v2 must not be larger than v1", v2Gz < v1Gz)

        // The actual measurement is reported, not asserted to a fixed percentage: the saving
        // depends on the fixtures, and a 3-batch field sample is not a daily guarantee.
        val report = File("build/outputs/bnf_frame_representation.txt").apply { parentFile?.mkdirs() }
        report.writeText(
            "frames=${raws.size}\n" +
                "v1_json_bytes=${v1.size}\nv2_json_bytes=${v2.size}\n" +
                "v1_gzip6_bytes=$v1Gz\nv2_gzip6_bytes=$v2Gz\n" +
                "gzip_reduction_pct=${"%.2f".format(100.0 * (v1Gz - v2Gz) / v1Gz)}\n" +
                "json_reduction_pct=${"%.2f".format(100.0 * (v1.size - v2.size) / v1.size)}\n" +
                "fixture=synthetic_full_feed_with_unknown_field\n"
        )
    }

    private fun gzip(bytes: ByteArray): Int = ByteArrayOutputStream().also { out ->
        GZIPOutputStream(out).use { it.write(bytes) }   // java.util.zip default level 6
    }.size()
}
