package com.marketradar.app

import java.time.LocalDate
import java.time.LocalTime
import java.time.ZonedDateTime
import org.junit.Assert.*
import org.junit.Test

/**
 * Task D: ONE eligibility predicate, shared by proof selection and deletion.
 *
 * The contradiction being resolved: a past calendar date is over, but `session_date < today` is
 * not what the same-evening case needs — today's captures become eligible only after today's own
 * close is confirmed, and never while the market is live.
 */
class RawCaptureEligibilityTest {
    private fun ist(d: String, t: String): Long =
        ZonedDateTime.of(LocalDate.parse(d), LocalTime.parse(t), RawCaptureEligibility.IST)
            .toInstant().toEpochMilli()

    /** 2026-11-27 is a Friday trading day; 2026-11-24 and 2026-12-25 are declared holidays. */
    private val tradingDay: (LocalDate) -> Boolean? = { d ->
        when {
            d.year != 2026 -> null
            d.dayOfWeek.value > 5 -> false
            d.toString() in setOf("2026-11-24", "2026-12-25") -> false
            else -> true
        }
    }
    private fun decide(capture: Long, now: Long, special: Boolean = false) =
        RawCaptureEligibility.decide(capture, now, tradingDay) { special }

    // ---------------------------------------------------------------- same session

    @Test fun duringLiveTradingTheCurrentSessionIsProtected() {
        val capture = ist("2026-11-27", "09:20:00")
        for (t in listOf("09:21:00", "11:56:00", "15:29:59", "15:59:59")) {
            val d = decide(capture, ist("2026-11-27", t))
            assertFalse("$t must not be eligible", d.eligible)
            assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED, d)
        }
    }

    @Test fun todayBecomesEligibleOnlyAfterItsConfirmedClose() {
        val capture = ist("2026-11-27", "09:20:00")
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE,
            decide(capture, ist("2026-11-27", "16:00:00")))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE,
            decide(capture, ist("2026-11-27", "21:30:00")))
    }

    @Test fun theSameEveningRuleIsClockBasedNotJustDateBased() {
        // 23:59 of the SAME date is eligible because the close is long past; 15:45 is not, even
        // though both are "after 15:30" by a careless reading of the old 48-hour gate.
        val capture = ist("2026-11-27", "10:00:00")
        assertTrue(decide(capture, ist("2026-11-27", "23:59:59")).eligible)
        assertFalse(decide(capture, ist("2026-11-27", "15:45:00")).eligible)
    }

    // ---------------------------------------------------------------- previous sessions

    @Test fun aPreviousSessionIsEligibleAsSoonAsTheIstDateHasRolled() {
        val capture = ist("2026-11-26", "14:00:00")
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_PAST_SESSION,
            decide(capture, ist("2026-11-27", "00:00:01")))
        assertEquals(RawCaptureEligibility.Decision.ELIGIBLE_PAST_SESSION,
            decide(capture, ist("2026-11-27", "09:20:00")))
    }

    @Test fun overnightCapturesBelongToTheIstDateTheyWereTakenOn() {
        // 23:30 IST on the 26th is 18:00 UTC on the 26th: the session date must not slide.
        val capture = ist("2026-11-26", "23:30:00")
        assertEquals(LocalDate.parse("2026-11-26"), RawCaptureEligibility.sessionDate(capture))
        assertTrue(decide(capture, ist("2026-11-26", "23:40:00")).eligible)
        assertTrue(decide(capture, ist("2026-11-27", "01:00:00")).eligible)
    }

    @Test fun aWeekendOrHolidayDoesNotBlockAPastSession() {
        val friday = ist("2026-11-27", "10:00:00")
        assertTrue(decide(friday, ist("2026-11-28", "22:00:00")).eligible)   // Saturday
        assertTrue(decide(friday, ist("2026-11-29", "22:00:00")).eligible)   // Sunday
        // A capture taken ON a holiday is still protected until that day's close hour passes.
        val holiday = ist("2026-11-24", "10:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SESSION_NOT_CLOSED,
            decide(holiday, ist("2026-11-24", "12:00:00")))
        assertTrue(decide(holiday, ist("2026-11-24", "16:30:00")).eligible)
        assertTrue(decide(holiday, ist("2026-11-25", "09:00:00")).eligible)
    }

    // ---------------------------------------------------------------- unknown is protected

    @Test fun aYearTheCalendarDoesNotCoverIsProtectedNotAssumedClosed() {
        val capture = ist("2027-01-05", "10:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CALENDAR_UNKNOWN,
            decide(capture, ist("2027-01-05", "20:00:00")))
        // A past date needs no calendar: it has ended by the clock alone.
        assertTrue(decide(capture, ist("2027-01-06", "01:00:00")).eligible)
    }

    @Test fun aSpecialSessionWhoseCloseIsNotStatedIsProtected() {
        val capture = ist("2026-11-27", "10:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_SPECIAL_SESSION_CLOSE_NOT_STATED,
            decide(capture, ist("2026-11-27", "20:00:00"), special = true))
    }

    @Test fun aClockReadingBeforeTheCaptureIsProtected() {
        val capture = ist("2026-11-27", "14:00:00")
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CLOCK_BEFORE_CAPTURE,
            decide(capture, ist("2026-11-27", "13:59:59")))
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_CLOCK_BEFORE_CAPTURE,
            decide(capture, ist("2026-11-20", "10:00:00")))      // rollback across days
    }

    @Test fun anUnparseableOrAbsentIdentityIsProtected() {
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_UNPARSEABLE_IDENTITY,
            RawCaptureEligibility.decide("notatimestamp_abc", ist("2026-11-27", "20:00:00")))
        assertEquals(RawCaptureEligibility.Decision.PROTECTED_UNPARSEABLE_IDENTITY,
            RawCaptureEligibility.decide(0L, ist("2026-11-27", "20:00:00"), tradingDay))
        assertNull(RawCaptureEligibility.captureMs("abc_def"))
        assertEquals(1764000000000L,
            RawCaptureEligibility.captureMs("1764000000000_00000000-0000-4000-8000-000000000001"))
    }

    // ---------------------------------------------------------------- one shared predicate

    @Test fun theSamePredicateDecidesProofSelectionAndDeletion() {
        // Both call sites were separate `now - captureMs < 48h` comparisons. The regression guard
        // is textual on purpose: a reintroduced private copy would pass every behavioural test.
        // The unit-test working directory is the module directory; fall back to the repo root.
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
    }

    @Test fun theContractIsNamedSoADiagnosticCanStateIt() {
        assertEquals("raw_capture_eligibility_v1_completed_session_calendar_aware",
            RawCaptureEligibility.VERSION)
        assertEquals(LocalTime.of(15, 30), RawCaptureEligibility.CLOSE)
        assertEquals(30L, RawCaptureEligibility.SETTLE_MINUTES)
    }
}
