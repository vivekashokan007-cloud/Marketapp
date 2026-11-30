package com.marketradar.app

import java.time.Instant
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZoneId

/**
 * The ONE eligibility rule for removing an acknowledged raw capture's local bytes.
 *
 * It replaces the bare "elapsed at least 48 hours" gate that existed twice — in
 * `BnfSourceUploader.retentionProofs` (which chose what to prove) and in
 * `RawCaptureRetention.trim` (which chose what to delete). Two copies of a numeric gate can drift,
 * and a plain elapsed interval is not what the requirement is about: what matters is whether the
 * trading session a capture belongs to has finished, which is a calendar question.
 *
 * Resolving the contradiction explicitly: `session_date < today` alone does NOT authorise
 * same-evening cleanup, and today's captures are NOT eligible merely because the clock has passed
 * some hour. Today becomes eligible only once today's own close is confirmed past
 * ([CLOSE] + [SETTLE_MINUTES] IST, i.e. 16:00 IST) AND the calendar states what today is. While
 * the market is live, the current session is always protected.
 *
 * "Unknown whether closed" is protected, never eligible: an uncovered calendar year, a declared
 * special session whose close this build does not state, and a clock that reads earlier than the
 * capture itself all return a PROTECTED reason.
 *
 * This decides nothing else. Eligibility is necessary, not sufficient: the caller still requires a
 * local acknowledgement, a fresh owner-scoped readback of the actual stored payload, unchanged
 * local metadata and body, and a durable receipt written before deletion. It makes no network or
 * broker call, and asks the calendar once per capture date, not once per file.
 */
object RawCaptureEligibility {
    const val VERSION = "raw_capture_eligibility_v1_completed_session_calendar_aware"

    val IST: ZoneId = ZoneId.of("Asia/Kolkata")

    /** NSE regular close. */
    val CLOSE: LocalTime = LocalTime.of(15, 30)

    /** Margin after the close before today's captures are treated as belonging to a past session. */
    const val SETTLE_MINUTES = 30L

    enum class Decision(val eligible: Boolean, val reason: String) {
        ELIGIBLE_PAST_SESSION(true, "ELIGIBLE_PAST_SESSION"),
        ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE(true, "ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE"),
        PROTECTED_SESSION_NOT_CLOSED(false, "PROTECTED_SESSION_NOT_CLOSED"),
        PROTECTED_CALENDAR_UNKNOWN(false, "PROTECTED_CALENDAR_UNKNOWN"),
        PROTECTED_SPECIAL_SESSION_CLOSE_NOT_STATED(false, "PROTECTED_SPECIAL_SESSION_CLOSE_NOT_STATED"),
        PROTECTED_CLOCK_BEFORE_CAPTURE(false, "PROTECTED_CLOCK_BEFORE_CAPTURE"),
        PROTECTED_UNPARSEABLE_IDENTITY(false, "PROTECTED_UNPARSEABLE_IDENTITY")
    }

    /** IST calendar date a capture belongs to. */
    fun sessionDate(captureMs: Long): LocalDate =
        Instant.ofEpochMilli(captureMs).atZone(IST).toLocalDate()

    /**
     * @param captureMs the capture's own millisecond stamp (the prefix of its id).
     * @param nowMs the current wall clock.
     * @param isSession calendar authority: true/false for a known day, null when the year is not
     *        covered. Defaults to [ResearchCalendar.isSession].
     * @param specialSession true when the date is a declared special session whose close this
     *        build does not state.
     */
    fun decide(
        captureMs: Long,
        nowMs: Long,
        isSession: (LocalDate) -> Boolean? = { ResearchCalendar.isSession(it) },
        specialSession: (LocalDate) -> Boolean = { ResearchCalendar.specialSession(it) != null }
    ): Decision {
        if (captureMs <= 0L) return Decision.PROTECTED_UNPARSEABLE_IDENTITY
        // A clock that reads before the capture (manual change, rollback, bad restore) tells us
        // nothing about whether the session closed.
        if (nowMs < captureMs) return Decision.PROTECTED_CLOCK_BEFORE_CAPTURE

        val captured = sessionDate(captureMs)
        val now = Instant.ofEpochMilli(nowMs).atZone(IST)
        val today = now.toLocalDate()

        if (captured.isAfter(today)) return Decision.PROTECTED_CLOCK_BEFORE_CAPTURE
        // A calendar date strictly before today has ended, whatever kind of day it was: a weekend,
        // a holiday and a traded session are all over once the date has rolled in IST.
        if (captured.isBefore(today)) return Decision.ELIGIBLE_PAST_SESSION

        // Same IST date as now. Nothing here may be removed until today's close is confirmed.
        if (isSession(today) == null) return Decision.PROTECTED_CALENDAR_UNKNOWN
        if (specialSession(today)) return Decision.PROTECTED_SPECIAL_SESSION_CLOSE_NOT_STATED
        val closed = now.toLocalTime() >= CLOSE.plusMinutes(SETTLE_MINUTES)
        return if (closed) Decision.ELIGIBLE_TODAY_AFTER_CONFIRMED_CLOSE
        else Decision.PROTECTED_SESSION_NOT_CLOSED
    }

    /** Capture millisecond stamp from a `<ms>_<uuid>` id, or null when it is not one. */
    fun captureMs(id: String): Long? = id.substringBefore('_').toLongOrNull()

    fun decide(id: String, nowMs: Long): Decision =
        captureMs(id)?.let { decide(it, nowMs) } ?: Decision.PROTECTED_UNPARSEABLE_IDENTITY
}
