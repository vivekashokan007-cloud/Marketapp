package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/** Exact-key, current-poll context enrichment; never mutates the source chain. */
object OpeningIvFallback {
    private const val MAX_AGE_MS = 30_000L
    private const val UNDERLYING = "NSE_INDEX|Nifty Bank"

    private fun atmLegs(chain: JSONObject, expiry: String): List<JSONObject> {
        if (expiry.isBlank() || chain.optString("requested_expiry") != expiry ||
            chain.optString("requested_underlying_key") != UNDERLYING) return emptyList()
        val atm = chain.optDouble("atm", Double.NaN)
        if (!atm.isFinite() || atm <= 0.0 || atm != atm.toInt().toDouble()) return emptyList()
        val pair = chain.optJSONObject("strikes")?.optJSONObject(atm.toInt().toString()) ?: return emptyList()
        val legs = listOf("CE", "PE").map { pair.optJSONObject(it) ?: return emptyList() }
        if (legs.any { it.optString("contract_expiry") != expiry || it.optString("underlying_key") != UNDERLYING ||
                    !it.optString("instrument_key").startsWith("NSE_FO|") } ||
            legs[0].optString("instrument_key") == legs[1].optString("instrument_key")) return emptyList()
        return legs
    }

    private fun validIv(value: Double) = value.isFinite() && value > 0.0

    fun missingKeys(chain: JSONObject, expiry: String): List<String> =
        atmLegs(chain, expiry).filter { !validIv(it.optDouble("iv", Double.NaN)) }
            .map { it.optString("instrument_key") }

    /** start is a conservative lower bound on receipt; known is after body capture returned. */
    fun enrich(chain: JSONObject, expiry: String, response: JSONObject?, requested: List<String>,
               startedMs: Long, knownMs: Long, asofMs: Long): JSONObject {
        val out = JSONObject(chain.toString())
        val legs = atmLegs(out, expiry)
        if (legs.isEmpty() || requested.isEmpty() || requested.toSet().size != requested.size ||
            startedMs <= 0 || knownMs < startedMs || asofMs < knownMs || asofMs - startedMs > MAX_AGE_MS ||
            response?.optString("status") != "success") return out
        val needed = missingKeys(out, expiry).toSet()
        if (requested.toSet() != needed) return out
        val captureId = response?.optString("_market_radar_capture_id", "") ?: ""
        if (captureId.isBlank()) return out
        val data = response?.optJSONObject("data") ?: return out
        val byToken = mutableMapOf<String, MutableList<JSONObject>>()
        val keys = data.keys()
        while (keys.hasNext()) {
            val item = data.optJSONObject(keys.next()) ?: continue
            val token = item.optString("instrument_token")
            if (token in needed) byToken.getOrPut(token) { mutableListOf() }.add(item)
        }
        val applied = JSONArray()
        for (leg in legs) {
            val token = leg.optString("instrument_key")
            if (token !in needed) continue
            val greek = byToken[token]?.singleOrNull() ?: continue
            val iv = greek.optDouble("iv", Double.NaN)
            // 1%-150% is the existing research solve range, not a trading threshold.
            if (!iv.isFinite() || iv < 0.01 || iv > 1.5) continue
            leg.put("iv", iv * 100.0)
            applied.put(token)
        }
        if (applied.length() > 0) {
            val values = legs.map { it.optDouble("iv", 0.0) }.filter { validIv(it) }
            out.put("atmIv", if (values.isEmpty()) 0.0 else values.average())
            out.put("atm_iv_fallback", JSONObject().put("source", "UPSTOX_V3_OPTION_GREEK")
                .put("capture_id", captureId)
                .put("known_ms", knownMs).put("request_started_ms", startedMs)
                .put("expiry", expiry).put("instrument_keys", applied)
                .put("exchange_event_time", JSONObject.NULL))
        }
        return out
    }
}
