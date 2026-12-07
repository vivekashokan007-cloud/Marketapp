package com.marketradar.app

import java.time.LocalDate
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** Handoff 2026-12-07: the 15:45 slot, the expiring-contract 15:30 stop and the preserved historical grids, from ONE clock. */
class SessionClockTest {
    private fun d(s: String) = LocalDate.parse(s)

    @Test fun pollGridFollowsTheDatedRegime() {
        assertEquals(15 * 60 + 30, SessionClock.pollCloseMinute(d("2026-07-15")))      // R0
        assertEquals(15 * 60 + 40, SessionClock.pollCloseMinute(d("2026-12-04")))      // R1 last day
        assertEquals(15 * 60 + 45, SessionClock.pollCloseMinute(d("2026-12-07")))      // R2 first day
        assertEquals(76, SessionClock.fullDaySlots("2026-07-15"))
        assertEquals(78, SessionClock.fullDaySlots("2026-12-04"))
        assertEquals(79, SessionClock.fullDaySlots("2026-12-07"))
        assertEquals(79, SessionClock.MAX_FULL_DAY_SLOTS)
    }

    @Test fun unknownAuthorityIsExplicitAndNeverShortensThePollGrid() {
        assertTrue(SessionClock.regimeVerified(d("2026-12-08")))
        assertFalse(SessionClock.regimeVerified(d("2027-02-09")))                       // R2b: end times NOT_STATED
        assertEquals(15 * 60 + 45, SessionClock.pollCloseMinute(d("2027-02-09")))       // last known value, flagged by regimeVerified
        assertEquals(15 * 60 + 45, SessionClock.pollCloseMinute("not-a-date"))          // widest grid, never a shorter one
    }

    @Test fun expiringContractStopsAt1530WhileOthersTradeTo1545FromTheSplit() {
        assertEquals(15 * 60 + 30, SessionClock.contractCloseMinute(d("2026-12-29"), d("2026-12-29")))
        assertEquals(15 * 60 + 45, SessionClock.contractCloseMinute(d("2026-12-29"), d("2026-12-31")))
        assertEquals(15 * 60 + 40, SessionClock.contractCloseMinute(d("2026-12-04"), d("2026-12-29")))
        assertEquals(15 * 60 + 40, SessionClock.contractCloseMinute(d("2026-12-04"), d("2026-12-04")))   // R1: expiring also to 15:40
        assertNull(SessionClock.contractCloseMinute(d("2027-02-09"), d("2027-02-23")))                   // not stated -> unknown, no default
    }

    @Test fun ownerExitPreferenceIsNotAnExchangeRule() {
        assertEquals("15:40", SessionClock.OWNER_EXIT_PREFERENCE_HH_MM)
        assertTrue(SessionClock.OWNER_EXIT_PREFERENCE_MINUTE < SessionClock.pollCloseMinute(d("2026-12-08")))   // the exchange is still open
    }

    @Test fun marketOpenSchedulerUsesTheDatedClose() {
        fun at(date: String, h: Int, m: Int): java.util.Calendar {
            val c = java.util.Calendar.getInstance(java.util.TimeZone.getTimeZone("Asia/Kolkata"))
            val p = date.split("-").map { it.toInt() }
            c.clear(); c.set(p[0], p[1] - 1, p[2], h, m, 0); return c
        }
        assertFalse(MarketOpenScheduler.currentStatus(at("2026-12-04", 15, 41)).marketOpen)   // 15:41 on the last R1 day: closed
        assertTrue(MarketOpenScheduler.currentStatus(at("2026-12-08", 15, 41)).marketOpen)    // 15:41 on an R2 day: open
        assertTrue(MarketOpenScheduler.currentStatus(at("2026-12-08", 15, 45)).marketOpen)    // the 15:45 slot is polled
        assertFalse(MarketOpenScheduler.currentStatus(at("2026-12-08", 15, 46)).marketOpen)
    }
}
