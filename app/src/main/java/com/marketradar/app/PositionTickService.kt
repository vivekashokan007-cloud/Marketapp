package com.marketradar.app

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import com.marketradar.app.util.LogBuffer
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import kotlin.math.max
import kotlin.math.min
import kotlin.random.Random

class PositionTickService : Service() {
    private lateinit var prefs: SharedPreferences
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var loopJob: Job? = null
    private val paperCloseJobs = ConcurrentHashMap<String, Job>()
    private var foregroundReady = false
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(10, TimeUnit.SECONDS)
        .build()

    override fun onCreate() {
        super.onCreate()
        prefs = getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        // B1.1: service start is an upload trigger. The drain runs on its own
        // thread and needs neither this service nor an open trade.
        PositionTickUploadRunner.request(applicationContext, PositionTickDrainTrigger.SERVICE_START)
        if (foregroundStartBackoffRemainingMs() > 0L) {
            val remainingMs = foregroundStartBackoffRemainingMs()
            Log.w(TAG, "POSITION_TICK_START_BACKOFF_ACTIVE: remainingMs=$remainingMs")
            LogBuffer.add('W', TAG, "POSITION_TICK_START_BACKOFF_ACTIVE: remainingMs=$remainingMs")
            stopSelf()
            return
        }
        try {
            startTickForeground(NOTIFICATION_ID, buildNotification())
            foregroundReady = true
            clearForegroundStartBackoff()
        } catch (t: Throwable) {
            Log.e(TAG, "POSITION_TICK_FOREGROUND_BLOCKED: ${t.javaClass.simpleName}: ${t.message}")
            LogBuffer.add('E', TAG, "POSITION_TICK_FOREGROUND_BLOCKED: ${t.javaClass.simpleName}: ${t.message}")
            recordForegroundStartBlocked(t)
            stopSelf()
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // A user's fresh Paper close quote remains available during a cloud outage.
        // Only background monitoring needs the shared device lease.
        if (!CloudRecovery.canMonitor() && intent?.action != ACTION_CAPTURE_PAPER_CLOSE_QUOTE) { stopSelf(); return START_NOT_STICKY }
        if (!foregroundReady) return START_NOT_STICKY
        if (intent?.action == ACTION_CAPTURE_PAPER_CLOSE_QUOTE) {
            val requestId = intent.getStringExtra(EXTRA_PAPER_CLOSE_REQUEST_ID)?.trim().orEmpty()
            val tradeId = intent.getStringExtra(EXTRA_PAPER_CLOSE_TRADE_ID)?.trim().orEmpty()
            if (requestId.isNotEmpty() && tradeId.isNotEmpty() && !paperCloseJobs.containsKey(requestId)) {
                paperCloseJobs[requestId] = serviceScope.launch {
                    try {
                        capturePaperCloseQuote(requestId, tradeId)
                    } finally {
                        paperCloseJobs.remove(requestId)
                        if (loopJob?.isActive != true) stopSelf()
                    }
                }
            } else if (requestId.isBlank() || tradeId.isBlank()) {
                Log.w(TAG, "PAPER_CLOSE_QUOTE_REJECTED: REQUEST_MISMATCH")
            }
        }
        if (intent?.action == ACTION_EV_ACCEPT) {
            val requestId = intent.getStringExtra(EXTRA_EV_REQUEST_ID)?.trim().orEmpty()
            val sessionDate = intent.getStringExtra(EXTRA_EV_SESSION_DATE)?.trim().orEmpty()
            val decisionId = intent.getStringExtra(EXTRA_EV_DECISION_ID)?.trim().orEmpty()
            if (requestId.isNotEmpty() && sessionDate.isNotEmpty() && !paperCloseJobs.containsKey(requestId)) {
                paperCloseJobs[requestId] = serviceScope.launch {
                    try {
                        captureEvAcceptance(requestId, sessionDate, decisionId)
                    } finally {
                        paperCloseJobs.remove(requestId)
                        if (loopJob?.isActive != true) stopSelf()
                    }
                }
            }
            return START_STICKY
        }
        if (intent?.action != ACTION_CAPTURE_PAPER_CLOSE_QUOTE && loopJob?.isActive != true) {
            loopJob = serviceScope.launch { runLoop() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        PositionTickUploadRunner.request(applicationContext, PositionTickDrainTrigger.SERVICE_DESTROY)
        serviceScope.cancel()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startTickForeground(id: Int, notification: android.app.Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(id, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(id, notification)
        }
    }

    private fun foregroundStartBackoffRemainingMs(nowMs: Long = System.currentTimeMillis()): Long {
        val untilMs = prefs.getLong(PREF_FGS_BLOCKED_UNTIL_MS, 0L)
        return (untilMs - nowMs).coerceAtLeast(0L)
    }

    private fun clearForegroundStartBackoff() {
        if (!prefs.contains(PREF_FGS_BLOCKED_UNTIL_MS) && !prefs.contains(PREF_FGS_BLOCKED_COUNT)) return
        prefs.edit()
            .remove(PREF_FGS_BLOCKED_UNTIL_MS)
            .remove(PREF_FGS_BLOCKED_COUNT)
            .commit()
        LogBuffer.add('I', TAG, "POSITION_TICK_BACKOFF_CLEARED")
    }

    private fun recordForegroundStartBlocked(t: Throwable) {
        val now = System.currentTimeMillis()
        val previousCount = prefs.getInt(PREF_FGS_BLOCKED_COUNT, 0)
        val count = (previousCount + 1).coerceAtMost(6)
        val backoffMs = (FGS_BLOCKED_BASE_BACKOFF_MS * count).coerceAtMost(FGS_BLOCKED_MAX_BACKOFF_MS)
        prefs.edit()
            .putInt(PREF_FGS_BLOCKED_COUNT, count)
            .putLong(PREF_FGS_BLOCKED_UNTIL_MS, now + backoffMs)
            .commit()
        Log.w(TAG, "POSITION_TICK_FOREGROUND_BACKOFF: count=$count backoffMs=$backoffMs error=${t.javaClass.simpleName}")
        LogBuffer.add('W', TAG, "POSITION_TICK_FOREGROUND_BACKOFF: count=$count backoffMs=$backoffMs error=${t.javaClass.simpleName}")
    }

    private suspend fun runLoop() {
        while (serviceScope.coroutineContext.isActive) {
            if (!CloudRecovery.canMonitor()) { stopSelf(); return }
            // Position checks outrank maintenance: a running checkpoint/cleanup parks for the tick.
            val shouldContinue = MaintenancePriority.run("position_tick") { captureOnce() }
            if (!shouldContinue) {
                if (paperCloseJobs.isEmpty()) {
                    stopSelf()
                    return
                }
                delay(500L)
                continue
            }
            val jitterMs = Random.nextLong(-JITTER_MS, JITTER_MS + 1)
            delay(max(15_000L, TICK_MS + jitterMs))
        }
    }

    private fun captureOnce(): Boolean {
        if (!isMarketSessionActive()) {
            // B1.1: upload is independent of capture; no quotes are fetched here.
            PositionTickUploadRunner.request(applicationContext, PositionTickDrainTrigger.SESSION_CLOSED)
            return false
        }

        // D7: prune before the zero-trade early return — the moment every position
        // closes is exactly when the leftover per-trade keys need clearing. Skipped
        // when open_trades could not be parsed, so a transient read failure cannot
        // wipe the cooldown anchors of positions that are still live.
        val parsedOpenTrades = parseOpenTradesFromPrefs()
        if (parsedOpenTrades != null) pruneShadowNotifyState(parsedOpenTrades)

        val openTrades = parsedOpenTrades ?: JSONArray()
        if (openTrades.length() == 0) {
            PositionTickUploadRunner.request(applicationContext, PositionTickDrainTrigger.NO_OPEN_TRADES)
            return false
        }

        val requestStartedTs = isoUtcNow()
        val sessionDate = istSessionDate()
        val trades = (0 until openTrades.length()).mapNotNull { openTrades.optJSONObject(it) }
        val allKeys = trades
            .flatMap { extractLegs(it).mapNotNull { leg -> leg.instrumentKey?.takeIf { key -> key.isNotBlank() } } }
            .distinct()

        val quoteFetch = fetchQuotesWithFallback(allKeys)
        // Valuation instant is AFTER the quote response. Quotes that arrive a few
        // hundred ms after request_started but before valuation_ts are valid when fresh.
        val valuationTs = isoUtcNow()
        // B3 item 3 (Paper only): one capped re-fetch of only the invalid legs of
        // Paper marks. Real trades always value from the original response.
        val refresh = maybeRefreshPaperInvalidLegs(trades, quoteFetch, valuationTs)
        val rows = JSONArray()
        trades.forEach { trade ->
            val isPaperTrade = trade.optBoolean("paper", false)
            val tradeIdForRefresh = trade.optStringAny("id").trim()
            val refreshed = isPaperTrade && refresh != null &&
                refresh.plan.requestedByTrade.containsKey(tradeIdForRefresh)
            val row = if (refreshed) {
                buildTickRow(
                    trade, sessionDate, requestStartedTs, refresh!!.valuationTs,
                    refresh.fetchForTrade(extractLegs(trade).mapNotNull { it.instrumentKey?.takeIf { k -> k.isNotBlank() } })
                )
            } else {
                buildTickRow(trade, sessionDate, requestStartedTs, valuationTs, quoteFetch)
            } ?: return@forEach
            if (refreshed) {
                row.optJSONObject("policy_trace_json")?.put("quote_refresh", refresh!!.traceFor(tradeIdForRefresh))
            }
            // Implied-EV v1.2 (Codex R2, Paper only): an experiment trade is governed by its frozen policy, never by
            // the legacy TP/SL/EOD path. Rule B is the published action; legacy actions become informational
            // diagnostics and raise no notification. An unknown experiment policy fails closed.
            val policyClass = if (isPaperTrade) RuleBExitPolicy.policyClass(trade) else RuleBExitPolicy.PolicyClass.LEGACY
            when (policyClass) {
                RuleBExitPolicy.PolicyClass.LEGACY -> {
                    maybeNotifyShadowExit(row, trade)
                    if (row.optJSONObject("policy_trace_json")?.optBoolean("manual_expiry_reminder_due") == true) {
                        maybeNotifyShadowExit(row, trade, "SHADOW_MANUAL_EXPIRY")
                    }
                }
                RuleBExitPolicy.PolicyClass.RULE_B -> {
                    val step = try {
                        stepRuleB(trade, if (refreshed) refresh!!.fetchForTrade(extractLegs(trade).mapNotNull {
                            it.instrumentKey?.takeIf { k -> k.isNotBlank() } }) else quoteFetch, row)
                    } catch (e: Exception) {
                        LogBuffer.add('W', TAG, "RULE_B_STEP_FAIL: trade=$tradeIdForRefresh ${e.message}"); null
                    }
                    publishExperimentPolicy(row, RuleBExitPolicy.publishedAction(step), step?.reason ?: "RULE_B_STEP_UNAVAILABLE")
                }
                RuleBExitPolicy.PolicyClass.UNKNOWN_EXPERIMENT ->
                    publishExperimentPolicy(row, "POLICY_UNKNOWN_FAIL_CLOSED",
                        "unknown_policy:" + (RuleBExitPolicy.policyOf(trade)?.optString("position_policy_id") ?: "").take(60))
            }
            if (isPaperTrade) maybeEscalatePersistentMarkFailure(row, trade, sessionDate)
            rows.put(row)
        }
        // The 60-second service is the only path that obtains a complete
        // executable bid/ask book for every position leg. Keep its last accepted
        // mark locally so a later Brain/WebView payload gap cannot erase a
        // verified Paper valuation from the screen. The store never turns a
        // stale mark into an execution decision; it is presentation/audit state.
        PositionMarkStore.recordRows(prefs, rows)
        if (rows.length() > 0) {
            // MainActivity receives this package-scoped wake-up and asks the PWA
            // to pull the same native snapshot. This keeps verified Paper marks
            // visible between the five-minute Brain polls without granting P1
            // any execution authority.
            val tracking = readPositionTickTrackingStatus(prefs)
            sendBroadcast(
                Intent(ACTION_POSITION_MARK_TICK)
                    .setPackage(packageName)
                    .putExtra(EXTRA_POSITION_TICK_TRACKING_COMPLETE, tracking.trackingComplete)
                    .putExtra(EXTRA_POSITION_TICK_OVERFLOW_ACTIVE, tracking.overflowActive)
                    .putExtra(EXTRA_POSITION_TICK_OVERFLOW_REJECTED_COUNT, tracking.overflowRejectedCount)
                    .putExtra(
                        "data",
                        positionTickTrackingBroadcastPayload(tracking).toString()
                    )
            )
            LogBuffer.add(
                'D',
                TAG,
                "POSITION_MARK_BROADCAST_SENT: rows=${rows.length()} " +
                    "tracking_complete=${tracking.trackingComplete} " +
                    "overflow_active=${tracking.overflowActive}"
            )
        }
        enqueueRows(rows)
        PositionTickUploadRunner.request(applicationContext, PositionTickDrainTrigger.AFTER_ENQUEUE)
        return true
    }

    /** Capture one fresh, strict P1 quote for a manual Paper close. */
    private fun capturePaperCloseQuote(requestId: String, tradeId: String) {
        fun fail(reason: String, detail: String? = null) {
            PaperCloseQuoteStore.completeFailed(prefs, requestId, tradeId, reason, detail)
            sendBroadcast(
                Intent(ACTION_PAPER_CLOSE_QUOTE_READY)
                    .setPackage(packageName)
                    .putExtra(EXTRA_PAPER_CLOSE_REQUEST_ID, requestId)
                    .putExtra(EXTRA_PAPER_CLOSE_TRADE_ID, tradeId)
            )
        }

        try {
            PaperCloseQuoteStore.prune(prefs)
            val openTrades = parseOpenTradesFromPrefs()
                ?: return fail(PAPER_CLOSE_INTERNAL_ERROR, "open_trades_parse_failed")
            val matches = (0 until openTrades.length())
                .mapNotNull { openTrades.optJSONObject(it) }
                .filter { it.optStringAny("id").trim() == tradeId }
            if (matches.size != 1) return fail(PAPER_CLOSE_TRADE_NOT_FOUND)

            val trade = matches.single()
            val tradeStatus = trade.optStringAny("status", "state").trim()
            if (tradeStatus.isNotEmpty() && !tradeStatus.equals("OPEN", ignoreCase = true)) {
                return fail(PAPER_CLOSE_TRADE_NOT_FOUND)
            }
            if (!trade.optBoolean("paper", false)) return fail(PAPER_CLOSE_PAPER_ONLY)
            if (!isMarketSessionActive()) return fail(PAPER_CLOSE_MARKET_SESSION_INACTIVE)

            val lotMeta = resolvePositionTickLotMeta(trade)
                ?: return fail(PAPER_CLOSE_LOT_AUTHORITY_UNRESOLVED)
            if (!lotMeta.authoritative || lotMeta.contractLotSize == null || lotMeta.numberOfLots <= 0.0) {
                return fail(PAPER_CLOSE_LOT_AUTHORITY_UNRESOLVED)
            }

            val strategyType = trade.optStringAny("strategy_type", "strategyType")
            val expectedLegs = expectedLegCount(strategyType)
                ?: return fail(PAPER_CLOSE_STRUCTURE_INVALID)
            val legs = extractLegs(trade)
            if (legs.size != expectedLegs) return fail(PAPER_CLOSE_STRUCTURE_INVALID)
            if (legs.any { it.instrumentKey.isNullOrBlank() }) {
                return fail(PAPER_CLOSE_INSTRUMENT_KEY_MISSING)
            }
            val structure = validateStructure(strategyType, legs)
            if (structure.status != STRUCTURE_ROLES_OK) {
                return fail(PAPER_CLOSE_STRUCTURE_INVALID, structure.problems.joinToString(",").take(180))
            }

            val keys = legs.mapNotNull { it.instrumentKey }.distinct()
            val isCredit = isCreditTrade(trade, strategyType)
            val entryPremium = trade.optDoubleAny("entry_premium", "entryPremium", "net_premium", "netPremium")
            val maxProfit = trade.optDoubleAny("max_profit", "maxProfit")
            val maxLoss = trade.optDoubleAny("max_loss", "maxLoss")
            fun valueWith(fetch: QuoteFetch): TickValuation = valuePositionTick(
                strategyType = strategyType,
                legs = legs,
                quotes = legs.mapNotNull { leg ->
                    leg.instrumentKey?.let { key ->
                        fetch.quotes[key]?.let { quote -> key to LegQuote(quote.bid, quote.ask, quote.ltp) }
                    }
                }.toMap(),
                isCredit = isCredit,
                entryPremium = entryPremium,
                maxProfit = maxProfit,
                maxLoss = maxLoss,
                lotSize = lotMeta.lotSize
            )
            /** Pre-B3 executable gates; null when the book yields an executable close. */
            fun bookGateFailure(v: TickValuation): String? = when {
                v.crossedQuoteLegs > 0 -> PAPER_CLOSE_CROSSED_QUOTE
                v.nonPositiveQuoteLegs > 0 -> PAPER_CLOSE_NON_POSITIVE_EXECUTABLE_QUOTE
                v.legValuations.any { it.bid == null || it.ask == null || it.executablePrice == null } ->
                    PAPER_CLOSE_QUOTE_INCOMPLETE
                !v.valuationAccepted || v.valuationQuality != "OK" ||
                    v.executableMark == null || v.currentPnl == null -> PAPER_CLOSE_VALUATION_NOT_ACCEPTED
                else -> null
            }
            val quoteFetch = fetchQuotesWithFallback(keys)
            var valuation = valueWith(quoteFetch)
            bookGateFailure(valuation)?.let { return fail(it) }
            // B3: per-leg quote validity (exact key, source time, session, expiry,
            // quantity). Decision 9: one bounded refresh, then allow a DEGRADED
            // close with the reason recorded; Paper is never un-closable on
            // validity alone. A wide-but-valid book stays closable as before.
            var closeA1 = assessMarkTrust(
                trade, tradeId, strategyType, legs, valuation, quoteFetch, isoUtcNow(),
                lotMeta, isCredit, entryPremium, maxProfit, maxLoss
            )
            val firstValidity = closeA1.validity
            val refreshKeys = paperCloseRefreshKeys(firstValidity)
            var refreshedValidity: PositionQuoteValidity? = null
            var refreshStatus: String? = null
            if (!firstValidity.valid && refreshKeys.isNotEmpty()) {
                try { Thread.sleep(QUOTE_REFRESH_DELAY_MS) } catch (_: InterruptedException) { }
                val refreshed = fetchQuotesWithFallback(refreshKeys)
                refreshStatus = refreshed.fetchStatus
                val (mq, mx, replaced) = mergeRefreshedLegQuotes(
                    quoteFetch.quotes, quoteFetch.exactKeys, refreshed.quotes, refreshed.exactKeys, refreshKeys
                )
                val mergedFetch = quoteFetch.copy(
                    quotes = mq, exactKeys = mx,
                    fetchStatus = mergedFetchStatus(quoteFetch.fetchStatus, refreshed.fetchStatus, keys, replaced)
                )
                val v2 = valueWith(mergedFetch)
                if (bookGateFailure(v2) == null) {
                    val a2 = assessMarkTrust(
                        trade, tradeId, strategyType, legs, v2, mergedFetch, isoUtcNow(),
                        lotMeta, isCredit, entryPremium, maxProfit, maxLoss
                    )
                    refreshedValidity = a2.validity
                    valuation = v2
                    closeA1 = a2
                }
            }
            val closeQuality = decidePaperCloseQuality(firstValidity, refreshKeys, refreshedValidity)
            if (closeQuality.quality == PAPER_CLOSE_QUOTE_QUALITY_DEGRADED) {
                val line = "PAPER_CLOSE_QUOTE_DEGRADED: trade=$tradeId refresh=${closeQuality.refreshAttempted} " +
                    "refresh_status=${refreshStatus ?: "-"} reason=${closeQuality.reason?.take(120)}"
                Log.w(TAG, line)
                LogBuffer.add('W', TAG, line)
            }

            val quotedAt = System.currentTimeMillis()
            val payload = JSONObject().apply {
                put("trade_id", tradeId)
                put("requested_at_ms", PaperCloseQuoteStore.read(prefs, requestId, quotedAt)
                    .optLong("requested_at_ms", quotedAt))
                put("quoted_at_ms", quotedAt)
                put("expires_at_ms", quotedAt + PAPER_CLOSE_QUOTE_TTL_MS)
                put("source", PAPER_CLOSE_SOURCE)
                put("valuation_quality", valuation.valuationQuality)
                put("mark_basis", "EXECUTABLE")
                put("executable_close_premium", valuation.executableMark)
                put("gross_close_pnl", valuation.currentPnl)
                put("leg_count", legs.size)
                put("expected_leg_count", expectedLegs)
                put("index_key", trade.optStringAny("index_key", "indexKey", "index"))
                put("strategy_type", strategyType)
                put("contract_lot_size", lotMeta.contractLotSize)
                put("number_of_lots", lotMeta.numberOfLots)
                put("quantity_units", lotMeta.lotSize)
                put("position_tick_guards_version", POSITION_TICK_GUARDS_VERSION)
                put("quote_validity_state", closeA1.validity.state)
                put("quote_validity_contract", QUOTE_VALIDITY_CONTRACT)
                put("source_quote_ts", closeA1.validity.earliestSourceTs ?: JSONObject.NULL)
                put("max_source_age_ms", closeA1.validity.maxSourceAgeMs ?: JSONObject.NULL)
                put("mark_trust_state", closeA1.trust.state)
                put("mark_trust_cause", closeA1.trust.cause ?: JSONObject.NULL)
                put("close_permission_basis", "QUOTE_VALIDITY_OR_DEGRADED_AFTER_ONE_REFRESH_BOUND_TRUST_RECORDED")
                // Decision 9: explicit quality + reason; DEGRADED is never silent.
                put("close_quote_quality_contract", PAPER_CLOSE_QUALITY_CONTRACT)
                put("close_quote_quality", closeQuality.quality)
                put("close_quote_degraded_reason", closeQuality.reason ?: JSONObject.NULL)
                put("close_quote_refresh_attempted", closeQuality.refreshAttempted)
                put("close_quote_refresh_keys", JSONArray(closeQuality.refreshKeys))
                put("close_quote_first_validity_reasons", JSONArray(firstValidity.reasons.take(12)))
                // ONE accepted bundle for gross P&L, fees and saved evidence. Without these the
                // caller has a net price but no legs, and the fee path falls back to the last
                // periodic card mark (see TickValuation.closeLegQuotesJson).
                put("close_bundle_contract", PAPER_CLOSE_BUNDLE_CONTRACT)
                put("legs", annotateLegsWithSourceValidity(valuation.legsJson(), closeA1.validity))
                val closeLegQuotes = valuation.closeLegQuotesJson()
                put("close_leg_quotes", closeLegQuotes ?: JSONObject.NULL)
                put("close_bundle_complete", closeLegQuotes != null && valuation.closeBundleComplete())
                put(
                    "close_bundle_unavailable_reason",
                    when {
                        closeLegQuotes == null -> "LEGS_NOT_MAPPABLE_TO_BUY_SELL"
                        !valuation.closeBundleComplete() -> "LEG_EXECUTABLE_PRICE_MISSING"
                        else -> JSONObject.NULL
                    }
                )
            }
            PaperCloseQuoteStore.completeReady(prefs, requestId, payload)
            sendBroadcast(
                Intent(ACTION_PAPER_CLOSE_QUOTE_READY)
                    .setPackage(packageName)
                    .putExtra(EXTRA_PAPER_CLOSE_REQUEST_ID, requestId)
                    .putExtra(EXTRA_PAPER_CLOSE_TRADE_ID, tradeId)
            )
        } catch (t: Throwable) {
            Log.e(TAG, "PAPER_CLOSE_QUOTE_FAILED: ${t.javaClass.simpleName}")
            LogBuffer.add('W', TAG, "PAPER_CLOSE_QUOTE_FAILED: ${t.javaClass.simpleName}")
            fail(PAPER_CLOSE_INTERNAL_ERROR, t.javaClass.simpleName)
        }
    }

    private fun getOpenTradesFromPrefs(): JSONArray = parseOpenTradesFromPrefs() ?: JSONArray()

    /** Returns null — distinct from "no open trades" — when the blob cannot be parsed. */
    private fun parseOpenTradesFromPrefs(): JSONArray? {
        val raw = prefs.getString(PREF_OPEN_TRADES, "[]") ?: "[]"
        return try {
            val rows = JSONArray(raw)
            val out = JSONArray()
            for (i in 0 until rows.length()) {
                val obj = rows.optJSONObject(i) ?: continue
                val status = obj.optStringAny("status").ifBlank { "OPEN" }
                if (status.isBlank() || status.equals("OPEN", ignoreCase = true)) out.put(obj)
            }
            out
        } catch (e: Exception) {
            Log.e(TAG, "Open trade parse failed: ${e.message}")
            null
        }
    }

    /**
     * Drop per-trade shadow notification state for trades that are no longer open.
     *
     * `shadow_last_action_<tradeId>` and `shadow_last_notify_ms_<class>_<tradeId>`
     * were written per trade and never removed, so every trade the app ever
     * alerted on left entries in SharedPreferences for the life of the install.
     */
    private fun pruneShadowNotifyState(openTrades: JSONArray) {
        val live = HashSet<String>()
        for (i in 0 until openTrades.length()) {
            val id = openTrades.optJSONObject(i)?.optStringAny("id")?.trim().orEmpty()
            if (id.isNotEmpty()) live.add(id)
        }

        // B3: trusted-extrema blob is per trade; drop closed trades.
        prefs.getString(PREF_TRUSTED_EXTREMA_STATE, null)?.let { rawExtrema ->
            val obj = try { JSONObject(rawExtrema) } catch (_: Exception) { JSONObject() }
            val closed = obj.keys().asSequence().filter { !live.contains(it) }.toList()
            if (closed.isNotEmpty()) {
                closed.forEach { obj.remove(it) }
                prefs.edit().putString(PREF_TRUSTED_EXTREMA_STATE, obj.toString()).apply()
            }
        }

        // B3 item 3: failure episodes are per trade; drop closed trades.
        prefs.getString(PREF_MARK_FAILURE_EPISODES, null)?.let {
            val before = readMarkFailureEpisodes()
            val after = pruneMarkFailureEpisodes(before, live)
            if (after.length() != before.length()) {
                prefs.edit().putString(PREF_MARK_FAILURE_EPISODES, after.toString()).apply()
            }
        }

        // B3: the delivery ledger is one bounded blob; drop closed-trade events.
        val ledgerRaw = prefs.getString(PREF_SHADOW_DELIVERY_LEDGER, null)
        if (ledgerRaw != null) {
            val before = readShadowDeliveryLedger()
            val after = pruneShadowDeliveryLedger(before, live)
            if (after.length() != before.length()) {
                prefs.edit().putString(PREF_SHADOW_DELIVERY_LEDGER, after.toString()).apply()
            }
        }

        val stale = prefs.all.keys.filter { key ->
            val tradeId = shadowStateKeyTradeId(key) ?: return@filter false
            tradeId.isNotEmpty() && !live.contains(tradeId)
        }
        if (stale.isEmpty()) return

        val editor = prefs.edit()
        stale.forEach(editor::remove)
        editor.apply()
        val line = "SHADOW_NOTIFY_STATE_PRUNED: removed=${stale.size} liveTrades=${live.size}"
        Log.i(TAG, line)
        LogBuffer.add('I', TAG, line)
    }

    /**
     * Names the arm that set an effective threshold: the published percentile
     * level only when it actually won the composition, otherwise the constant.
     */
    private fun thresholdBasis(
        constant: Double?,
        publishedLevel: Double?,
        effective: Double?,
        published: JSONObject?,
        brainBasisKey: String
    ): String {
        if (effective == null) return "unavailable"
        if (publishedLevel == null) return "constant_only"
        if (constant != null && effective == constant && effective != publishedLevel) {
            return "constant_safety_floor"
        }
        val brainBasis = published?.optString(brainBasisKey, "") ?: ""
        return if (brainBasis.isNotBlank()) "published_$brainBasis" else "published"
    }

    /** Trade id embedded in a shadow-notify prefs key, or null if not one of ours. */
    private fun shadowStateKeyTradeId(key: String): String? {
        if (key.startsWith(SHADOW_LAST_ACTION_PREFIX)) {
            return key.removePrefix(SHADOW_LAST_ACTION_PREFIX)
        }
        if (!key.startsWith(SHADOW_LAST_NOTIFY_MS_PREFIX)) return null
        val remainder = key.removePrefix(SHADOW_LAST_NOTIFY_MS_PREFIX)
        for (alertClass in SHADOW_ALERT_CLASSES) {
            val classPrefix = "${alertClass}_"
            if (remainder.startsWith(classPrefix)) return remainder.removePrefix(classPrefix)
        }
        return null
    }

    private fun buildTickRow(
        trade: JSONObject,
        sessionDate: String,
        requestStartedTs: String,
        valuationTs: String,
        quoteFetch: QuoteFetch
    ): JSONObject? {
        val tickTs = valuationTs
        val tradeId = trade.optStringAny("id", "")
        val strategyType = trade.optStringAny("strategy_type", "strategyType")
        val isCredit = isCreditTrade(trade, strategyType)
        val entryPremium = trade.optDoubleAny("entry_premium", "entryPremium", "net_premium", "netPremium")
        val maxLoss = trade.optDoubleAny("max_loss", "maxLoss")
        val maxProfit = trade.optDoubleAny("max_profit", "maxProfit")
        val lotMeta = resolvePositionTickLotMeta(trade)
        if (lotMeta == null) {
            val indexKey = trade.optStringAny("index_key", "indexKey", "index")
            val reason = "trade_id=${tradeId.ifBlank { "__missing__" }} index_key=${indexKey.ifBlank { "__missing__" }} valuation_quality=LOT_SIZE_MISSING"
            Log.w(TAG, "POSITION_TICK_SKIPPED: $reason")
            LogBuffer.add('W', TAG, "POSITION_TICK_SKIPPED: $reason")
            return null
        }
        val lotSize = lotMeta.lotSize

        val legs = extractLegs(trade)

        // All quote resolution, structure validation, mark accumulation and P&L now
        // live in valuePositionTick() - a pure function with no Android dependency, so
        // the behaviour can be executed in a unit test rather than asserted about in
        // source text. This method is the adapter: fetch, delegate, log, serialize.
        val valuation = valuePositionTick(
            strategyType = strategyType,
            legs = legs,
            quotes = legs.mapNotNull { leg ->
                leg.instrumentKey?.let { k -> quoteFetch.quotes[k]?.let { k to LegQuote(it.bid, it.ask, it.ltp) } }
            }.toMap(),
            isCredit = isCredit,
            entryPremium = entryPremium,
            maxProfit = maxProfit,
            maxLoss = maxLoss,
            lotSize = lotSize
        )

        if (valuation.structure.status == STRUCTURE_LEGS_MISSING ||
            valuation.structure.status == STRUCTURE_ROLES_INVALID
        ) {
            val reason = "trade_id=${tradeId.ifBlank { "__missing__" }} strategy=$strategyType " +
                "status=${valuation.structure.status} expected=${valuation.structure.expected} " +
                "actual=${valuation.structure.actual} " +
                "problems=${valuation.structure.problems.joinToString(",")}"
            Log.w(TAG, "POSITION_TICK_STRUCTURE_REJECTED: $reason")
            LogBuffer.add('W', TAG, "POSITION_TICK_STRUCTURE_REJECTED: $reason")
        }
        if (valuation.nonPositiveQuoteLegs > 0 || valuation.crossedQuoteLegs > 0) {
            val reason = "trade_id=${tradeId.ifBlank { "__missing__" }} strategy=$strategyType " +
                "non_positive=${valuation.nonPositiveQuoteLegs} crossed=${valuation.crossedQuoteLegs} " +
                "valuation_quality=${valuation.valuationQuality}"
            Log.w(TAG, "POSITION_TICK_QUOTE_REJECTED: $reason")
            LogBuffer.add('W', TAG, "POSITION_TICK_QUOTE_REJECTED: $reason")
        }
        if (valuation.boundAnomaly) {
            val reason = "trade_id=${tradeId.ifBlank { "__missing__" }} strategy=$strategyType " +
                "current_pnl=${valuation.currentPnl} max_profit=$maxProfit max_loss=$maxLoss"
            Log.w(TAG, "POSITION_TICK_BOUND_ANOMALY: $reason")
            LogBuffer.add('W', TAG, "POSITION_TICK_BOUND_ANOMALY: $reason")
        }

        // Observed-extrema contract: every ACCEPTED valuation contributes, without
        // exception. A rejected valuation produces no P&L at all and so cannot reach
        // the extrema. Revision 2 additionally excluded bound anomalies here, which was
        // inconsistent - it trusted the bound check enough to censor research metrics
        // while deliberately not trusting it enough to veto P&L. One rule now.
        // B3 + A1: shared quote validity and mark trust. Paper gates price policy
        // on trust; Real records the same assessment as observation only so its
        // policy_action, notifications and extrema stay byte-identical.
        val isPaper = trade.optBoolean("paper", false)
        val a1 = assessMarkTrust(
            trade, tradeId, strategyType, legs, valuation, quoteFetch, valuationTs,
            lotMeta, isCredit, entryPremium, maxProfit, maxLoss
        )
        val priceGateApplied = isPaper && !a1.trust.trusted
        val running = updateRunningState(tradeId, valuation.currentPnl)
        val trustedExtrema = updateTrustedExtremaState(
            tradeId,
            if (a1.trust.trusted) valuation.currentPnl else null
        )
        val published = publishedExitThresholds(tradeId)
        val legacyPolicy = evaluateShadowPolicy(
            tickTs, valuation.currentPnl, maxLoss, maxProfit, valuation.valuationQuality, lotMeta,
            published
        )
        // B3.1: Paper only — a wide-book untrusted mark with VALID current quotes
        // may still stop on its mid P&L. Real never reaches this (priceGateApplied).
        val midFallbackPnl = if (priceGateApplied) midFallbackStopPnl(a1.trust, a1.validity) else null
        val legacyTrustedPolicy = if (priceGateApplied) {
            evaluateShadowPolicy(
                tickTs, valuation.currentPnl, maxLoss, maxProfit, valuation.valuationQuality, lotMeta,
                published, priceUntrustedCause = a1.trust.cause ?: CAUSE_UNRESOLVED,
                midFallbackPnl = midFallbackPnl
            )
        } else {
            legacyPolicy
        }
        val snapshot = trade.optJSONObjectAny("entry_snapshot", "entrySnapshot")
        val ownerPlan = snapshot?.optJSONObject("owner_exit_plan")
        val policy = if (isPaper && snapshot?.optInt("manual_paper_contract_version") == 1 && ownerPlan != null) {
            val ownerAction = manualPaperExitAlert(
                if (a1.trust.trusted) valuation.executableMark else null,
                entryPremium, ownerPlan.optDouble("stop_close_premium"), ownerPlan.optDouble("target_close_premium"), isCredit
            )
            val action = if (ownerAction == "SHADOW_DEGRADED" && midFallbackPnl != null) {
                "SHADOW_MANUAL_WIDE_BOOK"
            } else ownerAction
            PolicyDecision(action, if (priceGateApplied) "mark_untrusted:${a1.trust.cause}" else "owner_exit_plan",
                JSONObject(legacyTrustedPolicy.trace.toString()).apply {
                    put("owner_exit_plan", ownerPlan)
                    putOptNumber("owner_exit_executable_mark", if (a1.trust.trusted) valuation.executableMark else null)
                    put("owner_exit_alert_only", true)
                    put("manual_expiry_reminder_due", manualPaperExpiryReminderDue(positionTradeExpiry(trade), tickTs))
                })
        } else legacyTrustedPolicy
        if (priceGateApplied) {
            // Real assessments are recorded in policy_trace_json only (no log noise).
            val line = "POSITION_MARK_UNTRUSTED: trade_id=${tradeId.ifBlank { "__missing__" }} " +
                "paper=$isPaper cause=${a1.trust.cause} gate_applied=$priceGateApplied " +
                "quote_validity=${a1.validity.state} raw_action=${legacyPolicy.action} action=${policy.action}"
            Log.w(TAG, line)
            LogBuffer.add('W', TAG, line)
        }
        // Diagnostics ride in policy_trace_json (jsonb, free-form) rather than new
        // top-level columns, so this ships without a position_ticks migration.
        policy.trace.apply {
            put("position_tick_guards_version", POSITION_TICK_GUARDS_VERSION)
            put("structure_contract", STRUCTURE_CONTRACT)
            put("quote_contract", QUOTE_CONTRACT)
            put("extrema_contract", EXTREMA_CONTRACT)
            put("structure_status", valuation.structure.status)
            put("expected_leg_count", valuation.structure.expected ?: JSONObject.NULL)
            put("actual_leg_count", valuation.structure.actual)
            put("structure_problems", JSONArray(valuation.structure.problems))
            put("valuation_accepted", valuation.valuationAccepted)
            put("bound_anomaly", valuation.boundAnomaly)
            put("non_positive_quote_legs", valuation.nonPositiveQuoteLegs)
            put("crossed_quote_legs", valuation.crossedQuoteLegs)
            put("raw_mark_complete", valuation.rawMarkComplete)
            put("running_state_updated", valuation.currentPnl != null)
            // B3 + A1 diagnostics (jsonb only — no position_ticks schema change).
            put("quote_validity", a1.validity.toJson())
            put("mark_trust", a1.trust.toJson().apply {
                put("paper", isPaper)
                put("price_gate_applied", priceGateApplied)
                put("real_observation_only", !isPaper)
            })
            put("a1_raw_policy_action", legacyPolicy.action)
            put("a1_raw_policy_reason", legacyPolicy.reason)
            put("mark_store_trust", JSONObject().apply {
                put("paper", isPaper)
                put("trust_state", a1.trust.state)
                put("trust_cause", a1.trust.cause ?: JSONObject.NULL)
                put("quote_validity_state", a1.validity.state)
                put("earliest_source_ms", a1.validity.earliestSourceMs ?: JSONObject.NULL)
                put("earliest_source_ts", a1.validity.earliestSourceTs ?: JSONObject.NULL)
                put("latest_source_ms", a1.validity.latestSourceMs ?: JSONObject.NULL)
                put("book_fingerprint", a1.validity.bookFingerprint ?: JSONObject.NULL)
            })
            put("trusted_extrema_contract", TRUSTED_EXTREMA_CONTRACT)
            putOptNumber("trusted_mae", trustedExtrema.first)
            putOptNumber("trusted_mfe", trustedExtrema.second)
            putOptNumber("raw_executable_mark", valuation.rawExecutableMark)
            putOptNumber("max_profit_ref", maxProfit)
            putOptNumber("max_loss_ref", maxLoss)
            // Batch B B4: silent same-event parity observation. Recording only —
            // does NOT change maybeNotifyShadowExit gating or select an authority.
            put("batch_b_parity_observation", true)
            put("batch_b_parity_contract_version", "advice_parity_v5_batch_b_reject_fix_r5_20260923")
            put("batch_b_shadow_action", policy.action)
            put("batch_b_shadow_reason", policy.reason)
            put("batch_b_observation_only", true)
            put("batch_b_notification_authority_selected", false)

            put("batch_b_parity_source", "kotlin_evaluateShadowPolicy")
            put("batch_b_parity_trade_id", tradeId)
            put("batch_b_parity_session_id", sessionDate)
            put("batch_b_parity_event_ts", tickTs)
            put("batch_b_parity_request_started_ts", requestStartedTs)
            put("batch_b_parity_valuation_ts", valuationTs)
            // R5/R7: validate source timing for EVERY required valued leg against
            // valuation_ts (post-fetch). request_started_ts is retained for diagnostics.
            // A quote ~210ms after request_started but before valuation_ts must PASS when fresh.
            val requiredLegKeys = legs.mapNotNull { leg ->
                leg.instrumentKey?.takeIf { it.isNotBlank() }
            }
            val sourceTsByKey = requiredLegKeys.associateWith { k ->
                quoteFetch.quotes[k]?.sourceTs
            }
            val timing = resolveParitySourceQuoteTiming(
                requiredLegKeys = requiredLegKeys,
                sourceTsByInstrumentKey = sourceTsByKey,
                valuationTsIso = valuationTs,
                requestStartedTsIso = requestStartedTs
            )
            if (timing.available && !timing.quoteTs.isNullOrBlank()) {
                put("batch_b_parity_quote_ts", timing.quoteTs)
            } else {
                put("batch_b_parity_quote_ts", JSONObject.NULL)
                put(
                    "batch_b_parity_quote_ts_unavailable_reason",
                    timing.reason.ifBlank { "source_quote_ts_unavailable" }
                )
            }
            put("batch_b_parity_leg_quote_timings", JSONArray().apply {
                timing.legTimings.forEach { lt ->
                    put(JSONObject().apply {
                        put("instrument_key", lt.instrumentKey)
                        put("source_ts", lt.sourceTs ?: JSONObject.NULL)
                        put("ok", lt.ok)
                        put("reason", lt.reason)
                    })
                }
            })
            put("batch_b_parity_action", policy.action)
            put("batch_b_parity_reason", policy.reason)
            // Join is performed offline against python parity_observations.jsonl;
            // unmatched/late/incomplete => unavailable, never agreement.
            put("batch_b_parity_join_authority", "python_import_kotlin_parity_from_policy_trace+join_stored_observations")

        }

        return JSONObject().apply {
            put("trade_id", tradeId)
            put("session_date", sessionDate)
            put("tick_ts", tickTs)
            put("source", SOURCE)
            put("auth_source", quoteFetch.authSource)
            put("index_key", trade.optStringAny("index_key", "indexKey"))
            put("strategy_type", strategyType)
            put("status", trade.optStringAny("status").ifBlank { "OPEN" })
            put("leg_count", legs.size)
            putOptNumber("quantity_units", lotSize)
            putOptNumber("contract_lot_size", lotMeta.contractLotSize)
            putOptNumber("number_of_lots", lotMeta.numberOfLots)
            put("lot_authoritative", lotMeta.authoritative)
            put("valuation_quality", valuation.valuationQuality)
            put("mark_basis", if (valuation.executableMark != null) "EXECUTABLE" else "NONE")
            putOptNumber("executable_mark", valuation.executableMark)
            putOptNumber("mid_mark", valuation.midMark)
            putOptNumber("ltp_mark", valuation.ltpMark)
            putOptNumber("current_pnl", valuation.currentPnl)
            putOptNumber("current_pnl_r", valuation.currentPnlR)
            putOptNumber("running_mae", running.mae)
            putOptNumber("running_mfe", running.mfe)
            put("policy_action", policy.action)
            put("policy_reason", policy.reason)
            put("policy_trace_json", policy.trace)
            put("legs_json", annotateLegsWithSourceValidity(valuation.legsJson(), a1.validity))
        }
    }

    private data class A1Assessment(val validity: PositionQuoteValidity, val trust: MarkTrust)

    /** Builds the shared validity + trust assessment for one position tick. */
    private fun assessMarkTrust(
        trade: JSONObject,
        tradeId: String,
        strategyType: String,
        legs: List<PositionLeg>,
        valuation: TickValuation,
        quoteFetch: QuoteFetch,
        receiptTs: String,
        lotMeta: PositionTickLotMeta,
        isCredit: Boolean,
        entryPremium: Double?,
        maxProfit: Double?,
        maxLoss: Double?
    ): A1Assessment {
        val validity = validatePositionQuotes(
            requiredLegKeys = legs.map { it.instrumentKey },
            structureStatus = valuation.structure.status,
            bookStatusByKey = valuation.legValuations
                .mapNotNull { lv -> lv.leg.instrumentKey?.let { it to lv.quoteStatus } }
                .toMap(),
            quotes = legSourceQuotes(legs, quoteFetch),
            receiptTsIso = receiptTs,
            expiry = positionTradeExpiry(trade),
            quantityUnits = lotMeta.lotSize,
            quantityAuthoritative = lotMeta.authoritative,
            fetchStatus = quoteFetch.fetchStatus
        )
        val expected = expectedStructuralBounds(strategyType, legs, entryPremium, isCredit, lotMeta.lotSize)
        val raw = classifyPositionMarkTrust(
            validity = validity,
            valuationAccepted = valuation.valuationAccepted,
            currentPnl = valuation.currentPnl,
            midMark = valuation.midMark,
            entryPremium = entryPremium,
            isCredit = isCredit,
            quantityUnits = lotMeta.lotSize,
            storedMaxProfit = maxProfit,
            storedMaxLoss = maxLoss,
            expected = expected
        )
        val prior = PositionMarkStore.trustRecoveryState(prefs, tradeId)
        return A1Assessment(validity, applyTrustRecovery(raw, validity, prior.first, prior.second))
    }

    private fun legSourceQuotes(legs: List<PositionLeg>, quoteFetch: QuoteFetch): Map<String, LegSourceQuote> =
        legs.mapNotNull { leg ->
            val key = leg.instrumentKey?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            val q = quoteFetch.quotes[key]
            key to LegSourceQuote(
                instrumentKey = key,
                present = q != null,
                exactKeyMatch = quoteFetch.exactKeys.contains(key),
                responseKey = q?.responseKey,
                bid = q?.bid,
                ask = q?.ask,
                sourceTs = q?.sourceTs,
                lastTradeTs = q?.lastTradeTs
            )
        }.toMap()

    /**
     * Percentile-contextual exit levels resolved by brain.py for this trade, or
     * null when none are published or they have gone stale.
     *
     * brain.py owns the statistics — poll history, context percentiles, support,
     * diversity and stability gating. Reimplementing that here would put one
     * policy in two languages and guarantee drift, so this reads the resolved
     * rupee levels instead. Stale or absent means the fixed constants stand.
     */
    private fun publishedExitThresholds(tradeId: String): JSONObject? {
        if (tradeId.isBlank()) return null
        val raw = prefs.getString(PREF_POSITION_EXIT_THRESHOLDS, null) ?: return null
        return try {
            val row = JSONObject(raw).optJSONObject(tradeId) ?: return null
            val computedAt = row.optLong("computed_at_ms", 0L)
            val age = System.currentTimeMillis() - computedAt
            if (computedAt <= 0L || age > POSITION_EXIT_THRESHOLD_MAX_AGE_MS || age < 0L) {
                LogBuffer.add(
                    'I',
                    TAG,
                    "POSITION_EXIT_THRESHOLDS_STALE: trade=$tradeId ageMs=$age"
                )
                null
            } else {
                row.put("age_ms", age)
            }
        } catch (e: Exception) {
            Log.w(TAG, "Published exit threshold parse failed: ${e.message}")
            null
        }
    }

    private fun evaluateShadowPolicy(
        tickTs: String,
        currentPnl: Double?,
        maxLoss: Double?,
        maxProfit: Double?,
        valuationQuality: String,
        lotMeta: PositionTickLotMeta,
        published: JSONObject? = null,
        priceUntrustedCause: String? = null,
        midFallbackPnl: Double? = null
    ): PolicyDecision {
        // A1 (Paper only, via buildTickRow): an untrusted mark cannot reach the
        // price thresholds. Deadlines (EOD) stay visible; the result is an explicit
        // data-quality state, never a silent HOLD. null cause => legacy behaviour.
        val pricePnl = if (priceUntrustedCause == null) currentPnl else null
        val constantSl = maxLoss?.let { -PositionPolicyV1.SL_MULT * it }
        val constantTp = maxProfit?.let { PositionPolicyV1.TP_MULT * it }
        val publishedSl = published?.optNullableDouble("stop_pnl_at")
        val publishedTp = published?.optNullableDouble("target_pnl_at")

        // Compose so the published level can only make the alert fire EARLIER,
        // never later — today's constants remain the least sensitive case.
        // Profit rises toward the target, so the lower level triggers first.
        // Loss falls toward the stop and both levels are negative, so the level
        // closer to zero triggers first.
        val tpThreshold = listOfNotNull(constantTp, publishedTp).minOrNull()
        val slThreshold = listOfNotNull(constantSl, publishedSl).maxOrNull()
        val tpBasis = thresholdBasis(constantTp, publishedTp, tpThreshold, published, "target_basis")
        val slBasis = thresholdBasis(constantSl, publishedSl, slThreshold, published, "stop_basis")
        val eod = isAtOrAfterPolicyEod()
        // B3.1: SL only (never TP), only when the caller supplied an eligible mid
        // P&L (Paper, wide-book cause, valid current quotes). See midFallbackStopPnl.
        val midFallbackSl = isMidFallbackStop(pricePnl, midFallbackPnl, slThreshold)
        val action = decideShadowAction(
            pricePnl, midFallbackPnl, slThreshold, tpThreshold, eod, priceUntrustedCause, valuationQuality
        )
        val reason = when (action) {
            "SHADOW_SL" -> if (midFallbackSl) {
                "stop_basis=$STOP_BASIS_MID_FALLBACK_WIDE_BOOK: mid_pnl <= sl_threshold " +
                    "(executable mark untrusted:$priceUntrustedCause)"
            } else {
                "current_pnl <= -${PositionPolicyV1.SL_MULT} * max_loss"
            }
            "SHADOW_TP" -> "current_pnl >= ${PositionPolicyV1.TP_MULT} * max_profit"
            "SHADOW_EOD" -> "tick_ts >= ${PositionPolicyV1.EOD_HH_MM} IST"
            "SHADOW_DEGRADED" -> if (priceUntrustedCause != null) {
                "mark_untrusted:$priceUntrustedCause"
            } else {
                "valuation_quality=$valuationQuality"
            }
            else -> "no shadow exit rule matched"
        }
        return PolicyDecision(
            action = action,
            reason = reason,
            trace = JSONObject().apply {
                put("policy_version", PositionPolicyV1.VERSION)
                put("position_exit_policy_version", PositionExitPolicy.CONTRACT_VERSION)
                put("net_target_version", PositionExitPolicy.NET_TARGET_VERSION)
                put("net_basis_alignment_is_new_policy_version", true)
                put("tick_ts", tickTs)
                putOptNumber("current_pnl", currentPnl)
                putOptNumber("sl_threshold", slThreshold)
                putOptNumber("tp_threshold", tpThreshold)
                put("eod_hh_mm", PositionPolicyV1.EOD_HH_MM)
                put("is_eod", eod)
                put("valuation_quality", valuationQuality)
                if (priceUntrustedCause != null) {
                    put("price_policy_trusted", false)
                    put("price_policy_untrusted_cause", priceUntrustedCause)
                    put("stop_target_evaluation", if (midFallbackSl) "MID_FALLBACK_STOP_ONLY" else "UNAVAILABLE_MARK_UNTRUSTED")
                    put("mid_fallback_contract", MID_FALLBACK_CONTRACT)
                    put("mid_fallback_eligible", midFallbackPnl != null)
                    putOptNumber("mid_fallback_pnl", midFallbackPnl)
                    put("mid_fallback_stop", midFallbackSl)
                    if (midFallbackSl) {
                        put("stop_basis", STOP_BASIS_MID_FALLBACK_WIDE_BOOK)
                        putOptNumber("executable_pnl_untrusted", currentPnl)
                        // Addendum A: executable = expected fill cost; mid = indicative.
                        put("expected_fill_basis", "EXECUTABLE_BID_ASK")
                        put("mid_fallback_pnl_role", "INDICATIVE_NOT_A_CLOSING_PRICE")
                    }
                }
                // Which arm set each level, so a session can be audited for how
                // often the published percentile context actually moved a
                // threshold versus the constants standing alone.
                put("target_threshold_basis", tpBasis)
                put("stop_threshold_basis", slBasis)
                putOptNumber("constant_tp_threshold", constantTp)
                putOptNumber("constant_sl_threshold", constantSl)
                putOptNumber("published_tp_threshold", publishedTp)
                putOptNumber("published_sl_threshold", publishedSl)
                put("published_age_ms", published?.optLong("age_ms", -1L) ?: -1L)
                put(
                    "published_schema_version",
                    published?.optString("schema_version", "") ?: ""
                )
                putOptNumber("lot_size_resolved", lotMeta.lotSize)
                put("lot_size_assumed", lotMeta.assumed)
                put("lot_size_source", lotMeta.source)
                put("lot_table_version", lotMeta.lotTableVersion)
                put("lot_identity_authoritative", lotMeta.authoritative)
                if (lotMeta.lotAsOf != null) put("lot_as_of", lotMeta.lotAsOf)
                put("number_of_lots", lotMeta.numberOfLots)
                put("number_of_lots_assumed", lotMeta.numberOfLotsAssumed)
                if (lotMeta.numberOfLotsDefaultPolicy != null) {
                    put("number_of_lots_default_policy", lotMeta.numberOfLotsDefaultPolicy)
                }
                if (lotMeta.contractLotSize != null) put("contract_lot_size", lotMeta.contractLotSize)
            }
        )
    }

    private fun updateRunningState(tradeId: String, currentPnl: Double?): RunningState {
        if (tradeId.isBlank()) return RunningState(currentPnl, currentPnl)
        val all = try {
            JSONObject(prefs.getString(PREF_RUNNING_STATE, "{}") ?: "{}")
        } catch (_: Exception) {
            JSONObject()
        }
        val prev = all.optJSONObject(tradeId) ?: JSONObject()
        val prevMae = prev.optNullableDouble("mae")
        val prevMfe = prev.optNullableDouble("mfe")
        val mae = when {
            currentPnl == null -> prevMae
            prevMae == null -> currentPnl
            else -> min(prevMae, currentPnl)
        }
        val mfe = when {
            currentPnl == null -> prevMfe
            prevMfe == null -> currentPnl
            else -> max(prevMfe, currentPnl)
        }
        all.put(tradeId, JSONObject().apply {
            putOptNumber("mae", mae)
            putOptNumber("mfe", mfe)
            put("updated_at", isoUtcNow())
        })
        prefs.edit().putString(PREF_RUNNING_STATE, all.toString()).apply()
        return RunningState(mae, mfe)
    }

    /**
     * B3/A1: trusted extrema live in their own prefs blob so the raw observed
     * MAE/MFE (EXTREMA_CONTRACT, every accepted valuation) are untouched. Only
     * TRUSTED marks reach this; null leaves the prior trusted extrema as-is.
     */
    private fun updateTrustedExtremaState(tradeId: String, trustedPnl: Double?): Pair<Double?, Double?> {
        if (tradeId.isBlank()) return updateTrustedExtrema(null, null, trustedPnl)
        val all = try {
            JSONObject(prefs.getString(PREF_TRUSTED_EXTREMA_STATE, "{}") ?: "{}")
        } catch (_: Exception) {
            JSONObject()
        }
        val prev = all.optJSONObject(tradeId) ?: JSONObject()
        val next = updateTrustedExtrema(prev.optNullableDouble("trusted_mae"), prev.optNullableDouble("trusted_mfe"), trustedPnl)
        if (trustedPnl != null && trustedPnl.isFinite()) {
            all.put(tradeId, JSONObject().apply {
                putOptNumber("trusted_mae", next.first)
                putOptNumber("trusted_mfe", next.second)
                put("updated_at", isoUtcNow())
            })
            prefs.edit().putString(PREF_TRUSTED_EXTREMA_STATE, all.toString()).apply()
        }
        return next
    }

    private fun extractLegs(trade: JSONObject): List<PositionLeg> {
        val legs = mutableListOf<PositionLeg>()
        addLeg(legs, trade, "sell", "SHORT", CloseSide.BUY_TO_CLOSE)
        addLeg(legs, trade, "buy", "LONG", CloseSide.SELL_TO_CLOSE)
        addLeg(legs, trade, "sell2", "SHORT", CloseSide.BUY_TO_CLOSE)
        addLeg(legs, trade, "buy2", "LONG", CloseSide.SELL_TO_CLOSE)
        return legs
    }

    private fun addLeg(
        legs: MutableList<PositionLeg>,
        trade: JSONObject,
        prefix: String,
        side: String,
        closeSide: CloseSide
    ) {
        // PWA trades record a second leg as sell_instrument_key2/sellStrike2,
        // whereas an earlier tracker draft expected sell2_instrument_key/sell2Strike.
        // Accept both forms so an IC/IB is always marked with all four legs.
        val keyNames = when (prefix) {
            "sell2" -> arrayOf("sell_instrument_key2", "sellInstrumentKey2", "sell2_instrument_key", "sell2InstrumentKey")
            "buy2" -> arrayOf("buy_instrument_key2", "buyInstrumentKey2", "buy2_instrument_key", "buy2InstrumentKey")
            else -> arrayOf("${prefix}_instrument_key", "${prefix}InstrumentKey")
        }
        val strikeNames = when (prefix) {
            "sell2" -> arrayOf("sell_strike2", "sellStrike2", "sell2_strike", "sell2Strike")
            "buy2" -> arrayOf("buy_strike2", "buyStrike2", "buy2_strike", "buy2Strike")
            else -> arrayOf("${prefix}_strike", "${prefix}Strike")
        }
        val typeNames = when (prefix) {
            "sell2" -> arrayOf("sell_type2", "sellType2", "sell2_type", "sell2Type", "sell_option_type2", "sellOptionType2", "sell2_option_type", "sell2OptionType")
            "buy2" -> arrayOf("buy_type2", "buyType2", "buy2_type", "buy2Type", "buy_option_type2", "buyOptionType2", "buy2_option_type", "buy2OptionType")
            else -> arrayOf("${prefix}_type", "${prefix}Type", "${prefix}_option_type", "${prefix}OptionType")
        }
        val key = trade.optStringAny(*keyNames)
        val strike = trade.optDoubleAny(*strikeNames)
        val type = trade.optStringAny(*typeNames)
        if (key.isBlank() && strike == null && type.isBlank()) return
        legs.add(PositionLeg(
            instrumentKey = key.ifBlank { null },
            side = side,
            closeSide = closeSide,
            optionType = type.ifBlank { null },
            strike = strike
        ))
    }

    private fun fetchQuotesWithFallback(keys: List<String>): QuoteFetch {
        if (keys.isEmpty()) return QuoteFetch("NONE", emptyMap(), fetchStatus = "NO_KEYS")
        val analyticsEnabled = prefs.getBoolean(PREF_ANALYTICS_ENABLED, false)
        val analyticsToken = listOf(PREF_ANALYTICS_TOKEN, PREF_ANALYTICS_TOKEN_ALT)
            .firstNotNullOfOrNull { prefs.getString(it, null)?.takeIf { token -> token.isNotBlank() } }
        if (analyticsEnabled && analyticsToken != null) {
            val analytics = fetchQuotes(keys, analyticsToken)
            val parsed = analytics.parsed
            if (parsed != null) {
                return QuoteFetch("ANALYTICS", parsed.quotes, parsed.exactKeys, analytics.status, keys.size)
            }
            LogBuffer.add('W', TAG, "Analytics token quote fetch failed; falling back to daily token status=${analytics.status}")
        }
        val dailyToken = prefs.getString(PREF_DAILY_TOKEN, null)?.takeIf { it.isNotBlank() }
            ?: return QuoteFetch("NONE", emptyMap(), fetchStatus = "NO_TOKEN", requestedKeys = keys.size)
        val daily = fetchQuotes(keys, dailyToken)
        val parsed = daily.parsed
        return QuoteFetch(
            "DAILY",
            parsed?.quotes ?: emptyMap(),
            parsed?.exactKeys ?: emptySet(),
            daily.status,
            keys.size
        )
    }

    private fun fetchQuotes(keys: List<String>, token: String): FetchAttempt {
        val url = "https://api.upstox.com/v2/market-quote/quotes?instrument_key=${keys.joinToString(",")}"
        val request = Request.Builder()
            .url(url)
            .addHeader("Authorization", "Bearer $token")
            .addHeader("Accept", "application/json")
            .get()
            .build()
        return try {
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    Log.e(TAG, "Quote fetch failed: ${response.code} ${response.message}")
                    val status = if (response.code == 401 || response.code == 403) {
                        "AUTH_REJECTED_${response.code}"
                    } else {
                        "HTTP_${response.code}"
                    }
                    return FetchAttempt(null, status)
                }
                val raw = response.body?.let {
                    BnfBoundedBody.read(it.byteStream(), it.contentLength()).toString(Charsets.UTF_8)
                } ?: "{}"
                FetchAttempt(parseQuotes(raw, keys), "OK")
            }
        } catch (e: Exception) {
            Log.e(TAG, "Quote fetch exception: ${e.message}")
            FetchAttempt(null, if (e is BnfBoundedBody.TooLarge) "BROKER_RESPONSE_TOO_LARGE" else "EXCEPTION_${e.javaClass.simpleName}")
        }
    }

    private fun parseQuotes(raw: String, requestedKeys: List<String>): ParsedQuotes {
        val out = mutableMapOf<String, Quote>()
        val data = try {
            JSONObject(raw).optJSONObject("data") ?: JSONObject(raw)
        } catch (_: Exception) {
            JSONObject()
        }
        data.keys().forEach { responseKey ->
            val quoteObj = data.optJSONObject(responseKey) ?: return@forEach
            val instrumentKey = quoteObj.optStringAny("instrument_key", "instrument_token").ifBlank { responseKey }
            val quote = Quote(
                bid = quoteObj.bestDepthPrice("buy") ?: quoteObj.optDoubleAny("best_bid_price", "bid_price", "bid"),
                ask = quoteObj.bestDepthPrice("sell") ?: quoteObj.optDoubleAny("best_ask_price", "ask_price", "ask"),
                ltp = quoteObj.optDoubleAny("last_price", "ltp", "last_traded_price"),
                // R4: actual source quote timestamp when Upstox provides one.
                // Never invent tickTs here — missing => parity marks unavailable.
                sourceTs = quoteObj.sourceQuoteTimestamp(),
                // B3: diagnostic only — last-trade time is not book-update time.
                lastTradeTs = quoteObj.lastTradeTimestamp(),
                responseKey = responseKey
            )
            out[instrumentKey] = quote
            out[responseKey] = quote
        }
        val exact = requestedKeys.filter { out.containsKey(it) }.toSet()
        requestedKeys.forEach { key ->
            if (!out.containsKey(key)) {
                out.entries.firstOrNull { it.key.endsWith(key) || key.endsWith(it.key) }?.let { out[key] = it.value }
            }
        }
        return ParsedQuotes(out, exact)
    }

    private fun enqueueRows(rows: JSONArray) {
        // B1.1: identity is fixed at enqueue from the final queued content
        // (after quote_refresh / mark_failure_episode annotations were added).
        ensurePositionTickIdentities(rows)
        synchronized(PositionTickQueueLock) { enqueueRowsLocked(rows) }
    }

    private fun enqueueRowsLocked(rows: JSONArray) {
        // B1.1 R2: shared atomic queue + overflow/tracking transition (caller holds PositionTickQueueLock).
        val c = admitAndCommitPositionTicksLocked(SharedPrefsPositionTickKv(prefs), rows, MAX_PENDING_TICKS, durable = false)
        if (c.overflowed) {
            Log.w(
                TAG,
                "Position tick queue overflow: admitted=${c.admitted} rejected=${c.rejected} " +
                    "pending=${c.pending} max=$MAX_PENDING_TICKS tracking_complete=false"
            )
            LogBuffer.add(
                'W',
                TAG,
                "POSITION_TICK_QUEUE_OVERFLOW: admitted=${c.admitted} rejected=${c.rejected} " +
                    "pending=${c.pending} max=$MAX_PENDING_TICKS " +
                    "rejected_total=${c.rejectedTotal} tracking_complete=false"
            )
        }
    }

    private fun isMarketSessionActive(): Boolean {
        val cal = Calendar.getInstance(IST)
        val minutes = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        return minutes in MARKET_OPEN_MINUTES..SessionClock.pollCloseMinute(istDateString(System.currentTimeMillis()))
    }

    private fun isAtOrAfterPolicyEod(): Boolean {
        val cal = Calendar.getInstance(IST)
        val minutes = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        return minutes >= POLICY_EOD_MINUTES
    }

    private fun istSessionDate(): String = IST_DATE_FORMAT.get().format(Date())

    private fun isoUtcNow(): String = UTC_DATE_FORMAT.get().format(Date())


    /**
     * Live shadow-exit alerts. Dual path with brain.py position alerts for now —
     * notify only on (tradeId, shadowAction) transitions, with a per-class cooldown
     * against rapid flapping between recommendations.
     *
     * The cooldown anchor is keyed by alert class and is deliberately NOT cleared
     * when the position returns to HOLD. b460 cleared the whole state on every HOLD
     * tick, so `lastAction` was empty on the next SHADOW tick and the old
     * `lastAction.isNotEmpty()` guard skipped the throttle entirely. Measured against
     * production position_ticks, HOLD->SHADOW was the *only* transition that ever
     * occurred (6 per trade on 2026-09-10, 0 SHADOW->other-SHADOW across both
     * sessions), so the throttle was unreachable and 2026-09-10 would have produced
     * 24 alerts across four open positions — five of six per trade being
     * SHADOW_DEGRADED with a null P&L.
     */
    /**
     * Implied-EV v1.2 acceptance (user tap, Paper only): fetch FRESH executable quotes for the decided legs
     * and let Python revalidate validity window, price tolerance, duplicates, max-2, EV, fees, risk and
     * capital. The result (never a fill at the old decision prices) is stored for the PWA to poll.
     */
    private fun captureEvAcceptance(requestId: String, sessionDate: String, decisionId: String) {
        val store = getSharedPreferences(EV_ACCEPT_PREFS, MODE_PRIVATE)
        fun done(o: JSONObject) {
            store.edit().putString(requestId, o.put("request_id", requestId)
                .put("created_ms", System.currentTimeMillis()).toString()).commit()
        }
        try {
            EvAcceptance.pruneRequests(store, System.currentTimeMillis())
            val dir = EvExperiment.stateDir(filesDir)
            val slotFile = java.io.File(dir, "slot_NF_$sessionDate.json")
            val ctx = (if (slotFile.exists()) JSONObject(slotFile.readText()) else JSONObject()).optJSONObject("acceptance_context")
                ?: return done(JSONObject().put("status", "REJECTED").put("reason", "NO_DECIDED_SLOT"))
            val legs = ctx.optJSONArray("legs") ?: JSONArray()
            val keys = (0 until legs.length()).mapNotNull { legs.optJSONObject(it)?.optString("instrument_key")?.ifBlank { null } }
            val fetch = fetchQuotesWithFallback(keys)
            val receiptMs = System.currentTimeMillis()
            // Codex R2: SOURCE-timed, exact-key quotes; receipt time is kept separately and never substituted.
            val adapted = RuleBQuoteAdapter.adapt(keys, keySourceQuotes(keys, fetch), receiptMs, fetch.fetchStatus)
            val raw = EvAcceptance.prepare(dir, sessionDate, decisionId, adapted.acceptanceQuotesJson(), receiptMs, prefs)
            val res = JSONObject(raw)
            done(res.put("quote_fetch_status", fetch.fetchStatus).put("quote_adapter", adapted.toJson())
                .put("receipt_ms", receiptMs))
            LogBuffer.add('I', TAG, "EV12_PREPARE: request=$requestId session=$sessionDate status=${res.optString("status")} " +
                "reason=${res.optString("reason")}")
        } catch (e: Exception) {
            done(JSONObject().put("status", "FAILED").put("reason", "ACCEPT_INTERNAL_ERROR:${e.javaClass.simpleName}"))
        }
    }

    /** Experiment trades: the row's policy is the experiment's; the legacy result survives as diagnostics only. */
    private fun publishExperimentPolicy(row: JSONObject, action: String, reason: String) {
        val trace = row.optJSONObject("policy_trace_json") ?: JSONObject().also { row.put("policy_trace_json", it) }
        trace.put("legacy_policy_informational", JSONObject()
            .put("action", row.optString("policy_action")).put("reason", row.optString("policy_reason"))
            .put("actionable", false).put("note", "experiment trade: TP/SL/EOD are diagnostics, never alerts"))
        trace.put("authoritative_policy", action)
        row.put("policy_action", action)
        row.put("policy_reason", reason)
    }

    /**
     * Rule B step for one Paper trade (Codex R2). Legs are the FROZEN entry legs; quotes pass the shared adapter
     * (exact key, source time, freshness, inter-leg skew). Receipt time is kept separately and never used as a
     * quote time.
     */
    private fun stepRuleB(trade: JSONObject, fetch: QuoteFetch, row: JSONObject): RuleBExitPolicy.Step? {
        val tradeId = trade.optStringAny("id").trim()
        val es = RuleBExitPolicy.policyOf(trade) ?: return null
        val dir = EvExperiment.stateDir(filesDir)
        val tradeLegs = extractLegs(trade).mapNotNull { l -> l.instrumentKey?.takeIf { it.isNotBlank() }?.let {
            RuleBExitPolicy.Leg(if (l.closeSide == CloseSide.BUY_TO_CLOSE) -1 else 1, it) } }
        val frozen = RuleBQuoteAdapter.frozenLegs(es)
        fun fail(status: String): RuleBExitPolicy.Step? {
            row.optJSONObject("policy_trace_json")?.put("rule_b", JSONObject().put("status", status))
            return RuleBExitPolicy.Step(RuleBFillLedger.stateOf(dir, tradeId) ?: "OPEN", "NONE", status)
        }
        if (frozen == null) return fail("POLICY_FROZEN_LEGS_MISSING")
        if (!RuleBQuoteAdapter.legsMatch(frozen, tradeLegs)) return fail("POLICY_LEG_MISMATCH")
        val pos = RuleBExitPolicy.Position(
            es.optString("position_policy_id"), RuleBFillLedger.stateOf(dir, tradeId) ?: "OPEN",
            es.optString("planned_exit_session"), es.optString("expiry"), frozen)
        if (pos.plannedExitSession.isBlank() || pos.expiry.isBlank()) return fail("POLICY_FIELDS_MISSING")
        val receiptMs = System.currentTimeMillis()
        val tsIso = java.time.Instant.ofEpochMilli(receiptMs).atOffset(java.time.ZoneOffset.ofHoursMinutes(5, 30)).toString()
        val keys = frozen.map { it.instrumentKey }
        val adapted = RuleBQuoteAdapter.adapt(keys, keySourceQuotes(keys, fetch), receiptMs, fetch.fetchStatus)
        val step = RuleBExitPolicy.step(pos, RuleBExitPolicy.Tick(tsIso, adapted.policyQuotes()))
        val changed = RuleBFillLedger.record(dir, tradeId, es.optString("ev_decision_id").ifBlank { null }, step, receiptMs)
        if (changed && step.fill != null) {
            // R4: net economics with the dated canonical fee model, computed once at fill time and journaled
            val fillJson = RuleBExitPolicy.stepToJson(step).getJSONObject("fill").toString()
            val econ = try { JSONObject(EvAcceptance.closeEconomics(dir, es.optString("ev_decision_id"), fillJson,
                es.optJSONObject("entry_fill")?.toString())) } catch (e: Exception) {
                JSONObject().put("status", "UNKNOWN").put("reason", "ECONOMICS_PARSE") }
            RuleBFillLedger.putEconomics(dir, tradeId, econ)
        }
        row.optJSONObject("policy_trace_json")?.put("rule_b", JSONObject().put("policy_id", RuleBExitPolicy.POLICY_ID)
            .put("state", step.state ?: JSONObject.NULL).put("action", step.action).put("reason", step.reason)
            .put("ledger_changed", changed).put("quote_adapter", adapted.toJson()))
        if (changed) LogBuffer.add('I', TAG, "RULE_B: trade=$tradeId action=${step.action} state=${step.state} reason=${step.reason}")
        return step
    }

    private fun keySourceQuotes(keys: List<String>, quoteFetch: QuoteFetch): Map<String, LegSourceQuote> =
        keys.associateWith { key ->
            val q = quoteFetch.quotes[key]
            LegSourceQuote(key, q != null, quoteFetch.exactKeys.contains(key), q?.responseKey, q?.bid, q?.ask,
                q?.sourceTs, q?.lastTradeTs)
        }

    private fun maybeNotifyShadowExit(
        row: JSONObject,
        trade: JSONObject,
        action: String = row.optString("policy_action", "HOLD")
    ) {
        val tradeId = row.optString("trade_id", "").ifBlank { trade.optStringAny("id") }
        if (tradeId.isBlank()) return
        val sessionDate = row.optString("session_date", "")
        val lastActionKey = "$SHADOW_LAST_ACTION_PREFIX$tradeId"
        val expiryReminder = action == "SHADOW_MANUAL_EXPIRY"
        if (!action.startsWith("SHADOW_")) {
            // Clearing the state marker lets a genuine re-entry alert again. The
            // cooldown anchor below must survive this, otherwise the throttle is
            // bypassed by exactly the HOLD-interleaved flapping it exists to damp.
            if (prefs.contains(lastActionKey)) {
                prefs.edit().remove(lastActionKey).apply()
            }
            return
        }

        val alertClass = shadowAlertClass(action)
        if (alertClass.isEmpty()) return

        val now = System.currentTimeMillis()
        val lastAction = prefs.getString(lastActionKey, "") ?: ""
        if (!expiryReminder && action == lastAction) return

        val lastNotifyMsKey = "$SHADOW_LAST_NOTIFY_MS_PREFIX${alertClass}_$tradeId"
        val lastNotifyMs = prefs.getLong(lastNotifyMsKey, 0L)
        // The expiry date is fixed for this exact contract. A successful reminder is once per trade.
        if (expiryReminder && lastNotifyMs > 0L) return
        val cooldownMs = if (action in SHADOW_EXIT_ACTIONS) {
            SHADOW_EXIT_NOTIFY_COOLDOWN_MS
        } else {
            SHADOW_DEGRADED_NOTIFY_COOLDOWN_MS
        }
        if (lastNotifyMs > 0L && now - lastNotifyMs < cooldownMs) {
            // Deliberately does not record lastAction: if the condition persists,
            // the alert must fire as soon as the cooldown expires.
            LogBuffer.add(
                'I',
                TAG,
                "SHADOW_EXIT_NOTIFY_THROTTLED: trade=$tradeId action=$action class=$alertClass " +
                    "prev=$lastAction sinceMs=${now - lastNotifyMs}"
            )
            return
        }

        val indexKey = row.optString("index_key", trade.optStringAny("index_key", "indexKey", "index"))
        val strategy = row.optString("strategy_type", trade.optStringAny("strategy_type", "strategyType"))
        val label = listOf(indexKey, strategy).filter { it.isNotBlank() }.joinToString(" ").ifBlank { tradeId }
        val (title, body, notifType) = shadowExitNotificationContent(action, label, row) ?: return

        val delivery = try {
            NotificationHelper.send(this, title, body, notifType, "positions")
        } catch (t: Throwable) {
            NotificationHelper.DeliveryResult(true, false, "NOTIFY_FAILED", t.javaClass.simpleName)
        }
        // B3 item 7 + owner decision 1: decision, attempt and OS post are distinct.
        // Paper AND Real consume the transition/cooldown only on an OS-accepted
        // post; every failure stays retryable (see shadowAlertAttemptConsumes).
        val isPaper = trade.optBoolean("paper", false)
        val deliveryClass = classifyNotificationDelivery(delivery.outcome, delivery.postedToOs)
        val consumed = shadowAlertAttemptConsumes(deliveryClass)
        val ledger = recordShadowDeliveryAttempt(
            readShadowDeliveryLedger(), tradeId, action, sessionDate, isPaper,
            deliveryClass, delivery.outcome, delivery.detail, consumed, now
        )
        val editor = prefs.edit().putString(PREF_SHADOW_DELIVERY_LEDGER, ledger.toString())
        if (consumed) {
            if (!expiryReminder) editor.putString(lastActionKey, action)
            editor.putLong(lastNotifyMsKey, now)
        }
        editor.apply()
        val line = "SHADOW_EXIT_NOTIFY: trade=$tradeId action=$action class=$alertClass " +
            "outcome=${delivery.outcome} delivery=$deliveryClass paper=$isPaper consumed=$consumed " +
            "event=${shadowDeliveryEventId(tradeId, action, sessionDate)}"
        Log.i(TAG, line)
        LogBuffer.add(if (delivery.postedToOs) 'I' else 'W', TAG, line)
    }

    private inner class PaperQuoteRefresh(
        val plan: QuoteRefreshPlan,
        val status: String,
        val original: QuoteFetch,
        val mergedQuotes: Map<String, Quote>,
        val mergedExact: Set<String>,
        val replacedKeys: List<String>,
        val valuationTs: String,
        val firstAttemptReasons: Map<String, List<String>>,
        val firstReceiptTs: String
    ) {
        fun fetchForTrade(tradeKeys: List<String>): QuoteFetch = original.copy(
            quotes = mergedQuotes,
            exactKeys = mergedExact,
            fetchStatus = mergedFetchStatus(original.fetchStatus, status, tradeKeys, replacedKeys)
        )

        fun traceFor(tradeId: String): JSONObject = JSONObject().apply {
            val requested = plan.requestedByTrade[tradeId].orEmpty()
            put("contract", QUOTE_REFRESH_CONTRACT)
            put("paper_only", true)
            put("attempted", true)
            put("requests_this_tick", QUOTE_REFRESH_MAX_REQUESTS_PER_TICK)
            put("requested_keys", org.json.JSONArray(requested))
            put("replaced_keys", org.json.JSONArray(requested.filter { it in replacedKeys }))
            put("refresh_status", status)
            put("plan_truncated", plan.truncated)
            put("max_keys", QUOTE_REFRESH_MAX_KEYS)
            put("first_attempt_receipt_ts", firstReceiptTs)
            put("refreshed_receipt_ts", valuationTs)
            put("first_attempt_reasons", org.json.JSONArray(firstAttemptReasons[tradeId].orEmpty().take(12)))
        }
    }

    /** Per-leg quote validity of one Paper trade against [quoteFetch], or null if it cannot be assessed. */
    private fun paperQuoteValidity(trade: JSONObject, quoteFetch: QuoteFetch, receiptTs: String): PositionQuoteValidity? {
        val lotMeta = resolvePositionTickLotMeta(trade) ?: return null
        val strategyType = trade.optStringAny("strategy_type", "strategyType")
        val legs = extractLegs(trade)
        val valuation = valuePositionTick(
            strategyType = strategyType,
            legs = legs,
            quotes = legs.mapNotNull { leg ->
                leg.instrumentKey?.let { k -> quoteFetch.quotes[k]?.let { k to LegQuote(it.bid, it.ask, it.ltp) } }
            }.toMap(),
            isCredit = isCreditTrade(trade, strategyType),
            entryPremium = trade.optDoubleAny("entry_premium", "entryPremium", "net_premium", "netPremium"),
            maxProfit = trade.optDoubleAny("max_profit", "maxProfit"),
            maxLoss = trade.optDoubleAny("max_loss", "maxLoss"),
            lotSize = lotMeta.lotSize
        )
        return validatePositionQuotes(
            requiredLegKeys = legs.map { it.instrumentKey },
            structureStatus = valuation.structure.status,
            bookStatusByKey = valuation.legValuations
                .mapNotNull { lv -> lv.leg.instrumentKey?.let { it to lv.quoteStatus } }
                .toMap(),
            quotes = legSourceQuotes(legs, quoteFetch),
            receiptTsIso = receiptTs,
            expiry = positionTradeExpiry(trade),
            quantityUnits = lotMeta.lotSize,
            quantityAuthoritative = lotMeta.authoritative,
            fetchStatus = quoteFetch.fetchStatus
        )
    }

    /**
     * B3 item 3: at most one extra quote request per tick, for at most
     * QUOTE_REFRESH_MAX_KEYS keys, covering only the refreshable invalid legs of
     * Paper marks. Returns null (no request) when nothing qualifies.
     */
    private fun maybeRefreshPaperInvalidLegs(
        trades: List<JSONObject>,
        quoteFetch: QuoteFetch,
        receiptTs: String
    ): PaperQuoteRefresh? {
        val invalidByTrade = linkedMapOf<String, List<String>>()
        val reasonsByTrade = mutableMapOf<String, List<String>>()
        trades.filter { it.optBoolean("paper", false) }.forEach { trade ->
            val tid = trade.optStringAny("id").trim()
            if (tid.isEmpty()) return@forEach
            val validity = try { paperQuoteValidity(trade, quoteFetch, receiptTs) } catch (_: Exception) { null }
                ?: return@forEach
            val keys = refreshableInvalidLegKeys(validity)
            if (keys.isNotEmpty()) {
                invalidByTrade[tid] = keys
                reasonsByTrade[tid] = validity.reasons
            }
        }
        val plan = planQuoteRefresh(invalidByTrade)
        if (plan.keys.isEmpty()) return null
        try { Thread.sleep(QUOTE_REFRESH_DELAY_MS) } catch (_: InterruptedException) { }
        val refreshed = fetchQuotesWithFallback(plan.keys)
        val refreshedTs = isoUtcNow()
        val (quotes, exact, replaced) = mergeRefreshedLegQuotes(
            quoteFetch.quotes, quoteFetch.exactKeys,
            refreshed.quotes, refreshed.exactKeys, plan.keys
        )
        val line = "POSITION_QUOTE_REFRESH: keys=${plan.keys.size} replaced=${replaced.size} " +
            "status=${refreshed.fetchStatus} trades=${plan.requestedByTrade.size} truncated=${plan.truncated}"
        Log.i(TAG, line)
        LogBuffer.add(if (refreshed.fetchStatus == "OK") 'I' else 'W', TAG, line)
        return PaperQuoteRefresh(
            plan, refreshed.fetchStatus, quoteFetch, quotes, exact, replaced,
            refreshedTs, reasonsByTrade, receiptTs
        )
    }

    /**
     * B3 item 3 (Paper only): one escalation notice per persistent mark-failure
     * episode, with a durable identity; a failed post stays retryable.
     */
    private fun maybeEscalatePersistentMarkFailure(row: JSONObject, trade: JSONObject, sessionDate: String) {
        if (!trade.optBoolean("paper", false)) return
        val tradeId = row.optString("trade_id", "").ifBlank { trade.optStringAny("id") }.trim()
        if (tradeId.isEmpty()) return
        val trust = row.optJSONObject("policy_trace_json")?.optJSONObject("mark_trust")
        val untrusted = trust?.optString("state", "") == TRUST_UNTRUSTED
        val cause = trust?.optString("cause", "")?.takeIf { it.isNotBlank() && it != "null" }
        val now = System.currentTimeMillis()
        val all = readMarkFailureEpisodes()
        val prev = all.optJSONObject(tradeId)
        val step = advanceMarkFailureEpisode(prev, tradeId, sessionDate, untrusted, cause, now)
        var state = step.state
        if (step.shouldEscalate && state != null) {
            val label = listOf(
                row.optString("index_key", ""), row.optString("strategy_type", "")
            ).filter { it.isNotBlank() }.joinToString(" ").ifBlank { tradeId }
            val (title, body) = markFailureEscalationText(label, state)
            val delivery = try {
                NotificationHelper.send(this, title, body, "warning", "positions")
            } catch (t: Throwable) {
                NotificationHelper.DeliveryResult(true, false, "NOTIFY_FAILED", t.javaClass.simpleName)
            }
            val deliveryClass = classifyNotificationDelivery(delivery.outcome, delivery.postedToOs)
            state = recordMarkFailureEscalationAttempt(state, deliveryClass, now)
            val ledger = recordShadowDeliveryAttempt(
                readShadowDeliveryLedger(), tradeId, "MARK_FAILURE_ESCALATION", sessionDate, true,
                deliveryClass, delivery.outcome, state.optString("episode_id", ""),
                deliveryClass == DELIVERY_POSTED, now
            )
            prefs.edit().putString(PREF_SHADOW_DELIVERY_LEDGER, ledger.toString()).apply()
            val line = "MARK_FAILURE_ESCALATION: trade=$tradeId episode=${state.optString("episode_id")} " +
                "ticks=${state.optInt("consecutive_ticks")} observed_ms=${state.optLong("observed_failure_ms")} " +
                "cause=$cause outcome=${delivery.outcome} delivery=$deliveryClass"
            Log.w(TAG, line)
            LogBuffer.add('W', TAG, line)
        }
        if (step.episodeClosed) {
            LogBuffer.add('I', TAG, "MARK_FAILURE_EPISODE_CLOSED: trade=$tradeId episode=${prev?.optString("episode_id")}")
        }
        if (state != null) {
            all.put(tradeId, state)
            row.optJSONObject("policy_trace_json")?.put("mark_failure_episode", JSONObject(state.toString()))
        } else {
            all.remove(tradeId)
        }
        if (state != null || step.episodeClosed) {
            prefs.edit().putString(PREF_MARK_FAILURE_EPISODES, pruneMarkFailureEpisodes(all, null).toString()).apply()
        }
    }

    private fun readMarkFailureEpisodes(): JSONObject = try {
        JSONObject(prefs.getString(PREF_MARK_FAILURE_EPISODES, "{}") ?: "{}")
    } catch (_: Exception) {
        JSONObject()
    }

    private fun readShadowDeliveryLedger(): JSONObject = try {
        JSONObject(prefs.getString(PREF_SHADOW_DELIVERY_LEDGER, "{}") ?: "{}")
    } catch (_: Exception) {
        JSONObject()
    }

    private fun buildNotification() =
        NotificationCompat.Builder(this, NOTIFICATION_CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("Market Radar position capture")
            .setContentText("Shadow position ticks active")
            .setOngoing(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .also {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    val manager = getSystemService(NotificationManager::class.java)
                    manager.createNotificationChannel(
                        NotificationChannel(
                            NOTIFICATION_CHANNEL_ID,
                            "Position capture",
                            NotificationManager.IMPORTANCE_LOW
                        )
                    )
                }
            }
            .build()

    private fun isCreditTrade(trade: JSONObject, strategyType: String): Boolean {
        if (trade.has("is_credit")) return trade.optBoolean("is_credit", false)
        if (trade.has("isCredit")) return trade.optBoolean("isCredit", false)
        val normalized = strategyType.uppercase(Locale.US)
        return normalized == "BULL_PUT" ||
            normalized == "BEAR_CALL" ||
            normalized == "IRON_CONDOR" ||
            normalized == "SELL_PREMIUM"
    }

    /* PositionLeg / CloseSide live at file level (bottom of this file) so the
       structure validator that consumes them can be unit-tested. */

    private data class Quote(
        val bid: Double?,
        val ask: Double?,
        val ltp: Double?,
        val sourceTs: String? = null,
        val lastTradeTs: String? = null,
        val responseKey: String? = null
    )

    /**
     * B3: [quotes] keeps the legacy lookup (including the historical fuzzy suffix
     * match) so Real valuation is byte-identical. [exactKeys] records which
     * requested keys were matched exactly; [fetchStatus] records request/auth
     * failures that previously collapsed silently into an empty map.
     */
    private data class QuoteFetch(
        val authSource: String,
        val quotes: Map<String, Quote>,
        val exactKeys: Set<String> = emptySet(),
        val fetchStatus: String = "OK",
        val requestedKeys: Int = 0
    )

    private data class ParsedQuotes(val quotes: Map<String, Quote>, val exactKeys: Set<String>)

    private data class FetchAttempt(val parsed: ParsedQuotes?, val status: String)

    private data class RunningState(val mae: Double?, val mfe: Double?)

    private data class PolicyDecision(val action: String, val reason: String, val trace: JSONObject)

    companion object {
        private const val TAG = "PositionTickService"
        const val ACTION_POSITION_MARK_TICK = "com.marketradar.POSITION_MARK_TICK"
        const val ACTION_CAPTURE_PAPER_CLOSE_QUOTE = "com.marketradar.CAPTURE_PAPER_CLOSE_QUOTE"
        const val ACTION_EV_ACCEPT = "com.marketradar.EV12_ACCEPT"
        const val EXTRA_EV_REQUEST_ID = "ev_request_id"
        const val EXTRA_EV_SESSION_DATE = "ev_session_date"
        const val EXTRA_EV_DECISION_ID = "ev_decision_id"
        const val EV_ACCEPT_PREFS = "ev_v12_acceptance"
        const val ACTION_PAPER_CLOSE_QUOTE_READY = "com.marketradar.PAPER_CLOSE_QUOTE_READY"
        const val EXTRA_PAPER_CLOSE_REQUEST_ID = "paper_close_request_id"
        const val EXTRA_PAPER_CLOSE_TRADE_ID = "paper_close_trade_id"
        const val PAPER_CLOSE_SOURCE = "P1_REST_60S_MANUAL_CLOSE"
        const val PAPER_CLOSE_QUOTE_TTL_MS = 30_000L

        /**
         * The accepted close quote now publishes its own legs, so gross P&L, fees and the saved
         * evidence can all be priced from ONE bundle instead of the caller supplying a second
         * (stale) one. See TickValuation.closeLegQuotesJson for the defect this closes.
         */
        const val PAPER_CLOSE_BUNDLE_CONTRACT =
            "paper_close_bundle_v1_one_accepted_quote_for_pnl_fees_and_evidence"
        const val PAPER_CLOSE_TRADE_NOT_FOUND = "TRADE_NOT_FOUND"
        const val PAPER_CLOSE_PAPER_ONLY = "PAPER_ONLY"
        const val PAPER_CLOSE_MARKET_SESSION_INACTIVE = "MARKET_SESSION_INACTIVE"
        const val PAPER_CLOSE_LOT_AUTHORITY_UNRESOLVED = "LOT_AUTHORITY_UNRESOLVED"
        const val PAPER_CLOSE_STRUCTURE_INVALID = "STRUCTURE_INVALID"
        const val PAPER_CLOSE_INSTRUMENT_KEY_MISSING = "INSTRUMENT_KEY_MISSING"
        const val PAPER_CLOSE_QUOTE_INCOMPLETE = "QUOTE_INCOMPLETE"
        const val PAPER_CLOSE_CROSSED_QUOTE = "CROSSED_QUOTE"
        const val PAPER_CLOSE_NON_POSITIVE_EXECUTABLE_QUOTE = "NON_POSITIVE_EXECUTABLE_QUOTE"
        const val PAPER_CLOSE_VALUATION_NOT_ACCEPTED = "VALUATION_NOT_ACCEPTED"
        const val PAPER_CLOSE_QUOTE_SOURCE_INVALID = "QUOTE_SOURCE_INVALID"
        const val PAPER_CLOSE_INTERNAL_ERROR = "INTERNAL_ERROR"
        private const val PREFS_NAME = "market_radar"
        private const val PREF_OPEN_TRADES = "open_trades"
        private const val PREF_DAILY_TOKEN = "auth_token"
        private const val PREF_ANALYTICS_ENABLED = "position_tick_analytics_enabled"
        private const val PREF_ANALYTICS_TOKEN = "upstox_analytics_token"
        private const val PREF_ANALYTICS_TOKEN_ALT = "analytics_token"
        private const val PREF_PENDING_QUEUE = PREF_POSITION_TICK_PENDING_QUEUE
        private const val PREF_RUNNING_STATE = "position_tick_running_state"
        private const val PREF_DROPPED_TICK_COUNT = "position_tick_dropped_count"
        /** True while new ticks were refused because the bounded queue is full. */
        private val PREF_OVERFLOW_ACTIVE = PREF_POSITION_TICK_OVERFLOW_ACTIVE
        /** Cumulative count of ticks refused at enqueue (never silently deleted). */
        private val PREF_OVERFLOW_REJECTED_COUNT = PREF_POSITION_TICK_OVERFLOW_REJECTED_COUNT
        /** False after overflow refuses new ticks until explicitly restored. */
        private val PREF_TRACKING_COMPLETE = PREF_POSITION_TICK_TRACKING_COMPLETE
        private const val PREF_FGS_BLOCKED_UNTIL_MS = "position_tick_fgs_blocked_until_ms"
        private const val PREF_FGS_BLOCKED_COUNT = "position_tick_fgs_blocked_count"
        private const val NOTIFICATION_CHANNEL_ID = "position_tick_capture"
        private const val NOTIFICATION_ID = 23018
        private const val SOURCE = "P1_REST_60S"
        /**
         * Bumped whenever the valuation guards change, so a production row proves which
         * logic wrote it. v2 validates leg roles/uniqueness (not just count), rejects a
         * zero executable price contradicted by a positive LTP, and records bound
         * breaches as anomalies rather than nulling P&L. v3 extracts valuation into the
         * pure, directly-testable valuePositionTick(); adds explicit crossed-quote
         * detection; makes raw_executable_mark all-or-nothing (never a partial sum);
         * stops excluding bound anomalies from running MAE/MFE (EXTREMA_CONTRACT: every
         * accepted valuation contributes); and reports an UNSUPPORTED strategy as
         * STRUCTURE_UNCHECKED rather than letting it reach valuation_quality=OK. v4
         * restores the complete bid/ask requirement for accepted marks and requires
         * every strategy leg before raw_mark_complete can be true.
         */
        internal const val POSITION_TICK_GUARDS_VERSION = "position_tick_guards_v4_complete_book_position"
        private const val TICK_MS = 60_000L
        /**
         * Suppress repeat shadow alerts per (trade, alert class). Anchors are kept
         * separate so a SHADOW_DEGRADED notice never consumes the exit cooldown.
         */
        private const val SHADOW_EXIT_NOTIFY_COOLDOWN_MS = 10 * 60 * 1000L
        private const val SHADOW_DEGRADED_NOTIFY_COOLDOWN_MS = 60 * 60 * 1000L

        // Single definition of the per-trade key shapes so the writer and the
        // pruner cannot drift apart and leak keys the pruner no longer recognises.
        // Written by MarketWatchService from brain.py's position_exit_thresholds.
        // Max age mirrors brain.POSITION_EXIT_THRESHOLD_MAX_AGE_MS — polls are 5
        // minutes apart, so this tolerates a couple of missed polls before the
        // fixed constants take over again.
        private const val PREF_POSITION_EXIT_THRESHOLDS = "position_exit_thresholds"
        private const val POSITION_EXIT_THRESHOLD_MAX_AGE_MS = 20 * 60 * 1000L

        private const val PREF_SHADOW_DELIVERY_LEDGER = "shadow_delivery_ledger_v1"
        // One spelling, shared with validatedExtremaFor() so the reader and the writer cannot drift.
        private const val PREF_TRUSTED_EXTREMA_STATE = PREF_TRUSTED_EXTREMA_BLOB
        // B3 item 3: Paper persistent mark-failure episodes (one bounded blob).
        private const val PREF_MARK_FAILURE_EPISODES = "position_mark_failure_episodes_v1"
        private const val SHADOW_LAST_ACTION_PREFIX = "shadow_last_action_"
        private const val SHADOW_LAST_NOTIFY_MS_PREFIX = "shadow_last_notify_ms_"
        private val SHADOW_ALERT_CLASSES = SHADOW_ALERT_CLASS_BY_ACTION.values.toSet()
        private const val JITTER_MS = 5_000L
        private const val MAX_PENDING_TICKS = POSITION_TICK_MAX_PENDING
        private const val FGS_BLOCKED_BASE_BACKOFF_MS = 10 * 60 * 1000L
        private const val FGS_BLOCKED_MAX_BACKOFF_MS = 30 * 60 * 1000L
        // Shared schedule (G4): policy exit intent = 15:15; native session
        // close = 15:40; Python readiness helper = 15:30. Do not randomly
        // change these windows. Net-basis alignment is a new policy version
        // (PositionExitPolicy); live SHADOW_* still uses PositionPolicyV1.
        private const val MARKET_OPEN_MINUTES = 9 * 60 + 15
        // date-aware via SessionClock: 15:40 to 2026-12-04, 15:45 from 2026-12-07 (expiring contract 15:30)
        private fun istDateString(epochMs: Long): String =
            java.text.SimpleDateFormat("yyyy-MM-dd", java.util.Locale.US).apply { timeZone = TimeZone.getTimeZone("Asia/Kolkata") }.format(java.util.Date(epochMs))
        private const val POLICY_EOD_MINUTES = 15 * 60 + 15
        private val IST = TimeZone.getTimeZone("Asia/Kolkata")
        private val UTC = TimeZone.getTimeZone("UTC")
        private val IST_DATE_FORMAT = ThreadLocal.withInitial {
            SimpleDateFormat("yyyy-MM-dd", Locale.US).apply { timeZone = IST }
        }
        private val UTC_DATE_FORMAT = ThreadLocal.withInitial {
            SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US).apply { timeZone = UTC }
        }

        fun ensureRunning(context: Context) {
            val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            val open = try {
                JSONArray(prefs.getString(PREF_OPEN_TRADES, "[]") ?: "[]")
            } catch (_: Exception) {
                JSONArray()
            }
            // B1.1: capture eligibility (quotes/policy) is unchanged — open trade AND
            // regular session. Upload eligibility is separate: a non-empty queue
            // drains now even with no trade or outside the session.
            if (!positionTickCaptureEligible(open.length(), marketSessionActiveNow())) {
                PositionTickUploadRunner.request(context, PositionTickDrainTrigger.ENSURE_RUNNING_NO_CAPTURE)
                return
            }
            val blockedUntilMs = prefs.getLong(PREF_FGS_BLOCKED_UNTIL_MS, 0L)
            val remainingMs = (blockedUntilMs - System.currentTimeMillis()).coerceAtLeast(0L)
            if (remainingMs > 0L) {
                LogBuffer.add('W', TAG, "POSITION_TICK_START_BACKOFF_ACTIVE: remainingMs=$remainingMs")
                return
            }
            val intent = Intent(context.applicationContext, PositionTickService::class.java)
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    context.applicationContext.startForegroundService(intent)
                } else {
                    context.applicationContext.startService(intent)
                }
            } catch (t: Throwable) {
                Log.e(TAG, "POSITION_TICK_START_BLOCKED: ${t.javaClass.simpleName}: ${t.message}")
                LogBuffer.add('E', TAG, "POSITION_TICK_START_BLOCKED: ${t.javaClass.simpleName}: ${t.message}")
            }
        }

        private fun marketSessionActiveNow(): Boolean {
            val cal = Calendar.getInstance(IST)
            val minutes = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
            return minutes in MARKET_OPEN_MINUTES..SessionClock.pollCloseMinute(istDateString(System.currentTimeMillis()))
        }
    }
}

private fun JSONObject.optStringAny(vararg names: String, default: String = ""): String {
    names.forEach { name ->
        if (has(name) && !isNull(name)) {
            val value = optString(name, "")
            if (value.isNotBlank() && value != "null") return value
        }
    }
    return default
}

private fun JSONObject.optJSONObjectAny(vararg names: String): JSONObject? {
    names.forEach { name ->
        if (!has(name) || isNull(name)) return@forEach
        when (val raw = opt(name)) {
            is JSONObject -> return raw
            is String -> {
                val parsed = runCatching { JSONObject(raw) }.getOrNull()
                if (parsed != null) return parsed
            }
        }
    }
    return null
}

private fun JSONObject.optDoubleAny(vararg names: String): Double? {
    names.forEach { name ->
        if (has(name) && !isNull(name)) {
            val raw = opt(name)
            val value = when (raw) {
                is Number -> raw.toDouble()
                is String -> raw.trim().toDoubleOrNull()
                else -> null
            }
            if (value != null && value.isFinite()) return value
        }
    }
    return null
}

private fun JSONObject.optNullableDouble(name: String): Double? {
    if (!has(name) || isNull(name)) return null
    val raw = opt(name)
    return when (raw) {
        is Number -> raw.toDouble()
        is String -> raw.trim().toDoubleOrNull()
        else -> null
    }?.takeIf { it.isFinite() }
}

private fun JSONObject.putOptNumber(name: String, value: Double?) {
    if (value == null || !value.isFinite()) put(name, JSONObject.NULL) else put(name, value)
}

private fun JSONObject.bestDepthPrice(side: String): Double? {
    val depth = optJSONObject("depth") ?: return null
    val arr = depth.optJSONArray(side) ?: return null
    val first = arr.optJSONObject(0) ?: return null
    return first.optDoubleAny("price")
}

/** B3 diagnostic: Upstox last_trade_time (epoch ms string) → ISO UTC; never a validity gate. */
private fun JSONObject.lastTradeTimestamp(): String? {
    val raw = optStringAny("last_trade_time", "ltt").trim()
    if (raw.isEmpty() || raw == "null" || raw == "0") return null
    val asLong = raw.toLongOrNull() ?: return raw
    val millis = if (asLong < 100_000_000_000L) asLong * 1000L else asLong
    return java.time.Instant.ofEpochMilli(millis).toString()
}

internal data class PositionTickLotMeta(
    val lotSize: Double,
    val assumed: Boolean,
    val source: String,
    val contractLotSize: Double? = null,
    val numberOfLots: Double = 1.0,
    val numberOfLotsAssumed: Boolean = false,
    val numberOfLotsDefaultPolicy: String? = null,
    val lotTableVersion: String = ContractLotTable.VERSION_ID,
    val lotAsOf: String? = null,
    val authoritative: Boolean = false
)

internal fun resolvePositionTickLotMeta(trade: JSONObject): PositionTickLotMeta? {
    // Shared contract-specific table with Python contract_lot_table.py — never invent BNF.
    // R3.1: prefer explicit triplet (contract_lot_size, number_of_lots, quantity_units);
    // validate multiplication; fail closed on conflict. Legacy lot_size = TOTAL units.
    val indexRaw = trade.optStringAny("index_key", "indexKey", "index")
    val entrySnapshot = trade.optJSONObjectAny("entry_snapshot", "entrySnapshot") ?: JSONObject()
    val asOfText = trade.optStringAny("session_date", "sessionDate", "entry_date", "entryDate")
        .ifBlank { entrySnapshot.optStringAny("session_date", "sessionDate") }
    val asOf = try {
        if (asOfText.length >= 10) java.time.LocalDate.parse(asOfText.substring(0, 10)) else null
    } catch (_: Exception) { null }
    val expiryText = trade.optStringAny("expiry", "expiry_date", "expiryDate")
        .ifBlank { entrySnapshot.optStringAny("expiry", "expiry_date", "expiryDate") }
    val expiry = try {
        if (expiryText.length >= 10) java.time.LocalDate.parse(expiryText.substring(0, 10)) else null
    } catch (_: Exception) { null }
    val cycle = trade.optStringAny("expiry_cycle", "expiryCycle")
        .ifBlank { entrySnapshot.optStringAny("expiry_cycle", "expiryCycle") }
        .ifBlank { null }

    val tripletCls = trade.optDoubleAny("contract_lot_size", "contractLotSize")
        ?: entrySnapshot.optDoubleAny("contract_lot_size", "contractLotSize")
    val rawTripletLots = when {
        trade.has("number_of_lots") && !trade.isNull("number_of_lots") -> trade.opt("number_of_lots")
        entrySnapshot.has("number_of_lots") && !entrySnapshot.isNull("number_of_lots") -> entrySnapshot.opt("number_of_lots")
        trade.has("lots") && !trade.isNull("lots") -> trade.opt("lots")
        else -> null
    }
    val tripletLotsParsed = if (rawTripletLots != null) {
        ContractLotTable.parseNumberOfLots(rawTripletLots, allowMissingDefaultOne = false)
    } else null
    val tripletLots = tripletLotsParsed?.first
    val tripletQty = trade.optDoubleAny("quantity_units")
        ?: entrySnapshot.optDoubleAny("quantity_units")

    // Explicit triplet present → validate product, never silently substitute one lot.
    if (tripletCls != null || tripletLots != null || tripletQty != null) {
        val clsParsed = if (tripletCls != null) ContractLotTable.parsePositiveIntegralLot(tripletCls) else null
        if (tripletCls != null && clsParsed == null) return null
        if (rawTripletLots != null && (tripletLotsParsed == null || !tripletLotsParsed.second || tripletLots == null)) return null
        val qtyParsed = if (tripletQty != null) ContractLotTable.parsePositiveIntegralLot(tripletQty) else null
        if (tripletQty != null && qtyParsed == null) return null
        if (clsParsed != null && tripletLots != null && qtyParsed != null) {
            val expected = clsParsed.toLong() * tripletLots.toLong()
            if (expected != qtyParsed.toLong()) return null // fail closed on disagreement
            val identity = ContractLotTable.resolve(
                indexRaw,
                asOf = asOf,
                numberOfLots = tripletLots,
                expiry = expiry,
                expiryCycle = cycle,
                capturedContractLot = clsParsed.toDouble(),
                allowOperationalCurrent = asOf == null && expiry == null
            )
            if (!identity.resolved || identity.lotConflict || !identity.authoritative) return null
            return PositionTickLotMeta(
                lotSize = qtyParsed.toDouble(), // total units for P&L
                assumed = false,
                source = "entry_snapshot_triplet",
                contractLotSize = clsParsed.toDouble(),
                numberOfLots = tripletLots,
                numberOfLotsAssumed = identity.numberOfLotsAssumed,
                numberOfLotsDefaultPolicy = identity.numberOfLotsDefaultPolicy,
                lotTableVersion = identity.lotTableVersion,
                lotAsOf = identity.lotAsOf,
                authoritative = identity.authoritative
            )
        }
        if (clsParsed != null && tripletLots != null && qtyParsed == null) {
            val total = clsParsed.toLong() * tripletLots.toLong()
            val identity = ContractLotTable.resolve(
                indexRaw,
                asOf = asOf,
                numberOfLots = tripletLots,
                expiry = expiry,
                expiryCycle = cycle,
                capturedContractLot = clsParsed.toDouble(),
                allowOperationalCurrent = asOf == null && expiry == null
            )
            if (!identity.resolved || identity.lotConflict || !identity.authoritative) return null
            return PositionTickLotMeta(
                lotSize = total.toDouble(),
                assumed = false,
                source = "entry_snapshot_triplet_derived",
                contractLotSize = clsParsed.toDouble(),
                numberOfLots = tripletLots,
                numberOfLotsAssumed = identity.numberOfLotsAssumed,
                numberOfLotsDefaultPolicy = identity.numberOfLotsDefaultPolicy,
                lotTableVersion = identity.lotTableVersion,
                lotAsOf = identity.lotAsOf,
                authoritative = identity.authoritative
            )
        }
        // Partial/conflicting triplet without enough fields to derive safely → fail closed
        // rather than falling through to a one-lot substitute when any triplet field was present.
        if (tripletCls != null || (rawTripletLots != null && tripletLotsParsed?.second == true) || tripletQty != null) {
            // Allow fallthrough only when solely number_of_lots/lots was present (legacy path).
            if (tripletCls != null || tripletQty != null) return null
        }
    }

    val tradeLot = trade.optDoubleAny("lot_size", "lotSize")
    val entrySnapshotLot = entrySnapshot.optDoubleAny("lot_size", "lotSize")
    // Legacy lot_size = TOTAL position units (R3.1).
    val explicitTotalUnits = tradeLot ?: entrySnapshotLot ?: 0.0
    val rawLots = trade.opt("number_of_lots") ?: trade.opt("lots") ?: entrySnapshot.opt("number_of_lots")
    val lotsParsed = ContractLotTable.parseNumberOfLots(rawLots, allowMissingDefaultOne = true)
    val lotsCount = lotsParsed.first ?: return null
    if (!lotsParsed.second && rawLots != null) return null
    val capturedClsExplicit = trade.optDoubleAny("contract_lot_size", "contractLotSize")
        ?: entrySnapshot.optDoubleAny("contract_lot_size", "contractLotSize")
    val inVerifiedWindow = asOf != null || expiry != null
    // When legacy total units + lots are both present, derive per-contract for authority compare.
    val capturedCls = when {
        capturedClsExplicit != null -> capturedClsExplicit
        inVerifiedWindow && explicitTotalUnits > 0.0 && lotsCount > 0.0 -> {
            val derived = explicitTotalUnits / lotsCount
            ContractLotTable.parsePositiveIntegralLot(derived)?.toDouble()
        }
        else -> null
    }
    val dated = ContractLotTable.resolve(
        indexRaw,
        asOf = asOf,
        numberOfLots = if (rawLots == null || (rawLots is String && rawLots.isBlank())) null else lotsCount,
        expiry = expiry,
        expiryCycle = cycle,
        capturedContractLot = capturedCls,
        allowOperationalCurrent = asOf == null && expiry == null
    )
    if (dated.lotConflict) return null
    val lotSize = when {
        !inVerifiedWindow && explicitTotalUnits > 0.0 -> explicitTotalUnits
        else -> dated.lotSize ?: 0.0
    }
    if (lotSize <= 0.0) return null
    val source = when {
        (tradeLot ?: 0.0) > 0.0 -> "trade"
        (entrySnapshotLot ?: 0.0) > 0.0 -> "entry_snapshot"
        dated.resolved -> dated.lotSource
        else -> dated.lotSource
    }
    return PositionTickLotMeta(
        lotSize = lotSize,
        assumed = source !in setOf("trade", "entry_snapshot", "entry_snapshot_triplet", "entry_snapshot_triplet_derived"),
        source = source,
        contractLotSize = when {
            source in setOf("trade", "entry_snapshot") -> {
                if (lotsCount > 0.0) ContractLotTable.parsePositiveIntegralLot(lotSize / lotsCount)?.toDouble() else null
            }
            else -> dated.contractLotSize
        },
        numberOfLots = dated.numberOfLots,
        numberOfLotsAssumed = dated.numberOfLotsAssumed,
        numberOfLotsDefaultPolicy = dated.numberOfLotsDefaultPolicy,
        lotTableVersion = dated.lotTableVersion,
        lotAsOf = dated.lotAsOf,
        authoritative = dated.authoritative
    )
}

internal data class PositionLeg(
    val instrumentKey: String?,
    val side: String,
    val closeSide: CloseSide,
    val optionType: String?,
    val strike: Double?
)

internal enum class CloseSide { BUY_TO_CLOSE, SELL_TO_CLOSE }

internal fun computePositionTickCurrentPnl(
    entryPremium: Double,
    executableMarkValue: Double,
    isCredit: Boolean,
    lotSize: Double
): Double {
    return if (isCredit) {
        (entryPremium - executableMarkValue) * lotSize
    } else {
        (executableMarkValue - entryPremium) * lotSize
    }
}

// ---------------------------------------------------------------------------
// Published contracts. These strings are written into every tick's policy trace
// so a downstream reader knows exactly what was and was not asserted, without
// having to infer it from a status name.
// ---------------------------------------------------------------------------

/**
 * What structure validation does and does NOT cover.
 *
 * It asserts leg COUNT, leg ROLES (side + option type multiset) and instrument-key
 * UNIQUENESS. It does NOT validate strike geometry, expiry alignment, quantities, or
 * the relationship between the two short strikes - so it cannot distinguish an iron
 * butterfly from an iron condor, and `ROLES_OK` must never be read as "economically
 * valid structure".
 */
internal const val STRUCTURE_CONTRACT =
    "roles_count_keys_only_no_strike_or_expiry_geometry"

/**
 * What counts as an executable price.
 *
 * Requires finite bid and ask, a non-crossed book, and a strictly positive finite
 * side that must be traded to close - ask for a short leg, bid for a long leg -
 * independent of LTP. This matches the Python teacher contract
 * (`net_economics_v2_executable_quote_contract`); the Kotlin tick path did not
 * previously enforce it.
 *
 * Zero is not accepted as "worthless". Across 47,338 persisted legs, every one of the
 * four zero executable prices carried a positive LTP (83.05, 404.15 x2, 1010.0) and
 * none carried a zero LTP, so no genuinely worthless leg has ever been observed and
 * the strict rule costs nothing measurable. If one appears it degrades that tick
 * rather than pricing the leg at nothing - the conservative direction.
 */
internal const val QUOTE_CONTRACT =
    "finite_two_sided_non_crossed_book_plus_strictly_positive_executable_side_independent_of_ltp"

/**
 * Which marks contribute to running MAE/MFE.
 *
 * Observed extrema: every ACCEPTED valuation contributes, with no further filtering.
 * A rejected valuation yields no P&L and therefore cannot reach the extrema. Bound
 * anomalies are recorded but do NOT censor the extrema - censoring there while
 * deliberately not vetoing P&L would be two different levels of trust in one check.
 */
internal const val EXTREMA_CONTRACT = "observed_every_accepted_valuation_no_exclusions"

internal const val STRUCTURE_ROLES_OK = "ROLES_OK"
internal const val STRUCTURE_LEGS_MISSING = "LEGS_MISSING"
internal const val STRUCTURE_ROLES_INVALID = "ROLES_INVALID"
internal const val STRUCTURE_UNSUPPORTED = "UNSUPPORTED"

/**
 * Outcome of validating a resolved leg set against its declared strategy.
 *
 * [status] is one of:
 *  - [STRUCTURE_ROLES_OK]       - count, roles and key uniqueness all matched.
 *                                 NOT a statement about strike or expiry geometry.
 *  - [STRUCTURE_LEGS_MISSING]   - supported strategy, fewer legs than required
 *  - [STRUCTURE_ROLES_INVALID]  - wrong roles, duplicate instruments, or extra legs
 *  - [STRUCTURE_UNSUPPORTED]    - strategy not in the supported set; nothing asserted
 *
 * The names deliberately avoid "COMPLETE"/"VALID" so that no reader can mistake a
 * role check for an economic one. See [STRUCTURE_CONTRACT].
 */
internal data class StructureCheck(
    val status: String,
    val expected: Int?,
    val actual: Int,
    val problems: List<String>
)

/** A raw quote for one leg, as returned by the market-data fetch. */

/**
 * R5: extract bid/ask *source* quote timestamp when the vendor provides one.
 *
 * Do NOT treat last_trade_time / ltt as bid/ask source time — the Upstox feed
 * contract does not establish that last-trade time equals book update time.
 * Missing reliable source timing ⇒ parity unavailable (never invent tickTs).
 */
private fun JSONObject.sourceQuoteTimestamp(): String? {
    val raw = sequenceOf(
        optStringAny("timestamp", "ts", "quote_ts", "exchange_timestamp")
    ).map { it.trim() }.firstOrNull { it.isNotEmpty() && it != "null" && it != "0" }
        ?: return null
    // Epoch millis / seconds → ISO-8601 UTC; otherwise pass through ISO-like strings.
    val asLong = raw.toLongOrNull()
    if (asLong != null) {
        val millis = if (asLong < 100_000_000_000L) asLong * 1000L else asLong
        return java.time.Instant.ofEpochMilli(millis).toString()
    }
    return raw
}

/** Per-leg outcome of R5 parity source-timing validation. */
internal data class ParityLegQuoteTiming(
    val instrumentKey: String,
    val sourceTs: String?,
    val ok: Boolean,
    val reason: String
)

/** Aggregate R5 parity source-timing result across all required valued legs. */
internal data class ParitySourceQuoteTiming(
    val available: Boolean,
    val quoteTs: String?,
    val reason: String,
    val legTimings: List<ParityLegQuoteTiming>
)

/**
 * R5/R7: record/validate source timing for each required valued leg.
 *
 * Compare each leg quote source instant to [valuationTsIso] (captured AFTER the
 * quote response). [requestStartedTsIso] is diagnostics-only (pre-fetch).
 * Quotes that land after request_started but before valuation_ts PASS when fresh.
 * Missing / unparseable / stale / genuinely future vs valuation → unavailable.
 * Compares parsed UTC instants (not timestamp strings). Pure / unit-testable.
 */
internal fun resolveParitySourceQuoteTiming(
    requiredLegKeys: List<String>,
    sourceTsByInstrumentKey: Map<String, String?>,
    valuationTsIso: String,
    requestStartedTsIso: String? = null,
    maxQuoteAgeSeconds: Long = 90L
): ParitySourceQuoteTiming {
    val keys = requiredLegKeys.map { it.trim() }.filter { it.isNotEmpty() }
    val legTimings = mutableListOf<ParityLegQuoteTiming>()
    if (keys.isEmpty()) {
        return ParitySourceQuoteTiming(
            available = false,
            quoteTs = null,
            reason = "missing_required_valued_legs",
            legTimings = legTimings
        )
    }
    val valuationInstant = parseParityInstantUtc(valuationTsIso)
        ?: return ParitySourceQuoteTiming(
            available = false,
            quoteTs = null,
            reason = "missing_or_naive_valuation_ts",
            legTimings = legTimings
        )
    // request_started is diagnostic only — never invent; never used as reject gate alone.
    @Suppress("UNUSED_VARIABLE")
    val requestStartedInstant = parseParityInstantUtc(requestStartedTsIso)
    val okParsed = mutableListOf<Pair<java.time.Instant, String>>()
    for (key in keys) {
        val raw = sourceTsByInstrumentKey[key]
        if (raw.isNullOrBlank()) {
            val reason = "leg_source_ts_missing:$key"
            legTimings.add(ParityLegQuoteTiming(key, raw, false, "leg_source_ts_missing"))
            return ParitySourceQuoteTiming(false, null, reason, legTimings)
        }
        val quoteInstant = parseParityInstantUtc(raw)
        if (quoteInstant == null) {
            val reason = "leg_source_ts_unparseable:$key"
            legTimings.add(ParityLegQuoteTiming(key, raw, false, "leg_source_ts_unparseable"))
            return ParitySourceQuoteTiming(false, null, reason, legTimings)
        }
        if (quoteInstant.isAfter(valuationInstant)) {
            val after = java.time.Duration.between(valuationInstant, quoteInstant).toMillis()
            val reason = "leg_quote_ts_after_valuation:$key:${after}ms"
            legTimings.add(ParityLegQuoteTiming(key, raw, false, reason))
            return ParitySourceQuoteTiming(false, null, reason, legTimings)
        }
        val age = java.time.Duration.between(quoteInstant, valuationInstant).seconds
        if (age > maxQuoteAgeSeconds) {
            val reason = "leg_quote_stale_vs_valuation:$key:$age"
            legTimings.add(ParityLegQuoteTiming(key, raw, false, reason))
            return ParitySourceQuoteTiming(false, null, reason, legTimings)
        }
        legTimings.add(
            ParityLegQuoteTiming(key, raw, true, "leg_quote_fresh_vs_valuation_seconds:$age")
        )
        okParsed.add(quoteInstant to raw)
    }
    val earliest = okParsed.minBy { it.first }
    return ParitySourceQuoteTiming(
        available = true,
        quoteTs = earliest.second,
        reason = "all_required_legs_fresh",
        legTimings = legTimings
    )
}

/** Parse ISO-8601 / offset timestamps to UTC Instant; naive strings → null. */
internal fun parseParityInstantUtc(raw: String?): java.time.Instant? {
    if (raw.isNullOrBlank()) return null
    val trimmed = raw.trim()
    return try {
        java.time.Instant.parse(trimmed)
    } catch (_: Exception) {
        try {
            java.time.OffsetDateTime.parse(trimmed).toInstant()
        } catch (_: Exception) {
            try {
                // Space-separated Postgres-style: "2026-09-23 10:00:00+00"
                val normalized = trimmed.replace(' ', 'T')
                java.time.OffsetDateTime.parse(normalized).toInstant()
            } catch (_: Exception) {
                val asLong = trimmed.toLongOrNull() ?: return null
                val millis = if (asLong < 100_000_000_000L) asLong * 1000L else asLong
                java.time.Instant.ofEpochMilli(millis)
            }
        }
    }
}

internal data class LegQuote(val bid: Double?, val ask: Double?, val ltp: Double?)

/** Per-leg valuation outcome, serialized into `legs_json`. */
internal data class LegValuation(
    val leg: PositionLeg,
    val bid: Double?,
    val ask: Double?,
    val ltp: Double?,
    val mid: Double?,
    val executablePrice: Double?,
    val priceBasis: String,
    val quoteStatus: String
)

/**
 * Complete outcome of valuing one position tick.
 *
 * Accepted vs raw is explicit throughout: [executableMark], [currentPnl] and
 * [currentPnlR] are null unless [valuationAccepted]; [rawExecutableMark] is a
 * diagnostic that is null unless [rawMarkComplete].
 */
internal data class TickValuation(
    val legValuations: List<LegValuation>,
    val structure: StructureCheck,
    val valuationQuality: String,
    val valuationAccepted: Boolean,
    val executableMark: Double?,
    val midMark: Double?,
    val ltpMark: Double?,
    val rawExecutableMark: Double?,
    val rawMarkComplete: Boolean,
    val currentPnl: Double?,
    val currentPnlR: Double?,
    val boundAnomaly: Boolean,
    val nonPositiveQuoteLegs: Int,
    val crossedQuoteLegs: Int
) {
    fun legsJson(): JSONArray {
        val out = JSONArray()
        legValuations.forEach { lv ->
            out.put(JSONObject().apply {
                put("instrument_key", lv.leg.instrumentKey ?: JSONObject.NULL)
                put("side", lv.leg.side)
                put("option_type", lv.leg.optionType ?: JSONObject.NULL)
                put("strike", lv.leg.strike ?: JSONObject.NULL)
                putOptNumber("bid", lv.bid)
                putOptNumber("ask", lv.ask)
                putOptNumber("ltp", lv.ltp)
                putOptNumber("mid", lv.mid)
                putOptNumber("executable_price", lv.executablePrice)
                put("price_basis", lv.priceBasis)
                put("quote_status", lv.quoteStatus)
            })
        }
        return out
    }

    /**
     * The SAME legs that produced [executableMark], in the `{buy, sell}` shape the Python
     * friction path already consumes as `close_leg_quotes`.
     *
     * Why this exists: the close-quote payload used to publish only `executable_close_premium`,
     * so a caller closing a Paper position had a net price but no legs, and whatever persisted
     * the outcome had to supply its own leg bundle - in practice the last periodic card mark.
     * Gross P&L was then priced from the fresh close quote while fees were priced from a stale
     * one. Trade 320 is the worked example: booked exit 87.50 from a 12:31:46.921 close request,
     * fee bundle 91.85 reproducing the 12:29:44.749 tick exactly, 2m05s older.
     *
     * Emitting the legs here lets one accepted bundle drive gross P&L, fees and saved evidence.
     * Returns null when the legs cannot be mapped unambiguously, so the caller can say which
     * amount is unverified rather than silently substituting a different bundle.
     */
    fun closeLegQuotesJson(): JSONObject? {
        if (legValuations.isEmpty()) return null
        val out = JSONObject()
        legValuations.forEach { lv ->
            val slot = when (lv.leg.side.uppercase()) {
                "LONG", "BUY" -> "buy"
                "SHORT", "SELL" -> "sell"
                else -> return null
            }
            // Two legs on the same side cannot be told apart in this shape; refuse rather
            // than overwrite one with the other.
            if (out.has(slot)) return null
            out.put(slot, JSONObject().apply {
                putOptNumber("bid", lv.bid)
                putOptNumber("ask", lv.ask)
                putOptNumber("ltp", lv.ltp)
                putOptNumber("executable_price", lv.executablePrice)
                put("instrument_key", lv.leg.instrumentKey ?: JSONObject.NULL)
                put("strike", lv.leg.strike ?: JSONObject.NULL)
                put("option_type", lv.leg.optionType ?: JSONObject.NULL)
                put("side", lv.leg.side)
                put("quote_status", lv.quoteStatus)
            })
        }
        return out
    }

    /** Every leg carries a usable executable price, so one bundle can price both sides. */
    fun closeBundleComplete(): Boolean =
        legValuations.isNotEmpty() && legValuations.all { it.executablePrice.usable() }
}

private fun Double?.usable(): Boolean = this != null && this.isFinite() && this > 0.0

/** Sign a leg contributes to the close-out mark (BUY_TO_CLOSE vs SELL_TO_CLOSE, credit vs debit). */
private fun legMarkSign(leg: PositionLeg, isCredit: Boolean): Double {
    val closing = leg.closeSide == CloseSide.BUY_TO_CLOSE
    return if (isCredit) {
        if (closing) 1.0 else -1.0
    } else {
        if (closing) -1.0 else 1.0
    }
}

/**
 * Values one position tick. Pure: no Android, no prefs, no clock, no I/O.
 *
 * This is the function that decides `valuation_quality`, which marks are published,
 * and whether a P&L exists. It exists as a separate pure function specifically so
 * that tests can execute the real decision path instead of asserting that source
 * strings are present - a distinction that matters, because a test suite asserting on
 * source text passes unchanged when the behaviour it describes is deleted.
 */
internal fun valuePositionTick(
    strategyType: String,
    legs: List<PositionLeg>,
    quotes: Map<String, LegQuote>,
    isCredit: Boolean,
    entryPremium: Double?,
    maxProfit: Double?,
    maxLoss: Double?,
    lotSize: Double,
    boundTolerance: Double = STRUCTURAL_BOUND_TOLERANCE_VALUE
): TickValuation {
    val structure = validateStructure(strategyType, legs)

    var anyQuote = false
    var hasMissingKey = false
    var hasMissingExecutableSide = false
    var nonPositive = 0
    var crossed = 0
    var executableMark = 0.0
    var rawExecutableMark = 0.0
    var midMark = 0.0
    var ltpMark = 0.0
    var midComplete = legs.isNotEmpty()
    var ltpComplete = legs.isNotEmpty()
    var rawMarkComplete = legs.isNotEmpty()

    val legValuations = legs.map { leg ->
        val q = leg.instrumentKey?.let { quotes[it] }
        val bid = q?.bid?.takeIf { it.isFinite() }
        val ask = q?.ask?.takeIf { it.isFinite() }
        val ltp = q?.ltp?.takeIf { it.isFinite() }
        val isCrossed = bid != null && ask != null && bid > ask
        val mid = if (bid != null && ask != null && !isCrossed) (bid + ask) / 2.0 else null
        val executableRaw = if (leg.closeSide == CloseSide.BUY_TO_CLOSE) ask else bid
        // QUOTE_CONTRACT: finite two-sided non-crossed book plus a strictly
        // positive executable close side, independent of LTP.
        val executablePrice = if (executableRaw.usable() && !isCrossed) executableRaw else null

        val status = when {
            leg.instrumentKey.isNullOrBlank() -> "KEY_MISSING"
            q == null || (bid == null && ask == null && ltp == null) -> "NO_QUOTE"
            isCrossed -> "CROSSED_QUOTE"
            bid == null || ask == null -> "NO_DEPTH"
            !executableRaw.usable() -> "NON_POSITIVE_QUOTE"
            else -> "OK"
        }
        val priceBasis = when {
            executablePrice != null -> "EXECUTABLE"
            ltp != null -> "LTP"
            else -> "NONE"
        }

        if (status == "KEY_MISSING") hasMissingKey = true
        if (status == "NON_POSITIVE_QUOTE") nonPositive += 1
        if (isCrossed) crossed += 1
        if (bid != null || ask != null || ltp != null) anyQuote = true
        // A complete two-sided book is required for an accepted tick. The closing
        // side alone is insufficient: without both sides a reader cannot validate
        // the book or detect a crossed quote. Keep any raw side as diagnostics only.
        if (bid == null || ask == null || executablePrice == null) hasMissingExecutableSide = true

        val sign = legMarkSign(leg, isCredit)
        if (executablePrice != null) executableMark += sign * executablePrice
        // rawExecutableMark is a DIAGNOSTIC of what the venue actually quoted, so it
        // uses the unfiltered side - but it is only published when every leg supplied
        // one, never as a partial sum (see rawMarkComplete).
        if (executableRaw != null) rawExecutableMark += sign * executableRaw else rawMarkComplete = false
        if (mid != null) midMark += sign * mid else midComplete = false
        if (ltp != null) ltpMark += sign * ltp else ltpComplete = false

        LegValuation(leg, bid, ask, ltp, mid, executablePrice, priceBasis, status)
    }

    val valuationQuality = when {
        structure.status == STRUCTURE_LEGS_MISSING -> "STRUCTURE_INCOMPLETE"
        structure.status == STRUCTURE_ROLES_INVALID -> "STRUCTURE_MALFORMED"
        // An UNSUPPORTED strategy was never role-checked at all - not "checked and
        // fine". Reported distinctly so "OK" is never reached without validateStructure()
        // actually having asserted the leg roles. Found while extracting this function;
        // not something revision 2 or Codex's review raised, and it costs nothing
        // measurable - every strategy_type ever persisted (IRON_BUTTERFLY, BEAR_CALL,
        // BEAR_PUT, IRON_CONDOR, BULL_PUT) is in STRUCTURE_SPEC.
        structure.status == STRUCTURE_UNSUPPORTED -> "STRUCTURE_UNCHECKED"
        !anyQuote -> "UNAVAILABLE"
        hasMissingKey || hasMissingExecutableSide -> "DEGRADED"
        else -> "OK"
    }
    val valuationAccepted = valuationQuality == "OK" && legs.isNotEmpty()
    val structureUsable =
        structure.status == STRUCTURE_ROLES_OK || structure.status == STRUCTURE_UNSUPPORTED

    val executableMarkValue = if (valuationAccepted) executableMark else null
    // Diagnostic marks. Published whenever they are internally complete and the
    // structure is not rejected; they are NOT executable valuations and must never be
    // substituted for executable_mark by a consumer.
    val midMarkValue = if (structureUsable && midComplete && legs.isNotEmpty()) midMark else null
    val ltpMarkValue = if (structureUsable && ltpComplete && legs.isNotEmpty()) ltpMark else null
    // A raw mark only represents a complete position when every required leg was
    // present and supplied the relevant side. It must not look complete for a
    // truncated four-leg structure.
    val rawMarkIsCompletePosition = rawMarkComplete && structure.status == STRUCTURE_ROLES_OK && legs.isNotEmpty()
    val rawMarkValue = if (rawMarkIsCompletePosition) rawExecutableMark else null

    val currentPnl = if (entryPremium != null && executableMarkValue != null) {
        computePositionTickCurrentPnl(entryPremium, executableMarkValue, isCredit, lotSize)
    } else {
        null
    }
    val currentPnlR =
        if (currentPnl != null && maxLoss != null && maxLoss > 0.0) currentPnl / maxLoss else null
    val boundAnomaly = violatesStructuralBounds(currentPnl, maxProfit, maxLoss, boundTolerance)

    return TickValuation(
        legValuations = legValuations,
        structure = structure,
        valuationQuality = valuationQuality,
        valuationAccepted = valuationAccepted,
        executableMark = executableMarkValue,
        midMark = midMarkValue,
        ltpMark = ltpMarkValue,
        rawExecutableMark = rawMarkValue,
        rawMarkComplete = rawMarkIsCompletePosition,
        currentPnl = currentPnl,
        currentPnlR = currentPnlR,
        boundAnomaly = boundAnomaly,
        nonPositiveQuoteLegs = nonPositive,
        crossedQuoteLegs = crossed
    )
}

/** Required (side, optionType) multiset per supported strategy. */
private val STRUCTURE_SPEC: Map<String, List<Pair<String, String>>> = mapOf(
    "LONG_CE" to listOf("LONG" to "CE"),
    "LONG_PE" to listOf("LONG" to "PE"),
    "BEAR_CALL" to listOf("SHORT" to "CE", "LONG" to "CE"),
    "BULL_CALL" to listOf("LONG" to "CE", "SHORT" to "CE"),
    "BULL_PUT" to listOf("SHORT" to "PE", "LONG" to "PE"),
    "BEAR_PUT" to listOf("LONG" to "PE", "SHORT" to "PE"),
    "IRON_CONDOR" to listOf("SHORT" to "CE", "LONG" to "CE", "SHORT" to "PE", "LONG" to "PE"),
    "IRON_BUTTERFLY" to listOf("SHORT" to "CE", "LONG" to "CE", "SHORT" to "PE", "LONG" to "PE")
)

/** Legs a supported structure must have; null when the strategy is not recognised. */
internal fun expectedLegCount(strategyType: String): Int? =
    STRUCTURE_SPEC[strategyType.uppercase()]?.size

/**
 * Validates that a resolved leg set actually is the structure it claims to be.
 *
 * Counting alone is insufficient - duplicate instruments, inverted roles, or an extra
 * leg all satisfy `legs.size >= expected`. This asserts the exact multiset of
 * (side, option type) plus instrument-key uniqueness.
 */
internal fun validateStructure(strategyType: String, legs: List<PositionLeg>): StructureCheck {
    val spec = STRUCTURE_SPEC[strategyType.uppercase()]
        ?: return StructureCheck(STRUCTURE_UNSUPPORTED, null, legs.size, listOf("unsupported_strategy"))

    val problems = mutableListOf<String>()
    if (legs.size < spec.size) {
        problems.add("missing_legs:${spec.size - legs.size}")
        return StructureCheck(STRUCTURE_LEGS_MISSING, spec.size, legs.size, problems)
    }
    if (legs.size > spec.size) problems.add("extra_legs:${legs.size - spec.size}")

    val keys = legs.mapNotNull { it.instrumentKey?.takeIf { k -> k.isNotBlank() } }
    if (keys.size != keys.distinct().size) problems.add("duplicate_instrument_keys")
    if (legs.any { it.instrumentKey.isNullOrBlank() }) problems.add("blank_instrument_key")

    val want = spec.map { "${it.first}:${it.second}" }.sorted()
    val got = legs.map { "${it.side}:${(it.optionType ?: "?").uppercase()}" }.sorted()
    if (want != got) problems.add("role_mismatch:expected=${want.joinToString("|")}:got=${got.joinToString("|")}")

    val status = if (problems.isEmpty()) STRUCTURE_ROLES_OK else STRUCTURE_ROLES_INVALID
    return StructureCheck(status, spec.size, legs.size, problems)
}

/**
 * Slack allowed on the defined-risk P&L bounds before a mark is flagged as anomalous.
 *
 * max_profit / max_loss are recorded gross of friction while the mark is executable
 * (bid/ask), so a few percent of legitimate drift is expected.
 */
internal const val STRUCTURAL_BOUND_TOLERANCE_VALUE: Double = 1.05

/**
 * True when a mark lies outside what a defined-risk structure can realise.
 *
 * This is an ANOMALY SIGNAL, not a veto. Callers record it and keep the P&L: a wide
 * quoted market can briefly price outside the expiry payoff envelope without the
 * position being mismarked, and suppressing P&L on those ticks would blind the shadow
 * stop-loss path at exactly the moment it matters most.
 */
internal fun violatesStructuralBounds(
    pnl: Double?,
    maxProfit: Double?,
    maxLoss: Double?,
    tolerance: Double = STRUCTURAL_BOUND_TOLERANCE_VALUE
): Boolean {
    if (pnl == null || !pnl.isFinite()) return false
    if (maxProfit != null && maxProfit > 0.0 && pnl > maxProfit * tolerance) return true
    if (maxLoss != null && maxLoss > 0.0 && pnl < -maxLoss * tolerance) return true
    return false
}

/** B3: raw observed extrema are separate; only TRUSTED marks update these. */
internal const val TRUSTED_EXTREMA_CONTRACT = "a1_trusted_extrema_v1_trusted_marks_only_raw_extrema_unchanged"

/**
 * The prefs blob holding the trusted extrema, readable outside this service.
 *
 * Shape: { "<tradeId>": { "trusted_mae": Double?, "trusted_mfe": Double?, "updated_at": iso } }
 *
 * It was private, which meant the validated extrema existed only inside this service and inside
 * `position_ticks.policy_trace_json`. The PWA writes `trades_v2.peak_pnl` / `trough_pnl` from its
 * own close payload (see ClosedTradeLedger: "Kotlin does not itself write trades_v2 close
 * patches"), and had no way to read these. Exposing the key is what lets the summary, daily review
 * and export consume one validated series instead of each deriving its own.
 */
internal const val PREF_TRUSTED_EXTREMA_BLOB = "position_tick_trusted_extrema_v1"

/** Status for a validated-extrema lookup. Absence is reported, never coerced to zero. */
internal const val VALIDATED_EXTREMA_STATUS_OK = "VALIDATED"
internal const val VALIDATED_EXTREMA_STATUS_UNKNOWN = "UNKNOWN_NO_VALIDATED_EVIDENCE"

/** Basis of the numbers returned: gross, i.e. before entry and exit charges. */
internal const val VALIDATED_EXTREMA_BASIS = "GROSS_BEFORE_CHARGES"

/**
 * One trade's validated extrema, or an explicit unknown.
 *
 * `trusted_mae` / `trusted_mfe` are **gross** (mark minus entry premium, times quantity) and cover
 * every TRUSTED mark observed up to the moment of the lookup. They deliberately do NOT include the
 * accepted close unless a tick happened to observe it, so a peak sampled before exit can be below
 * a booked close -- that is correct under this contract, not a discrepancy. Callers comparing
 * against a booked outcome must account for it.
 */
internal fun validatedExtremaFromBlob(blob: String?, tradeId: String): JSONObject {
    val out = JSONObject().apply {
        put("trade_id", tradeId)
        put("contract", TRUSTED_EXTREMA_CONTRACT)
        put("basis", VALIDATED_EXTREMA_BASIS)
        put("includes_accepted_close", false)
    }
    if (tradeId.isBlank()) {
        return out.put("status", VALIDATED_EXTREMA_STATUS_UNKNOWN)
    }
    val row = try {
        JSONObject(blob ?: "{}").optJSONObject(tradeId)
    } catch (_: Exception) {
        // A corrupt blob is unknown evidence, not zero evidence of an excursion.
        null
    }
    val mae = row?.optNullableDouble("trusted_mae")
    val mfe = row?.optNullableDouble("trusted_mfe")
    if (row == null || (mae == null && mfe == null)) {
        // No validated evidence: app data cleared, a position closed before this contract
        // shipped, or one that never produced a single TRUSTED mark. Report it as unknown.
        return out.put("status", VALIDATED_EXTREMA_STATUS_UNKNOWN)
    }
    return out.apply {
        put("status", VALIDATED_EXTREMA_STATUS_OK)
        if (mae != null) putOptNumber("trusted_mae", mae)
        if (mfe != null) putOptNumber("trusted_mfe", mfe)
        put("updated_at", row.optString("updated_at", ""))
    }
}

/** Prefs-backed wrapper. The logic lives in validatedExtremaFromBlob so it is directly testable. */
internal fun validatedExtremaFor(prefs: SharedPreferences, tradeId: String): JSONObject =
    validatedExtremaFromBlob(prefs.getString(PREF_TRUSTED_EXTREMA_BLOB, "{}"), tradeId)

internal fun updateTrustedExtrema(prevMae: Double?, prevMfe: Double?, trustedPnl: Double?): Pair<Double?, Double?> {
    if (trustedPnl == null || !trustedPnl.isFinite()) return prevMae to prevMfe
    val mae = if (prevMae == null) trustedPnl else min(prevMae, trustedPnl)
    val mfe = if (prevMfe == null) trustedPnl else max(prevMfe, trustedPnl)
    return mae to mfe
}

/** Contract expiry (IST calendar date) from the trade or its entry snapshot. */
internal fun positionTradeExpiry(trade: JSONObject): java.time.LocalDate? {
    val entrySnapshot = trade.optJSONObjectAny("entry_snapshot", "entrySnapshot") ?: JSONObject()
    val text = trade.optStringAny("expiry", "expiry_date", "expiryDate")
        .ifBlank { entrySnapshot.optStringAny("expiry", "expiry_date", "expiryDate") }
    return try {
        if (text.length >= 10) java.time.LocalDate.parse(text.substring(0, 10)) else null
    } catch (_: Exception) {
        null
    }
}

/**
 * B3 item 8/12: add request/source-age causes to the EXISTING legs_json entries
 * (quote_status is left untouched — no duplicated field, no renamed status).
 */
internal fun annotateLegsWithSourceValidity(legsJson: JSONArray, validity: PositionQuoteValidity): JSONArray {
    for (i in 0 until legsJson.length()) {
        val leg = legsJson.optJSONObject(i) ?: continue
        val key = if (leg.isNull("instrument_key")) null else leg.optString("instrument_key", "")
        val lv = validity.legFor(key) ?: continue
        leg.put("source_ts", lv.sourceTs ?: JSONObject.NULL)
        leg.put("source_age_ms", lv.sourceAgeMs ?: JSONObject.NULL)
        leg.put("last_trade_ts", lv.lastTradeTs ?: JSONObject.NULL)
        leg.put("key_match", if (lv.exactKeyMatch) "EXACT" else "INEXACT_OR_MISSING")
        leg.put("source_validity", if (lv.ok) "OK" else lv.reasons.joinToString(","))
    }
    return legsJson
}
