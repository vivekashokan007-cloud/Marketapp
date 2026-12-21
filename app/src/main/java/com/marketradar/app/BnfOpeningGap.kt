package com.marketradar.app

import org.json.JSONObject
import java.text.ParsePosition
import java.text.SimpleDateFormat
import java.util.Locale
import java.util.TimeZone

/** Broker-derived opening gap. A missing or non-causal input is never labelled FLAT. */
object BnfOpeningGap {
    private const val INSTRUMENT = "NSE_INDEX|Nifty Bank"
    private const val MAX_AGE_MS = 90_000L

    private fun parseQuoteFeedTime(value: Any?): Long? {
        if (value == null || value == JSONObject.NULL) return null
        if (value is Number) {
            val number = value.toDouble()
            return if (number.isFinite() && number > 0 && number == value.toLong().toDouble()) value.toLong() else null
        }
        val text = (value as? String)?.trim() ?: return null
        text.toLongOrNull()?.let { return it.takeIf { n -> n > 0 } }
        for (pattern in listOf("yyyy-MM-dd'T'HH:mm:ss.SSSXXX", "yyyy-MM-dd'T'HH:mm:ssXXX", "yyyy-MM-dd'T'HH:mm:ss.SSSZ")) {
            val parser = SimpleDateFormat(pattern, Locale.US).apply { isLenient = false }
            val pos = ParsePosition(0)
            val parsed = parser.parse(text, pos)
            if (parsed != null && pos.index == text.length && parsed.time > 0) return parsed.time
        }
        return null
    }

    // Keep the raw fields and their receipt clock with this poll for later refreshes.
    fun observation(quote: JSONObject?, receiptMs: Long): JSONObject {
        val out = JSONObject().put("receipt_ms", receiptMs)
        if (quote == null) return out
        for (key in listOf("instrument_token", "timestamp", "last_price", "net_change")) {
            val value = quote.opt(key)
            if (value != null && value != JSONObject.NULL) out.put(key, value)
        }
        quote.optJSONObject("ohlc")?.opt("open")?.let { out.put("open", it) }
        return out
    }

    fun derive(obs: JSONObject?, session: String, decisionMs: Long, history: JSONObject? = null): JSONObject {
        fun missing(reason: String) = JSONObject().put("status", "UNAVAILABLE")
            .put("type", "UNKNOWN").put("reason", reason)
        if (obs == null) return missing("QUOTE_MISSING")
        if (obs.optString("instrument_token") != INSTRUMENT) return missing("INSTRUMENT_MISMATCH")
        val receipt = obs.optLong("receipt_ms", 0L)
        val feed = parseQuoteFeedTime(obs.opt("timestamp"))
            ?: return missing("FEED_TIMESTAMP_INVALID")
        if (receipt <= 0 || decisionMs < receipt || decisionMs - receipt > MAX_AGE_MS ||
            feed > decisionMs || decisionMs - feed > MAX_AGE_MS) return missing("QUOTE_NOT_CAUSAL_OR_FRESH")
        val date = SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }
        if (date.format(java.util.Date(receipt)) != session || date.format(java.util.Date(feed)) != session ||
            date.format(java.util.Date(decisionMs)) != session)
            return missing("SESSION_MISMATCH")
        val clock = java.util.Calendar.getInstance(TimeZone.getTimeZone("Asia/Kolkata")).apply { timeInMillis = feed }
        if (clock.get(java.util.Calendar.HOUR_OF_DAY) * 60 + clock.get(java.util.Calendar.MINUTE) < 9 * 60 + 15)
            return missing("BEFORE_MARKET_OPEN")
        fun number(key: String) = (obs.opt(key) as? Number)?.toDouble()?.takeIf { it.isFinite() }
        val opening = number("open")?.takeIf { it > 0 } ?: return missing("OPEN_MISSING")
        val last = number("last_price")?.takeIf { it > 0 } ?: return missing("LAST_PRICE_MISSING")
        val change = number("net_change") ?: return missing("NET_CHANGE_MISSING")
        val previous = (last - change).takeIf { it.isFinite() && it > 0 } ?: return missing("REFERENCE_INVALID")
        val historyUsable = BnfHistoricalReference.usable(history, session, decisionMs)
        val historyClose = if (historyUsable) history!!.getDouble("close") else null
        // A two-paise tolerance covers decimal representation/rounding, not a trading threshold.
        if (historyClose != null && kotlin.math.abs(previous - historyClose) > 0.02)
            return missing("PREVIOUS_CLOSE_DISAGREEMENT").put("quote_prev_close", previous)
                .put("historical_close", historyClose).put("historical_reference", history)
        val points = opening - previous
        val pct = 100.0 * points / previous
        if (!points.isFinite() || !pct.isFinite()) return missing("GAP_INVALID")
        return JSONObject().put("status", "AVAILABLE")
            .put("type", if (pct > 0.3) "GAP_UP" else if (pct < -0.3) "GAP_DOWN" else "FLAT")
            .put("points", points).put("pct", pct).put("sigma", pct / 0.5)
            .put("open", opening).put("prevClose", previous)
            .put("source", "UPSTOX_V2_LAST_MINUS_NET_CHANGE")
            .put("reference_qualification", "BROKER_DERIVED_NOT_INDEPENDENTLY_VERIFIED")
            .put("historical_comparison", if (historyClose == null) "UNAVAILABLE" else "MATCH")
            .put("historical_reference", history?.takeIf { historyUsable } ?: JSONObject.NULL)
            .put("session_date", session).put("feed_ms", feed).put("receipt_ms", receipt).put("decision_ms", decisionMs)
    }

}
