package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Request shapes and parsers for the broker evidence feeding the BNF Paper authority (fake transport; no network). */
class BnfBrokerInputsTest {
    private val target = JSONObject("""{"candidate_id":"BEAR_PUT_X","quantity":30,"legs":[
        {"instrument_key":"NSE_FO|111","side":"LONG"},{"instrument_key":"NSE_FO|222","side":"SHORT"}]}""")

    @Test fun dayContextUsesNestedRangeAndBrokerNetChange() {
        val quote = JSONObject("""{"last_price":64552.9,"net_change":683.35,
            "ohlc":{"open":63536.35,"high":64639.85,"low":63439.95,"close":64552.9}}""")
        val day = BnfBrokerInputs.indexDayContext(quote)
        assertEquals(63869.55, day.previousClose!!, 1e-7)
        assertEquals(64639.85, day.high!!, 0.0)
        assertEquals(63439.95, day.low!!, 0.0)
        quote.put("net_change", -15.0)
        assertEquals(64567.9, BnfBrokerInputs.indexDayContext(quote).previousClose!!, 1e-7)
    }

    @Test fun dayContextLeavesMissingPreviousCloseAndInvalidRangeUnavailable() {
        val quote = JSONObject("""{"last_price":64552.9,"ohlc":{"high":63000,"low":64000,"close":64552.9}}""")
        val day = BnfBrokerInputs.indexDayContext(quote)
        assertNull(day.previousClose)
        assertNull(day.high)
        assertNull(day.low)
    }

    @Test fun marginRequestCarriesEveryLegWithSideProductAndExactQuantity() {
        val ins: JSONArray = BnfBrokerInputs.marginRequest(target).getJSONArray("instruments")
        assertEquals(2, ins.length())
        assertEquals("BUY", ins.getJSONObject(0).getString("transaction_type"))
        assertEquals("SELL", ins.getJSONObject(1).getString("transaction_type"))
        for (i in 0 until 2) {
            assertEquals(30, ins.getJSONObject(i).getInt("quantity"))
            assertEquals(BnfBrokerInputs.MARGIN_PRODUCT, ins.getJSONObject(i).getString("product"))
        }
    }

    @Test fun marginPrefersFinalMarginThenRequiredAndRefusesGarbage() {
        assertEquals(1500.0, BnfBrokerInputs.parseMargin("""{"status":"success","data":{"required_margin":9000.0,"final_margin":1500.0}}""")!!, 0.0)
        assertEquals(9000.0, BnfBrokerInputs.parseMargin("""{"status":"success","data":{"required_margin":9000.0}}""")!!, 0.0)
        assertNull(BnfBrokerInputs.parseMargin("""{"status":"error","data":{"required_margin":9000.0}}"""))
        assertNull(BnfBrokerInputs.parseMargin("""{"status":"success","data":{"required_margin":-1.0}}"""))
        assertNull(BnfBrokerInputs.parseMargin("""{"status":"success","data":{}}"""))
        assertNull(BnfBrokerInputs.parseMargin("not json"))
    }

    @Test fun fetchMarginStampsSourceAndAsOfAndNeverGuessesOnFailure() {
        var seen: Triple<String, String, String?>? = null
        val ok = BnfBrokerInputs.Http { m, u, b -> seen = Triple(m, u, b); 200 to """{"status":"success","data":{"final_margin":21000.5}}""" }
        val row = BnfBrokerInputs.fetchMargin(target, ok, 12345L)!!
        assertEquals(21000.5, row.getDouble("required_margin_rupees"), 0.0)
        assertEquals(12345L, row.getLong("as_of_ms"))
        assertEquals(false, row.getBoolean("includes_debit"))
        assertEquals("POST", seen!!.first); assertTrue(seen!!.second.endsWith("/v2/charges/margin"))
        assertNull(BnfBrokerInputs.fetchMargin(target, BnfBrokerInputs.Http { _, _, _ -> 500 to "x" }, 1L))
        assertNull(BnfBrokerInputs.fetchMargin(target, BnfBrokerInputs.Http { _, _, _ -> throw java.io.IOException("t") }, 1L))
        val single = JSONObject("""{"candidate_id":"X","quantity":30,"legs":[{"instrument_key":"NSE_FO|1","side":"LONG"}]}""")
        assertNull(BnfBrokerInputs.fetchMargin(single, ok, 1L))                    // a single long leg needs no margin quote
    }

    @Test fun fundsAreReadFromEquityAvailableMargin() {
        val http = BnfBrokerInputs.Http { _, u, _ -> assertTrue(u.contains("get-funds-and-margin")); 200 to """{"status":"success","data":{"equity":{"available_margin":250000.0}}}""" }
        assertEquals(250000.0, BnfBrokerInputs.fetchFunds(http, 7L)!!.getDouble("available_rupees"), 0.0)
        assertNull(BnfBrokerInputs.fetchFunds(BnfBrokerInputs.Http { _, _, _ -> 200 to """{"status":"success","data":{}}""" }, 7L))
    }

    @Test fun existingPaperRiskSumsMaxLossAndUnknownIsNeverZero() {
        assertEquals(0.0, BnfBrokerInputs.openPaperRisk(null)!!, 0.0)
        assertEquals(0.0, BnfBrokerInputs.openPaperRisk("[]")!!, 0.0)
        assertEquals(5500.0, BnfBrokerInputs.openPaperRisk("""[{"max_loss":-3000},{"maxLoss":2500.0}]""")!!, 0.0)
        assertNull(BnfBrokerInputs.openPaperRisk("""[{"max_loss":-3000},{"id":"x"}]"""))        // one unknown => whole figure unknown
        assertNull(BnfBrokerInputs.openPaperRisk("{broken"))
    }
}
