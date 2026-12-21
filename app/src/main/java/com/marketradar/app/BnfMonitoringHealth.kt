package com.marketradar.app

/** UI observations and bounded slot retry only. Never grants trading or restore authority. */
internal object BnfMonitoringHealth {
    fun healthy(serviceLive: Boolean, monitorLease: Boolean, sessionActive: Boolean,
                marketOpen: Boolean, leaseStartedMs: Long, lastPollMs: Long,
                nowMs: Long, pollMinutes: Int): Boolean {
        val freshnessMs = pollMinutes.coerceIn(1, 5) * 60_000L + 90_000L
        return serviceLive && monitorLease && sessionActive && marketOpen &&
            leaseStartedMs > 0L && lastPollMs >= leaseStartedMs &&
            nowMs - lastPollMs in 0L..freshnessMs
    }

    fun retryCurrentSlot(slot: String?, alreadyDispatched: String?, alreadyCompleted: String?,
                         busy: Boolean, headroomMs: Long): Boolean =
        slot != null && slot != alreadyDispatched && slot != alreadyCompleted &&
            !busy && headroomMs >= 60_000L
}
