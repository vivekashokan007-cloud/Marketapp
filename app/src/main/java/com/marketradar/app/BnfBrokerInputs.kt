package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * Pure-JVM adapters that turn broker/app state into the evidence the BNF Paper authority consumes:
 *  - hedged-structure margin  : Upstox POST /v2/charges/margin with ALL legs of the candidate (BUY + SELL together, so the
 *                               broker applies its own hedge benefit), explicit product and exact quantity;
 *  - available funds          : Upstox GET /v2/user/get-funds-and-margin?segment=SEC, equity.available_margin;
 *  - existing Paper exposure  : the app's own open_trades (manual Paper) worst-case, summed.
 *
 * No Android dependency, so the request shapes and parsers are unit-tested on the JVM with a fake transport.
 *
 * UNVERIFIED AGAINST THE LIVE BROKER (no credential or network path in the authoring sandbox): the exact semantics of
 * `final_margin` vs `required_margin` for a hedged basket, the product code, and the funds field. Each parser refuses a
 * missing/non-finite figure, and every figure is stamped with its source and as-of so Python can refuse a stale one.
 */
object BnfBrokerInputs {
    const val BASE = "https://api.upstox.com"
    const val MARGIN_PRODUCT = "D"          // NRML: a Paper position may be held past the day, so margin is sized for carry
    const val MARGIN_SOURCE = "UPSTOX_POST_/v2/charges/margin_MULTI_LEG"
    const val FUNDS_SOURCE = "UPSTOX_GET_/v2/user/get-funds-and-margin_SEC"

    fun interface Http { fun call(method: String, url: String, body: String?): Pair<Int, String?> }

    fun marginRequest(target: JSONObject): JSONObject {
        val qty = target.getInt("quantity")
        val legs = target.getJSONArray("legs")
        val instruments = JSONArray()
        for (i in 0 until legs.length()) {
            val leg = legs.getJSONObject(i)
            instruments.put(JSONObject().put("instrument_key", leg.getString("instrument_key")).put("quantity", qty)
                .put("product", MARGIN_PRODUCT)
                .put("transaction_type", if (leg.getString("side") == "SHORT") "SELL" else "BUY"))
        }
        return JSONObject().put("instruments", instruments)
    }

    private fun finiteNonNegative(v: Any?): Double? =
        (v as? Number)?.toDouble()?.takeIf { it.isFinite() && it >= 0.0 }

    /** The margin figure for the whole basket: `final_margin` (after the broker's hedge benefit) when present, otherwise
     *  `required_margin`. Null when neither is a finite non-negative number. */
    fun parseMargin(body: String): Double? = try {
        val data = JSONObject(body).takeIf { it.optString("status") == "success" }?.optJSONObject("data")
        data?.let { finiteNonNegative(it.opt("final_margin")) ?: finiteNonNegative(it.opt("required_margin")) }
    } catch (e: Exception) { null }

    fun fetchMargin(target: JSONObject, http: Http, nowMs: Long): JSONObject? {
        if (!target.has("quantity") || target.getJSONArray("legs").length() < 2) return null    // only hedged baskets
        val (code, body) = try { http.call("POST", "$BASE/v2/charges/margin", marginRequest(target).toString()) }
        catch (e: Exception) { return null }
        if (code != 200 || body == null) return null
        val figure = parseMargin(body) ?: return null
        // The basket figure is margin for the SHORT leg(s) net of hedge; the long leg's premium is a separate debit
        // that the authority adds (includes_debit=false), which can only over-state capital, never under-state it.
        return JSONObject().put("required_margin_rupees", figure).put("includes_debit", false)
            .put("as_of_ms", nowMs).put("source", MARGIN_SOURCE)
    }

    fun parseAvailableFunds(body: String): Double? = try {
        val data = JSONObject(body).takeIf { it.optString("status") == "success" }?.optJSONObject("data")
        data?.optJSONObject("equity")?.let { finiteNonNegative(it.opt("available_margin")) }
    } catch (e: Exception) { null }

    fun fetchFunds(http: Http, nowMs: Long): JSONObject? {
        val (code, body) = try { http.call("GET", "$BASE/v2/user/get-funds-and-margin?segment=SEC", null) }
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
