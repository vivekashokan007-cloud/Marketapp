package com.marketradar.app

import com.google.protobuf.util.JsonFormat
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3
import org.json.JSONObject
import java.util.Base64

object BnfFeedDecoder {
    const val DECODED = "DECODED"
    const val DECODE_FAILED = "DECODE_FAILED"

    /**
     * One captured frame. The original bytes, their hash and the receipt time are always kept,
     * and the decode status is always established by actually parsing the frame.
     *
     * `persistDecoded` controls only whether the derived JSON copy is stored in the record.
     * `upstox_v3_frames_v2` omits it and recomputes it through [BnfFeedBatch.decoded] with the
     * same pinned descriptor; v1 records keep theirs. A frame that does not parse keeps its raw
     * bytes and `DECODE_FAILED` either way, and unknown fields survive because the original bytes
     * are never rewritten.
     */
    fun frame(raw: ByteArray, receiptMs: Long, persistDecoded: Boolean = true,
              parsed: MarketDataFeedV3.FeedResponse? = null): JSONObject {
        val row = JSONObject().put("receipt_ms", receiptMs).put("raw_sha256", CloudVault.hash(raw))
            .put("raw_protobuf_base64", Base64.getEncoder().encodeToString(raw))
        try {
            require(raw.isNotEmpty())
            val decoded = parsed ?: MarketDataFeedV3.FeedResponse.parseFrom(raw)
            if (persistDecoded) row.put("decoded",
                JSONObject(JsonFormat.printer().preservingProtoFieldNames().print(decoded)))
            row.put("decode_status", DECODED)
        } catch (_: Exception) { row.put("decode_status", DECODE_FAILED) }
        return row
    }
}
