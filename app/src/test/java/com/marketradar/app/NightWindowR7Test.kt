package com.marketradar.app

import org.junit.After
import org.junit.Assert.*
import org.junit.Test
import java.time.LocalDateTime
import java.time.ZoneId
import java.util.TimeZone

/** R7: IST night window [21:00, 07:00) and next-wakeup planning. Pure; SYNTHETIC clocks. */
class NightWindowR7Test {
    private val ist = ZoneId.of("Asia/Kolkata")
    private fun at(s: String) = LocalDateTime.parse(s).atZone(ist).toInstant().toEpochMilli()
    private val saved = TimeZone.getDefault()
    @After fun restore() { TimeZone.setDefault(saved) }

    private fun assertBoundaries() {
        assertFalse(NightWindow.isOpen(at("2026-11-29T20:59:59")))
        assertFalse(NightWindow.isOpen(at("2026-11-29T20:59:59.999")))
        assertTrue(NightWindow.isOpen(at("2026-11-29T21:00:00")))
        assertTrue(NightWindow.isOpen(at("2026-11-29T23:59:59.999")))
        assertTrue(NightWindow.isOpen(at("2026-11-30T00:00:00")))      // midnight crossing
        assertTrue(NightWindow.isOpen(at("2026-11-30T06:59:59")))
        assertTrue(NightWindow.isOpen(at("2026-11-30T06:59:59.999")))
        assertFalse(NightWindow.isOpen(at("2026-11-30T07:00:00")))
        assertFalse(NightWindow.isOpen(at("2026-11-30T12:00:00")))
    }

    @Test fun boundariesExact() = assertBoundaries()

    @Test fun deviceTimeZoneDoesNotMoveTheWindow() {
        for (tz in listOf("UTC", "America/New_York", "Pacific/Kiritimati", "Pacific/Pago_Pago", "Asia/Kathmandu", "Europe/London")) {
            TimeZone.setDefault(TimeZone.getTimeZone(tz))
            assertBoundaries()
            assertEquals(at("2026-11-30T07:00:00"), NightWindow.closesAt(at("2026-11-29T21:00:00")))
            assertEquals(at("2026-11-29T21:00:00"), NightWindow.startOnOrAfter(at("2026-11-29T07:00:00")))
            assertEquals("2026-11-29", NightWindow.nightKey(at("2026-11-30T03:00:00")))
        }
    }

    @Test fun closesAtStartOnOrAfterAndNightKey() {
        assertEquals(at("2026-11-30T07:00:00"), NightWindow.closesAt(at("2026-11-29T23:00:00")))
        assertEquals(at("2026-11-30T07:00:00"), NightWindow.closesAt(at("2026-11-30T06:59:59")))
        assertEquals(at("2026-12-01T07:00:00"), NightWindow.closesAt(at("2026-11-30T07:00:00")))
        assertEquals(at("2026-11-29T21:00:00"), NightWindow.startOnOrAfter(at("2026-11-29T20:59:59")))
        assertEquals(at("2026-11-29T21:00:00"), NightWindow.startOnOrAfter(at("2026-11-29T21:00:00")))
        assertEquals(at("2026-11-30T00:30:00"), NightWindow.startOnOrAfter(at("2026-11-30T00:30:00")))
        assertEquals(at("2026-11-30T21:00:00"), NightWindow.startOnOrAfter(at("2026-11-30T07:00:00")))
        assertEquals("2026-11-29", NightWindow.nightKey(at("2026-11-29T21:00:00")))
        assertEquals("2026-11-29", NightWindow.nightKey(at("2026-11-30T06:59:59")))
        assertEquals("2026-11-30", NightWindow.nightKey(at("2026-11-30T07:00:00")))   // next night
        assertEquals("2026-11-29", NightWindow.nightKey(at("2026-11-29T15:00:00")))
        assertEquals("2026-11-30", NightWindow.todayIst(at("2026-11-30T00:00:00")))
    }

    @Test fun plannerAfterSession() {
        val n = at("2026-11-29T23:00:00")
        NightPlanner.afterSession("CONTINUE", n, null).let { assertEquals("NIGHT", it.kind); assertEquals(n + 60_000L, it.runAtMs) }
        // A chain gap that would land after 07:00 moves to the next 21:00, never into the day.
        NightPlanner.afterSession("CONTINUE", at("2026-11-30T06:59:30"), null).let { assertEquals(at("2026-11-30T21:00:00"), it.runAtMs) }
        NightPlanner.afterSession("PAUSED_WINDOW", at("2026-11-30T07:00:00"), null).let { assertEquals(at("2026-11-30T21:00:00"), it.runAtMs) }
        NightPlanner.afterSession("PAUSED_STOPPED", n, null).let { assertEquals("SYSTEM", it.kind); assertNull(it.runAtMs) }
        NightPlanner.afterSession("DEFERRED", n, null).let { assertEquals(n + 15 * 60_000L, it.runAtMs) }
        NightPlanner.afterSession("DEFERRED", at("2026-11-30T06:50:00"), null).let { assertEquals(at("2026-11-30T21:00:00"), it.runAtMs) }
        // Empty queue: no wakeup at all unless something will become eligible; then the first window at/after it.
        NightPlanner.afterSession("EMPTY", n, null).let { assertEquals("NONE", it.kind); assertNull(it.runAtMs) }
        NightPlanner.afterSession("EMPTY", n, at("2026-12-03T10:00:00")).let { assertEquals("DISCOVERY", it.kind); assertEquals(at("2026-12-03T21:00:00"), it.runAtMs) }
        NightPlanner.afterSession("EMPTY", n, at("2026-12-04T02:00:00")).let { assertEquals(at("2026-12-04T02:00:00"), it.runAtMs) }
    }

    @Test fun plannerInitialFromLedgerOnly() {
        assertEquals(at("2026-11-29T21:00:00"), NightPlanner.initial(at("2026-11-29T10:22:00"), false, null).runAtMs)
        assertEquals(at("2026-11-29T22:10:00"), NightPlanner.initial(at("2026-11-29T22:10:00"), false, null).runAtMs)
        assertNull(NightPlanner.initial(at("2026-11-29T10:00:00"), true, null).runAtMs)
        // Past discovery time -> now/next window, never in the past.
        assertEquals(at("2026-11-29T21:00:00"), NightPlanner.initial(at("2026-11-29T10:00:00"), true, at("2026-11-20T00:00:00")).runAtMs)
        assertEquals(at("2026-12-02T21:00:00"), NightPlanner.initial(at("2026-11-29T10:00:00"), true, at("2026-12-02T09:00:00")).runAtMs)
    }
}
