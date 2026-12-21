package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpeningIvFallbackTest {
    private val expiry = "2026-12-29"
    private val underlying = "NSE_INDEX|Nifty Bank"
    private fun leg(key: String, iv: Double = 0.0) = JSONObject().put("instrument_key", key)
        .put("contract_expiry", expiry).put("underlying_key", underlying).put("iv", iv)
    private fun chain() = JSONObject().put("requested_expiry", expiry).put("requested_underlying_key", underlying)
        .put("atm", 63000).put("atmIv", 0.0).put("strikes", JSONObject().put("63000",
            JSONObject().put("CE", leg("NSE_FO|1")).put("PE", leg("NSE_FO|2"))))
    private fun response() = JSONObject().put("status", "success").put("_market_radar_capture_id", "cap-1").put("data", JSONObject()
        .put("BANKCE", JSONObject().put("instrument_token", "NSE_FO|1").put("iv", .1712))
        .put("BANKPE", JSONObject().put("instrument_token", "NSE_FO|2").put("iv", .1813)))
    private fun iv(c: JSONObject, side: String) = c.getJSONObject("strikes").getJSONObject("63000")
        .getJSONObject(side).getDouble("iv")

    @Test fun exactKeysEnrichDecimalGreeksWithoutMutatingOriginal() {
        val original = chain()
        val keys = OpeningIvFallback.missingKeys(original, expiry)
        assertEquals(listOf("NSE_FO|1", "NSE_FO|2"), keys)
        val out = OpeningIvFallback.enrich(original, expiry, response(), keys, 1000, 1100, 1200)
        assertEquals(17.12, iv(out, "CE"), 0.00001)
        assertEquals(18.13, iv(out, "PE"), 0.00001)
        assertEquals((17.12 + 18.13) / 2, out.getDouble("atmIv"), 0.00001)
        assertEquals(0.0, iv(original, "CE"), 0.0)
        assertEquals("cap-1", out.getJSONObject("atm_iv_fallback").getString("capture_id"))
        assertTrue(out.getJSONObject("atm_iv_fallback").isNull("exchange_event_time"))
    }

    @Test fun causalTimeExpiryAndRequestIdentityRequired() {
        val original = chain(); val keys = OpeningIvFallback.missingKeys(original, expiry)
        for (candidate in listOf(
            OpeningIvFallback.enrich(original, expiry, response(), keys, 1000, 1100, 1099),
            OpeningIvFallback.enrich(original, expiry, response(), keys, 1000, 1100, 31001),
            OpeningIvFallback.enrich(original, expiry, response().removeAndReturnCapture(), keys, 1000, 1100, 1200),
            OpeningIvFallback.enrich(original, "2027-01-25", response(), keys, 1000, 1100, 1200),
            OpeningIvFallback.enrich(original, expiry, response(), listOf("NSE_FO|1"), 1000, 1100, 1200))) {
            assertEquals(0.0, iv(candidate, "CE"), 0.0)
            assertFalse(candidate.has("atm_iv_fallback"))
        }
    }

    private fun JSONObject.removeAndReturnCapture(): JSONObject { remove("_market_radar_capture_id"); return this }

    @Test fun preservesValidChainIvAndRejectsAmbiguousOrBadGreek() {
        val original = chain()
        original.getJSONObject("strikes").getJSONObject("63000").getJSONObject("CE").put("iv", 19.0)
        val keys = OpeningIvFallback.missingKeys(original, expiry)
        assertEquals(listOf("NSE_FO|2"), keys)
        val bad = response()
        bad.getJSONObject("data").put("DUP", JSONObject().put("instrument_token", "NSE_FO|2").put("iv", .2))
        val out = OpeningIvFallback.enrich(original, expiry, bad, keys, 1000, 1100, 1200)
        assertEquals(19.0, iv(out, "CE"), 0.0)
        assertEquals(0.0, iv(out, "PE"), 0.0)
        val valid = OpeningIvFallback.enrich(original, expiry, response(), keys, 1000, 1100, 1200)
        assertEquals(19.0, iv(valid, "CE"), 0.0)
        assertEquals(18.13, iv(valid, "PE"), 0.00001)
    }
}
