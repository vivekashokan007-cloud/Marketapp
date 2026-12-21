package com.marketradar.app

/**
 * How long a wake lock was actually held, for the battery comparison only (R1-C).
 *
 * The poll lock is acquired with a timeout (`acquire(30_000)`), so the platform may release it
 * before the code does. Elapsed time from acquire to the `release()` call is therefore an UPPER
 * BOUND on the hold, not a measurement of it: a 120-second poll whose lock timed out after 30
 * seconds held the lock for at most 30 seconds. Reporting 120 would invalidate the very evidence
 * this instrumentation exists to produce.
 *
 * This decides nothing about acquiring or releasing. It only labels what is known.
 */
internal object WakeLockAccounting {
    const val VERSION = "wakelock_accounting_v1_timeout_aware_upper_bound"

    /** The poll lock's acquisition timeout; the same value is passed to `acquire`. */
    const val POLL_TIMEOUT_MS = 30_000L

    /** No timeout: the session lock is acquired indefinitely and released explicitly. */
    const val NO_TIMEOUT = 0L

    /**
     * `upperBoundMs` is an UPPER BOUND: the real hold is at most this, never more. `counted` is
     * false when nothing may be added to a running total.
     */
    data class Hold(
        val basis: String,
        val upperBoundMs: Long,
        val elapsedMs: Long,
        val counted: Boolean
    )

    /**
     * @param sinceMs monotonic acquire stamp, or <= 0 when no hold is open (never acquired, or
     *        already accounted by an earlier release). Returns null then, so a duplicate release
     *        and a release without an acquire both add nothing.
     * @param nowMs monotonic now.
     * @param timeoutMs the acquisition timeout, or [NO_TIMEOUT] for an untimed lock.
     * @param stillHeld whether the platform still reported the lock held at the release call.
     */
    fun account(sinceMs: Long, nowMs: Long, timeoutMs: Long, stillHeld: Boolean): Hold? {
        if (sinceMs <= 0L) return null
        val elapsed = nowMs - sinceMs
        // A monotonic clock should not go backwards; if it did, nothing here is trustworthy.
        if (elapsed < 0L) return Hold("UNAVAILABLE_CLOCK_WENT_BACKWARDS", 0L, elapsed, false)
        if (stillHeld) {
            // The platform still held it when we released, so elapsed IS the hold, to the
            // resolution of this call.
            return Hold("OBSERVED_HELD_TO_RELEASE", elapsed, elapsed, true)
        }
        // Not held any more. Either the timeout released it, or something else did.
        if (timeoutMs > 0L && elapsed > timeoutMs) {
            return Hold("TIMED_OUT_UPPER_BOUND", timeoutMs, elapsed, true)
        }
        return Hold("NOT_HELD_AT_RELEASE_UPPER_BOUND", elapsed, elapsed, true)
    }

    /** One bounded log line. `elapsedMs` is kept beside the bound so neither is mistaken for the other. */
    fun line(name: String, hold: Hold, totalUpperBoundMs: Long, holds: Int): String =
        "WAKELOCK_RELEASED: lock=$name basis=${hold.basis} heldUpperBoundMs=${hold.upperBoundMs} " +
            "elapsedToReleaseMs=${hold.elapsedMs} totalUpperBoundMs=$totalUpperBoundMs " +
            "holds=$holds contract=$VERSION"
}
