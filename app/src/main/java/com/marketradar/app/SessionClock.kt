package com.marketradar.app

import java.time.LocalDate

/**
 * ONE date-aware answer to "when does the app's poll grid end, and when does a given option contract stop trading".
 *
 * Why this exists (handoff 2026-12-07). From 7 Dec 2026 normal NSE index derivatives close at 15:45 IST while the contract EXPIRING that
 * day stops at 15:30 (SEBI circular of 15 Oct 2026 as encoded in [ResearchCalendar] regime R2; the NSE FAQ/Upstox revised-timings notices
 * give the same 15:45). The native service, the capture identity, the coverage/integrity counters, the market-open scheduler and the
 * position tick service each kept their own `15 * 60 + 40` constant, so from that date the 15:45 slot would be neither polled, nor
 * counted as expected, nor accepted as a capture key. They now read this object, which in turn reads the dated regimes of
 * [ResearchCalendar] (R0 to 2026-07-31: 15:30, R1 2026-08-03..12-04: 15:40, R2 from 2026-12-07: 15:45), so historical dates keep the
 * rule that applied on them.
 *
 * Three different times are deliberately NOT conflated:
 *   * the exchange close of a CONTRACT ([contractCloseMinute]): expiring contract 15:30, other index derivatives 15:45 (R2);
 *   * the end of the app's poll grid ([pollCloseMinute]): the latest contract close of the day, so the 15:45 slot exists on R2 days;
 *   * the OWNER'S stated 15:40 exit preference ([OWNER_EXIT_PREFERENCE_HH_MM]): a preference for when a person wants to be flat,
 *     not an exchange rule and not an entry cutoff. Nothing here, or in the BNF authority, applies a fixed 15:40 cutoff.
 * Unknown authority is explicit: [regimeVerified] is false for dates after the last sourced regime (R2b, from 2027-02-08, end times
 * NOT_STATED); [pollCloseMinute] then keeps the last known R2 value so polling is not silently shortened, and says so.
 */
object SessionClock {
    const val OPEN_MINUTE = ResearchCalendar.OPEN_MINUTE
    const val SLOT_MINUTES = ResearchCalendar.SLOT_MINUTES
    /** Latest minute any dated regime puts on the poll grid (R2). Used as the schema upper bound where only a time-of-day is known. */
    const val MAX_POLL_CLOSE_MINUTE = 15 * 60 + 45
    const val MAX_FULL_DAY_SLOTS = (MAX_POLL_CLOSE_MINUTE - OPEN_MINUTE) / SLOT_MINUTES + 1
    /** The owner's previously stated preference. A preference, not a market rule. */
    const val OWNER_EXIT_PREFERENCE_HH_MM = "15:40"
    const val OWNER_EXIT_PREFERENCE_MINUTE = 15 * 60 + 40

    private val FALLBACK_LAST_KNOWN = ResearchCalendar.REGIMES.first { it.id == "R2" }

    private fun parse(dateIso: String?): LocalDate? =
        try { if (dateIso == null) null else LocalDate.parse(dateIso) } catch (_: Exception) { null }

    /** True when a dated, sourced regime states the end times for [date]. */
    fun regimeVerified(date: LocalDate): Boolean = ResearchCalendar.regimeOf(date)?.gridEndMinute != null

    /** Last minute of the poll grid on [date] (inclusive). */
    fun pollCloseMinute(date: LocalDate): Int =
        ResearchCalendar.regimeOf(date)?.gridEndMinute ?: FALLBACK_LAST_KNOWN.gridEndMinute!!

    /** Date given as "yyyy-MM-dd"; an unparsable date gets the widest grid rather than a silently shorter one. */
    fun pollCloseMinute(dateIso: String?): Int = parse(dateIso)?.let { pollCloseMinute(it) } ?: MAX_POLL_CLOSE_MINUTE

    fun fullDaySlots(date: LocalDate): Int = (pollCloseMinute(date) - OPEN_MINUTE) / SLOT_MINUTES + 1
    fun fullDaySlots(dateIso: String?): Int = (pollCloseMinute(dateIso) - OPEN_MINUTE) / SLOT_MINUTES + 1

    /**
     * Minute at which an option on [contractExpiry] stops trading on [date]: the EXPIRING contract on its own expiry date stops
     * earlier than the rest. null when no sourced regime states it (never a default).
     */
    fun contractCloseMinute(date: LocalDate, contractExpiry: LocalDate?): Int? {
        val r = ResearchCalendar.regimeOf(date) ?: return null
        return if (contractExpiry != null && contractExpiry == date) r.expiringEndMinute else r.nonExpiringEndMinute
    }

    /** 1-based slot ordinal of [minuteOfDay] on [date]'s grid; null before the open or after the dated last slot. */
    fun slotOrdinal(date: LocalDate, minuteOfDay: Int): Int? =
        if (minuteOfDay < OPEN_MINUTE || minuteOfDay > pollCloseMinute(date)) null else (minuteOfDay - OPEN_MINUTE) / SLOT_MINUTES + 1

    /** Start minute of the slot AFTER the one containing [minuteOfDay]; null when that slot is past the dated last slot (nothing left today). */
    fun nextSlotMinute(date: LocalDate, minuteOfDay: Int): Int? {
        if (minuteOfDay < OPEN_MINUTE) return OPEN_MINUTE
        val next = OPEN_MINUTE + ((minuteOfDay - OPEN_MINUTE) / SLOT_MINUTES + 1) * SLOT_MINUTES
        return if (next > pollCloseMinute(date)) null else next
    }

    /**
     * How a poll callback that fired at [actualMinute]:[actualSecond] relates to the slot it was scheduled for ([slotOrdinal]).
     * ON_TIME / WITHIN_SLOT keep the slot; LATE_INTO_NEXT_SLOT means the callback belongs to the earlier slot but ran after the next
     * slot began (the slot is recorded under its own ordinal, with the real receipt time, never relabelled); AFTER_CLOSE is past the
     * dated last slot (no ordinal exists, so it is a `closed` capture, not a slot).
     */
    fun classifyCallback(date: LocalDate, slotOrdinal: Int, actualMinute: Int, actualSecond: Int): String {
        val scheduled = OPEN_MINUTE + (slotOrdinal - 1) * SLOT_MINUTES
        val actualOrd = slotOrdinal(date, actualMinute) ?: return "AFTER_CLOSE"
        return when {
            actualOrd > slotOrdinal -> "LATE_INTO_NEXT_SLOT"
            actualMinute == scheduled && actualSecond <= 10 -> "ON_TIME"
            else -> "WITHIN_SLOT"
        }
    }

    /** First date on which the 15:45 / 15:30 split applies (regime R2), for labels and tests. */
    val SPLIT_EFFECTIVE_FROM: LocalDate get() = FALLBACK_LAST_KNOWN.from!!
}
