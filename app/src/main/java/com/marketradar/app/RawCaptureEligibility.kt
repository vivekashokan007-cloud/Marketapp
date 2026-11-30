package com.marketradar.app

import java.time.Instant
import java.time.LocalDate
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
 * **The close comes from the existing dated authority, not from a constant here (R1-E).**
 * `ResearchCalendar` already encodes per-date session ends — 15:30 under R0, 15:40 under R1,
 * 15:45/15:30 under R2, NOT_STATED under R2b — plus gaps between regimes and special sessions with
 * their own continuous-market end. This asks that authority for the capture's own date rather than
 * inventing a close time or a settle margin.
 *
 * Resolving the contradiction explicitly: `session_date < today` alone does NOT authorise
 * same-evening cleanup, and today's captures are NOT eligible merely because some hour has passed.
 * Today becomes eligible only once today's own supported close has passed. While the market is
 * live, the current session is always protected.
 *
 * "Unknown whether closed" is protected, never eligible: an uncovered calendar year, a date no
 * regime covers, a regime whose end time the authority does not state, a special session without a
 * stated continuous end, and a clock reading earlier than the capture all return a PROTECTED
 * reason. A day that is not a session at all stays protected until the IST date rolls, because
 * there is no stated close to compare against.
 *
 * This decides nothing else. Eligibility is necessary, not sufficient: the caller still requires a
 * local acknowledgement, a fresh owner-scoped readback of the actual stored payload, unchanged
 * local metadata and body, and a durable receipt written before deletion. It makes no network or
 * broker call, and asks the calendar once per capture date, not once per file.
 */
object RawCaptureEligibility {
    const val VERSION = "raw_capture_eligibility_v2_dated_session_authority"

    val IST: ZoneId = ZoneId.of("Asia/Kolkata")

    enum class Decision(val eligible: Boolean, val reason: String) {
        ELIGIBLE_PAST_SESSION(true, "ELIGIBLE_PAST_SESSION"),
        ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE(true, "ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE"),
        PROTECTED_SESSION_NOT_CLOSED(false, "PROTECTED_SESSION_NOT_CLOSED"),
        PROTECTED_CALENDAR_UNKNOWN(false, "PROTECTED_CALENDAR_UNKNOWN"),
        PROTECTED_SESSION_END_NOT_STATED(false, "PROTECTED_SESSION_END_NOT_STATED"),
        PROTECTED_NON_SESSION_DAY_NOT_ENDED(false, "PROTECTED_NON_SESSION_DAY_NOT_ENDED"),
        PROTECTED_CLOCK_BEFORE_CAPTURE(false, "PROTECTED_CLOCK_BEFORE_CAPTURE"),
        PROTECTED_UNPARSEABLE_IDENTITY(false, "PROTECTED_UNPARSEABLE_IDENTITY")
    }

    /**
     * What the dated authority says about one IST date.
     *
     * `endMinute` is minutes after IST midnight, or null when the authority does not state it.
     * `isSession` is null when no authority covers the date at all.
     */
    data class Close(val isSession: Boolean?, val endMinute: Int?, val special: Boolean)

    /** The default authority: the same [ResearchCalendar] the rest of the app uses. */
    fun supportedClose(d: LocalDate): Close {
        val session = ResearchCalendar.isSession(d)
        ResearchCalendar.specialSession(d)?.let {
            // A special session is not a REGULAR session; its own continuous-market end governs,
            // and when that is not stated the date stays protected.
            return Close(isSession = true, endMinute = it.continuousEndMinute, special = true)
        }
        if (session == null) return Close(null, null, false)
        if (!session) return Close(false, null, false)
        return Close(true, ResearchCalendar.regimeOf(d)?.gridEndMinute, false)
    }

    /** IST calendar date a capture belongs to. */
    fun sessionDate(captureMs: Long): LocalDate =
        Instant.ofEpochMilli(captureMs).atZone(IST).toLocalDate()

    /**
     * @param captureMs the capture's own millisecond stamp (the prefix of its id).
     * @param nowMs the current wall clock.
     * @param close the dated closure authority; defaults to [supportedClose].
     */
    fun decide(
        captureMs: Long,
        nowMs: Long,
        close: (LocalDate) -> Close = { supportedClose(it) }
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
        // a holiday and a traded session are all over once the IST date has rolled.
        if (captured.isBefore(today)) return Decision.ELIGIBLE_PAST_SESSION

        // Same IST date as now. Nothing here may be removed until today's own close has passed,
        // and only the dated authority may say when that is.
        val stated = close(today)
        if (stated.isSession == null) return Decision.PROTECTED_CALENDAR_UNKNOWN
        if (stated.isSession == false) return Decision.PROTECTED_NON_SESSION_DAY_NOT_ENDED
        val endMinute = stated.endMinute ?: return Decision.PROTECTED_SESSION_END_NOT_STATED
        val nowMinute = now.toLocalTime().hour * 60 + now.toLocalTime().minute
        return if (nowMinute >= endMinute) Decision.ELIGIBLE_TODAY_AFTER_SUPPORTED_CLOSE
        else Decision.PROTECTED_SESSION_NOT_CLOSED
    }

    /** Capture millisecond stamp from a `<ms>_<uuid>` id, or null when it is not one. */
    fun captureMs(id: String): Long? = id.substringBefore('_').toLongOrNull()

    fun decide(id: String, nowMs: Long): Decision =
        captureMs(id)?.let { decide(it, nowMs) } ?: Decision.PROTECTED_UNPARSEABLE_IDENTITY
}
