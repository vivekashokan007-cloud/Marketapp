package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.time.OffsetDateTime

class BnfHistoricalReferenceTest {
    private val feed = OffsetDateTime.parse("2026-11-26T16:03:11.492+05:30").toInstant().toEpochMilli()
    private fun historical(ts: String = "2026-11-25T00:00:00+05:30", close: Double = 63703.25) =
        JSONObject("""{"status":"success","data":{"candles":[["$ts",63408.6,64133.8,63247.9,$close,0,0]]}}""")
    private fun quote() = JSONObject("""{"instrument_token":"NSE_INDEX|Nifty Bank",
        "timestamp":"2026-11-26T16:03:11.492+05:30","last_price":63535.30,
        "net_change":-167.95,"ohlc":{"open":63883.10}}""")

    @Test fun calendarUsesDatedSessionAndRefusesUnknownYear() {
        assertEquals("2026-11-25", BnfHistoricalReference.previousSession("2026-11-26"))
        assertEquals("2026-11-23", BnfHistoricalReference.previousSession("2026-11-25")) // NSE holiday 24th
        assertEquals("2026-12-11", BnfHistoricalReference.previousSession("2026-12-14")) // weekend
        assertNull(BnfHistoricalReference.previousSession("2027-01-04"))
    }

    @Test fun datedDailyCloseMatchesQuoteAndDisagreementIsUnknown() {
        val ref = BnfHistoricalReference.parse(historical(), "2026-11-26", feed - 100)!!
        val obs = BnfOpeningGap.observation(quote(), feed - 50)
        val matched = BnfOpeningGap.derive(obs, "2026-11-26", feed + 100, ref)
        assertEquals("AVAILABLE", matched.getString("status"))
        assertEquals("MATCH", matched.getString("historical_comparison"))
        assertEquals(63703.25, matched.getDouble("prevClose"), 0.001)
        assertEquals(179.85, matched.getDouble("points"), 0.001)
        val mismatch = BnfHistoricalReference.parse(historical(close = 63600.0), "2026-11-26", feed - 100)!!
        val bad = BnfOpeningGap.derive(obs, "2026-11-26", feed + 100, mismatch)
        assertEquals("UNKNOWN", bad.getString("type"))
        assertEquals("PREVIOUS_CLOSE_DISAGREEMENT", bad.getString("reason"))
        assertFalse(bad.has("sigma"))
    }

    @Test fun minuteCandleWrongDateAndLateReferenceAreNotTreatedAsDailyEvidence() {
        assertNull(BnfHistoricalReference.parse(historical("2026-11-25T15:29:00+05:30"), "2026-11-26", feed))
        assertNull(BnfHistoricalReference.parse(historical("2026-11-23T00:00:00+05:30"), "2026-11-26", feed))
        val ref = BnfHistoricalReference.parse(historical(), "2026-11-26", feed + 5000)!!
        val out = BnfOpeningGap.derive(BnfOpeningGap.observation(quote(), feed - 50), "2026-11-26", feed + 100, ref)
        assertEquals("AVAILABLE", out.getString("status"))
        assertEquals("UNAVAILABLE", out.getString("historical_comparison"))
        assertTrue(out.isNull("historical_reference"))
    }
}
