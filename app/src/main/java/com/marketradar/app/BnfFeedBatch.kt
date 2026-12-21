package com.marketradar.app

import com.google.protobuf.util.JsonFormat
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3
import org.json.JSONArray
import org.json.JSONObject
import java.util.Base64

/**
 * The one supported reader for captured WebSocket batches, for both representations.
 *
 * `upstox_v3_frames_v1` persisted a decoded JSON copy of every frame beside the original
 * Protobuf bytes. `upstox_v3_frames_v2` keeps the original bytes, hash, receipt time, decode
 * status and connection events unchanged and omits only that derived copy, which is recomputed
 * on demand from the same pinned descriptor that produced it.
 *
 * v1 records are read exactly as before — their stored `decoded` object is returned verbatim and
 * never recomputed, so an old record cannot change meaning. Nothing here infers an exchange
 * timestamp, frame type or protocol error the decoder did not establish.
 */
object BnfFeedBatch {
    const val SCHEMA_V1 = "upstox_v3_frames_v1"
    const val SCHEMA_V2 = "upstox_v3_frames_v2"
    const val FEED = "upstox_market_data_feed_v3"

    /** Digest of the ACTUAL pinned descriptor bytes compiled into this build, not a constant. */
    val PROTO_DESCRIPTOR_SHA256: String by lazy {
        CloudVault.hash(MarketDataFeedV3.getDescriptor().toProto().toByteArray())
    }

    /** 1, 2, or 0 for a body this build does not know how to read. */
    fun version(body: JSONObject): Int = when (body.optString("schema")) {
        SCHEMA_V1 -> 1
        SCHEMA_V2 -> 2
        else -> 0
    }

    /**
     * The batch's frames. A missing or wrong-typed `frames` is structural corruption and must not
     * be presented as an empty batch, which would disguise a truncated or malformed record as a
     * quiet session. A present-but-empty array is a legitimate batch and is returned as such.
     */
    fun frames(body: JSONObject): JSONArray {
        if (version(body) == 0) throw IllegalStateException("BNF_FEED_BATCH_SCHEMA_UNKNOWN")
        if (!body.has("frames")) throw IllegalStateException("BNF_FEED_BATCH_FRAMES_MISSING")
        return body.optJSONArray("frames")
            ?: throw IllegalStateException("BNF_FEED_BATCH_FRAMES_NOT_AN_ARRAY")
    }

    /** Provenance recorded by the writer; v1 bodies carry none. */
    fun decoderProvenance(body: JSONObject): JSONObject? = body.optJSONObject("decoder")

    fun decodedIsPersisted(body: JSONObject): Boolean = when (version(body)) {
        1 -> true
        2 -> decoderProvenance(body)?.optBoolean("decoded_persisted", false) ?: false
        else -> false
    }

    fun isEvent(row: JSONObject): Boolean = row.has("connection_state")

    /**
     * Original vendor bytes for a data row; null for a connection-event row.
     *
     * The bytes are checked against the row's recorded `raw_sha256` when [verify] is true, which
     * is what every decode path uses: a changed but still parseable Protobuf payload would
     * otherwise yield plausible-looking fields that disagree with the stored frame hash.
     * Base64 that does not decode is corruption, not an absent frame.
     */
    @JvmOverloads
    fun rawBytes(row: JSONObject, verify: Boolean = false): ByteArray? {
        val encoded = row.optString("raw_protobuf_base64").takeUnless { it.isBlank() } ?: return null
        val bytes = runCatching { Base64.getDecoder().decode(encoded) }.getOrNull()
            ?: throw IllegalStateException("BNF_FEED_FRAME_BASE64_INVALID")
        if (verify) {
            val recorded = row.optString("raw_sha256").takeUnless { it.isBlank() }
                ?: throw IllegalStateException("BNF_FEED_FRAME_HASH_MISSING")
            if (!recorded.equals(CloudVault.hash(bytes), ignoreCase = true))
                throw IllegalStateException("BNF_FEED_FRAME_HASH_MISMATCH")
        }
        return bytes
    }

    /**
     * Decoded fields for one row: the persisted object when the record has one, otherwise decoded
     * on demand with the pinned descriptor. Returns null for event rows and for frames the
     * decoder itself could not parse — those keep their raw bytes and `DECODE_FAILED` status.
     *
     * Throws when the record was written against a different descriptor than this build pins, so
     * a replay can never silently read a frame through the wrong schema.
     */
    fun decoded(body: JSONObject, row: JSONObject): JSONObject? {
        // The batch's own format is established FIRST. An unrecognised schema carrying a `decoded`
        // object must not be accepted through a shortcut.
        val version = version(body)
        if (version == 0) throw IllegalStateException("BNF_FEED_BATCH_SCHEMA_UNKNOWN")
        // An event row carries no vendor frame in either version.
        if (isEvent(row)) return null

        if (version == 1) {
            // v1 persisted its own decoded copy and never recorded provenance. Return it verbatim
            // and require nothing of it: a valid legacy record cannot be made invalid by a later
            // contract. This shortcut is available to v1 ONLY.
            row.optJSONObject("decoded")?.let { return it }
            return null
        }

        // ---- v2. The persisted-copy shortcut does not exist here (R2-1). -------------------
        // The writer never emits `decoded` on a v2 frame and always records
        // `decoded_persisted = false`. Either appearing means the record is not the shape it
        // claims to be, so it is REFUSED rather than trusted or quietly ignored: ignoring it
        // would let a substituted object sit in a record that still reads as valid.
        if (row.has("decoded")) throw IllegalStateException("BNF_FEED_V2_UNEXPECTED_PERSISTED_DECODE")
        if (decodedIsPersisted(body)) throw IllegalStateException("BNF_FEED_V2_CONTRADICTORY_PROVENANCE")
        // A genuine recorded decode failure is not corruption; the raw bytes stay and no fields
        // are produced for it. This stays distinguishable from the refusals above.
        if (row.optString("decode_status") != BnfFeedDecoder.DECODED) return null
        // v2 decodes on demand, so it must prove WHICH descriptor produced the record. Missing or
        // blank provenance is not a licence to decode through whatever this build happens to pin.
        val recorded = decoderProvenance(body)?.optString("proto_descriptor_sha256").orEmpty()
        if (recorded.isEmpty()) throw IllegalStateException("BNF_FEED_DECODER_PROVENANCE_MISSING")
        if (!recorded.equals(PROTO_DESCRIPTOR_SHA256, ignoreCase = true))
            throw IllegalStateException("BNF_FEED_DECODER_SCHEMA_MISMATCH")
        // A frame claiming DECODED owes its bytes. Returning null here would make a truncated
        // record look like an absent optional result.
        val raw = rawBytes(row, verify = true)
            ?: throw IllegalStateException("BNF_FEED_FRAME_RAW_BYTES_MISSING")
        return runCatching {
            JSONObject(JsonFormat.printer().preservingProtoFieldNames()
                .print(MarketDataFeedV3.FeedResponse.parseFrom(raw)))
        }.getOrNull()
    }

    /**
     * Connection generation this row belongs to, or null for a v1 record that never recorded one.
     * Together with the batch's `capture_process_uuid` and the row's `frame_ordinal` this
     * separates a reconnect from a process restart, so a sequence reset is not read as a gap.
     */
    fun generation(row: JSONObject): Long? =
        if (row.has("capture_generation")) row.optLong("capture_generation") else null

    fun frameOrdinal(row: JSONObject): Long? =
        if (row.has("frame_ordinal")) row.optLong("frame_ordinal") else null

    fun processUuid(body: JSONObject): String? =
        body.optString("capture_process_uuid").takeUnless { it.isBlank() }

    /** Subscribed keys per generation, from the connection events in this batch. */
    fun subscriptionsByGeneration(body: JSONObject): Map<Long, List<String>> {
        val out = LinkedHashMap<Long, List<String>>()
        val rows = frames(body)
        for (i in 0 until rows.length()) {
            val row = rows.optJSONObject(i) ?: continue
            if (!isEvent(row)) continue
            val keys = row.optJSONArray("subscribed_keys") ?: continue
            if (keys.length() == 0) continue
            val gen = generation(row) ?: continue
            out[gen] = (0 until keys.length()).map { keys.getString(it) }
        }
        return out
    }
}
