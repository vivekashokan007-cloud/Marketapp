package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

/**
 * R1-C regressions. On b7a065f the poll lock's held time was elapsed-to-release regardless of the
 * 30-second acquisition timeout, so a 120-second poll was logged as a 120-second hold.
 */
class WakeLockAccountingTest {
    private val timeout = WakeLockAccounting.POLL_TIMEOUT_MS

    @Test fun aHoldReleasedBeforeTheTimeoutIsMeasuredExactly() {
        val h = WakeLockAccounting.account(1_000, 1_000 + 12_000, timeout, stillHeld = true)!!
        assertEquals("OBSERVED_HELD_TO_RELEASE", h.basis)
        assertEquals(12_000L, h.upperBoundMs)
        assertEquals(12_000L, h.elapsedMs)
        assertTrue(h.counted)
    }

    @Test fun aHoldThatTimedOutIsBoundedByTheTimeoutNotByElapsedTime() {
        // The regression: a 120-second poll whose lock auto-released at 30 seconds.
        val h = WakeLockAccounting.account(0 + 1, 1 + 120_000, timeout, stillHeld = false)!!
        assertEquals("TIMED_OUT_UPPER_BOUND", h.basis)
        assertEquals(timeout, h.upperBoundMs)
        assertEquals(120_000L, h.elapsedMs)
        assertNotEquals("elapsed must not be presented as the hold", h.elapsedMs, h.upperBoundMs)
        assertTrue(h.counted)
    }

    @Test fun aLockNoLongerHeldWithinTheTimeoutIsBoundedByElapsedTime() {
        val h = WakeLockAccounting.account(1_000, 1_000 + 5_000, timeout, stillHeld = false)!!
        assertEquals("NOT_HELD_AT_RELEASE_UPPER_BOUND", h.basis)
        assertEquals(5_000L, h.upperBoundMs)
        assertTrue(h.counted)
    }

    @Test fun exactlyAtTheTimeoutIsNotTreatedAsOverrun() {
        val h = WakeLockAccounting.account(0 + 1, 1 + timeout, timeout, stillHeld = false)!!
        assertEquals("NOT_HELD_AT_RELEASE_UPPER_BOUND", h.basis)
        assertEquals(timeout, h.upperBoundMs)
    }

    @Test fun aDuplicateReleaseAccountsNothing() {
        assertNull(WakeLockAccounting.account(0L, 50_000, timeout, stillHeld = false))
        assertNull(WakeLockAccounting.account(-1L, 50_000, timeout, stillHeld = true))
    }

    @Test fun reacquisitionAccountsEachHoldOnceAndNeverDoubleCounts() {
        var total = 0L; var holds = 0
        fun release(since: Long, now: Long, held: Boolean) {
            WakeLockAccounting.account(since, now, timeout, held)?.let {
                if (it.counted) { total += it.upperBoundMs; holds++ }
            }
        }
        release(1_000, 1_000 + 10_000, true)      // 10 s, exact
        release(0, 99_999, false)                 // duplicate: nothing
        release(50_000, 50_000 + 90_000, false)   // timed out: bounded at 30 s
        assertEquals(2, holds)
        assertEquals(10_000L + timeout, total)
    }

    @Test fun aBackwardsClockIsReportedAndNotCounted() {
        val h = WakeLockAccounting.account(90_000, 10_000, timeout, stillHeld = true)!!
        assertEquals("UNAVAILABLE_CLOCK_WENT_BACKWARDS", h.basis)
        assertEquals(0L, h.upperBoundMs)
        assertFalse(h.counted)
    }

    @Test fun theUntimedSessionLockIsNeverBoundedByAPollTimeout() {
        // The session lock is acquired without a timeout under the EXISTING unchanged policy.
        val h = WakeLockAccounting.account(1_000, 1_000 + 5 * 60 * 60 * 1000L,
            WakeLockAccounting.NO_TIMEOUT, stillHeld = true)!!
        assertEquals("OBSERVED_HELD_TO_RELEASE", h.basis)
        assertEquals(5 * 60 * 60 * 1000L, h.upperBoundMs)
    }

    @Test fun anUntimedLockThatIsNoLongerHeldKeepsElapsedAsItsBound() {
        val h = WakeLockAccounting.account(1_000, 1_000 + 7_000,
            WakeLockAccounting.NO_TIMEOUT, stillHeld = false)!!
        assertEquals("NOT_HELD_AT_RELEASE_UPPER_BOUND", h.basis)
        assertEquals(7_000L, h.upperBoundMs)
    }

    @Test fun theLogLineKeepsTheBoundAndTheElapsedIntervalDistinct() {
        val h = WakeLockAccounting.account(1, 1 + 120_000, timeout, stillHeld = false)!!
        val line = WakeLockAccounting.line("MarketRadar::Poll", h, 30_000, 1)
        assertTrue(line.contains("heldUpperBoundMs=30000"))
        assertTrue(line.contains("elapsedToReleaseMs=120000"))
        assertTrue(line.contains("basis=TIMED_OUT_UPPER_BOUND"))
        assertTrue(line.contains(WakeLockAccounting.VERSION))
        // No field may be called a measured hold.
        assertFalse(line.contains("heldMs="))
    }

    @Test fun theServiceUsesTheSameTimeoutItAccountsWith() {
        val source = listOf(
            java.io.File("src/main/java/com/marketradar/app/MarketWatchService.kt"),
            java.io.File("app/src/main/java/com/marketradar/app/MarketWatchService.kt")
        ).first { it.isFile }.readText()
        assertTrue("acquire must use the accounted timeout",
            source.contains("acquire(WakeLockAccounting.POLL_TIMEOUT_MS)"))
        assertFalse("no second copy of the timeout", source.contains("acquire(30*1000L)"))
    }
}
