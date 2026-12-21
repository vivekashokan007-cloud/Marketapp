package com.marketradar.app

import org.json.JSONObject
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneId

/** Optional dated Upstox daily-candle cross-check; no admission or polling control. */
object BnfHistoricalReference {
    private val ist = ZoneId.of("Asia/Kolkata")
    const val SOURCE = "UPSTOX_V3_HISTORICAL_DAILY"

    /** Refuse an unknown calendar year or unknown special session, rather than guessing a weekday. */
    fun previousSession(session: String): String? {
        val day = try { LocalDate.parse(session) } catch (_: Exception) { return null }
        if (!ResearchCalendar.covered(day)) return null
        var candidate = day
        repeat(14) {
            candidate = candidate.minusDays(1)
            if (!ResearchCalendar.covered(candidate) || candidate.toString() in ResearchCalendar.PENDING_SPECIAL_SESSIONS)
                return null
            if (ResearchCalendar.specialSession(candidate) != null || ResearchCalendar.isSession(candidate) == true)
                return candidate.toString()
        }
        return null
    }

    fun parse(body: JSONObject, session: String, receivedMs: Long): JSONObject? {
        if (body.optString("status") != "success" || receivedMs <= 0) return null
        val previous = previousSession(session) ?: return null
        val rows = body.optJSONObject("data")?.optJSONArray("candles") ?: return null
        var found: JSONObject? = null
        for (i in 0 until rows.length()) {
            val row = rows.optJSONArray(i) ?: return null
            if (row.length() !in 5..7) return null
            val raw = row.optString(0, "")
            val timestamp = try { OffsetDateTime.parse(raw).atZoneSameInstant(ist) } catch (_: Exception) { return null }
            // A daily candle starts at midnight IST; never substitute an intraday 15:29 bar.
            if (timestamp.toLocalDate().toString() != previous) continue
            if (timestamp.toLocalTime().toString() != "00:00") return null
            val prices = (1..4).map { n -> (row.opt(n) as? Number)?.toDouble()?.takeIf { it.isFinite() && it > 0 } }
            if (prices.any { it == null }) return null
            val open = prices[0]!!; val high = prices[1]!!; val low = prices[2]!!
            val close = (row.opt(4) as? Number)?.toDouble()?.takeIf { it.isFinite() && it > 0 } ?: return null
            if (high < maxOf(open, close) || low > minOf(open, close) || high < low) return null
            if (found != null) return null // duplicate dated candles are ambiguous
            found = JSONObject().put("source", SOURCE).put("session_date", session)
                .put("previous_session", previous).put("candle_timestamp", raw)
                .put("close", close).put("received_ms", receivedMs).put("candle", row)
        }
        return found
    }

    fun usable(reference: JSONObject?, session: String, decisionMs: Long): Boolean {
        if (reference == null || reference.optString("source") != SOURCE || reference.optString("session_date") != session)
            return false
        val previous = previousSession(session) ?: return false
        if (reference.optString("previous_session") != previous) return false
        val candle = try { OffsetDateTime.parse(reference.optString("candle_timestamp")).atZoneSameInstant(ist) }
            catch (_: Exception) { return false }
        if (candle.toLocalDate().toString() != previous || candle.toLocalTime().toString() != "00:00") return false
        val received = reference.optLong("received_ms", 0L)
        val started = reference.optLong("request_started_ms", 0L)
        if (reference.has("request_started_ms") && (started <= 0 || started > received)) return false
        val receivedDay = try { java.time.Instant.ofEpochMilli(received).atZone(ist).toLocalDate().toString() }
            catch (_: Exception) { return false }
        val close = (reference.opt("close") as? Number)?.toDouble()
        val row = reference.optJSONArray("candle") ?: return false
        val rowClose = (row.opt(4) as? Number)?.toDouble()
        return received > 0 && received <= decisionMs && receivedDay == session && close != null && close.isFinite() &&
            close > 0 && row.optString(0) == reference.optString("candle_timestamp") && rowClose == close
    }
}
