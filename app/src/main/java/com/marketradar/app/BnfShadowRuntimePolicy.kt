package com.marketradar.app

import androidx.annotation.Keep

/** Research can wait for Paper, never the reverse. All durations are elapsed/monotonic. */
internal object BnfShadowRuntimePolicy {
    const val MAX_ORIGIN_WAIT_MS = 75_000L
    const val PASS_MS = 30_000L
    const val POLL_GUARD_MS = 15_000L
    const val BRIDGE_WORK_MS = 3_500L
    const val BRIDGE_TIMEOUT_MS = 5_000L
    const val PY_KEY = "bnf-sync-shadow-review"

    fun originUsable(sealedElapsed: Long, nowElapsed: Long): Boolean =
        nowElapsed - sealedElapsed in 0L..MAX_ORIGIN_WAIT_MS

    fun canStart(sealedElapsed: Long, nowElapsed: Long, higherPriorityBusy: Boolean,
                 untilNextPollMs: Long): Boolean =
        !higherPriorityBusy && originUsable(sealedElapsed, nowElapsed) &&
            untilNextPollMs >= PASS_MS + POLL_GUARD_MS

    fun canContinue(startElapsed: Long, nowElapsed: Long, higherPriorityBusy: Boolean,
                    untilNextPollMs: Long): Boolean =
        !higherPriorityBusy && nowElapsed - startElapsed in 0L until PASS_MS &&
            untilNextPollMs >= POLL_GUARD_MS
}

/** Called by the Python worker, including after a native timeout before entering Python.
 * This does not grant authority to write; owner and restore checks still apply separately. */
@Keep
class BnfShadowWorkPermit(
    private val deadlineElapsed: Long,
    private val elapsed: () -> Long,
    private val allowed: () -> Boolean
) {
    @Keep
    fun shouldContinue(): Boolean = elapsed() < deadlineElapsed && allowed()
}
