package com.marketradar.app

import java.time.LocalDate
import java.time.LocalTime
import java.time.ZonedDateTime
import org.junit.Assert.*
import org.junit.Test

/**
 * Task D / R1-E: ONE eligibility predicate, shared by proof selection and deletion, whose close
 * comes from the existing dated authority rather than a constant invented here.
 *
 * The contradiction being resolved: a past calendar date is over, but `session_date < today` is
 * not what the same-evening case needs — today's captures become eligible only after today's own
 * supported close, and never while the market is live.
 */
class RawCaptureEligibilityTest {
    private fun ist(d: String, t: String): Long =
        ZonedDateTime.of(LocalDate.parse(d), LocalTime.parse(t), RawCaptureEligibility.IST)
            .toInstant().toEpochMilli()

    private fun close(isSession: Boolean?, endMinute: Int?, special: Boolean = false) =
        RawCaptureEligibility.Close(isSession, endMinute, special)

    /** A stub authority, so the rule is tested independently of today's calendar contents. */
    private fun decide(capture: Long, now: Long, stated: RawCaptureEligibility.Close) =
        RawCaptureEligibility.decide(capture, now) { stated }

    // ---------------------------------------------------------------- the real authority

    @Test fun theSupportedCloseComesFromTheDatedRegimeNotAConstant() {
        // R0 ends 15:30, R1 (3 Aug - 4 Dec 2026) ends 15:40, R2 (from 7 Dec 2026) ends 15:45.
        assertEquals(15 * 60 + 30, RawCaptureEligibility.supportedClose(LocalDate.parse("2026-07-30")).endMinute)
        assertEquals(15 * 60 + 40, RawCaptureEligibility.supportedClose(LocalDate.parse("2026-11-30")).endMinute)
        assertEquals(15 * 60 + 45, RawCaptureEligibility.supportedClose(LocalDate.parse("2026-12-08")).endMinute)
        // A date no regime covers, and a regime whose ends are NOT_STATED, both withhold a time.
        assertNull(RawCaptureEligibility.supportedClose(LocalDate.parse("2026-12-05")).endMinute)
        assertNull(RawCaptureEligibility.supportedClose(LocalDate.parse("2027-03-01")).endMinute)
        // An uncovered year states nothing at all.
        assertNull(RawCaptureEligibility.supportedClose(LocalDate.parse("2029-04-02")).isSession)
    }

    @Test fun theLiveCalendarDrivesTheDecisionEndToEnd() {
        // 30 November 2026 is a trading Monday under R1, so 15:40 is the boundary, not 15:30.
        val capture = ist("2026-11-30", "09:20:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED,
            RawCaptureEligibility.decide(capture, ist("2026-11-30", "15:39:59")))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE,
            RawCaptureEligibility.decide(capture, ist("2026-11-30", "15:40:00")))
        // The owner's 14:45 reading is inside the session: protected.
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED,
            RawCaptureEligibility.decide(capture, ist("2026-11-30", "14:45:00")))
    }

    @Test fun aDeclaredHolidayAndAWeekendAreNonSessionDays() {
        // 24 November 2026 is a declared holiday; 28/29 November are the weekend.
        for (d in listOf("2026-11-24", "2026-11-28", "2026-11-29"))
            assertEquals(d, false, RawCaptureEligibility.supportedClose(LocalDate.parse(d)).isSession)
    }

    // ---------------------------------------------------------------- same session

    @Test fun duringLiveTradingTheCurrentSessionIsProtected() {
        val stated = close(true, 15 * 60 + 40)
        val capture = ist("2026-11-27", "09:20:00")
        for (t in listOf("09:21:00", "11:56:00", "15:29:59", "15:39:59")) {
            val d = decide(capture, ist("2026-11-27", t), stated)
            assertFalse("$t must not be eligible", d.eligible)
            assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED, d)
        }
    }

    @Test fun todayBecomesEligibleExactlyAtTheSupportedClose() {
        val stated = close(true, 15 * 60 + 40)
        val capture = ist("2026-11-27", "09:20:00")
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE,
            decide(capture, ist("2026-11-27", "15:40:00"), stated))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE,
            decide(capture, ist("2026-11-27", "23:59:59"), stated))
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED,
            decide(capture, ist("2026-11-27", "15:39:00"), stated))
    }

    @Test fun aDifferentDatedCloseMovesTheBoundaryWithIt() {
        val capture = ist("2026-07-30", "09:20:00")
        val r0 = close(true, 15 * 60 + 30)
        assertTrue(decide(capture, ist("2026-07-30", "15:30:00"), r0).eligible)
        assertFalse(decide(capture, ist("2026-07-30", "15:29:00"), r0).eligible)
        // The same clock time under a later regime is still inside the session.
        assertFalse(decide(ist("2026-12-08", "09:20:00"), ist("2026-12-08", "15:41:00"),
            close(true, 15 * 60 + 45)).eligible)
    }

    // ---------------------------------------------------------------- previous sessions

    @Test fun aPreviousSessionIsEligibleAsSoonAsTheIstDateHasRolled() {
        val stated = close(true, 15 * 60 + 40)
        val capture = ist("2026-11-26", "14:00:00")
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_PAST_SESSION,
            decide(capture, ist("2026-11-27", "00:00:01"), stated))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_PAST_SESSION,
            decide(capture, ist("2026-11-27", "09:20:00"), stated))
    }

    @Test fun overnightCapturesBelongToTheIstDateTheyWereTakenOn() {
        // 23:30 IST on the 26th is 18:00 UTC on the 26th: the session date must not slide.
        val capture = ist("2026-11-26", "23:30:00")
        assertEquals(LocalDate.parse("2026-11-26"), RawCaptureEligibility.sessionDate(capture))
        val stated = close(true, 15 * 60 + 40)
        assertTrue(decide(capture, ist("2026-11-26", "23:40:00"), stated).eligible)
        assertTrue(decide(capture, ist("2026-11-27", "01:00:00"), stated).eligible)
    }

    @Test fun aNonSessionDayIsProtectedUntilItsDateRolls() {
        // No session means no stated close, so nothing may be invented to clear the same day.
        val capture = ist("2026-11-24", "10:00:00")
        val holiday = close(false, null)
        for (t in listOf("10:01:00", "16:30:00", "23:59:59"))
            assertEquals(RawCaptureEligibility.Decision.PROTECTED_NON_SESSION_DAY_NOT_ENDED,
                decide(capture, ist("2026-11-24", t), holiday))
        // Once the date has rolled it is a past date like any other.
        assertTrue(decide(capture, ist("2026-11-25", "00:00:01"), close(true, 15 * 60 + 40)).eligible)
    }

    // ---------------------------------------------------------------- unknown is protected

    @Test fun anUncoveredCalendarIsProtectedNotAssumedClosed() {
        val capture = ist("2027-06-05", "10:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CALENDAR_UNKNOWN,
            decide(capture, ist("2027-06-05", "20:00:00"), close(null, null)))
        // A past date needs no calendar: it has ended by the clock alone.
        assertTrue(decide(capture, ist("2027-06-06", "01:00:00"), close(null, null)).eligible)
    }

    @Test fun aSessionWhoseEndIsNotStatedIsProtected() {
        val capture = ist("2027-03-01", "10:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_END_NOT_STATED,
            decide(capture, ist("2027-03-01", "23:00:00"), close(true, null)))
    }

    @Test fun aSpecialSessionUsesItsOwnContinuousEnd() {
        // Muhurat 2026: continuous market 14:20-15:40 on 8 November 2026.
        val stated = RawCaptureEligibility.supportedClose(LocalDate.parse("2026-11-08"))
        assertTrue(stated.special)
        assertEquals(15 * 60 + 40, stated.endMinute)
        val capture = ist("2026-11-08", "14:30:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED,
            RawCaptureEligibility.decide(capture, ist("2026-11-08", "15:00:00")))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE,
            RawCaptureEligibility.decide(capture, ist("2026-11-08", "15:40:00")))
    }

    @Test fun aSpecialSessionWithoutAStatedEndIsProtected() {
        val capture = ist("2026-11-08", "14:30:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_END_NOT_STATED,
            decide(capture, ist("2026-11-08", "23:00:00"), close(true, null, special = true)))
    }

    @Test fun aClockReadingBeforeTheCaptureIsProtected() {
        val stated = close(true, 15 * 60 + 40)
        val capture = ist("2026-11-27", "14:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CLOCK_BEFORE_CAPTURE,
            decide(capture, ist("2026-11-27", "13:59:59"), stated))
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CLOCK_BEFORE_CAPTURE,
            decide(capture, ist("2026-11-20", "10:00:00"), stated))      // rollback across days
    }

    @Test fun anUnparseableOrAbsentIdentityIsProtected() {
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_UNPARSEABLE_IDENTITY,
            RawCaptureEligibility.decide("notatimestamp_abc", ist("2026-11-27", "20:00:00")))
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_UNPARSEABLE_IDENTITY,
            decide(0L, ist("2026-11-27", "20:00:00"), close(true, 940)))
        assertNull(RawCaptureEligibility.captureMs("abc_def"))
        assertEquals(1764000000000L,
            RawCaptureEligibility.captureMs("1764000000000_00000000-0000-4000-8000-000000000001"))
    }

    // ---------------------------------------------------------------- one shared predicate

    @Test fun theSamePredicateDecidesProofSelectionAndDeletion() {
        // Both call sites were separate `now - captureMs < 48h` comparisons. The regression guard
        // is textual on purpose: a reintroduced private copy would pass every behavioural test.
        fun source(name: String) = listOf(
            java.io.File("src/main/java/com/marketradar/app/$name"),
            java.io.File("app/src/main/java/com/marketradar/app/$name")
        ).first { it.isFile }
        for (file in listOf(source("BnfSourceUploader.kt"), source("RawCaptureRetention.kt"))) {
            val text = file.readText()
            assertTrue("${file.name} must use the shared predicate",
                text.contains("RawCaptureEligibility.decide("))
            assertFalse("${file.name} must not keep a private elapsed-hours gate",
                text.contains("2L * 86400000") || text.contains("2L*86400000"))
        }
        // And no invented close constant may come back into the predicate itself.
        val rule = source("RawCaptureEligibility.kt").readText()
        assertFalse("the close must come from the dated authority",
            rule.contains("SETTLE_MINUTES") || rule.contains("LocalTime.of(15, 30)"))
        assertTrue(rule.contains("ResearchCalendar.regimeOf"))
    }

    @Test fun theContractIsNamedSoADiagnosticCanStateIt() {
        assertEquals("raw_capture_eligibility_v2_dated_session_authority",
            RawCaptureEligibility.VERSION)
    }
}
