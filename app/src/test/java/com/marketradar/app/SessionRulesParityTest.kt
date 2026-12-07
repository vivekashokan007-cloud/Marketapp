package com.marketradar.app

import java.time.LocalDate
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Cross-language parity (review 2026-12-07 item 1): the SAME fixture is asserted by Python (tests/test_session_rules_parity_v1.py). */
class SessionRulesParityTest {
    private val doc = JSONObject(javaClass.getResource("/session_rules/parity_cases.json")!!.readText())

    @Test fun everyFixtureCaseMatchesSessionClockAndTheRegimeId() {
        val cases = doc.getJSONArray("cases")
        assertTrue(cases.length() >= 30)
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            val date = LocalDate.parse(c.getString("date"))
            val expiry = if (c.isNull("contract_expiry")) null else LocalDate.parse(c.getString("contract_expiry"))
            val want = if (c.isNull("close_minute")) null else c.getInt("close_minute")
            assertEquals("$date/$expiry", want, SessionClock.contractCloseMinute(date, expiry))
            assertEquals("$date regime", c.getString("regime"), ResearchCalendar.regimeOf(date)!!.id)
        }
    }

    @Test fun pollGridIsTheLatestContractCloseOfTheDay() {
        val cases = doc.getJSONArray("cases")
        for (i in 0 until cases.length()) {
            val c = cases.getJSONObject(i)
            if (c.isNull("contract_expiry") && !c.isNull("close_minute")) {
                assertEquals(c.getString("date"), c.getInt("close_minute"), SessionClock.pollCloseMinute(LocalDate.parse(c.getString("date"))))
            }
        }
    }
}
