package com.marketradar.app

import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.atomic.AtomicReference

/**
 * A bounded native streaming WAKE-UP detector. The canonical Python plan must
 * confirm any hint on a newly acquired executable REST receipt. No fill, order,
 * thesis change or lifecycle commit exists here.
 */
internal class BnfPositionStreamGate {
    data class Leg(val key: String, val side: String, val entry: Double)
    data class Plan(val id: String, val units: Int, val legs: List<Leg>, val entryFee: Double,
                    val stop: Double, val target: Double, val feeFixed: Double,
                    val feeSellPerPoint: Double, val feeBuyPerPoint: Double)
    data class Targets(val owner: String?, val keys: List<String>, val plans: List<Plan>) {
        companion object {
            fun parse(doc: JSONObject): Targets {
                val keys = doc.getJSONArray("keys")
                val ps = doc.getJSONArray("stream_plans")
                return Targets(if (doc.isNull("owner")) null else doc.getString("owner"),
                    (0 until keys.length()).map { keys.getString(it) },
                    (0 until ps.length()).mapNotNull { i ->
                        // An incomplete or unpriceable plan still has its REST fallback;
                        // it is not permitted to generate streaming hints.
                        runCatching {
                            val p = ps.getJSONObject(i); val legs = p.getJSONArray("legs")
                            Plan(p.getString("plan_id"), p.getInt("units"), (0 until legs.length()).map { j ->
                                legs.getJSONObject(j).let { l -> Leg(l.getString("instrument_key"),
                                    l.getString("side"), l.getDouble("entry_px")) }
                            }, p.getDouble("entry_fee_rupees"), p.getDouble("planned_stop_rupees"),
                                p.getDouble("planned_target_rupees"), p.getDouble("fee_fixed"),
                                p.getDouble("fee_sell_per_point"), p.getDouble("fee_buy_per_point"))
                        }.getOrNull()
                    })
            }
        }
    }
    data class Quote(val key: String, val bid: Double, val ask: Double,
                     val bidQty: Long, val askQty: Long, val providerMs: Long,
                     val receiptMs: Long, val generation: Long, val rawSha: String)
    data class Hint(val id: String, val owner: String?, val planId: String, val reason: String,
                    val netRupees: Double, val receiptMs: Long, val generation: Long,
                    val book: List<Quote>) {
        fun evidence(): JSONObject = JSONObject()
            .put("hint_id", id).put("plan_id", planId).put("reason", reason)
            .put("indicative_net_rupees", netRupees).put("receipt_ms", receiptMs)
            .put("generation", generation).put("basis", "STREAM_HINT_NOT_EXECUTABLE_FILL")
            .put("book", org.json.JSONArray().also { rows -> book.forEach { q ->
                rows.put(JSONObject().put("instrument_key", q.key).put("bid", q.bid).put("ask", q.ask)
                    .put("bid_qty", q.bidQty).put("ask_qty", q.askQty)
                    .put("provider_ms", q.providerMs).put("receipt_ms", q.receiptMs)
                    .put("raw_sha256", q.rawSha))
            } })
    }

    companion object {
        const val MAX_KEYS = 32
        const val MAX_AGE_MS = 5_000L  // engineering trial, NOT the REST execution freshness policy
        const val MAX_SKEW_MS = 2_000L
        const val MAX_FUTURE_MS = 1_000L
        const val MIN_HINT_GAP_MS = 5_000L
    }
    private var targets = Targets(null, emptyList(), emptyList())
    private var generation = -1L
    private val quotes = mutableMapOf<String, Quote>()
    private val lastHintMs = mutableMapOf<String, Long>()
    private val lastProviderMs = mutableMapOf<String, Long>()

    @Synchronized fun updateTargets(next: Targets) {
        val validKeys = next.keys.distinct().filter { it.startsWith("NSE_FO|") }.take(MAX_KEYS)
        val validSet = validKeys.toSet()
        val validPlans = next.plans.filter { p ->
            p.units > 0 && p.legs.isNotEmpty() && p.legs.size <= MAX_KEYS &&
              p.legs.map { it.key }.distinct().size == p.legs.size &&
              p.legs.all { it.key in validSet && it.side in setOf("LONG", "SHORT") && it.entry.isFinite() && it.entry > 0 } &&
              listOf(p.entryFee,p.stop,p.target,p.feeFixed,p.feeSellPerPoint,p.feeBuyPerPoint).all { it.isFinite() } &&
              p.entryFee >= 0 && p.feeFixed >= 0 && p.feeSellPerPoint >= 0 && p.feeBuyPerPoint >= 0 &&
              p.stop < p.target
        }
        val clean = Targets(next.owner, validKeys, validPlans)
        if (clean == targets) return
        targets = clean
        quotes.clear(); lastHintMs.clear(); lastProviderMs.clear()
    }
    @Synchronized fun resetConnection(gen: Long) {
        generation = gen
        quotes.clear(); lastHintMs.clear(); lastProviderMs.clear()
    }
    @Synchronized fun acceptFrame(gen: Long, received: Long, rows: List<Quote>): List<Hint> {
        if (gen != generation || targets.plans.isEmpty()) return emptyList()
        val selected = targets.keys.toSet()
        var updated = false
        for (q in rows) {
            if (q.key !in selected || q.generation != gen) continue
            val previous = lastProviderMs[q.key]
            // Out-of-order ticks cannot overwrite a newer book, even if later received.
            if (previous != null && q.providerMs < previous) continue
            val valid = q.providerMs > 0 && q.receiptMs == received &&
                received - q.providerMs in -MAX_FUTURE_MS..MAX_AGE_MS &&
                q.bid.isFinite() && q.ask.isFinite() && q.bid > 0 && q.ask >= q.bid &&
                q.bidQty >= 0 && q.askQty >= 0
            if (!valid) {
                quotes.remove(q.key)
                if (q.providerMs > 0 && received - q.providerMs in -MAX_FUTURE_MS..MAX_AGE_MS)
                    lastProviderMs[q.key] = q.providerMs
                continue
            }
            lastProviderMs[q.key] = q.providerMs
            quotes[q.key] = q
            updated = true
        }
        if (!updated) return emptyList()
        return targets.plans.mapNotNull { p ->
            val last = lastHintMs[p.id]
            if (last != null && received - last < MIN_HINT_GAP_MS) return@mapNotNull null
            val book = p.legs.map { quotes[it.key] ?: return@mapNotNull null }
            if (book.any { received - it.receiptMs !in 0L..MAX_AGE_MS ||
                        received - it.providerMs !in -MAX_FUTURE_MS..MAX_AGE_MS }) return@mapNotNull null
            val times = book.map { it.providerMs }
            if (times.maxOrNull()!! - times.minOrNull()!! > MAX_SKEW_MS) return@mapNotNull null
            var sell = 0.0; var buy = 0.0; var cash = 0.0
            var thin = false
            for ((i, leg) in p.legs.withIndex()) {
                val q = book[i]
                if (leg.side == "LONG") {
                    if (q.bidQty < p.units) thin = true
                    sell += q.bid; cash += q.bid - leg.entry
                } else {
                    if (q.askQty < p.units) thin = true
                    buy += q.ask; cash += leg.entry - q.ask
                }
            }
            val net = cash * p.units - p.entryFee - (p.feeFixed + p.feeSellPerPoint * sell + p.feeBuyPerPoint * buy)
            if (!net.isFinite()) return@mapNotNull null
            // A 1-paise tolerance only wakes REST at numerical equality. It never adjusts the plan's barriers.
            val reason = if (thin) "THIN_BOOK_HINT" else if (net <= p.stop + .01) "STOP_HINT" else if (net >= p.target - .01) "TARGET_HINT" else return@mapNotNull null
            lastHintMs[p.id] = received
            Hint(UUID.randomUUID().toString(), targets.owner, p.id, reason, net, received, gen, book)
        }
    }
}

/** One process-local lifecycle signal, registered/unregistered by the foreground service. */
internal object BnfPositionWatchSignals {
    private val listener = AtomicReference<(() -> Unit)?>(null)
    fun install(callback: () -> Unit) { listener.set(callback) }
    fun remove(callback: () -> Unit) { listener.compareAndSet(callback, null) }
    fun changed() { listener.get()?.let { runCatching { it() } } }
}
