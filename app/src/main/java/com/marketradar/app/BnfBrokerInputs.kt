package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest

/**
 * Pure-JVM adapters that turn broker/app state into the evidence the BNF Paper authority consumes:
 *  - hedged-structure margin  : Upstox POST /v2/charges/margin with ALL legs of the candidate (BUY + SELL together, so the
 *                               broker applies its own hedge benefit), explicit product and exact quantity;
 *  - available funds          : Upstox GET /v2/user/get-funds-and-margin (no segment parameter: since 19 Jul 2025 the
 *                               `equity` object carries the combined funds), data.equity.available_margin;
 *  - existing Paper exposure  : the app's own open_trades (manual Paper) worst-case, summed.
 *
 * No Android dependency, so the request shapes and parsers are unit-tested on the JVM with a fake transport.
 *
 * VERIFIED AGAINST THE OFFICIAL DOCS (upstox.com/developer, read 2026-12-07): funds = GET /v2/user/get-funds-and-margin ->
 * data.equity.available_margin (combined funds since 19 Jul 2025); margin = POST /v2/charges/margin, body
 * {instruments:[{instrument_key, quantity (multiple of lot), transaction_type BUY|SELL, product I|D|CO|MTF}]}, max 20
 * instruments, response data.required_margin and data.final_margin (+ per-instrument data.margins[]).
 * NOT VERIFIED AGAINST A LIVE RESPONSE (no credential in the authoring sandbox): how `final_margin` reflects a hedged
 * BUY+SELL basket for a Bank Nifty spread. Each parser refuses a missing/non-finite figure, and every figure is stamped
 * with its source and as-of so Python can refuse a stale one.
 */
object BnfBrokerInputs {
    const val BASE = "https://api.upstox.com"
    const val MARGIN_PRODUCT = "D"          // NRML: a Paper position may be held past the day, so margin is sized for carry
    const val MARGIN_SOURCE = "UPSTOX_POST_/v2/charges/margin_MULTI_LEG"
    const val FUNDS_SOURCE = "UPSTOX_GET_/v2/user/get-funds-and-margin"

    fun interface Http { fun call(method: String, url: String, body: String?): Pair<Int, String?> }

    fun marginRequest(target: JSONObject): JSONObject {
        val qty = target.getInt("quantity").also { require(it > 0) }
        val legs = target.getJSONArray("legs")
        val instruments = JSONArray()
        require(legs.length() in 1..20)
        val seen = mutableSetOf<String>()
        for (i in 0 until legs.length()) {
            val leg = legs.getJSONObject(i)
            val key = leg.getString("instrument_key")
            val side = leg.getString("side")
            require(key.matches(Regex("NSE_FO\\|[1-9][0-9]*")) && seen.add(key) && side in setOf("LONG", "SHORT"))
            instruments.put(JSONObject().put("instrument_key", key).put("quantity", qty)
                .put("product", MARGIN_PRODUCT)
                .put("transaction_type", if (side == "SHORT") "SELL" else "BUY"))
        }
        return JSONObject().put("instruments", instruments)
    }

    private fun finiteNonNegative(v: Any?): Double? =
        (v as? Number)?.toDouble()?.takeIf { it.isFinite() && it >= 0.0 }

    data class IndexDayContext(val previousClose: Double?, val high: Double?, val low: Double?)

    /** Full-market quote ohlc contains today's prices. Upstox defines net_change against yesterday's close. */
    fun indexDayContext(quote: JSONObject): IndexDayContext {
        val ltp = finiteNonNegative(quote.opt("last_price"))?.takeIf { it > 0 }
        val change = (quote.opt("net_change") as? Number)?.toDouble()?.takeIf { it.isFinite() }
        val previous = if (ltp != null && change != null) (ltp - change).takeIf { it.isFinite() && it > 0 } else null
        val ohlc = quote.optJSONObject("ohlc")
        val high = finiteNonNegative(ohlc?.opt("high"))?.takeIf { it > 0 }
        val low = finiteNonNegative(ohlc?.opt("low"))?.takeIf { it > 0 }
        val validRange = high != null && low != null && high >= low
        return IndexDayContext(previous, high.takeIf { validRange }, low.takeIf { validRange })
    }

    /** Preserve both broker totals. Initial execution margin and post-benefit margin are not interchangeable.
     * Until the exact live debit basis is verified, reserve the larger reported total plus net debit.
     * A lone reported total is flagged incomplete, not proof of peak execution cost. */
    private fun marginData(body: String): JSONObject? = try {
        JSONObject(body).takeIf { it.optString("status") == "success" }?.optJSONObject("data")
    } catch (_: Exception) { null }

    fun parseMargin(body: String): Double? = marginData(body)?.let { data ->
        val figures = listOfNotNull(finiteNonNegative(data.opt("required_margin")), finiteNonNegative(data.opt("final_margin")))
        figures.maxOrNull()
    }

    private fun sha256(text: String): String = MessageDigest.getInstance("SHA-256")
        .digest(text.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    fun fetchMargin(target: JSONObject, http: Http, nowMs: Long, completedMs: () -> Long = { nowMs }): JSONObject? {
        val request = try {
            if (!target.has("quantity") || target.getJSONArray("legs").length() < 2) return null
            marginRequest(target).toString()
        } catch (_: Exception) { return null }
        val (code, body) = try { http.call("POST", "$BASE/v2/charges/margin", request) }
        catch (_: Exception) { return null }
        val completed = completedMs()
        if (code != 200 || body == null || body.length > MAX_BODY_BYTES || completed < nowMs) return null
        val data = marginData(body) ?: return null
        val required = finiteNonNegative(data.opt("required_margin"))
        val postBenefit = finiteNonNegative(data.opt("final_margin"))
        val figure = listOfNotNull(required, postBenefit).maxOrNull() ?: return null
        // Keep documented per-leg numbers in response order without assuming the response order
        // proves the exact leg identity. No full account/body/authorization data in evidence.
        val reported = JSONArray()
        val margins = data.optJSONArray("margins")
        if (margins != null && margins.length() <= 20) for (i in 0 until margins.length()) {
            val item = margins.optJSONObject(i) ?: continue
            val component = JSONObject().put("response_index", i)
            for (name in listOf("net_buy_premium", "span_margin", "exposure_margin", "required_margin", "final_margin")) {
                finiteNonNegative(item.opt(name))?.let { component.put(name, it) }
            }
            reported.put(component)
        }
        return JSONObject().put("required_margin_rupees", figure).put("includes_debit", false)
            .put("as_of_ms", completed).put("source", MARGIN_SOURCE)
            .put("basis", "DEBIT_BASIS_UNVERIFIED_CONSERVATIVE")
            .put("component_status", if (required != null && postBenefit != null) "BOTH_TOTALS_REPORTED" else "INCOMPLETE_TOTALS")
            .put("initial_required_margin", required ?: JSONObject.NULL).put("post_benefit_final_margin", postBenefit ?: JSONObject.NULL)
            .put("request_started_ms", nowMs).put("response_received_ms", completed)
            .put("request", JSONObject(request)).put("request_utf8_sha256", sha256(request))
            .put("response_utf8_sha256", sha256(body)).put("reported_components", reported)
    }

    /** V3 quote request for the EXACT keys (same URL the on-device captures use). */
    fun quoteUrl(keys: List<String>): String =
        "$BASE/v3/market-quote/quotes?instrument_key=" + keys.filter { it.isNotBlank() }.distinct().joinToString(",") {
            java.net.URLEncoder.encode(it, "UTF-8")
        }

    /** One bounded fetch of fresh executable quotes. Returns (url, startedMs, completedMs, body) or null; never a guess. */
    fun fetchQuotes(keys: List<String>, http: Http, nowMs: () -> Long): QuoteCapture? {
        val exact = keys.filter { it.isNotBlank() }.distinct().take(MAX_QUOTE_KEYS)
        if (exact.isEmpty()) return null
        val url = quoteUrl(exact)
        val started = nowMs()
        val (code, body) = try { http.call("GET", url, null) } catch (e: Exception) { return null }
        val done = nowMs()
        if (code != 200 || body.isNullOrBlank() || body.length > MAX_BODY_BYTES) return null
        return QuoteCapture(url, started, done, body)
    }

    data class QuoteCapture(val url: String, val startedMs: Long, val completedMs: Long, val body: String)
    const val MAX_QUOTE_KEYS = 50
    const val MAX_BODY_BYTES = 512 * 1024

    fun parseAvailableFunds(body: String): Double? = try {
        val data = JSONObject(body).takeIf { it.optString("status") == "success" }?.optJSONObject("data")
        data?.optJSONObject("equity")?.let { finiteNonNegative(it.opt("available_margin")) }
    } catch (e: Exception) { null }

    fun fetchFunds(http: Http, nowMs: Long): JSONObject? {
        val (code, body) = try { http.call("GET", "$BASE/v2/user/get-funds-and-margin", null) }
        catch (e: Exception) { return null }
        if (code != 200 || body == null) return null
        val avail = parseAvailableFunds(body) ?: return null
        return JSONObject().put("available_rupees", avail).put("as_of_ms", nowMs).put("source", FUNDS_SOURCE)
    }

    /** Worst-case rupee exposure of the app's open manual Paper trades (sum of |max_loss|). Null when the list cannot be
     *  read or ANY trade lacks a finite max loss: an unknown exposure must never be treated as zero. */
    fun openPaperRisk(openTradesJson: String?): Double? {
        if (openTradesJson.isNullOrBlank()) return 0.0
        return try {
            val arr = JSONArray(openTradesJson)
            var sum = 0.0
            for (i in 0 until arr.length()) {
                val t = arr.getJSONObject(i)
                val v = (t.opt("max_loss") as? Number) ?: (t.opt("maxLoss") as? Number) ?: return null
                val d = v.toDouble()
                if (!d.isFinite()) return null
                sum += Math.abs(d)
            }
            sum
        } catch (e: Exception) { null }
    }
}
