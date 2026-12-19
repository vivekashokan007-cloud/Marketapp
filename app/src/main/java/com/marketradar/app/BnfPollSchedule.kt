package com.marketradar.app

import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId

/** Pure schedule policy used by both native alarm/loop dispatch and virtual-clock tests.
 * A slot is completed by actual forecast evidence, not by a durable dispatch marker.
 * A delayed/restarted callback NEVER gets to backdate its capture. */
internal object BnfPollSchedule {
    private val ist = ZoneId.of("Asia/Kolkata")
    const val MAX_ATTEMPTS = 3
    const val RETRY_COOLDOWN_MS = 10_000L
    const val RETRY_HEADROOM_MS = 60_000L
    const val FIRST_HEADROOM_MS = 15_000L

    data class Window(val key: String, val startMs: Long, val endMs: Long, val closingSnapshot: Boolean)
    data class Progress(val attempts: Int = 0, val lastStartMs: Long = 0, val lastFinishMs: Long = 0,
                        val terminal: Boolean = false)
    data class Permit(val ready: Boolean, val reason: String, val retryAfterMs: Long = 0)

    fun window(nowMs: Long, marketDay: Boolean): Window? {
        if (!marketDay) return null
        val t = Instant.ofEpochMilli(nowMs).atZone(ist)
        val day = t.toLocalDate()
        if (t.dayOfWeek.value >= 6) return null
        val minute = t.hour * 60 + t.minute
        val ordinal = SessionClock.slotOrdinal(day, minute) ?: return null
        return windowForKey("$day|$ordinal")
    }

    fun windowForKey(key: String): Window {
        val day = LocalDate.parse(key.substringBefore('|'))
        val ordinal = key.substringAfter('|').toInt()
        val total = SessionClock.fullDaySlots(day)
        require(ordinal in 1..total)
        val start = day.atStartOfDay(ist).plusMinutes((SessionClock.OPEN_MINUTE +
            (ordinal - 1) * SessionClock.SLOT_MINUTES).toLong()).toInstant().toEpochMilli()
        val close = ordinal == total
        // Exchange-close observation is a one-minute receipt window, NOT a new entry window.
        return Window(key, start, start + if (close) 60_000L else 300_000L, close)
    }

    fun permit(window: Window, nowMs: Long, progress: Progress, busy: Boolean): Permit {
        if (nowMs !in window.startMs until window.endMs) return Permit(false, "OUTSIDE_SLOT")
        if (progress.terminal) return Permit(false, "FORECAST_TERMINAL")
        if (busy) return Permit(false, "OVERLAP")
        if (progress.attempts >= MAX_ATTEMPTS) return Permit(false, "ATTEMPT_LIMIT")
        val minHeadroom = if (progress.attempts == 0) FIRST_HEADROOM_MS else RETRY_HEADROOM_MS
        if (window.endMs - nowMs < minHeadroom) return Permit(false, "INSUFFICIENT_HEADROOM")
        // A dead process has no in-memory reservation. Its persisted start is recoverable,
        // but bounded; a clock rollback cannot grant an early retry.
        val last = maxOf(progress.lastStartMs, progress.lastFinishMs)
        if (progress.attempts > 0 && nowMs < last + RETRY_COOLDOWN_MS) {
            val after = last + RETRY_COOLDOWN_MS
            return if (window.endMs - after >= minHeadroom) Permit(false, "COOLDOWN", after - nowMs)
            else Permit(false, "INSUFFICIENT_HEADROOM")
        }
        return Permit(true, "READY")
    }
}
