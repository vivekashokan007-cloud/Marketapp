package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

class BnfMonitoringHealthTest {
    @Test fun staleOrUnownedProcessIsNeverGreen() {
        fun health(live: Boolean = true, lease: Boolean = true, last: Long = 100_000L,
                   now: Long = 101_000L) =
            BnfMonitoringHealth.healthy(live, lease, true, true, 99_000L, last, now, 5)
        assertTrue(health())
        assertFalse(health(live = false))
        assertFalse(health(lease = false))
        assertFalse(health(last = 98_999L))
        assertFalse(health(now = 99_999L))
        assertFalse(health(now = 490_001L))
    }

    @Test fun currentSlotRetryDoesNotConsumeBusyOrElapsedSlot() {
        assertTrue(BnfMonitoringHealth.retryCurrentSlot("today|2", "today|1", "today|1", false, 60_000L))
        assertFalse(BnfMonitoringHealth.retryCurrentSlot("today|2", "today|1", "today|1", true, 60_000L))
        assertFalse(BnfMonitoringHealth.retryCurrentSlot("today|2", "today|2", "today|1", false, 120_000L))
        assertFalse(BnfMonitoringHealth.retryCurrentSlot("today|2", "today|1", "today|2", false, 120_000L))
        assertFalse(BnfMonitoringHealth.retryCurrentSlot("today|2", "today|1", "today|1", false, 59_999L))
        assertFalse(BnfMonitoringHealth.retryCurrentSlot(null, "today|1", "today|1", false, 120_000L))
    }
}
