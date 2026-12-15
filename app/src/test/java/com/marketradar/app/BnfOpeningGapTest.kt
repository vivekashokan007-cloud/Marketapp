package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class BnfOpeningGapTest {
    private val feed = SpotProvenance.parseProviderTime("2026-12-11T09:15:01.037+05:30")!!
    private fun quote() = JSONObject("""{"instrument_token":"NSE_INDEX|Nifty Bank",
        "timestamp":"2026-12-11T09:15:01.037+05:30","last_price":63483.95,
        "net_change":-385.6,"ohlc":{"open":63536.35,"close":63483.95}}""")
    private fun derive(q: JSONObject = quote(), receipt: Long = feed - 8, decision: Long = feed + 2000,
                       session: String = "2026-12-11") =
        BnfOpeningGap.derive(BnfOpeningGap.observation(q, receipt), session, decision)

    @Test fun usesBrokerDerivedPreviousCloseRatherThanCurrentCandleClose() {
        val gap = derive()
        assertEquals("AVAILABLE", gap.getString("status"))
        assertEquals("GAP_DOWN", gap.getString("type"))
        assertEquals(63869.55, gap.getDouble("prevClose"), 0.001)
        assertEquals(-333.20, gap.getDouble("points"), 0.001)
        assertEquals(-0.521688, gap.getDouble("pct"), 0.00001)
        assertEquals(feed - 8, gap.getLong("receipt_ms"))
        assertEquals(feed, gap.getLong("feed_ms"))
    }

    @Test fun missingInvalidWrongSessionOrLateDataIsUnknownNeverFlat() {
        val missingChange = quote().apply { remove("net_change") }
        val wrong = quote().put("instrument_token", "NSE_INDEX|Nifty 50")
        val cases = listOf(derive(missingChange), derive(wrong), derive(session = "2026-12-10"),
            derive(decision = feed - 1), derive(receipt = feed + 3000), derive(decision = feed + 91_000),
            derive(quote().apply { remove("timestamp") }),
            derive(quote().put("timestamp", "2026-12-11T09:15:01.037+05:30junk")),
            BnfOpeningGap.derive(null, "2026-12-11", feed))
        for (gap in cases) {
            assertEquals("UNAVAILABLE", gap.getString("status"))
            assertEquals("UNKNOWN", gap.getString("type"))
            assertFalse(gap.has("sigma"))
            assertTrue(gap.has("reason"))
        }
    }

}
