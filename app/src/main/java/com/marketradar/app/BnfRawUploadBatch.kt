package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant

/** Bounded immutable insert/readback. No ack is inferred from HTTP success. */
internal object BnfRawUploadBatch {
    const val MAX_ROWS = 20
    const val MAX_PACKED = 2 * 1024 * 1024
    const val MAX_SINGLE_PACKED = 4 * 1024 * 1024
    const val MAX_JSON = 9 * 1024 * 1024
    private val idPattern = Regex("[0-9]+_[0-9a-fA-F-]{36}")

    fun ordered(names: List<String>, after: String?): List<String> {
        val sorted = names.sorted()
        val start = after?.let { a -> sorted.indexOfFirst { it > a }.coerceAtLeast(0) } ?: 0
        return sorted.drop(start) + sorted.take(start)
    }

    fun fits(count: Int, packed: Long, next: Long): Boolean =
        count in 0 until MAX_ROWS && next in 0..MAX_SINGLE_PACKED.toLong() &&
            if (count == 0) true else packed + next <= MAX_PACKED

    fun encode(rows: List<JSONObject>): String {
        require(rows.size in 1..MAX_ROWS)
        val owner = rows.first().getString("owner_id")
        require(owner.isNotBlank())
        var packed = 0L
        val ids = hashSetOf<String>()
        rows.forEachIndexed { i, row ->
            val n = if (row.isNull("stored_bytes")) 0L else row.getLong("stored_bytes")
            require(fits(i, packed, n))
            require(row.getString("owner_id") == owner && idPattern.matches(row.getString("capture_id")) &&
                ids.add(row.getString("capture_id")))
            packed += n
        }
        return JSONArray(rows).toString().also { require(it.toByteArray(Charsets.UTF_8).size <= MAX_JSON) }
    }

    private fun timeEqual(remote: JSONObject, local: JSONObject, key: String): Boolean =
        Instant.parse(remote.getString(key)) == Instant.parse(local.getString(key))

    /** Both paths compare the actual bytea, not just remotely declared hash/length.
     * Full insert proof also checks capture clock, endpoint, result and exact request identity.
     * Eviction's older proof contains a subset of these fields and is separately rehashed locally. */
    fun verified(expected: List<JSONObject>, saved: JSONArray, full: Boolean): Set<String> {
        val byId = expected.associateBy { it.getString("capture_id") }
        require(byId.size == expected.size && saved.length() <= byId.size)
        val seen = hashSetOf<String>()
        val out = hashSetOf<String>()
        for (i in 0 until saved.length()) {
            val r = saved.getJSONObject(i)
            val id = r.getString("capture_id")
            require(seen.add(id))
            val e = byId[id] ?: error("UNEXPECTED_CAPTURE_READBACK")
            val same = runCatching {
                r.getString("owner_id") == e.getString("owner_id") &&
                    r.has("original_sha256") && r.has("stored_bytes") && r.has("original_body") &&
                    valueEqual(r.opt("original_sha256"),e.opt("original_sha256")) &&
                    valueEqual(r.opt("stored_bytes"),e.opt("stored_bytes")) &&
                    (if (e.isNull("original_body")) r.has("original_body") && r.isNull("original_body")
                     else ByteaHex.sameBytes(r.getString("original_body"), e.getString("original_body"))) &&
                    r.getInt("http_status") == e.getInt("http_status") &&
                    r.getJSONObject("notes").getString("url") == e.getJSONObject("notes").getString("url") &&
                    (!full || (listOf("source","endpoint","instrument_key","contract_expiry","session_date",
                        "result","body_encoding","original_bytes").all { k -> r.has(k) && e.has(k) && valueEqual(r.opt(k),e.opt(k)) } &&
                        timeEqual(r,e,"request_started_at") && timeEqual(r,e,"response_received_at") &&
                        jsonEqual(r.getJSONObject("request_params"),e.getJSONObject("request_params"))))
            }.getOrDefault(false)
            if (same) out.add(id)
        }
        return out
    }

    private fun valueEqual(a: Any?, b: Any?): Boolean = when {
        a is Number && b is Number -> a.toString() == b.toString()
        a is JSONObject && b is JSONObject -> jsonEqual(a,b)
        else -> a == b
    }

    private fun jsonEqual(a: JSONObject, b: JSONObject): Boolean =
        a.length() == b.length() && a.keys().asSequence().all { key ->
            b.has(key) && valueEqual(a.opt(key),b.opt(key))
        }
}
