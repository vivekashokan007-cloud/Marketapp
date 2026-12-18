package com.marketradar.app

import org.json.JSONObject
import java.net.URLEncoder
import java.util.Base64
import java.util.UUID

/** Optional review-only transport orchestration. No Paper state, no normal raw capture writer,
 * no broker order route, and no retry/fallback to an adjacent expiry. */
internal object BnfSynchronizedShadowCollector {
    const val OPT_IN_OWNER = "bnf_review_sync_shadow_owner"
    const val MAX_BODY = 512 * 1024
    private const val MAX_PLAN_AGE_MS = 30_000L
    private val keyPattern = Regex("NSE_FO\\|[0-9]{1,12}")
    private val expiryPattern = Regex("[0-9]{4}-[0-9]{2}-[0-9]{2}")
    data class Reply(val status: Int, val body: ByteArray?)
    fun enabled(candidate: Boolean, owner: String?, optInOwner: String?): Boolean =
        candidate && !owner.isNullOrBlank() && owner == optInOwner

    fun run(prepared: JSONObject, owner: String, clock: () -> Long,
            stillAllowed: () -> Boolean, fetch: (String) -> Reply,
            observe: (String, JSONObject) -> Boolean): List<String> {
        val results = mutableListOf<String>()
        if (prepared.optString("schema") != "mr.bnf.synchronized_shadow.review.v2" ||
            prepared.optString("authority") != "NONE_RESEARCH_ONLY" ||
            prepared.optString("owner_id") != owner || prepared.optString("status") != "READY") return results
        val plans = prepared.optJSONObject("plans") ?: return results
        val before = prepared.optLong("cutoff_ms", -1)
        val expiries = plans.keys().asSequence().toList().sorted()
        if (expiries.size > 4 || before <= 0L || expiries.any { !expiryPattern.matches(it) }) return results
        for (expiry in expiries) {
            if (!stillAllowed() || clock()-before !in 0L..MAX_PLAN_AGE_MS) break
            val p = plans.optJSONObject(expiry) ?: break
            val envelope = JSONObject()
            if (p.optString("status") == "REQUEST_PLAN_ONLY") {
                val a = p.optJSONArray("instrument_keys") ?: break
                val keys = (0 until a.length()).map { a.optString(it) }
                if (p.optString("expiry") != expiry || p.optLong("origin_cutoff_ms") != before ||
                    keys.size !in 1..63 || keys.toSet().size != keys.size || keys.any { !keyPattern.matches(it) }) break
                val url = "https://api.upstox.com/v3/market-quote/quotes?instrument_key=" +
                    URLEncoder.encode(keys.joinToString(","), Charsets.UTF_8.name())
                val began = clock()
                val id = "${began}_${UUID.randomUUID()}"
                envelope.put("capture_id", id).put("url",url).put("request_started_ms",began)
                try {
                    val reply = fetch(url)
                    envelope.put("receipt_ms",clock()).put("http_status",reply.status)
                    val body = reply.body
                    if (reply.status !in 200..299) {
                        envelope.put("status", "BROKER_HTTP_ERROR")
                    } else if (body == null || body.size > MAX_BODY) {
                        envelope.put("status", "HTTP_BODY_UNAVAILABLE_OR_OVERSIZE")
                    } else {
                        envelope.put("status","HTTP_RESPONSE").put("body_bytes",body.size)
                            .put("sha256",CloudVault.hash(body))
                            .put("body_b64",Base64.getEncoder().encodeToString(body))
                    }
                } catch (e: Exception) {
                    envelope.put("receipt_ms",clock()).put("status","TRANSPORT_FAILED")
                    // No exception message (it can contain a URL or credentials).
                }
            } else {
                envelope.put("status","PLAN_REFUSED")
            }
            if (!stillAllowed()) break
            if (!observe(expiry,envelope)) break // evidence capacity, timeout or owner failure
            results.add(expiry)
            // A throttled or unauthorized supplemental request must not fan out.
            if (envelope.optInt("http_status") in setOf(401, 403, 429)) break
        }
        return results
    }
}
