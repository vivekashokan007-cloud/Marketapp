package com.marketradar.app

import org.json.JSONObject
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId

/*
 * Pure shadow-exit decision helpers (no Android), extracted so the notification
 * text and channel for every shadow action — including the B3.1 mid-fallback
 * stop — are executed by unit tests. The non-fallback strings are the exact
 * pre-B3.1 strings from PositionTickService.maybeNotifyShadowExit (Real parity).
 */

/**
 * B3.1: SL fires on mid only when the executable mark was withheld and mid <= SL.
 * Addendum A: the fallback can only ADD a stop. It is consulted only when
 * pricePnl == null (untrusted Paper mark); whenever the executable P&L is
 * available (trusted mark, all Real) decideShadowAction evaluates the
 * executable stop first and the mid is never read.
 */
internal fun isMidFallbackStop(pricePnl: Double?, midFallbackPnl: Double?, slThreshold: Double?): Boolean =
    pricePnl == null && midFallbackPnl != null && midFallbackPnl.isFinite() &&
        slThreshold != null && midFallbackPnl <= slThreshold

/**
 * The shadow action precedence used by PositionTickService.evaluateShadowPolicy.
 * [pricePnl] is null when a Paper mark is untrusted (A1). Order: SL on the
 * trusted executable mark, then the B3.1 mid-fallback SL, TP (executable only —
 * targets never use mid), EOD, then data-quality states, else HOLD.
 */
internal fun decideShadowAction(
    pricePnl: Double?,
    midFallbackPnl: Double?,
    slThreshold: Double?,
    tpThreshold: Double?,
    eod: Boolean,
    priceUntrustedCause: String?,
    valuationQuality: String
): String = when {
    pricePnl != null && slThreshold != null && pricePnl <= slThreshold -> "SHADOW_SL"
    isMidFallbackStop(pricePnl, midFallbackPnl, slThreshold) -> "SHADOW_SL"
    pricePnl != null && tpThreshold != null && pricePnl >= tpThreshold -> "SHADOW_TP"
    eod -> "SHADOW_EOD"
    priceUntrustedCause != null -> "SHADOW_DEGRADED"
    valuationQuality != "OK" -> "SHADOW_DEGRADED"
    else -> "HOLD"
}

private fun rupees(v: Double): String = "₹${"%,.0f".format(kotlin.math.round(v))}"

/**
 * (title, body, channel) for a shadow action row, or null for a non-alert action.
 * Channel "urgent" for SL/TP/EOD (the B3.1 mid-fallback stop included), "routine"
 * for SHADOW_DEGRADED data-quality notices.
 */
internal fun shadowExitNotificationContent(action: String, label: String, row: JSONObject): Triple<String, String, String>? {
    val pnl = if (row.isNull("current_pnl")) Double.NaN else row.optDouble("current_pnl", Double.NaN)
    val trace = row.optJSONObject("policy_trace_json")
    // A1: a Paper deadline notice on an untrusted mark labels the raw P&L.
    val priceGateApplied = trace?.optJSONObject("mark_trust")?.optBoolean("price_gate_applied", false) == true
    val pnlText = when {
        pnl.isNaN() -> "P&L n/a"
        priceGateApplied -> "P&L ${rupees(pnl)} (untrusted mark)"
        else -> "P&L ${rupees(pnl)}"
    }
    // A1: an untrusted Paper mark produces an explicit monitoring-risk notice
    // instead of a stop/target instruction; never a silent HOLD.
    val untrustedReason = row.optString("policy_reason", "")
    val markUntrusted = untrustedReason.startsWith("mark_untrusted:")
    val degradedTitle = if (markUntrusted) "⚠️ Stop/Target Unavailable" else "🧪 Position Data Incomplete"
    val degradedBody = if (markUntrusted) {
        "$label · mark untrusted (${untrustedReason.removePrefix("mark_untrusted:")}) · " +
            "stop/target cannot be evaluated · review position."
    } else {
        "$label · valuation degraded · review marks before trusting P&L."
    }
    val midFallback = trace?.optString("stop_basis", "") == STOP_BASIS_MID_FALLBACK_WIDE_BOOK &&
        trace.optBoolean("mid_fallback_stop", false)
    return when (action) {
        "SHADOW_MANUAL_STOP" -> Triple("Paper stop reached", "$label · $pnlText · Review for manual close.", "urgent")
        "SHADOW_MANUAL_TARGET" -> Triple("Paper target reached", "$label · $pnlText · Review for manual close.", "urgent")
        "SHADOW_MANUAL_EXPIRY" -> Triple("Paper position expires today",
            "$label · Review your manual Paper close or settlement plan.", "urgent")
        "SHADOW_MANUAL_WIDE_BOOK" -> Triple("Paper stop and target unavailable",
            "$label · The bid–ask spread is wide. Review executable quotes before acting.", "warning")
        "SHADOW_SL" -> if (midFallback) {
            val mid = trace!!.optDouble("mid_fallback_pnl", Double.NaN)
            val cause = trace.optString("price_policy_untrusted_cause", "WIDE_BOOK")
            // Addendum A (Codex): a wide book's mid is indicative, not a closing
            // price (buy-to-close pays the ask, sell-to-close gets the bid). The
            // executable P&L is shown FIRST as the expected fill cost so the
            // fallback can never make the position look safer than a close.
            Triple(
                "🛑 Stop Loss Near (mid basis)",
                "$label · expected fill (bid/ask) P&L ${if (pnl.isNaN()) "n/a" else rupees(pnl)} · " +
                    "mid P&L ${if (mid.isNaN()) "n/a" else rupees(mid)} (indicative) · wide book ($cause) · " +
                    "stop_basis=$STOP_BASIS_MID_FALLBACK_WIDE_BOOK · Cut position.",
                "urgent"
            )
        } else {
            Triple("🛑 Stop Loss Near", "$label · $pnlText · Cut position.", "urgent")
        }
        "SHADOW_TP" -> Triple("💰 Target Near", "$label · $pnlText · Book profit.", "urgent")
        "SHADOW_EOD" -> Triple("⏰ Exit — EOD", "$label · $pnlText · Square off before close.", "urgent")
        // Data-quality notice, not an exit signal: evaluateShadowPolicy only
        // reaches SHADOW_DEGRADED when no SL/TP/EOD rule matched, so nothing is
        // wrong with the position itself. Routed to the silent routine channel
        // so a transient quote gap cannot train the user to ignore the audible
        // position channels.
        "SHADOW_DEGRADED" -> Triple(degradedTitle, degradedBody, "routine")
        else -> null
    }
}


/** Compare owner premiums with the trusted executable mark. This only selects an alert. */
internal fun manualPaperExitAlert(mark: Double?, entry: Double?, stop: Double, target: Double, credit: Boolean): String {
    if (mark == null || !mark.isFinite() || entry == null || !entry.isFinite() ||
        !stop.isFinite() || !target.isFinite() || stop <= 0 || target <= 0 ||
        !(if (credit) target < entry && entry < stop else stop < entry && entry < target)) {
        return "SHADOW_DEGRADED"
    }
    return when {
        (if (credit) mark >= stop else mark <= stop) -> "SHADOW_MANUAL_STOP"
        (if (credit) mark <= target else mark >= target) -> "SHADOW_MANUAL_TARGET"
        else -> "HOLD"
    }
}


/** Owner alerts have independent cooldowns so a target cannot suppress a subsequent stop. */
internal val SHADOW_ALERT_CLASS_BY_ACTION = mapOf(
    "SHADOW_SL" to "exit",
    "SHADOW_TP" to "exit",
    "SHADOW_EOD" to "exit",
    "SHADOW_MANUAL_STOP" to "manual_stop",
    "SHADOW_MANUAL_TARGET" to "manual_target",
    "SHADOW_MANUAL_EXPIRY" to "manual_expiry",
    "SHADOW_MANUAL_WIDE_BOOK" to "manual_wide_book",
    "SHADOW_DEGRADED" to "degraded"
)
internal val SHADOW_EXIT_ACTIONS = setOf("SHADOW_SL", "SHADOW_TP", "SHADOW_EOD", "SHADOW_MANUAL_STOP", "SHADOW_MANUAL_TARGET")
internal fun shadowAlertClass(action: String): String = SHADOW_ALERT_CLASS_BY_ACTION[action].orEmpty()

internal fun manualPaperExpiryReminderDue(expiry: LocalDate?, tickTs: String): Boolean {
    if (expiry == null) return false
    val tick = runCatching { Instant.parse(tickTs).atZone(ZoneId.of("Asia/Kolkata")) }.getOrNull() ?: return false
    if (tick.toLocalDate() != expiry) return false
    // Warn ahead of the dated contract close. When hours are unverified the text only states the expiry date.
    val reminderMinute = SessionClock.contractCloseMinute(expiry, expiry)?.minus(15) ?: (15 * 60 + 15)
    return tick.hour * 60 + tick.minute >= reminderMinute
}
