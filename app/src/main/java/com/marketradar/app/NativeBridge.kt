package com.marketradar.app

import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.util.Base64
import android.util.JsonReader
import android.util.JsonToken
import android.util.Log
import android.webkit.JavascriptInterface
import android.widget.Toast
import com.chaquo.python.Python
import java.io.File
import java.net.URLEncoder
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.withPermit
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import com.marketradar.app.util.LogBuffer
import java.util.concurrent.atomic.AtomicBoolean

class NativeBridge(private val context: Context) {
    companion object {
        private const val TAG = "NativeBridge"
        private const val PY_VALIDATE_TIMEOUT_MS = 8_000L
        private const val PY_SCORE_TIMEOUT_MS = 2_500L
        private const val PREF_SANDBOX_ENABLED = "execution_sandbox_enabled"
        private const val PREF_SANDBOX_TOKEN = "SANDBOX_TOKEN"
        private const val PREF_ORDER_PROXY_URL = "order_proxy_url"
        private const val PREF_APPROVED_BRANCH_PROPOSALS = "approved_branch_proposals"
        private const val PREF_APPROVED_BRANCH_PROPOSALS_SYNC_MS = "approved_branch_proposals_sync_ms"
        private const val PREF_LAST_EVALUATOR_JOB = "last_evaluator_job"
        private const val PREF_TRADE_MODE = "trade_mode"
        private const val PREF_TRADE_MODE_EXPLICIT = "trade_mode_explicit"
        private const val PREF_NOTIFICATION_TRANSPORT_MODE = "brain_notification_transport_mode"
        private const val PREF_STAGE2A_MODE = "stage2a_guard_mode"
        private const val ORACLE_BASE_URL = "https://marketradar-oracle.online"
        private const val APPROVED_BRANCH_PROPOSALS_TTL_MS = 2 * 60 * 1000L
        private const val ML_BRAIN_SNAPSHOT_JS_MAX_ROWS = 5
        private const val ML_BRAIN_SNAPSHOT_JS_MAX_BYTES = 2L * 1024L * 1024L
        private const val ML_BRAIN_SNAPSHOT_JS_CACHE_TTL_MS = 60_000L
        private const val MARKET_OPEN_MINUTE = 9 * 60 + 15
        // Shared schedule (G4): native poll close = 15:40; policy exit intent
        // = 15:15; Python readiness = 15:30. See PositionExitPolicy.
        // date-aware via SessionClock (15:40 to 2026-12-04, 15:45 from 2026-12-07); see marketCloseMinuteOn()
        private const val POLL_SLOT_MINUTES = 5
        private const val TEACHER_RESEARCH_GENERATED_CANDIDATE_CAP = 20
        private const val TEACHER_RESEARCH_RANKED_CANDIDATE_CAP = 30
        private const val TEACHER_RESEARCH_REJECTED_CANDIDATE_CAP = 12
        private const val TEACHER_RESEARCH_REJECTED_OUTCOME_CAP = 500
        private val legacyWriteScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        private val legacyWriteSlots = kotlinx.coroutines.sync.Semaphore(4)
        private val legacyWritesInFlight = java.util.concurrent.atomic.AtomicInteger(0)
        private val teacherResearchScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
        private val teacherResearchRebuildInFlight = AtomicBoolean(false)
        private val bnfAdmissionInFlight = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
        /** Gemini B10: direct (non-scheduled) rebuilds currently running; the scheduled route never starts over one. */
        private val directRebuilds = java.util.concurrent.atomic.AtomicInteger(0)
        @Volatile private var teacherResearchLastRebuildKey = ""
    }
    private var lastScoredCandCount = -1
    private var lastScoredFirstCandId = ""
    private var lastScoredTotalLen = -1
    private val morningSnapshotCache = mutableMapOf<String, String>()
    private var yesterdayHistoryCache = "[]"
    private var yesterdayHistoryCacheKey = ""
    private var exportSessionId = ""
    private var exportSessionName = ""
    private var exportSessionMime = ""
    private var exportSessionBase64 = StringBuilder()
    private var mlBrainSnapshotsBridgeCacheKey = ""
    private var mlBrainSnapshotsBridgeCacheValue = "[]"
    private var mlBrainSnapshotsBridgeCacheMs = 0L

    // Use applicationContext to guarantee same SharedPreferences instance as MarketWatchService
    private val prefs: SharedPreferences = context.applicationContext.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
    private val httpClient = OkHttpClient()
    private val startDebounceMs = 15000L

    init {
        clearStaleSessionStateIfNeeded()
    }

    private fun defaultTradeMode(): String = "intraday"
    @JavascriptInterface fun cloudStatus(): String = CloudRecovery.status(context)
    @JavascriptInterface fun legacyCloudWriteAsync(id: String, json: String): Boolean = writeFromCurrentPage(false) {
        val activity = context as? MainActivity ?: return@writeFromCurrentPage false
        if (!id.matches(Regex("[A-Za-z0-9_-]{1,96}"))) return@writeFromCurrentPage false
        if (legacyWritesInFlight.incrementAndGet() > 16) {
            legacyWritesInFlight.decrementAndGet()
            return@writeFromCurrentPage false
        }
        legacyWriteScope.launch {
            try {
                val reply = legacyWriteSlots.withPermit {
                    if (restoreGeneration != RestoreWriteGate.activationGeneration)
                        "{\"status\":503,\"body\":\"restore in progress\"}"
                    else SupabaseClient.legacyCloudWrite(json)
                }
                activity.deliverLegacyCloudWrite(id, reply)
            } finally { legacyWritesInFlight.decrementAndGet() }
        }
        true
    }
    private val restoreGeneration = RestoreWriteGate.activationGeneration
    private inline fun <T> writeFromCurrentPage(deferred: T, action: () -> T): T =
        RestoreWriteGate.write(context, deferred) {
            if (restoreGeneration == RestoreWriteGate.activationGeneration) action() else deferred
        }

    @JavascriptInterface fun cloudSaveWeb(json: String): Boolean =
        writeFromCurrentPage(false) { CloudRecovery.saveWeb(context, json) }
    @JavascriptInterface fun cloudReadWeb(): String = CloudRecovery.web(context)
    @JavascriptInterface fun cloudRequestSync() { CloudRecovery.request(context) }

    private fun readJsonArrayFile(file: File): JSONArray {
        if (!file.exists()) return JSONArray()
        val raw = try {
            file.readText().trim()
        } catch (_: Exception) {
            ""
        }
        if (raw.isBlank()) return JSONArray()
        return try {
            JSONArray(raw)
        } catch (_: Exception) {
            JSONArray()
        }
    }

    private fun parseJsonObject(value: Any?): JSONObject? {
        return when (value) {
            is JSONObject -> value
            is String -> {
                val trimmed = value.trim()
                if (!trimmed.startsWith("{")) null else try {
                    JSONObject(trimmed)
                } catch (_: Exception) {
                    null
                }
            }
            else -> null
        }
    }

    private fun parseJsonArray(value: Any?): JSONArray? {
        return when (value) {
            is JSONArray -> value
            is String -> {
                val trimmed = value.trim()
                if (!trimmed.startsWith("[")) null else try {
                    JSONArray(trimmed)
                } catch (_: Exception) {
                    null
                }
            }
            else -> null
        }
    }

    private fun streamJsonArrayFile(file: File, onRow: (JSONObject) -> Unit) {
        // Exact-file reader (R6): callers hold an EvaluationStore pin and pass the authoritative plain path.
        if (!file.exists() || file.length() <= 0L) return
        file.bufferedReader().use { buffered ->
            JsonReader(buffered).use { reader ->
                reader.beginArray()
                while (reader.hasNext()) {
                    onRow(readJsonObject(reader))
                }
                reader.endArray()
            }
        }
    }

    private fun readJsonObject(reader: JsonReader): JSONObject {
        val obj = JSONObject()
        reader.beginObject()
        while (reader.hasNext()) {
            obj.put(reader.nextName(), readJsonValue(reader))
        }
        reader.endObject()
        return obj
    }

    private fun readJsonArray(reader: JsonReader): JSONArray {
        val arr = JSONArray()
        reader.beginArray()
        while (reader.hasNext()) {
            arr.put(readJsonValue(reader))
        }
        reader.endArray()
        return arr
    }

    private fun readJsonValue(reader: JsonReader): Any? {
        return when (reader.peek()) {
            JsonToken.BEGIN_OBJECT -> readJsonObject(reader)
            JsonToken.BEGIN_ARRAY -> readJsonArray(reader)
            JsonToken.STRING -> reader.nextString()
            JsonToken.BOOLEAN -> reader.nextBoolean()
            JsonToken.NULL -> {
                reader.nextNull()
                JSONObject.NULL
            }
            JsonToken.NUMBER -> {
                val raw = reader.nextString()
                raw.toLongOrNull() ?: raw.toDoubleOrNull() ?: raw
            }
            else -> {
                reader.skipValue()
                JSONObject.NULL
            }
        }
    }

    private fun compactTeacherResearchCandidate(raw: Any?): JSONObject? {
        val cand = parseJsonObject(raw) ?: return null
        val compact = JSONObject()
        val keys = arrayOf(
            "id", "candidate_id", "rank", "final_rank", "watchlist_rank",
            "evidence_source", "ranked_population_size", "ranked_evidence_retention_cap",
            "sampling_rule_version", "sampling_frame", "sampling_frame_size",
            "sampling_frame_digest", "sampling_sample_cap", "sampling_selected_count",
            "sampling_sample_rank", "sampling_inclusion_probability", "sampling_included",
            "sampling_hash_prefix",
            "type", "strategy_type", "index", "index_key", "lane", "trade_mode", "poll_ts", "session_date",
            "brain_version", "expiry", "expiry_cycle", "width", "tDTE", "calendar_dte", "trading_dte",
            "dte_basis", "dte_source", "dte_calendar_version",
            "premiumEdge", "ev", "evPer1k", "creditWidthRatio", "sigmaOTM", "ivRichness",
            "probProfit", "prob_source", "prob_status", "trueProb", "riskReward",
            "sellStrike", "sellLTP", "buyStrike", "buyLTP", "sellType", "buyType",
            "sellStrike2", "sellLTP2", "buyStrike2", "buyLTP2", "sellType2", "buyType2",
            "netPremium", "maxProfit", "maxLoss", "targetProfit", "stopLoss", "estCost", "isCredit",
            "capitalBlocked", "executionReady", "executionGate", "entryAction", "directionSafe",
            "marketConfidence", "entryConfidence", "entryEligible", "entryGate", "entryEligibility",
            "paperAnalysisEligible", "paperAnalysisGate", "paperAnalysisEligibility",
            "contract_lot_size", "number_of_lots", "lot_size", "quantity_units", "lot_source",
            "lot_table_version", "lot_as_of", "lot_conflict", "matched_rule_id",
            "captured_contract_lot", "rule_contract_lot", "contract_identity_quarantine",
            "evaluation_ineligible", "calibration_ineligible", "contract_identity",
            "contract_identity_digest", "identity_complete",
            "brainScore", "contextPercentileScore", "p_ml", "mlAction", "mlEdge", "mlRegime",
            "mlUnsure", "mlOodFlag", "deterministic_rank", "teacher_shadow_rank", "stage2a_live_rank",
            "pc2PaperRank", "pc2PaperResearchRank", "pc2PaperPrimaryEligible", "pc2PaperSelectorVersion", "pc2PaperMode",
            "pc2PaperSortComponents", "pc2PaperSortKey", "pc2PaperRandomControl", "pc2CompositeShadow",
            "pc2SupplyWidthSource", "pc2SupplyWidthExpanded", "pc2SupplyLadderVersion",
            "pc2BatchFCandleScore", "pc2BatchFCandleComponents", "pc2BatchFCandleExcludedPatterns",
            "pc2BatchFCandleScoringMethod",
            "reason_code", "reject_reason",
            "rejection_stage", "rejection_reason", "gate_name", "gate_field",
            "gate_basis", "pc2_gate_basis", "gate_basis_summary", "pct_target", "slice_key",
            "basis_support_count", "basis_stability_ratio", "basis_stability_bar",
            "basis_stability_pass", "counterfactual_basis",
            "observed_value", "threshold_value", "margin", "margin_pct",
            "marginRequired", "marginForSizing", "marginSource", "marginFallbackUsed",
            "marginFallbackValue", "marginFallbackReason", "marginModelVersion", "brainMaxLoss",
            "marginSizingBehavior", "marginQuoteStatus", "marginQuoteSource", "marginQuotedAt",
            "marginRequestUrl", "marginQuoteError", "realMargin", "upstoxRequiredMargin",
            "upstoxFinalMargin", "upstoxSpanMargin", "upstoxExposureMargin", "upstoxNetBuyPremium"
        )
        for (key in keys) {
            val value = cand.opt(key)
            if (value != null && value != JSONObject.NULL) {
                compact.put(key, value)
            }
        }
        parseJsonArray(cand.opt("legs"))?.let { legs ->
            if (legs.length() > 0) compact.put("legs", legs)
        }
        return if (compact.length() > 0) compact else null
    }

    private fun compactTeacherResearchCandidates(raw: Any?, limit: Int = Int.MAX_VALUE): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val compact = JSONArray()
        val end = minOf(source.length(), limit)
        for (i in 0 until end) {
            compactTeacherResearchCandidate(source.opt(i))?.let(compact::put)
        }
        return compact
    }

    private fun compactTeacherResearchSnapshot(snapshot: JSONObject, includeRejectedCandidates: Boolean = true): JSONObject {
        val compact = JSONObject()
        compact.put("id", snapshot.opt("id"))
        compact.put("action", snapshot.opt("action"))
        compact.put("strategy", snapshot.opt("strategy"))
        compact.put("is_labelable", snapshot.opt("is_labelable"))

        compactTeacherResearchCandidate(snapshot.opt("primary_candidate_json"))?.let {
            compact.put("primary_candidate_json", it.toString())
        }

        val context = parseJsonObject(snapshot.opt("context_json")) ?: JSONObject()
        val generated = parseJsonArray(context.opt("snapshot_generated_candidates"))
            ?: parseJsonArray(snapshot.opt("top_candidates_json"))
            ?: JSONArray()
        val rankedFull = parseJsonArray(context.opt("snapshot_ranked_candidates_full"))
        val rankedBelowCapSample = parseJsonArray(context.opt("snapshot_ranked_below_cap_sample"))

        val compactContext = JSONObject()
        val scalarKeys = arrayOf("vix", "bnfSpot", "nfSpot", "significant_move")
        for (key in scalarKeys) {
            val value = context.opt(key)
            if (value != null && value != JSONObject.NULL) {
                compactContext.put(key, value)
            }
        }
        parseJsonObject(context.opt("gap"))?.let { gap ->
            val gapType = gap.opt("type")
            if (gapType != null && gapType != JSONObject.NULL) {
                compactContext.put("gap", JSONObject().put("type", gapType))
            }
        }

        val compactGenerated = compactTeacherResearchCandidates(generated, TEACHER_RESEARCH_GENERATED_CANDIDATE_CAP)
        compactContext.put("snapshot_generated_candidates", compactGenerated)
        rankedFull?.let {
            val compactRankedFull = compactTeacherResearchCandidates(it, TEACHER_RESEARCH_RANKED_CANDIDATE_CAP)
            if (compactRankedFull.length() > 0) {
                compactContext.put("snapshot_ranked_candidates_full", compactRankedFull)
            }
        }
        rankedBelowCapSample?.let {
            val compactSample = compactTeacherResearchCandidates(it, 50)
            if (compactSample.length() > 0) {
                compactContext.put("snapshot_ranked_below_cap_sample", compactSample)
            }
        }
        parseJsonObject(context.opt("snapshot_ranked_below_cap_sampling"))?.let {
            compactContext.put("snapshot_ranked_below_cap_sampling", it)
        }
        if (includeRejectedCandidates) {
            val rejected = parseJsonArray(context.opt("snapshot_rejected_candidates_full"))
                ?: parseJsonArray(context.opt("snapshot_rejected_candidates"))
            val compactRejected = compactTeacherResearchCandidates(rejected, TEACHER_RESEARCH_REJECTED_CANDIDATE_CAP)
            if (compactRejected.length() > 0) {
                compactContext.put("snapshot_rejected_candidates", compactRejected)
            }
        }
        parseJsonObject(context.opt("snapshot_rejected_candidate_stats"))?.let { stats ->
            compactContext.put("snapshot_rejected_candidate_stats", stats)
        }
        parseJsonObject(context.opt("snapshot_build3_gate"))?.let { gate ->
            compactContext.put("snapshot_build3_gate", gate)
        }
        parseJsonObject(context.opt("snapshot_build3_lane_gate"))?.let { gate ->
            compactContext.put("snapshot_build3_lane_gate", gate)
        }
        parseJsonObject(context.opt("snapshot_build3_flow"))?.let { flow ->
            compactContext.put("snapshot_build3_flow", flow)
        }
        parseJsonObject(context.opt("snapshot_pc2_paper_primary"))?.let { policy ->
            compactContext.put("snapshot_pc2_paper_primary", policy)
        }
        parseJsonObject(context.opt("snapshot_daily_risk_state"))?.let { riskState ->
            compactContext.put("snapshot_daily_risk_state", riskState)
        }
        parseJsonObject(context.opt("snapshot_pc2_composite_shadow"))?.let { shadow ->
            compactContext.put("snapshot_pc2_composite_shadow", shadow)
        }
        parseJsonObject(context.opt("snapshot_pc2_supply_quality_shadow"))?.let { shadow ->
            compactContext.put("snapshot_pc2_supply_quality_shadow", shadow)
        }
        parseJsonObject(context.opt("snapshot_pc2_batch_f_paper_context"))?.let { batchF ->
            compactContext.put("snapshot_pc2_batch_f_paper_context", batchF)
        }
        val skipReason = context.opt("snapshot_generation_skip_reason")
        if (skipReason != null && skipReason != JSONObject.NULL) {
            compactContext.put("snapshot_generation_skip_reason", skipReason)
        }
        val skipReasons = parseJsonArray(context.opt("snapshot_generation_skip_reasons"))
        if (skipReasons != null && skipReasons.length() > 0) {
            compactContext.put("snapshot_generation_skip_reasons", skipReasons)
        }

        EvaluationEvidenceMenu.copyCoverageEvidence(context, compactContext) { raw, cap ->
            compactTeacherResearchCandidates(raw, cap)
        }
        compact.put("context_json", compactContext.toString())
        compact.put("top_candidates_json", compactGenerated.toString())
        return compact
    }

    private fun buildTeacherResearchSnapshotPayload(file: File): JSONArray {
        val compact = JSONArray()
        streamJsonArrayFile(file) { row ->
            compact.put(compactTeacherResearchSnapshot(row))
        }
        return compact
    }

    private fun writeTeacherResearchBridgeInput(file: File, payload: JSONArray) {
        file.parentFile?.mkdirs()
        file.bufferedWriter().use { writer -> writer.write(payload.toString()) }
    }

    private fun compactTeacherResearchOutcomeRow(src: JSONObject): JSONObject {
        val keys = arrayOf(
            "snapshot_id",
            "session_date",
            "poll_ts",
            "candidate_id",
            "lane",
            "index_key",
            "trade_mode",
            "strategy_type",
            "sim_pnl_h2",
            "outcome_h2",
            "canonical_won",
            "learning_result_net",
            "learning_won_net",
            "learning_flat_net",
            "net_target_version",
            "position_exit_policy_version",
            "legacy_position_policy_version",
            "net_basis_alignment_is_new_policy_version",
            "managed_pnl",
            "managed_gross_pnl",
            "friction_cost",
            "exit_reason",
            "exit_step",
            "exit_ts",
            "path_points_count",
            "r_multiple",
            "captured_pct",
            "is_success",
            "peak_pnl",
            "trough_pnl",
            "max_capture_pct",
            "near_target_pct",
            "target_gap_pnl",
            "time_to_peak_step",
            "target_was_reached",
            "risk_at_entry",
            "regime_bucket",
            "label_version",
            "teacher_config_version",
            "tp_threshold",
            "sl_threshold",
            "break_even_win_rate_pct",
            "price_integrity",
            "h2_price_integrity_reason",
            "premium_edge",
            "credit_width_ratio",
            "sigma_otm",
            "iv_richness",
            "width",
            "prob_profit",
            "rejection_stage",
            "rejection_reason",
            "gate_name",
            "gate_field",
            "observed_value",
            "threshold_value",
            "margin",
            "margin_pct",
            "rejected_rank_in_snapshot",
            "rejected_eval_rank",
            "rejected_eval_cap",
            "rejected_eval_source",
            "source_record_type"
        )
        val role = src.optString("role", "secondary").trim().lowercase(Locale.US).ifBlank { "secondary" }
        val row = JSONObject()
        row.put("role", role)
        for (key in keys) {
            val value = src.opt(key)
            if (value != null && value != JSONObject.NULL) row.put(key, value)
        }
        if (row.optString("price_integrity").equals("FAIL", ignoreCase = true)) {
            listOf(
                "managed_pnl",
                "managed_gross_pnl",
                "friction_cost",
                "r_multiple",
                "captured_pct",
                "is_success"
            ).forEach(row::remove)
        }
        return row
    }

    private fun compactTeacherResearchOutcomePayload(source: JSONArray): JSONArray {
        val out = JSONArray()
        var rejectedKept = 0
        for (i in 0 until source.length()) {
            val src = source.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary").trim().lowercase(Locale.US).ifBlank { "secondary" }
            if (role == "rejected") {
                if (rejectedKept >= TEACHER_RESEARCH_REJECTED_OUTCOME_CAP) continue
                rejectedKept += 1
            }
            out.put(compactTeacherResearchOutcomeRow(src))
        }
        Log.i(
            TAG,
            "teacher research outcome payload compacted input=${source.length()} output=${out.length()} rejectedKept=$rejectedKept rejectedCap=$TEACHER_RESEARCH_REJECTED_OUTCOME_CAP"
        )
        return out
    }

    private fun buildTeacherResearchOutcomePayload(file: File): JSONArray {
        val out = JSONArray()
        var inputCount = 0
        var rejectedKept = 0
        streamJsonArrayFile(file) { src ->
            inputCount += 1
            val role = src.optString("role", "secondary").trim().lowercase(Locale.US).ifBlank { "secondary" }
            if (role == "rejected") {
                if (rejectedKept >= TEACHER_RESEARCH_REJECTED_OUTCOME_CAP) return@streamJsonArrayFile
                rejectedKept += 1
            }
            out.put(compactTeacherResearchOutcomeRow(src))
        }
        Log.i(
            TAG,
            "teacher research outcome payload compacted (streamed) input=$inputCount output=${out.length()} rejectedKept=$rejectedKept rejectedCap=$TEACHER_RESEARCH_REJECTED_OUTCOME_CAP"
        )
        return out
    }

    private fun loadLocalSavedSnapshots(date: String, limit: Int = 200): JSONArray {
        val file = File(MarketMLService.evaluationSnapshotsPath(context, date))
        val rows = JSONArray()
        if (EvaluationStore.dateOf(file.name) == null) {
            if (!file.exists() || file.length() <= 0L) return JSONArray()
            streamJsonArrayFile(file) { row -> if (rows.length() < limit) rows.put(row) }
            return rows
        }
        // R6 read pin: plain if present, else the activated gz generation (cold history).
        try {
            EvaluationStorageMigrator.withRead(context, date) {
                val auth = EvaluationStore.authoritative(file) ?: return@withRead
                if (auth == file && file.length() <= 0L) return@withRead
                val reader = EvaluationStore.openAuthoritativeReader(file) ?: return@withRead
                reader.use { buffered ->
                    JsonReader(buffered).use { jr ->
                        jr.beginArray()
                        while (jr.hasNext() && rows.length() < limit) {
                            rows.put(readJsonObject(jr))
                        }
                    }
                }
            }
        } catch (_: IllegalArgumentException) {
            return JSONArray()
        }
        return rows
    }

    private fun logTeacherResearchThrowable(scope: String, t: Throwable) {
        val runtime = Runtime.getRuntime()
        val memory = "mem used=${(runtime.totalMemory() - runtime.freeMemory()) / 1048576}MB max=${runtime.maxMemory() / 1048576}MB"
        Log.e(TAG, "$scope failed throwable=${t.javaClass.name} message=${t.message ?: ""} $memory", t)
    }

    private fun teacherResearchRebuildKey(targetDate: String): String {
        val snapshotsFile = File(MarketMLService.evaluationSnapshotsPath(context, targetDate))
        val outcomesFile = File(MarketMLService.evaluationOutcomesPath(context, targetDate))
        // R6: key on the authoritative representation (plain if present, else activated gz).
        val snap = EvaluationStore.authoritative(snapshotsFile) ?: snapshotsFile
        val outs = EvaluationStore.authoritative(outcomesFile) ?: outcomesFile
        return listOf(
            targetDate,
            snap.length().toString(),
            snap.lastModified().toString(),
            outs.length().toString(),
            outs.lastModified().toString()
        ).joinToString(":")
    }

    private fun scheduleTeacherResearchRebuild(targetDate: String) {
        val rebuildKey = teacherResearchRebuildKey(targetDate)
        if (teacherResearchLastRebuildKey == rebuildKey) return
        // b553 W2: the rebuild is a long pure-Python call on the day's snapshot file and shares the one Chaquopy GIL
        // with brain.analyze (SYNTHETIC: concurrent Python CPU work made analyze 3.4x slower). It is a derived report,
        // so it starts only when a poll is neither running nor due (and no abandoned analyze is still running).
        // The key is not consumed, so the next request retries; the previous report and status stay as they are.
        if (!teacherResearchStartAllowed()) {
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_DEFERRED: date=$targetDate reason=PRIORITY_WINDOW")
            return
        }
        if (!teacherResearchRebuildInFlight.compareAndSet(false, true)) return
        // Gemini B10: a direct rebuild owns the date while it runs (CI 47497688148 / 47504015841: a scheduled rebuild
        // started by a status read held the pins or published first). Defer without consuming the key.
        if (directRebuilds.get() > 0) {
            teacherResearchRebuildInFlight.set(false)
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_DEFERRED: date=$targetDate reason=DIRECT_REBUILD_OWNS_DATE")
            return
        }
        teacherResearchLastRebuildKey = rebuildKey
        // b553 R4: the attempt owns the status it writes; any other status write or publication ends that ownership,
        // so a late deferral or failure of this attempt can never roll back a newer READY / error.
        val attempt = TeacherResearchPublication.beginRebuild(prefs,
            File(MarketMLService.evaluationResearchReportPath(context, targetDate)))
        teacherResearchLaunch {
            try {
                Log.i(TAG, "teacher research local rebuild scheduled date=$targetDate")
                when (runTeacherResearchRebuild(targetDate, attempt, sched = true)) {
                    TeacherResearchRun.PUBLISHED -> Unit
                    TeacherResearchRun.DEFERRED_AT_START, TeacherResearchRun.DEFERRED_AFTER_PREP,
                    TeacherResearchRun.INPUT_MOVED, TeacherResearchRun.STALE_INPUT, TeacherResearchRun.NEWER_REPORT -> {
                        // b553 R2: not a failure. The same key may retry; the previous report and status stay.
                        teacherResearchLastRebuildKey = ""
                        TeacherResearchPublication.restoreIfOwner(prefs, attempt)
                    }
                    TeacherResearchRun.NOT_AVAILABLE -> {
                        teacherResearchLastRebuildKey = ""
                        TeacherResearchPublication.failIfOwner(prefs, attempt, "LOCAL_REPORT_NOT_AVAILABLE")
                    }
                }
            } catch (t: Throwable) {
                teacherResearchLastRebuildKey = ""
                logTeacherResearchThrowable("scheduleTeacherResearchRebuild", t)
                TeacherResearchPublication.failIfOwner(prefs, attempt, t.javaClass.simpleName)
            } finally {
                teacherResearchRebuildInFlight.set(false)
            }
        }
    }

    /** Test seam (b553 W2): a poll is running or due, or an abandoned analyze still holds the interpreter. */
    internal var teacherResearchStartAllowed: () -> Boolean = {
        MaintenancePriority.startAllowed() && !PyTimeout.isTimedOutCallInFlight("poll.brain")
    }

    /** Test seam (b553 R2): where the rebuild body runs. Production: the IO-dispatched rebuild scope. */
    internal var teacherResearchLaunch: (suspend () -> Unit) -> Unit = { body -> teacherResearchScope.launch { body() } }

    /** Test seam (b553 R2): the Python report call. Production: brain.session_teacher_research_report. */
    internal var teacherResearchPython: (String, File, File) -> String = { date, snapshots, outcomes ->
        Python.getInstance().getModule("brain").callAttr("session_teacher_research_report", date,
            snapshots.absolutePath, outcomes.absolutePath).toString()
    }

    /**
     * b553 W2: the one Python call of both rebuild routes, as a telemetry stage (so a concurrent brain call can name
     * it) with its duration logged; the 4 Dec phone log showed rebuilds scheduled but never how long they ran.
     */
    private fun timedTeacherResearchReport(targetDate: String, snapshotsInput: File, outcomesInput: File,
                                           snapshotRows: Int, outcomeRows: Int): String {
        val inputBytes = snapshotsInput.length() + outcomesInput.length()
        val started = System.nanoTime()
        var ok = false
        try {
            return StageTelemetry.stage(StageTelemetry.TEACHER_RESEARCH, targetDate) {
                teacherResearchPython(targetDate, snapshotsInput, outcomesInput)
            }.also { ok = true }
        } finally {
            snapshotsInput.delete()
            outcomesInput.delete()
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_TIMING: date=$targetDate python_ms=${(System.nanoTime() - started) / 1_000_000L} " +
                "input_bytes=$inputBytes snapshots=$snapshotRows outcomes=$outcomeRows ok=$ok")
        }
    }

    internal enum class TeacherResearchRun { PUBLISHED, DEFERRED_AT_START, DEFERRED_AFTER_PREP, INPUT_MOVED, STALE_INPUT, NEWER_REPORT, NOT_AVAILABLE }

    private class TeacherResearchInputs(val key: String, val snapshots: JSONArray, val outcomes: JSONArray)

    /**
     * b553 R2: the ONLY part that runs under the evaluation writer pin. It copies a consistent, bounded compaction of
     * the day's inputs (the existing candidate/outcome caps) and checks the input identity did not move while copying.
     * Python and persistence run after the pin is released.
     */
    private fun copyTeacherResearchInputsPinned(targetDate: String): Pair<TeacherResearchInputs?, TeacherResearchRun?> {
        val snapshotsFile = File(MarketMLService.evaluationSnapshotsPath(context, targetDate))
        val outcomesFile = File(MarketMLService.evaluationOutcomesPath(context, targetDate))
        if (!snapshotsFile.exists() || !outcomesFile.exists()) return null to TeacherResearchRun.NOT_AVAILABLE
        val keyBefore = teacherResearchRebuildKey(targetDate)
        val compactSnapshots = buildTeacherResearchSnapshotPayload(snapshotsFile)
        val outcomes = buildTeacherResearchOutcomePayload(outcomesFile)
        if (teacherResearchRebuildKey(targetDate) != keyBefore) return null to TeacherResearchRun.INPUT_MOVED
        if (compactSnapshots.length() == 0 || outcomes.length() == 0) return null to TeacherResearchRun.NOT_AVAILABLE
        return TeacherResearchInputs(keyBefore, compactSnapshots, outcomes) to null
    }

    /**
     * b553 R2 (Codex review item 2). Before: the whole rebuild (input preparation, the Python call and persistence)
     * ran inside EvaluationStorageMigrator.withWrite, and the priority check ran only when the coroutine was launched.
     * Now: admission is rechecked when the worker actually starts and again after the copy; the pin covers only the
     * copy; Python runs unpinned; publication is a short pinned step that refuses stale work.
     */
    internal fun runTeacherResearchRebuild(
        targetDate: String,
        attempt: TeacherResearchPublication.Attempt = TeacherResearchPublication.observe(prefs,
            File(MarketMLService.evaluationResearchReportPath(context, targetDate))),
        sched: Boolean = false
    ): TeacherResearchRun {
        if (!sched) directRebuilds.incrementAndGet()
        try {
        val t0 = System.nanoTime()
        fun ms(from: Long) = (System.nanoTime() - from) / 1_000_000L
        if (!teacherResearchStartAllowed() || (sched && directRebuilds.get() > 0)) {
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_DEFERRED: date=$targetDate reason=PRIORITY_AT_WORKER_START")
            return TeacherResearchRun.DEFERRED_AT_START
        }
        val (inputs, notReady) = try {
            EvaluationStorageMigrator.withWrite(context, targetDate) { copyTeacherResearchInputsPinned(targetDate) }
        } catch (e: java.io.IOException) {
            logTeacherResearchThrowable("rebuildTeacherResearchReportIfPossible.storage", e)
            null to TeacherResearchRun.NOT_AVAILABLE
        } catch (e: IllegalArgumentException) {
            copyTeacherResearchInputsPinned(targetDate)
        }
        val pinnedMs = ms(t0)
        if (inputs == null) {
            val why = notReady ?: TeacherResearchRun.NOT_AVAILABLE
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_PHASES: date=$targetDate result=$why pinned_copy_ms=$pinnedMs")
            return why
        }
        if (!teacherResearchStartAllowed()) {
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_DEFERRED: date=$targetDate reason=PRIORITY_AFTER_PREP pinned_copy_ms=$pinnedMs")
            return TeacherResearchRun.DEFERRED_AFTER_PREP
        }
        val inputDir = File(context.cacheDir, "teacher_research_inputs").apply { mkdirs() }
        val snapshotsInput = File.createTempFile("${targetDate}_snapshots_", ".json", inputDir)
        val outcomesInput = File.createTempFile("${targetDate}_outcomes_", ".json", inputDir)
        val t1 = System.nanoTime()
        var pyMs = -1L
        var result = TeacherResearchRun.NOT_AVAILABLE
        try {
            writeTeacherResearchBridgeInput(snapshotsInput, inputs.snapshots)
            writeTeacherResearchBridgeInput(outcomesInput, inputs.outcomes)
            val reportRaw = timedTeacherResearchReport(targetDate, snapshotsInput, outcomesInput,
                inputs.snapshots.length(), inputs.outcomes.length())
            pyMs = ms(t1)
            val report = JSONObject(reportRaw)
            if (report.optBoolean("ok", false)) result = publishTeacherResearchReport(targetDate, report, inputs.key, attempt)
            return result
        } finally {
            snapshotsInput.delete(); outcomesInput.delete()
            Log.i(TAG, "TEACHER_RESEARCH_REBUILD_PHASES: date=$targetDate result=$result pinned_copy_ms=$pinnedMs " +
                "python_ms=$pyMs total_ms=${ms(t0)}")
        }
        } finally {
            if (!sched) directRebuilds.decrementAndGet()
        }
    }

    /** Test seam (B10): direct rebuilds currently owning their date. */
    internal fun teacherResearchDirectActiveForTest(): Int = directRebuilds.get()

    /**
     * b553 R4: the rebuild's commit step goes through the one process-wide [TeacherResearchPublication] operation (shared
     * with the evening evaluation): generation + content check, input identity re-check, atomic replace, readback and
     * cache under one lock. The date pin is taken outside that lock (same order as the evening path).
     */
    private fun publishTeacherResearchReport(targetDate: String, report: JSONObject, inputKey: String?,
                                             attempt: TeacherResearchPublication.Attempt): TeacherResearchRun =
        EvaluationStore.withRead(targetDate) {
            val r = TeacherResearchPublication.publish(prefs, File(MarketMLService.evaluationResearchReportPath(context, targetDate)),
                targetDate, report, TeacherResearchPublication.Source.REBUILD, attempt,
                stillCurrent = { inputKey == null || teacherResearchRebuildKey(targetDate) == inputKey })
            when (r.outcome) {
                TeacherResearchPublication.Outcome.PUBLISHED -> TeacherResearchRun.PUBLISHED
                TeacherResearchPublication.Outcome.NEWER_REPORT -> TeacherResearchRun.NEWER_REPORT
                TeacherResearchPublication.Outcome.STALE_INPUT -> TeacherResearchRun.STALE_INPUT
                TeacherResearchPublication.Outcome.READBACK_FAILED -> TeacherResearchRun.NOT_AVAILABLE
            }
        }

    private fun rebuildTeacherResearchReportFromRemoteIfPossible(targetDate: String): JSONObject? {
        return try {
            val snapshots = SupabaseClient.fetchBrainSnapshots(targetDate)
            val outcomes = compactTeacherResearchOutcomePayload(SupabaseClient.fetchEvaluationOutcomesForDate(targetDate))
            if (snapshots.length() <= 0 || outcomes.length() <= 0) return null

            val compactSnapshots = JSONArray()
            for (i in 0 until snapshots.length()) {
                val row = snapshots.optJSONObject(i) ?: continue
                compactSnapshots.put(compactTeacherResearchSnapshot(row))
            }
            if (compactSnapshots.length() <= 0) return null

            val attempt = TeacherResearchPublication.observe(prefs, File(MarketMLService.evaluationResearchReportPath(context, targetDate)))
            val inputDir = File(context.cacheDir, "teacher_research_inputs").apply { mkdirs() }
            val snapshotsInput = File.createTempFile("${targetDate}_remote_snapshots_", ".json", inputDir)
            val outcomesInput = File.createTempFile("${targetDate}_remote_outcomes_", ".json", inputDir)
            writeTeacherResearchBridgeInput(snapshotsInput, compactSnapshots)
            writeTeacherResearchBridgeInput(outcomesInput, outcomes)

            val reportRaw = timedTeacherResearchReport(targetDate, snapshotsInput, outcomesInput,
                compactSnapshots.length(), outcomes.length())
            val report = JSONObject(reportRaw)
            if (!report.optBoolean("ok", false)) return null

            if (publishTeacherResearchReport(targetDate, report, null, attempt) == TeacherResearchRun.PUBLISHED) report else null
        } catch (e: Throwable) {
            logTeacherResearchThrowable("rebuildTeacherResearchReportFromRemoteIfPossible", e)
            null
        }
    }

    private fun isTradeModeExplicit(): Boolean = prefs.getBoolean(PREF_TRADE_MODE_EXPLICIT, false)

    @JavascriptInterface
    fun isNative(): Boolean = true

    /**
     * M0 full-day research collector status (collection only). post-b549 correction: a FAST READ of the precomputed snapshot
     * ([ResearchStatusCache]); it takes no collector lock, reads no file and never reconciles, so it cannot wait behind the
     * collector's mutation lock or parse the growing evidence on the JavaScript bridge thread. `snapshot.state` says
     * FRESH / STALE / INITIALIZING / ERROR; a missing or too-old snapshot has no counts. The data is refreshed by one
     * background worker; reconciliation stays at its existing points (service start, `maybeReconcile` after polls).
     */
    @JavascriptInterface
    fun getResearchCollectorStatus(): String = try {
        ResearchStatusCache.read(File(context.filesDir, ResearchCollector.DIR))
    } catch (t: Throwable) {
        JSONObject().put("label", "ERROR").put("label_text", "Full-day research — status unavailable")
            .put("error", t.javaClass.simpleName).toString()
    }

    /**
     * Explicit user opt-in/out for the M0 collector. Changes no trading, Paper, Real or EV behaviour. This is a user tap, not
     * a render: as before, enabling reconciles once so the collector's start session exists immediately, and (only here) the
     * status is then recomputed synchronously so the readback is the REAL state. If that recompute fails the reply is an
     * explicit error, never the previous snapshot's `enabled`.
     */
    @JavascriptInterface
    fun setResearchCollectorEnabled(enabled: Boolean): String = try {
        val dir = File(context.filesDir, ResearchCollector.DIR)
        val now = System.currentTimeMillis()
        ResearchCollector.setEnabled(dir, enabled, now)
        if (enabled) ResearchCollector.reconcile(dir, now)
        if (ResearchStatusCache.refreshNow(dir)) getResearchCollectorStatus()
        else JSONObject().put("label", "ERROR").put("label_text", "Full-day research — status unavailable").put("error", "REFRESH_FAILED").toString()
    } catch (t: Throwable) {
        JSONObject().put("label", "ERROR").put("error", t.javaClass.simpleName).toString()
    }

    /**
     * Stage 2 CI-2: user-initiated, read-only research export via the Storage Access Framework (ACTION_CREATE_DOCUMENT).
     * Opens the system picker; the result is delivered to window.m0OnResearchExportResult and via
     * [getResearchExportResult]. [pwaIdentityJson] carries the PWA version/build/app.js identity for the manifest.
     */
    @JavascriptInterface
    fun exportResearchEvidence(pwaIdentityJson: String?): String = try {
        val act = context as? MainActivity
        when {
            act == null -> JSONObject().put("status", "UNAVAILABLE").put("reason", "NO_ACTIVITY").toString()
            ResearchExport.running -> JSONObject().put("status", "BUSY").toString()
            else -> { act.runOnUiThread { act.launchResearchExport(pwaIdentityJson) }
                JSONObject().put("status", "PICKER_OPENING").toString() }
        }
    } catch (t: Throwable) {
        JSONObject().put("status", "ERROR").put("error", t.javaClass.simpleName).toString()
    }

    /** Explicit one-seal research export; only current owner/head-verified archived
     * synchronized shadow envelopes. Preserve compressed bytes and hash-bearing name. */
    @JavascriptInterface
    fun exportBnfArchivedShadowSeal(filename: String, hash: String): String = try {
        require(!MaintenancePriority.shouldYield()) { "MARKET_WORK_BUSY" }
        val owner = CloudSession(context).cachedOwnerId() ?: error("OWNER_UNVERIFIED")
        val restored = CloudRecovery.restoreBnfCandidateAudit(context, filename, hash)
        require(restored.document.getString("schema") == "mr.bnf.synchronized_shadow.review.v2")
        require(restored.document.getString("owner_id") == owner &&
            CloudSession(context).cachedOwnerId() == owner && CloudRecovery.owner(context) == owner)
        saveExportBytes(filename, "application/gzip", restored.packed).put("sha256",hash).toString()
    } catch (e: Exception) {
        JSONObject().put("ok",false).put("reason","ARCHIVE_EXPORT_REFUSED").toString()
    }

    @JavascriptInterface
    fun getResearchExportResult(): String =
        (ResearchExport.lastResult ?: JSONObject().put("status", if (ResearchExport.running) "RUNNING" else "NONE"))
            .let { JSONObject(it.toString()).put("running", ResearchExport.running) }.toString()

    @JavascriptInterface
    fun cancelResearchExport(): String {
        if (ResearchExport.running) ResearchExport.cancelRequested = true
        return JSONObject().put("cancel_requested", ResearchExport.cancelRequested).put("running", ResearchExport.running).toString()
    }

    @JavascriptInterface
    fun startMarketService() {
        clearStaleSessionStateIfNeeded()
        if (!hasTodayBaseline()) {
            Log.w(TAG, "startMarketService skipped: no baseline locked for today")
            LogBuffer.add('W', TAG, "startMarketService skipped: no baseline locked for today")
            prefs.edit().putBoolean("service_running", false).commit()
            return
        }
        val now = System.currentTimeMillis()
        val running = prefs.getBoolean("service_running", false)
        val lastStartReq = prefs.getLong("last_start_req_ms", 0L)
        val sinceLastReq = if (lastStartReq > 0L) now - lastStartReq else Long.MAX_VALUE
        if (running && sinceLastReq in 0 until startDebounceMs) {
            Log.w(TAG, "startMarketService debounced: running=$running sinceLastReqMs=$sinceLastReq")
            LogBuffer.add('W', TAG, "startMarketService debounced: running=$running sinceLastReqMs=$sinceLastReq")
            return
        }
        prefs.edit().putLong("last_start_req_ms", now).commit()
        Log.i(TAG, "startMarketService request: running=$running sinceLastReqMs=$sinceLastReq")
        LogBuffer.add('I', TAG, "startMarketService request: running=$running sinceLastReqMs=$sinceLastReq")
        val intent = Intent(context, MarketWatchService::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            context.startForegroundService(intent)
        } else {
            context.startService(intent)
        }
    }

    @JavascriptInterface
    fun requestImmediatePoll() {
        clearStaleSessionStateIfNeeded()
        if (!hasTodayBaseline()) {
            Log.w(TAG, "requestImmediatePoll skipped: no baseline locked for today")
            LogBuffer.add('W', TAG, "requestImmediatePoll skipped: no baseline locked for today")
            return
        }
        val intent = Intent(context, MarketWatchService::class.java).apply {
            action = MarketWatchService.ACTION_FORCE_POLL
        }
        Log.i(TAG, "requestImmediatePoll")
        LogBuffer.add('I', TAG, "requestImmediatePoll")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            context.startForegroundService(intent)
        } else {
            context.startService(intent)
        }
    }

    @JavascriptInterface
    fun stopMarketService() {
        stopMarketServiceInternal(explicitUserStop = false)
    }

    @JavascriptInterface
    fun userStopMarketService() {
        stopMarketServiceInternal(explicitUserStop = true)
    }

    private fun stopMarketServiceInternal(explicitUserStop: Boolean) {
        try {
            // NB1: Use stopService() instead of startService("STOP") to avoid background runtime exceptions
            val intent = Intent(context, MarketWatchService::class.java)
            Log.i(TAG, "stopMarketService request")
            LogBuffer.add('I', TAG, "stopMarketService request")
            val running = prefs.getBoolean("service_running", false)
            if (running && !explicitUserStop) {
                LogBuffer.add('W', TAG, "stopMarketService ignored: healthy service adopted by recreated WebView")
                return
            }
            val now = System.currentTimeMillis()
            val lastStopReq = prefs.getLong("last_stop_req_ms", 0L)
            val sinceLastReq = if (lastStopReq > 0L) now - lastStopReq else Long.MAX_VALUE
            if (sinceLastReq in 0 until 1500L) {
                Log.w(TAG, "stopMarketService debounced: sinceLastReqMs=$sinceLastReq")
                LogBuffer.add('W', TAG, "stopMarketService debounced: sinceLastReqMs=$sinceLastReq")
                return
            }
            prefs.edit().putLong("last_stop_req_ms", now).commit()
            context.stopService(intent)
            
            // Explicitly update running flag for immediate UI response
            prefs.edit().putBoolean("service_running", false).commit()
        } catch (e: Exception) {
            Log.e(TAG, "stopMarketService failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun sendNotification(title: String, body: String, type: String) {
        if (!type.startsWith("ops_")) {
            Log.w(TAG, "sendNotification blocked for non-operational type=$type title=$title")
            LogBuffer.add('W', TAG, "JS_NOTIFICATION_BLOCKED: type=$type title=$title")
            return
        }
        NotificationHelper.send(context, title, body, type.removePrefix("ops_"))
    }

    // --- NEW: Data Push (JS -> Kotlin) ---

    @JavascriptInterface
    fun setApiToken(token: String): Boolean {
        val previous = BrokerTokenState.usable(prefs, System.currentTimeMillis())
        val ok = BrokerTokenState.set(prefs, token, System.currentTimeMillis())
        if (ok) {
            MarketOpenScheduler.scheduleNextMarketOpen(context)
            if (BrokerTokenState.shouldWake(previous, token, MarketWatchService.monitorServiceLive))
                MarketOpenScheduler.maybeStartIngestionNow(context, "token_update")
        }
        return ok
    }

    @JavascriptInterface
    fun setSupabaseUserSession(accessToken: String): String {
        val token = accessToken.trim()
        if (AuthAccess.isDisallowedClientSecret(token)) {
            Log.w(TAG, "setSupabaseUserSession rejected disallowed credential")
            return JSONObject()
                .put("ok", false)
                .put("error", "disallowed_credential")
                .put("containment", AuthAccess.CONTAINMENT)
                .toString()
        }
        AuthAccess.setUserAccessToken(token)
        prefs.edit().putString(AuthAccess.PREF_USER_ACCESS_TOKEN, AuthAccess.hasUserJwt().let {
            if (it) token else ""
        }).commit()
        return JSONObject(AuthAccess.statusJson()).put("ok", true).toString()
    }

    @JavascriptInterface
    fun clearSupabaseUserSession(): String {
        AuthAccess.clearUserAccessToken()
        prefs.edit().remove(AuthAccess.PREF_USER_ACCESS_TOKEN).commit()
        return JSONObject(AuthAccess.statusJson()).put("ok", true).toString()
    }

    @JavascriptInterface
    fun setAuthSessionEnabled(enabled: Boolean): String {
        AuthAccess.setSessionEnabled(enabled)
        prefs.edit().putBoolean(AuthAccess.PREF_SESSION_ENABLED, enabled).commit()
        Log.i(TAG, "setAuthSessionEnabled=$enabled containment=${AuthAccess.CONTAINMENT}")
        return JSONObject(AuthAccess.statusJson()).put("ok", true).toString()
    }

    @JavascriptInterface
    fun getAuthAccessStatus(): String = AuthAccess.statusJson()

    /**
     * Legacy whole-list write (an older PWA). Insert-only since the R3-lite revision: it can add a missing, not-closed id but never
     * overwrites, removes, or creates/clears a close marker (see [OpenTradesStore.write]). The PWA now uses the ID-scoped commands.
     */
    @JavascriptInterface
    fun setOpenTrades(json: String) {
        if (writeFromCurrentPage(OpenTradesStore.Write.FAILED) { OpenTradesStore.write(prefs, json) } ==
            OpenTradesStore.Write.WRITTEN) PositionTickService.ensureRunning(context)
    }

    /** ID-scoped ENTRY. Returns an ack JSON `{ok, outcome, id, detail, rows}`; refused for an id with a local close decision. */
    @JavascriptInterface
    fun openTradeUpsert(rowJson: String): String = openTradeCommand { OpenTradesStore.upsert(prefs, rowJson) }

    /** ID-scoped ALLOWED ROLLBACK of a removal (not recorded close, recovered acceptance). Refused when a durable close exists. */
    @JavascriptInterface
    fun openTradeRestore(rowJson: String): String = openTradeCommand { OpenTradesStore.restore(prefs, rowJson) }

    /** ID-scoped INTENTIONAL close/removal: the only command that creates a removal marker. */
    @JavascriptInterface
    fun openTradeRemove(id: String): String = openTradeCommand { OpenTradesStore.remove(prefs, id) }

    private inline fun openTradeCommand(block: () -> OpenTradesStore.Ack): String {
        val ack = try {
            writeFromCurrentPage(OpenTradesStore.Ack(OpenTradesStore.Outcome.CONTENDED, null, "RESTORE_IN_PROGRESS"), block)
        } catch (t: Throwable) {
            Log.w(TAG, "openTradeCommand failed: ${t.javaClass.simpleName}")
            OpenTradesStore.Ack(OpenTradesStore.Outcome.REJECTED_INVALID, null, "EXCEPTION_${t.javaClass.simpleName}")
        }
        // the command is already committed and acknowledged; a failure to start the tick service must not turn the ack into an exception
        if (ack.outcome == OpenTradesStore.Outcome.APPLIED && ack.id != null) {
            try { PositionTickService.ensureRunning(context) } catch (t: Throwable) { Log.w(TAG, "ensureRunning after open-trade command failed: ${t.javaClass.simpleName}") }
        }
        return ack.toJson()
    }

    @JavascriptInterface
    fun setBaseline(json: String) {
        val normalized = try {
            val obj = JSONObject(json)
            if (obj.optString("date", "").isBlank()) {
                obj.put("date", todayIstDate())
            }
            obj.toString()
        } catch (e: Exception) {
            json
        }
        val last = prefs.getString("morning_baseline", "")
        if (normalized == last) return
        prefs.edit()
            .putString("morning_baseline", normalized)
            .putString("last_poll_date", todayIstDate())
            .also { BrainResultStore.clear(context, it) }
            .commit()
    }

    @JavascriptInterface
    fun setMorningInput(json: String): String =
        writeFromCurrentPage(bridgeFail("RESTORE_IN_PROGRESS")) { setMorningInputLocal(json) }

    private fun setMorningInputLocal(json: String): String {
        return try {
            val obj = JSONObject(json)
            val missing = missingNumericFields(
                obj,
                listOf(
                    "fiiCash" to "FII Cash",
                    "fiiShortPct" to "FII Short %",
                    "diiCash" to "DII Cash",
                    "fiiIdxFut" to "FII Idx Fut",
                    "fiiStkFut" to "FII Stk Fut",
                    "dowClose" to "Dow Close",
                    "crudeSettle" to "Crude Settle",
                    "giftSpot" to "GIFT Spot"
                )
            )
            if (missing.isNotEmpty()) return bridgeFail("Missing required morning input: ${missing.joinToString(", ")}")

            val token = (prefs.getString("auth_token", "") ?: "").trim()
            if (token.isEmpty()) {
                return bridgeFail("Upstox token missing. Please paste token to enable auto polling and morning baseline lock.")
            }

            val bnfExpiry = resolveNearestExpiry("NSE_INDEX|Nifty Bank", token)
            if (bnfExpiry == null) {
                return bridgeFail("Failed to discover valid expiries from Upstox. Check token/connectivity.")
            }

            val live = fetchLiveIndexQuotes(token)
                ?: return bridgeFail("Failed to fetch live quotes from Upstox.")
            if (live.bnfSpot <= 0.0 || live.vix <= 0.0) {
                return bridgeFail("Invalid live quotes from Upstox.")
            }

            obj.put("bnfSpot", live.bnfSpot)
            obj.remove("nfSpot")
            obj.put("vix", live.vix)
            obj.put("bnfExpiry", bnfExpiry)
            obj.remove("nfExpiry")
            val today = todayIstDate()
            val nowMs = System.currentTimeMillis()
            obj.put("date", today)
            // b507: the lock carries its own session identity; consumers reject any other session.
            obj.put("_session", today)
            obj.put("_captured_at_ms", nowMs)

            val prior = SessionInputs.read(prefs.getString(SessionInputs.PREF_KEY, null))
            val built = SessionInputs.withMorning(prior, nowMs, obj)
            if (!built.ok) return bridgeFail("Morning lock rejected: ${built.error}")
            val rec = built.record!!
            obj.put("_morning_revision", rec.optString("revision"))
                .put("_snapshot_revision", rec.optString("snapshot_revision"))
            val globalDirection = JSONObject()
                .put("dowClose", rec.optString("dowClose").toDouble())
                .put("crudeSettle", rec.optString("crudeSettle").toDouble())
                .put("_date", today).put("session", today).put("morning_revision", rec.optString("revision"))

            // b507 (condition 4): one commit() for the lock, the acknowledged pair state and the result
            // invalidation; success is reported only after the write is confirmed and read back.
            val committed = AnalysisAuthority.shared.commitInputs { prefs.edit()
                .putString("morning_input", obj.toString())
                .putString("morning_baseline", obj.toString())
                .putString("global_direction", globalDirection.toString())
                .putString(SessionInputs.PREF_KEY, built.state!!.toString())
                .putString("expiry_bnf", bnfExpiry)
                .putString("last_poll_date", today)
                .also { BrainResultStore.clear(context, it) }
                .commit() }
            sessionInputSaveResult(committed, "morning", rec, today, nowMs)
        } catch (e: Exception) {
            bridgeFail("Invalid morning input: ${e.message}")
        }
    }

    @JavascriptInterface
    fun setEveningClose(json: String): String =
        writeFromCurrentPage(bridgeFail("RESTORE_IN_PROGRESS")) { setEveningCloseLocal(json) }

    private fun setEveningCloseLocal(json: String): String {
        return try {
            val obj = JSONObject(json)
            val missing = missingNumericFields(
                obj,
                listOf(
                    "dow" to "Dow Close",
                    "crude" to "Crude Settle",
                    "gift" to "GIFT Close"
                )
            )
            if (missing.isNotEmpty()) return bridgeFail("Missing required evening close: ${missing.joinToString(", ")}")
            val nowMs = System.currentTimeMillis()
            val prior = SessionInputs.read(prefs.getString(SessionInputs.PREF_KEY, null))
            val built = SessionInputs.withEvening(prior, nowMs, obj)
            if (!built.ok) return bridgeFail("Evening reference rejected: ${built.error}")
            val rec = built.record!!
            obj.put("_intended_session", rec.optString("intended_session")).put("_captured_at_ms", nowMs)
            val committed = AnalysisAuthority.shared.commitInputs { prefs.edit()
                .putString("evening_close_baseline", obj.toString())
                .putString(SessionInputs.PREF_KEY, built.state!!.toString())
                .also { BrainResultStore.clear(context, it) }
                .commit() }
            sessionInputSaveResult(committed, "evening", rec, todayIstDate(), nowMs)
        } catch (e: Exception) {
            bridgeFail("Invalid evening close: ${e.message}")
        }
    }

    /**
     * b507 (condition 4): authoritative save acknowledgement. Reads the pair back from prefs and returns the
     * stored values and revisions; any mismatch or failed commit is a failure the UI must show as NOT saved.
     */
    private fun sessionInputSaveResult(committed: Boolean, kind: String, rec: JSONObject, session: String, nowMs: Long): String {
        val ack = SessionInputs.acknowledge(committed, kind, rec, prefs.getString(SessionInputs.PREF_KEY, null), session, nowMs)
        if (!ack.optBoolean("ok")) {
            LogBuffer.add('E', TAG, "SESSION_INPUT_SAVE_FAILED: kind=$kind committed=$committed")
            return ack.toString()
        }
        LogBuffer.add('I', TAG, "SESSION_INPUT_SAVED: kind=$kind rev=${ack.optString("revision")} " +
            "input_rev=${ack.optJSONObject("state")?.optString("input_revision")} status=${ack.optJSONObject("state")?.optString("status")}")
        requestAnalysisRefreshAfterSave()
        return ack.toString()
    }

    private fun requestAnalysisRefreshAfterSave() {
        if (!prefs.getBoolean("service_running", false)) {
            LogBuffer.add('I', TAG, "ANALYSIS_REFRESH_PENDING: service not running; next poll computes")
            return
        }
        try {
            val intent = Intent(context, MarketWatchService::class.java).apply {
                action = MarketWatchService.ACTION_ANALYSIS_REFRESH
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(intent)
            else context.startService(intent)
        } catch (e: Exception) {
            LogBuffer.add('W', TAG, "ANALYSIS_REFRESH_REQUEST_FAILED: ${e.javaClass.simpleName}")
        }
    }

    /** b510 X1: bounded Paper buying research status (read-only; research only, no trade authority). */
    @JavascriptInterface
    fun getPaperBuyingResearchStatus(): String = PaperBuyingResearch.status(context.filesDir)

    /**
     * b510 X1: writes a bounded JSON export of the research journal to Downloads (native bytes; the
     * journal never transits the JS bridge). Returns {ok, status, file, sha256, bytes}; no local path.
     */
    @JavascriptInterface
    fun exportPaperBuyingResearchJournal(): String {
        return try {
            val now = System.currentTimeMillis()
            val env = PaperBuyingResearch.exportEnvelope(context.filesDir, now)
            if (env.optString("status") != "OK") return JSONObject().put("ok", false)
                .put("status", env.optString("status")).toString()
            val bytes = env.toString().toByteArray(Charsets.UTF_8)
            val name = "MarketRadar_X1_research_${todayIstDate()}_$now.json"
            saveExportBytes(name, "application/json", bytes)
            JSONObject().put("ok", true).put("status", "OK").put("file", name)
                .put("journal_sha256", env.optString("journal_sha256")).put("bytes", bytes.size).toString()
        } catch (e: Exception) {
            JSONObject().put("ok", false).put("status", "EXPORT_FAILED").toString()
        }
    }

    /** b507: acknowledged overnight input pair, its status for today and the refresh state (read-only). */
    @JavascriptInterface
    fun getOvernightInputState(): String {
        return try {
            val state = SessionInputs.read(prefs.getString(SessionInputs.PREF_KEY, null))
            SessionInputs.publicState(state, todayIstDate(), System.currentTimeMillis())
                .put("refresh", SessionInputs.read(prefs.getString(MarketWatchService.PREF_ANALYSIS_REFRESH_STATE, null)))
                .toString()
        } catch (e: Exception) {
            JSONObject().put("status", "UNAVAILABLE").put("error", e.javaClass.simpleName).toString()
        }
    }

    @JavascriptInterface
    fun setExpiries(bnf: String, @Suppress("UNUSED_PARAMETER") nf: String) {
        val today = todayIstDate()
        val expiry = bnf.trim()
        if (!isUsableExpiry(expiry, today)) {
            Log.w("NativeBridge", "IGNORING_INVALID_BNF_EXPIRY: bnf='$expiry' today=$today")
            return
        }
        prefs.edit().putString("expiry_bnf", expiry).commit()
    }

    @JavascriptInterface
    fun setContext(json: String) {
        var finalJson = json
        try {
            val ctxObj = JSONObject(finalJson)
            val modeFromCtx = normalizeTradeMode(ctxObj.optString("tradeMode", ""))
            val modeFromPrefs = normalizeTradeMode(prefs.getString(PREF_TRADE_MODE, ""))
            val explicit = isTradeModeExplicit()
            val resolvedMode = when {
                explicit && modeFromPrefs.isNotEmpty() -> modeFromPrefs
                modeFromCtx == "intraday" -> modeFromCtx
                modeFromPrefs == "intraday" -> modeFromPrefs
                else -> defaultTradeMode()
            }
            if (ctxObj.optString("tradeMode", "") != resolvedMode) {
                ctxObj.put("tradeMode", resolvedMode)
                finalJson = ctxObj.toString()
            }
            prefs.edit()
                .putString(PREF_TRADE_MODE, resolvedMode)
                .putBoolean(PREF_TRADE_MODE_EXPLICIT, explicit)
                .commit()
            LogBuffer.add('I', TAG, "TRADE_MODE_SET_CONTEXT: mode=$resolvedMode explicit=$explicit pref=${modeFromPrefs.ifEmpty { "none" }} ctx=${modeFromCtx.ifEmpty { "none" }}")
        } catch (e: Exception) {
            Log.w("NativeBridge", "setContext tradeMode normalize failed: ${e.message}")
        }
        try {
            if (isMLModelReady()) {
                val ctxObj = JSONObject(finalJson)
                val candsLite = ctxObj.optJSONArray("candsLite")
                if (candsLite != null && candsLite.length() > 0) {
                    val count = candsLite.length()
                    val firstId = candsLite.getJSONObject(0).optString("id", "")
                    
                    // b116/NB7: Enhanced change-guard (count + firstId + total length)
                    val totalLen = finalJson.length
                    if (count != lastScoredCandCount || firstId != lastScoredFirstCandId || totalLen != lastScoredTotalLen) {
                        for (i in 0 until count) {
                            val cand = candsLite.getJSONObject(i)
                            try {
                                // NB3: Per-iteration try/catch — if one candidate fails, others still score
                                val mlScored = scoreCandidate(cand)
                                if (mlScored != null) {
                                    // NB2: Copy all ML fields, guarding non-finite numbers rejected by JSONObject.
                                    cand.put("p_ml", finiteDouble(mlScored, "p_ml", 0.0))
                                    cand.put("mlAction", mlScored.optString("ml_action"))
                                    cand.put("mlEdge", finiteDouble(mlScored, "ml_edge", 0.0))
                                    cand.put("mlOod", mlScored.optBoolean("ml_ood", false))
                                    cand.put("mlOodFlag", mlScored.optBoolean("ml_ood_flag", mlScored.optBoolean("ml_ood", false)))
                                    cand.put("mlOodConf", finiteDouble(mlScored, "ml_ood_conf", 1.0))
                                    cand.put("mlOodWarn", mlScored.optJSONArray("ml_ood_warn") ?: JSONArray())
                                    cand.put("mlOodBlocked", mlScored.optBoolean("ml_ood_blocked", false))
                                    cand.put("mlRegime", mlScored.optString("ml_regime", ""))
                                }
                            } catch (e: Exception) {
                                Log.w("NativeBridge", "ML scoring failed for cand $i: ${e.message}")
                            }
                        }
                        lastScoredCandCount = count
                        lastScoredFirstCandId = firstId
                        lastScoredTotalLen = totalLen
                        finalJson = ctxObj.toString()
                        Log.d("NativeBridge", "Scored $count WebView candidates via setContext")
                    }
                }
            }
        } catch (e: Exception) {
            Log.w("NativeBridge", "setContext ML scoring failed: ${e.message}")
        }
        val lastCtx = prefs.getString("context", "")
        if (finalJson == lastCtx) return
        prefs.edit().putString("context", finalJson).commit()
    }

    @JavascriptInterface
    fun setGlobalDirection(json: String) {
        try {
            // b507: display-only copy. Analysis reads global direction solely from the acknowledged morning
            // record (SessionInputs.assemble); this no longer writes the analysis context.
            // b507: only the user-entered intraday quotes (dowNow/crudeNow/giftNow) are accepted here, dated by
            // native at receipt. dowClose/crudeSettle come solely from the acknowledged morning record, and this
            // no longer writes the analysis context.
            val incoming = JSONObject(json)
            val live = SessionInputs.liveQuotes(incoming, todayIstDate(), System.currentTimeMillis())
            prefs.edit().putString(SessionInputs.PREF_LIVE_KEY, live.toString()).commit()
        } catch (e: Exception) {
            Log.w(TAG, "setGlobalDirection failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun setTradeMode(mode: String) {
        persistTradeMode(mode, explicit = true)
    }

    @JavascriptInterface
    fun setTradeModeDefault(mode: String) {
        persistTradeMode(mode, explicit = false)
    }

    private fun persistTradeMode(mode: String, explicit: Boolean) {
        val normalized = normalizeTradeMode(mode).ifEmpty { defaultTradeMode() }
        val editor = prefs.edit()
            .putString(PREF_TRADE_MODE, normalized)
            .putBoolean(PREF_TRADE_MODE_EXPLICIT, explicit)
        try {
            val ctxObj = JSONObject(prefs.getString("context", "{}") ?: "{}")
            ctxObj.put("tradeMode", normalized)
            editor.putString("context", ctxObj.toString())
        } catch (e: Exception) {
            Log.w(TAG, "setTradeMode context update failed: ${e.message}")
        }
        editor.commit()
        LogBuffer.add('I', TAG, "TRADE_MODE_SET: mode=$normalized explicit=$explicit")
    }

    @JavascriptInterface
    fun triggerEvaluationJob(payloadJson: String): String {
        return try {
            val payload = try {
                JSONObject(payloadJson.ifBlank { "{}" })
            } catch (_: Exception) {
                JSONObject()
            }
            if (!payload.has("date_to") || payload.optString("date_to").isBlank()) {
                payload.put("date_to", todayIstDate())
            }
            if (!payload.has("date_from") || payload.optString("date_from").isBlank()) {
                val cal = Calendar.getInstance(TimeZone.getTimeZone("Asia/Kolkata"))
                cal.add(Calendar.DAY_OF_MONTH, -29)
                payload.put(
                    "date_from",
                    SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
                        timeZone = TimeZone.getTimeZone("Asia/Kolkata")
                    }.format(cal.time)
                )
            }
            if (!payload.has("mode") || payload.optString("mode").isBlank()) {
                payload.put("mode", "branch_evaluation")
            }
            if (!payload.has("index_scope") || payload.optJSONArray("index_scope") == null || payload.optJSONArray("index_scope")?.length() == 0) {
                payload.put("index_scope", JSONArray().put("BNF").put("NF"))
            }
            val raw = oraclePost("/evaluation-jobs", payload.toString())
            val obj = JSONObject(raw)
            obj.put("ok", true)
            obj.put("request_payload", payload)
            obj.put("requested_at", System.currentTimeMillis())
            val jobId = obj.optString("job_id", "")
            if (jobId.isNotBlank()) {
                prefs.edit()
                    .putString("last_evaluator_job_id", jobId)
                    .putLong("last_evaluator_job_started_ms", System.currentTimeMillis())
                    .commit()
            }
            saveEvaluationJobObject(obj)
            obj.toString()
        } catch (e: Exception) {
            bridgeFail("Evaluator trigger failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun getEvaluationJobStatus(jobId: String): String {
        return try {
            val resolvedJobId = jobId.trim().ifBlank {
                getCachedEvaluationJobObject().optString("job_id", "")
            }
            if (resolvedJobId.isBlank()) return bridgeFail("No evaluator job id available")
            val raw = oracleGet("/evaluation-jobs/$resolvedJobId")
            val obj = JSONObject(raw)
            obj.put("ok", true)
            val cached = getCachedEvaluationJobObject()
            if (cached.has("request_payload") && !obj.has("request_payload")) {
                obj.put("request_payload", cached.optJSONObject("request_payload"))
            }
            if (cached.has("requested_at") && !obj.has("requested_at")) {
                obj.put("requested_at", cached.optLong("requested_at"))
            }
            obj.put("updated_at", System.currentTimeMillis())
            saveEvaluationJobObject(obj)
            obj.toString()
        } catch (e: Exception) {
            bridgeFail("Evaluator status failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun getEvaluationJobProposals(jobId: String): String {
        return try {
            val resolvedJobId = jobId.trim().ifBlank {
                getCachedEvaluationJobObject().optString("job_id", "")
            }
            if (resolvedJobId.isBlank()) return bridgeFail("No evaluator job id available")
            val raw = oracleGet("/evaluation-jobs/$resolvedJobId/proposals")
            val obj = JSONObject(raw)
            obj.put("ok", true)
            obj.toString()
        } catch (e: Exception) {
            bridgeFail("Evaluator proposals failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun getApprovedBranchProposals(): String =
        mlDisplayData("proposals", 50, prefs.getString(PREF_APPROVED_BRANCH_PROPOSALS, "[]") ?: "[]")

    @JavascriptInterface
    fun refreshApprovedBranchProposals(): String = getApprovedBranchProposals()

    @JavascriptInterface
    fun getCachedEvaluationJob(): String {
        return getCachedEvaluationJobObject().toString()
    }

    @JavascriptInterface
    fun approveBranchProposal(rowId: String): String {
        return updateBranchProposalStatusInternal(rowId, "approved")
    }

    @JavascriptInterface
    fun rejectBranchProposal(rowId: String): String {
        return updateBranchProposalStatusInternal(rowId, "rejected")
    }

    @JavascriptInterface
    fun getTradeMode(): String {
        val stored = normalizeTradeMode(prefs.getString(PREF_TRADE_MODE, ""))
        return when {
            isTradeModeExplicit() && stored.isNotEmpty() -> stored
            stored == "intraday" -> stored
            else -> defaultTradeMode()
        }
    }

    @JavascriptInterface
    fun getTradeModeExplicit(): Boolean = isTradeModeExplicit()

    @JavascriptInterface
    fun setClosedTrades(json: String) {
        // same lock as recordClosedTrade, so neither loses the other's update
        OpenTradesStore.mergeClosedUnacknowledged(prefs, json)
    }

    /**
     * Persist a just-closed trade before the PWA's asynchronous remote update.
     * This gives the next brain poll a local daily-loss source even if the UI
     * reloads or the network write is delayed. The bounded id-deduplicated
     * ledger is intentionally compatible with the existing closed_trades JSON.
     */
    @JavascriptInterface
    fun recordClosedTrade(json: String): Boolean {
        // The close record and the removal from open_trades (with its marker) are ONE commit; false = nothing was recorded.
        val ok = writeFromCurrentPage(false) { OpenTradesStore.recordClosed(prefs, json) }
        if (ok) BridgeAsyncCache.invalidatePrefix("closed_trades:")
        return ok
    }

    // --- NEW: Data Pull (JS -> Kotlin) ---

    @JavascriptInterface
    fun getLatestPoll(): String {
        clearStaleSessionStateIfNeeded()
        if (!hasTodaySession()) return "null"
        return prefs.getString("latest_poll", "null") ?: "null"
    }

    @JavascriptInterface
    fun getPollHistory(): String {
        clearStaleSessionStateIfNeeded()
        if (!hasTodaySession()) return "[]"
        return prefs.getString("poll_history", "[]") ?: "[]"
    }

    @JavascriptInterface
    fun getBrainResult(): String {
        clearStaleSessionStateIfNeeded()
        if (!hasTodaySession()) return "null"
        if (prefs.getBoolean("paper_shared_inputs_unavailable", false)) return "null"
        // b507 R1 (F3 defence in depth): never hand out a result computed for other acknowledged inputs.
        return SessionInputs.currentResultOrNull(BrainResultStore.readBrainResult(context, prefs),
            SessionInputs.inputRevision(SessionInputs.read(prefs.getString(SessionInputs.PREF_KEY, null)), todayIstDate()))
            ?: "null"
    }

    @JavascriptInterface
    fun getNotificationTransportMode(): String {
        return prefs.getString(PREF_NOTIFICATION_TRANSPORT_MODE, "live") ?: "live"
    }

    @JavascriptInterface
    fun setNotificationTransportMode(mode: String): Boolean {
        val normalized = when (mode.trim().lowercase(Locale.US)) {
            "shadow" -> "shadow"
            else -> "live"
        }
        return prefs.edit().putString(PREF_NOTIFICATION_TRANSPORT_MODE, normalized).commit()
    }

    @JavascriptInterface
    fun getStage2AGuardMode(): String {
        val stored = prefs.getString(PREF_STAGE2A_MODE, "paper") ?: "paper"
        return when (stored.trim().lowercase(Locale.US)) {
            "off" -> "off"
            "live" -> "live"
            "shadow" -> "shadow"
            else -> "paper"
        }
    }

    @JavascriptInterface
    fun setStage2AGuardMode(mode: String): Boolean {
        val normalized = when (mode.trim().lowercase(Locale.US)) {
            "off" -> "off"
            "live" -> "live"
            "shadow" -> "shadow"
            else -> "paper"
        }
        return prefs.edit().putString(PREF_STAGE2A_MODE, normalized).commit()
    }

    /**
     * Validated (TRUSTED-mark-only) gross extrema for the given trade ids.
     *
     * `tradeIds` is a JSON array of strings; anything unparseable yields an empty reply rather
     * than a guess. The reply is a JSON object keyed by trade id, each value carrying `status`,
     * `contract`, `basis`, `includes_accepted_close` and, when validated, `trusted_mae` /
     * `trusted_mfe` / `updated_at`.
     *
     * Why this exists. `trades_v2.peak_pnl` / `trough_pnl` are written from the PWA close payload
     * -- Kotlin writes no trades_v2 close patch -- while the validated extrema lived only inside
     * PositionTickService and `position_ticks.policy_trace_json`. The summary, daily review and
     * export therefore each derived their own figure. This is the one read path they can share.
     *
     * Read the contract before comparing against a booked close: these are GROSS and exclude the
     * accepted close unless a tick observed it, so a peak below a booked close is correct here.
     * `UNKNOWN_NO_VALIDATED_EVIDENCE` means exactly that -- never zero, never a guess.
     */
    @JavascriptInterface
    fun getValidatedPositionExtrema(tradeIds: String): String {
        return try {
            val out = JSONObject()
            val ids = try {
                JSONArray(tradeIds)
            } catch (_: Exception) {
                JSONArray()
            }
            for (i in 0 until ids.length()) {
                val id = ids.optString(i, "").trim()
                if (id.isEmpty()) continue
                out.put(id, validatedExtremaFor(prefs, id))
            }
            out.toString()
        } catch (e: Exception) {
            Log.e(TAG, "getValidatedPositionExtrema failed: ${e.message}")
            "{}"
        }
    }

    /** BNF Paper card the Trade tab renders (the Python-written file, verbatim; "null" when none). Throwable-guarded. */
    @JavascriptInterface
    fun getBnfPaperCard(): String = try {
        BnfCloudAuth.install(context)
        BnfOwnerWorkGate.card(context.applicationContext.filesDir, BnfCloudAuth.cachedOwnerId(), "bnf_paper_card_v1.json")
    } catch (t: Throwable) { "null" }

    @JavascriptInterface
    fun getBnfProjectionStatus(): String = try {
        val f = java.io.File(context.applicationContext.filesDir, "bnf_projection_status_v1.json")
        if (f.isFile && f.length() <= 128 * 1024) f.readText() else "null"
    } catch (t: Throwable) { "null" }

    @Volatile private var lastBnfCardAckKey: String = ""

    /** Observational display acknowledgement from the PWA after renderBnfPaperCard() paints.
     *  Never carries prices, secrets, or trade commands. */
    @JavascriptInterface
    fun ackBnfCardDisplayed(slot: String, decisionId: String, state: String, renderMs: Long): Boolean = try {
        val cleanId = decisionId.take(64)
        val cleanState = state.take(32)
        val cleanSlot = slot.take(32)
        if (cleanId.isBlank()) false else {
            val key = "$cleanId|$cleanState|$cleanSlot"
            if (lastBnfCardAckKey == key) true else {
                lastBnfCardAckKey = key
                LogBuffer.add('I', TAG,
                    "BNF_CARD_DISPLAY_ACK: slot=$cleanSlot decision=$cleanId state=$cleanState renderMs=$renderMs ackMonoMs=${android.os.SystemClock.elapsedRealtime()} ackMs=${System.currentTimeMillis()}")
                true
            }
        }
    } catch (t: Throwable) { false }

    /** The Trade-card tap. Returns IMMEDIATELY with the durable PENDING request; fresh quotes, funds, margin and the one
     *  admission run on the background worker, and the card (getBnfPaperCard -> last_request) shows the outcome. A tap is bound
     *  to the decision id + legs shown and can never admit another trade. Throwable-guarded. */
    @JavascriptInterface
    fun requestBnfPaperAdmission(decisionId: String, legsSignature: String): String =
        writeFromCurrentPage(restorePendingPaperRequest) { requestBnfPaperAdmissionLocal(decisionId, legsSignature) }

    private fun requestBnfPaperAdmissionLocal(decisionId: String, legsSignature: String): String = try {
        val c = BnfPaperAndroidWiring.coordinator(context, prefs, "bnf_paper.tap")
        val registered = c.registerAdmission(decisionId, legsSignature)            // durable, no network, no broker call
        val status = JSONObject(registered).optJSONObject("request")?.optString("status").orEmpty()
        if (status == "PENDING" && bnfAdmissionInFlight.add(decisionId)) {
            BnfPaperAndroidWiring.runInBackground {
                try {
                    RestoreWriteGate.write(context, Unit) {
                        BnfPaperAndroidWiring.coordinator(context, prefs, "bnf_paper.tap.work").processAdmission(decisionId)
                    }
                } finally { bnfAdmissionInFlight.remove(decisionId) }
            }
        }
        registered
    } catch (t: Throwable) {
        """{"request":{"status":"ERROR","reason":"BRIDGE_${t.javaClass.simpleName}"},"events":[]}"""
    }

    private val restorePendingPaperRequest = """{"request":{"status":"ERROR","reason":"RESTORE_IN_PROGRESS"},"events":[]}"""

    /** "Close now": durable request registered at once; fresh quotes and the paired close run on the worker. */
    @JavascriptInterface
    fun requestBnfPaperClose(planId: String): String =
        writeFromCurrentPage(restorePendingPaperRequest) { requestBnfPaperCloseLocal(planId) }

    private fun requestBnfPaperCloseLocal(planId: String): String = try {
        val c = BnfPaperAndroidWiring.coordinator(context, prefs, "bnf_paper.close")
        val registered = c.registerClose(planId)
        BnfPaperAndroidWiring.runInBackground {
            RestoreWriteGate.write(context, Unit) {
                BnfPaperAndroidWiring.coordinator(context, prefs, "bnf_paper.close.work").processClose(planId)
            }
        }
        registered
    } catch (t: Throwable) {
        """{"request":{"status":"ERROR","reason":"BRIDGE_${t.javaClass.simpleName}"},"events":[]}"""
    }

    /** Owner enters the exchange's OFFICIAL final settlement value for an expiry (from NSE's publication). Booking is done
     *  by the next poll, once. Returns {"stored":bool,"status"|"reason":...}. Throwable-guarded. */
    @JavascriptInterface
    @Synchronized
    fun setBnfPaperSettlementValue(expiry: String, value: Double, sourceRef: String): String {
        if (!Regex("\\d{4}-\\d{2}-\\d{2}").matches(expiry) || !value.isFinite() || value <= 0 || sourceRef.isBlank()) {
            return """{"stored":false,"reason":"INVALID_SETTLEMENT_INPUT"}"""
        }
        if (!settlementsInFlight.add(expiry)) return """{"queued":true}"""
        settlementResults.remove(expiry)
        try {
            BnfPaperAndroidWiring.runInBackground {
                try {
                    val result = RestoreWriteGate.write(context, """{"stored":false,"reason":"RESTORE_IN_PROGRESS"}""") {
                        BnfPaperAndroidWiring.coordinator(context, prefs, "bnf_paper.settle").recordSettlementValue(expiry, value, sourceRef)
                    }
                    settlementResults[expiry] = result
                } catch (t: Throwable) {
                    settlementResults[expiry] = """{"stored":false,"reason":"BRIDGE_${t.javaClass.simpleName}"}"""
                } finally {
                    settlementsInFlight.remove(expiry)
                }
            }
            return """{"queued":true}"""
        } catch (t: Throwable) {
            settlementsInFlight.remove(expiry)
            return """{"stored":false,"reason":"BRIDGE_${t.javaClass.simpleName}"}"""
        }
    }

    private val settlementsInFlight = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
    private val settlementResults = java.util.concurrent.ConcurrentHashMap<String, String>()

    @JavascriptInterface
    fun getBnfPaperSettlementResult(expiry: String): String =
        if (expiry in settlementsInFlight) """{"queued":true}""" else settlementResults[expiry] ?: "{}"

    /** Owner settings for the BNF Paper cycle (rate, budgets, auto_admit_paper_entries, ...). JSON object only. */
    @JavascriptInterface
    fun setBnfPaperSettings(json: String): Boolean = try {
        // An ordinary save can never create or move the Paper account (see BnfPaperSettings): the stored account always wins.
        // The record is bound to the signed-in account FIRST (stored session only: no network, no Python on this thread), so a save made after the
        // account changed can never land in the previous account's slot; with no session it is kept locally and nothing is pushed.
        BnfCloudAuth.install(context)
        val ok = BnfSettingsOwner.save(prefs, BnfCloudAuth.cachedOwnerId(), json, System.currentTimeMillis()) != null
        if (ok) BnfPaperAndroidWiring.runInBackground { BnfPaperAndroidWiring.reconcileSettings(prefs, System.currentTimeMillis()) }   // push to the owner's remote record
        ok
    } catch (t: Throwable) { false }

    /** EXPLICIT owner action: restate the Paper account balance (current total, booked P&L included). Stamped with the native clock. */
    @JavascriptInterface
    fun resetBnfPaperAccount(balanceRupees: Double): String = try {
        BnfCloudAuth.install(context)
        val next = if (!balanceRupees.isFinite() || balanceRupees < 0.0) null
            else BnfSettingsOwner.reset(prefs, BnfCloudAuth.cachedOwnerId(), balanceRupees, System.currentTimeMillis())
        if (next == null) """{"ok":false,"reason":"${if (!balanceRupees.isFinite() || balanceRupees < 0.0) "BALANCE_INVALID" else "NOT_SAVED"}"}"""
        else if (next.isNotEmpty()) {
            BnfPaperAndroidWiring.runInBackground { BnfPaperAndroidWiring.reconcileSettings(prefs, System.currentTimeMillis()) }
            """{"ok":true,"paper_account":${JSONObject(next).getJSONObject("paper_account")}}"""
        } else """{"ok":false,"reason":"NOT_SAVED"}"""
    } catch (t: Throwable) { """{"ok":false,"reason":"BRIDGE_${t.javaClass.simpleName}"}""" }

    @JavascriptInterface
    fun getBnfPaperSettings(): String = try {
        // the removed per-trade cap is never shown or returned, even when an older build stored it
        BnfPaperSettings.stripRemoved(JSONObject(prefs.getString(BnfPaperAndroidWiring.PREF_SETTINGS, "{}") ?: "{}")).toString()
    } catch (t: Throwable) { "{}" }

    @JavascriptInterface
    fun getServiceStatus(): String {
        return try {
            clearStaleSessionStateIfNeeded()
            // NB6: Build JSON using JSONObject to avoid injection/escaping issues
            val status = JSONObject()
            val activeToday = hasTodaySession()
            val today = todayIstDate()
            val doneDate = prefs.getString("evaluation_done_date", "") ?: ""
            clearStaleEvaluationRunningIfNeeded()
            val runningDate = prefs.getString("evaluation_running_date", "") ?: ""
            val targetDate = latestEligibleEvaluationDate(today)
            val evaluationPhase = prefs.getString("evaluation_phase", "") ?: ""
            val evaluationCompleted = prefs.getInt("evaluation_completed_snapshots", 0)
            val evaluationTotal = prefs.getInt("evaluation_total_snapshots", 0)
            val marketClock = MarketOpenScheduler.currentStatus()
            val coverage = currentPollCoverage(marketClock)
            targetDate?.let { repairIncompleteSessionStateIfNeeded(it, coverage) }
            targetDate?.let { repairStaleResearchStateIfNeeded(it) }
            val retryEvaluation = targetDate?.let { shouldRetryDayEvaluation(it) } == true
            val serviceRunning = isServiceRunning()
            val coverageIntegrity = currentCoverageIntegrity(targetDate ?: today, coverage)
            val coverageIntegrityIssue = currentCoverageIntegrityIssue(targetDate ?: today)
            val integrityBroken = coverageIntegrity == "INTEGRITY_BROKEN"
            val forceEvaluationAllowed = !serviceRunning && !marketClock.marketOpen && !targetDate.isNullOrBlank() && integrityBroken
            val targetIsToday = targetDate == today
            val historicalReady = !targetDate.isNullOrBlank() && !targetIsToday
            val targetSessionRunnable = historicalReady || (activeToday && coverage.actual > 0 && !integrityBroken)
            val evaluationReady = !serviceRunning &&
                coverageIntegrity != "CALENDAR_UNVERIFIED" && !marketClock.marketOpen &&
                !targetDate.isNullOrBlank() &&
                targetSessionRunnable &&
                runningDate != targetDate &&
                (retryEvaluation || (targetSessionRunnable && doneDate != targetDate))
            val evaluationBlockedReason = when {
                retryEvaluation -> ""
                serviceRunning -> "WAIT_FOR_POST_CLOSE_HANDOFF"
                marketClock.marketOpen -> "MARKET_OPEN"
                targetDate.isNullOrBlank() -> "NO_SESSION"
                targetIsToday && (!activeToday || coverage.actual <= 0) -> "NO_SESSION"
                integrityBroken -> "INCOMPLETE_SESSION"
                runningDate == targetDate -> "RUNNING"
                doneDate == targetDate -> "DONE"
                else -> ""
            }
            status.put("running", serviceRunning)
            // Running is service intent. Health requires a valid recovery lease
            // and a recent successful poll on this device.
            val lastSuccess = prefs.getLong("last_successful_poll_ms", 0L)
            val nowForHealth = System.currentTimeMillis()
            val healthy = BnfMonitoringHealth.healthy(serviceRunning && MarketWatchService.monitorServiceLive,
                CloudRecovery.canMonitor(), activeToday, marketClock.marketOpen,
                prefs.getLong("lease_started_ms", 0L), lastSuccess, nowForHealth,
                ResearchCalendar.SLOT_MINUTES)
            status.put("monitorHealthy", healthy && marketClock.reason == "OPEN")
            status.put("projectionDispatch", runCatching {
                JSONObject(prefs.getString("projection_dispatch_status", "{}") ?: "{}")
            }.getOrDefault(JSONObject()))
            status.put("monitorHealthAtMs", lastSuccess)
            status.put("sessionActive", activeToday)
            status.put("lastPoll", if (activeToday) prefs.getString("last_poll_time", "Never") else "Never")
            status.put("polls", coverage.actual.coerceAtMost(coverage.expectedFullDay))
            status.put("brainResultSavedAtMs", BrainResultStore.savedAtMs(prefs))
            status.put("brainLastSuccessAtMs", prefs.getLong("last_brain_analysis_success_ms", 0L))
            status.put("brainLastFailureAtMs", prefs.getLong("last_brain_analysis_failure_ms", 0L))
            status.put("brainLastFailureReason", prefs.getString("last_brain_analysis_failure_reason", "") ?: "")
            status.put("brainLastDurationMs", prefs.getLong("last_brain_analysis_duration_ms", 0L))
            val tokenNow = System.currentTimeMillis()
            status.put("tokenReady", BrokerTokenState.usable(prefs, tokenNow).isNotBlank())
            status.put("brokerTokenVerifiedAtMs", BrokerTokenState.verifiedAt(prefs, tokenNow) ?: JSONObject.NULL)
            status.put("marketDay", marketClock.marketDay)
            status.put("marketOpen", marketClock.marketOpen)
            status.put("marketReason", marketClock.reason)
            status.put("autoStartAt", MarketOpenScheduler.nextScheduledAtMs(context))
            status.put("expectedPollsByNow", coverage.expectedByNow)
            status.put("expectedPollsFullDay", coverage.expectedFullDay)
            status.put("actualPollsToday", coverage.actual)
            status.put("missedPollsToday", coverage.missed)
            status.put("pollCoverageState", coverage.state)
            status.put("coverageIntegrity", coverageIntegrity)
            status.put("coverageIntegrityIssue", coverageIntegrityIssue)
            status.put("evaluationPromotionEligible", coverageIntegrity in setOf("COMPLETE", "COMPLETE_WITH_RETRIES", "PARTIAL"))
            status.put("evaluationTargetDate", targetDate ?: "")
            status.put("evaluationTargetIsToday", targetIsToday)
            status.put("evaluationReady", evaluationReady)
            status.put("evaluationBlockedReason", evaluationBlockedReason)
            status.put("evaluationDoneToday", doneDate == today)
            status.put("evaluationDoneForTarget", !targetDate.isNullOrBlank() && doneDate == targetDate)
            status.put("evaluationDoneDate", doneDate)
            status.put("evaluationRunning", !targetDate.isNullOrBlank() && runningDate == targetDate)
            status.put("evaluationPhase", evaluationPhase)
            status.put("evaluationProgressCurrent", evaluationCompleted)
            status.put("evaluationProgressTotal", evaluationTotal)
            status.put("evaluationRetryRecommended", retryEvaluation)
            status.put("evaluationRetryable", retryEvaluation)
            status.put("evaluationForceAllowed", forceEvaluationAllowed)
            status.put("evaluationLastError", prefs.getString("evaluation_last_error", "") ?: "")
            status.put("evaluationAlarmFiredDate", prefs.getString("evaluation_alarm_fired_date", "") ?: "")
            status.put("evaluationAlarmFiredAtMs", prefs.getLong("evaluation_alarm_fired_at_ms", 0L))
            status.put("evaluationAutoStartDate", prefs.getString("evaluation_auto_start_date", "") ?: "")
            status.put("evaluationAutoStartAtMs", prefs.getLong("evaluation_auto_start_at_ms", 0L))
            status.put("evaluationAutoStartStatus", prefs.getString("evaluation_auto_start_status", "") ?: "")
            status.put("evaluationAutoStartError", prefs.getString("evaluation_auto_start_error", "") ?: "")
            status.put("teacherResearchStatus", prefs.getString("teacher_research_report_status", "") ?: "")
            status.put("teacherResearchError", prefs.getString("teacher_research_report_error", "") ?: "")
            status.put("evaluationUpdatedAtMs", prefs.getLong("evaluation_job_updated_at_ms", 0L))
            status.put("lastEvaluationOutcomeCount", prefs.getInt("last_evaluation_outcome_count", 0))
            status.put("lastEvaluationProducedCount", prefs.getInt("last_evaluation_produced_count", 0))
            val lastEvaluationMessage = prefs.getString("last_evaluation_message", "") ?: ""
            status.put("lastEvaluationMessage", lastEvaluationMessage)
            status.put("c3FinalizationDate", prefs.getString("c3_finalization_date", "") ?: "")
            status.put("c3FinalizationSessionDate", prefs.getString("c3_finalization_session_date", prefs.getString("c3_finalization_date", "") ?: "") ?: "")
            status.put("c3FinalizationPhase", prefs.getString("c3_finalization_phase", "") ?: "")
            status.put("c3FinalizationMessage", prefs.getString("c3_finalization_message", "") ?: "")
            status.put("c3FinalizationReasonCode", prefs.getString("c3_finalization_reason_code", "") ?: "")
            status.put("c3FinalizationReason", prefs.getString("c3_finalization_reason", "") ?: "")
            status.put("c3FinalizationRunning", prefs.getBoolean("c3_finalization_running", false))
            status.put("c3FinalizationFrames", prefs.getInt("c3_finalization_frame_count", 0))
            status.put("c3FinalizationRows", prefs.getInt("c3_finalization_row_count", 0))
            status.put("c3FinalizationVerifiedRows", prefs.getInt("c3_finalization_verified_rows", 0))
            // Error is only meaningful for FAILED. INELIGIBLE reasons live in reason fields.
            status.put("c3FinalizationError", prefs.getString("c3_finalization_last_error", "") ?: "")
            status.put("c3FinalizationUpdatedAtMs", prefs.getLong("c3_finalization_updated_at_ms", 0L))
            // G5: Labels saved ≠ learning complete
            val g5Session = targetDate ?: today
            val g5Run = EvaluationRunLedger.loadLocal(context, prefs, g5Session)
            // Absent/stale ledger must not look like success. Only an exact run
            // for the selected session may assert true/false labelsSaved.
            if (g5Run != null) {
                status.put("labelsSaved", g5Run.optBoolean("labels_saved", false))
                status.put("learningComplete", g5Run.optBoolean("learning_complete", false))
                status.put("evidenceReady", g5Run.optBoolean("evidence_ready", false))
                status.put("modelTrained", g5Run.optBoolean("model_trained", false))
                status.put("modelValidated", g5Run.optBoolean("model_validated", false))
                status.put("paperModelActive", g5Run.optBoolean("paper_model_active", false))

                status.put("installedModelAtRunStart", g5Run.optJSONObject("installed_model_at_run_start") ?: JSONObject())
                status.put("labelsSavedKnown", true)
                status.put("missingIdentityCount", g5Run.optInt("missing_identity_count", 0))
                val missingArr = g5Run.optJSONArray("missing_identity_ids")
                val preview = mutableListOf<String>()
                if (missingArr != null) {
                    for (i in 0 until minOf(12, missingArr.length())) {
                        val v = missingArr.opt(i)?.toString()?.trim().orEmpty()
                        if (v.isNotEmpty()) preview.add(v)
                    }
                }
                status.put("missingIdentityPreview", preview.joinToString(","))
            } else {
                status.put("labelsSaved", JSONObject.NULL)
                status.put("learningComplete", JSONObject.NULL)
                status.put("labelsSavedKnown", false)
                status.put("missingIdentityCount", 0)
                status.put("missingIdentityPreview", "")
            }
            status.put("evaluationRunId", g5Run?.optString("run_id") ?: (prefs.getString("g5_evaluation_run_id", "") ?: ""))
            // The ledger's top-level missing count covers snapshots only. The
            // current persistence assessment includes every candidate composite.
            // Use its count/preview together, and distinguish unreadable proof
            // from identities proven absent by a successful readback.
            if (status.optString("evaluationPhase") in setOf("INCOMPLETE_IDENTITY", "FAILED_IDENTITY_COVERAGE")) {
                val persistence = g5Run?.optJSONObject("stages")?.optJSONObject("outcome_persistence")
                val detail = persistence?.optJSONObject("detail")
                if (persistence?.optString("state") == "failed" && detail?.has("missing_identity_count") == true) {
                    status.put("missingIdentityCount", detail.optInt("missing_identity_count"))
                    status.put("missingIdentityPreview", detail.optString("missing_identity_preview", ""))
                    status.put("identityReadbackFailed", persistence.optString("reason_code") == EvaluationIdentityCoverage.REASON_READBACK_FAILED)
                    status.put("identityReadbackError", if (detail.isNull("readback_error")) "" else detail.optString("readback_error"))
                }
            }
            status.put(
                "evaluationStages",
                if (g5Run != null) EvaluationRunLedger.stagesSummaryJson(g5Run) else JSONObject()
            )
            // Prefer truthful learningComplete over legacy evaluationDone aliases for UI.
            status.put("learningCompleteRequiresC3", true)
            status.put("learningStatusContract", "evidence_and_model_v1")
            status.put("trainingStatus", "DISABLED_PENDING_NET_TARGET_VALIDATION")

            // R8: Paper position_ticks overflow / history capture visibility for Position tab.
            val tickTracking = readPositionTickTrackingStatus(prefs)
            status.put("positionTickTrackingComplete", tickTracking.trackingComplete)
            status.put("positionTickOverflowActive", tickTracking.overflowActive)
            status.put("positionTickOverflowRejectedCount", tickTracking.overflowRejectedCount)
            // Snake aliases for PWA mark-quality rendering consistency.
            status.put("tracking_complete", tickTracking.trackingComplete)
            status.put("overflow_active", tickTracking.overflowActive)
            status.put("overflow_rejected_count", tickTracking.overflowRejectedCount)
            status.toString()
        } catch (e: Exception) {
            "{\"running\": false, \"error\": \"Internal failure\"}"
        }
    }

    @JavascriptInterface
    fun getCandidates(): String {
        clearStaleSessionStateIfNeeded()
        if (!hasTodaySession()) return "[]"
        return BrainResultStore.readCandidates(context, prefs)
    }

    private fun isServiceRunning(): Boolean {
        // This is a simplified check. A more robust check might query ActivityManager, 
        // but for now we'll rely on the service itself setting a flat in SharedPreferences.
        return prefs.getBoolean("service_running", false)
    }

    // Method 15: ML model status
    @JavascriptInterface
    fun getMLModelStatus(): String = mlDisplayData("model", 0, "{}")

    private fun loadMLModelStatus(): String {
        return try {
            val py = com.chaquo.python.Python.getInstance()
            val mod = py.getModule("ml_train")
            val modelPath = File(context.filesDir, "ml_model.json").absolutePath
            // H1: effective timeout (PyTimeout); the old coroutine timeout never fired around a blocking callAttr.
            val result = PyTimeout.callWithTimeout("bridge.validate_model", PY_VALIDATE_TIMEOUT_MS) {
                mod.callAttr("validate_model", modelPath).toString()
            }
            if (result == null) {
                Log.w(TAG, "ML_VALIDATE_TIMEOUT: validate_model exceeded ${PY_VALIDATE_TIMEOUT_MS}ms")
                "{\"ok\":false,\"error\":\"validate_model timeout\"}"
            } else {
                result
            }
        } catch (e: Exception) {
            "{\"ok\":false,\"error\":\"${e.message}\"}"
        }
    }

    // Delivery A: local Daily review (per index). Local files only; no network; no Supabase.
    @JavascriptInterface
    fun dailyReviewRun(sessionDate: String, pollsJson: String, @Suppress("UNUSED_PARAMETER") paperTradesJson: String): String {
        // PM1-2: the PWA's trade argument is IGNORED (signature kept for old PWAs); the manual input is read
        // from prefs.closed_trades inside the call, exactly as the service and catch-up runs read it.
        return try {
            val brain = com.chaquo.python.Python.getInstance().getModule("brain")
            val dir = context.filesDir
            PyTimeout.callWithTimeout("bridge.daily_review", PY_VALIDATE_TIMEOUT_MS) {
                val trades = IndexAuthorityContext.reviewTrades(prefs)
                brain.callAttr("daily_review_run",
                    IndexAuthorityContext.stateDir(dir).absolutePath,
                    IndexAuthorityContext.reportDir(dir).absolutePath,
                    sessionDate.take(10), pollsJson, trades.json, null,
                    IndexAuthorityContext.DAILY_REVIEW_BUDGET_S, null,
                    IndexAuthorityContext.REVIEW_TRADES_SOURCE, trades.status).toString()
            } ?: "{\"status\":\"TIMEOUT\",\"written\":false}"
        } catch (e: Exception) {
            "{\"status\":\"REPORT_ERROR\",\"written\":false}"
        }
    }

    /**
     * PM1-5: allow-listed, bounded session evidence export (mr.session_evidence.v1).  Runs on the ONE serialized
     * authority IO worker (so it never interleaves with a state write), waits at most 20 s, and saves through the
     * existing Downloads routine.  Reads only prefs.closed_trades (via reviewTrades) -- never another preference
     * and never a token.  Returns {ok, status, bytes, sha256, session_date_used, fileName}.
     */
    // ── premium evidence capture: control, status and the export section ──────────────────────
    //
    // These are the only approved bridge entry points to the capture library. Each catches
    // Throwable rather than Exception: an OutOfMemoryError is an Error, and CLAUDE.md records a
    // shipped outage (b321) where one escaped a bridge method and aborted the whole calling JS
    // function. The export section can allocate a large payload, so that is a live risk here.

    @JavascriptInterface
    fun getPremiumCaptureStatus(): String = try {
        PremiumCaptureControl.status(context.filesDir).toString()
    } catch (t: Throwable) {
        JSONObject().put("enabled", false).put("status", "STATUS_ERROR")
            .put("error", t.javaClass.simpleName).toString()
    }

    /**
     * The explicit operator control. A temporary data-collection switch only: it is not a trading
     * mode, does not touch the Paper/Real lock and changes no authority.
     */
    @JavascriptInterface
    fun setPremiumCapture(enabled: Boolean): String = try {
        val r = PremiumCaptureControl.setEnabled(context.filesDir, enabled)
        LogBuffer.add('I', "NativeBridge", "PREMIUM_CAPTURE_CONTROL: requested=$enabled ok=${r.ok}")
        JSONObject().put("ok", r.ok).put("enabled", r.enabled)
            .put("detail", r.detail ?: JSONObject.NULL)
            .put("is_trading_mode", false).put("changes_paper_authority", false)
            .put("takes_effect", "NEXT_POLL").toString()
    } catch (t: Throwable) {
        JSONObject().put("ok", false).put("status", "CONTROL_ERROR")
            .put("error", t.javaClass.simpleName).toString()
    }

    /** close_open_capture_v1 control: its own flag, default OFF; the premium flag never implies it. */
    @JavascriptInterface
    fun setCloseOpenCapture(enabled: Boolean): String = try {
        // candidate-only, like the C1 pilot switch: a production build cannot turn it on
        if (!BuildConfig.PWA_CANDIDATE) JSONObject().put("ok", false).put("status", "NOT_CANDIDATE_BUILD")
            .put("state", CloseOpenCapture.controlState(context.filesDir)).toString()
        else setCloseOpenCaptureCandidate(enabled)
    } catch (t: Throwable) {
        JSONObject().put("ok", false).put("status", "CONTROL_ERROR").put("error", t.javaClass.simpleName).toString()
    }

    private fun setCloseOpenCaptureCandidate(enabled: Boolean): String = try {
        val ok = CloseOpenCapture.setEnabled(context.filesDir, enabled)
        LogBuffer.add('I', "NativeBridge", "CLOSE_OPEN_CAPTURE_CONTROL: requested=$enabled ok=$ok")
        JSONObject().put("ok", ok).put("state", CloseOpenCapture.controlState(context.filesDir))
            .put("is_trading_mode", false).put("changes_paper_authority", false)
            .put("takes_effect", "NEXT_POLL").toString()
    } catch (t: Throwable) {
        JSONObject().put("ok", false).put("status", "CONTROL_ERROR").put("error", t.javaClass.simpleName).toString()
    }

    /** close_open_capture_v1 owner-visible status (control, rule, calendar, today's stages, queue). Read-only. */
    @JavascriptInterface
    fun getCloseOpenCaptureStatus(): String = try {
        CloseOpenCapture.statusSummary(context.filesDir,
            java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata")).toString())
            .put("available", true).put("candidate_build", BuildConfig.PWA_CANDIDATE).toString()
    } catch (t: Throwable) {
        JSONObject().put("available", false).put("reason", "STATUS_ERROR").put("error", t.javaClass.simpleName).toString()
    }

    @JavascriptInterface
    fun getCloseOpenCaptureState(): String = try {
        JSONObject().put("state", CloseOpenCapture.controlState(context.filesDir))
            .put("version", CloseOpenCapture.VERSION).toString()
    } catch (t: Throwable) {
        JSONObject().put("state", "ERROR").put("error", t.javaClass.simpleName).toString()
    }

    @JavascriptInterface
    fun exportSessionEvidence(sessionDate: String, pwaVersion: String): String {
        return try {
            val date = sessionDate.take(10)
            if (!Regex("""\d{4}-\d{2}-\d{2}""").matches(date)) {
                return JSONObject().put("ok", false).put("status", "INPUT_INVALID").toString()
            }
            val dir = context.filesDir
            val exportMeta = JSONObject().put("pwa", pwaVersion.take(40))
                .put("app", "${BuildConfig.VERSION_NAME}/${BuildConfig.VERSION_CODE}")
            val today = java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata")).toString()
            var archiveStatus = "CURRENT_SESSION"
            val archives = if (date < today || (date == today && BnfPollArchive.needsCloudSegments(dir, date))) try {
                CloudRecovery.readBnfPollArchive(context, date).also { archiveStatus = if (it.length() == 0) "VERIFIED_EMPTY" else "VERIFIED" }
            } catch (_: Exception) {
                archiveStatus = "UNAVAILABLE"
                org.json.JSONArray()
            } else org.json.JSONArray()
            val meta = exportMeta.put("bnf_poll_archive_status", archiveStatus).toString()
            val fut = IndexAuthorityIo.executor.submit(java.util.concurrent.Callable {
                val brain = com.chaquo.python.Python.getInstance().getModule("brain")
                // Keep Python's canonical numeric representation for evidence part hashes.
                brain.callAttr("session_evidence_bundle", dir.absolutePath, date,
                    IndexAuthorityContext.reviewTrades(prefs).json, meta, true, archives.toString()).toString()
            })
            val out = try { fut.get(20, java.util.concurrent.TimeUnit.SECONDS) } catch (e: java.util.concurrent.TimeoutException) {
                fut.cancel(false)
                return JSONObject().put("ok", false).put("status", "TIMEOUT").toString()
            }
            val bundleBytes = out.toByteArray(Charsets.UTF_8)
            val man = try { JSONObject(out).optJSONObject("manifest") } catch (e: Exception) { null }
            val status = man?.optString("status", "UNKNOWN") ?: "UNPARSABLE"
            val used = man?.optString("session_date_used", "")?.takeIf { it.length == 10 } ?: date
            // The premium section is assembled from LOCAL evidence for exactly the requested date,
            // before any save, so one valid evidence part is never discarded because another is
            // absent. It is a NEW top-level key: no existing part's meaning changes.
            val premium = PremiumExportSection.build(context.filesDir, date)
            val premiumHasData = premium.optBoolean("has_data", false)

            // G0: a user-selected session is exact.  Never save another day's evidence as the requested session.
            if (used != date || status == "SESSION_DATE_MISMATCH" || status == "SESSION_DATE_MISSING") {
                val base = JSONObject().put("status", if (status.startsWith("SESSION_DATE_")) status else "SESSION_DATE_MISMATCH")
                    .put("session_date_requested", date).put("session_date_used", man?.optString("session_date_used", "") ?: "")
                    .put("premium_state", premium.optString("state"))
                // PREMIUM_ONLY: the brain bundle has nothing for this date but premium evidence
                // for exactly this date exists. Saving it substitutes no other day, and refusing
                // to save it would discard a valid part because another is missing.
                if (!premiumHasData) return base.put("ok", false).toString()
                val onlyBytes = PremiumExportSection.premiumOnlyBytes(date, premium)
                if (onlyBytes.size > PremiumExportSection.COMBINED_CAP_BYTES)
                    return base.put("ok", false).put("status", "OVER_CAP")
                        .put("premium_bytes", onlyBytes.size).toString()
                val savedOnly = saveExportBytes("mr_session_evidence_$date.json", "application/json", onlyBytes)
                val shaOnly = java.security.MessageDigest.getInstance("SHA-256").digest(onlyBytes).joinToString("") { "%02x".format(it) }
                return base.put("ok", savedOnly.optBoolean("ok")).put("status", "PREMIUM_ONLY")
                    .put("bytes", onlyBytes.size).put("sha256", shaOnly)
                    .put("session_date_used", date)
                    .put("fileName", savedOnly.optString("fileName")).toString()
            }

            // Combined limit, enforced on the FINAL bytes including the premium section. The old
            // limit is not raised and old parts are never truncated: the premium section is
            // reduced in declared stages, and if it still will not fit the export is refused.
            val fit = PremiumExportSection.mergeWithinCap(out, bundleBytes, premium)
            // the FINAL payload actually saved. Named `bytes` deliberately: the pre-existing
            // G0/PM1 guards pin the save call text, and that contract is about WHICH bytes are
            // written for the exact session, so the final payload keeps the name.
            // close_open_capture_v1: a SEPARATE additive key, spliced only when the final payload
            // stays under the same combined cap; otherwise left out and reported, never truncated.
            val co = CloseOpenCapture.spliceWithinCap(fit.bytes, context.filesDir, used,
                PremiumExportSection.COMBINED_CAP_BYTES)
            val bytes = if (fit.overCap) fit.bytes else co.bytes
            val stage = fit.stage
            if (fit.overCap) {
                return JSONObject().put("ok", false).put("status", "OVER_CAP")
                    .put("bytes", bytes.size)
                    .put("cap", PremiumExportSection.COMBINED_CAP_BYTES)
                    .put("bundle_bytes", bundleBytes.size)
                    .put("premium_reduction_stage", stage)
                    .put("note", "old parts were not truncated and the limit was not raised")
                    .toString()
            }
            val sha = java.security.MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
            val saved = saveExportBytes("mr_session_evidence_$used.json", "application/json", bytes)
            JSONObject().put("ok", status in setOf("OK", "PARTIAL_BNF_EVIDENCE") && saved.optBoolean("ok"))
                .put("status", status)
                .put("bytes", bytes.size).put("sha256", sha).put("session_date_used", used)
                .put("session_date_requested", date).put("parts", man?.optJSONObject("parts") ?: JSONObject())
                // reported separately rather than folded into the existing parts object
                .put("premium", JSONObject()
                    .put("state", premium.optString("state"))
                    .put("has_data", premiumHasData)
                    .put("merged", fit.merged)
                    .put("reduction_stage", stage)
                    .put("concurrent_capture_write_detected",
                        premium.optBoolean("concurrent_capture_write_detected", false))
                    .put("bundle_bytes", bundleBytes.size)
                    .put("combined_bytes", bytes.size))
                .put("close_open", JSONObject().put("included", co.included && !fit.overCap)
                    .put("outcome", co.reason).put("key", CloseOpenCapture.SECTION_KEY))
                .put("fileName", saved.optString("fileName")).toString()
        } catch (t: Throwable) {
            // Throwable, not Exception. This method allocates multi-megabyte byte arrays — in
            // bundleBytes, in the merge, and in the premium-only encoding — and an
            // OutOfMemoryError is an Error, so `catch (Exception)` let it escape the bridge.
            // WebView then reports "Java exception was raised during method invocation" and the
            // ENTIRE calling JS function aborts, which this project has already shipped once as a
            // blank-tab outage. A helper's own guard does not cover these later allocations.
            //
            // The response is built allocation-light on purpose: short fixed literals and one
            // class name, with no payload echo and no formatting of the sizes that just failed to
            // fit, so reporting the failure cannot need the memory whose absence caused it. The
            // fallback is a constant string for the case where even that is too much.
            try {
                JSONObject().put("ok", false).put("status", "EXPORT_ERROR")
                    .put("error", t.javaClass.simpleName).toString()
            } catch (t2: Throwable) {
                "{\"ok\":false,\"status\":\"EXPORT_ERROR\"}"
            }
        }
    }

    // Keep the bridge methods for cached WebViews. Only BNF is selectable for new activity.
    @JavascriptInterface
    fun setIndexSelector(selector: String): String {
        val v = IndexAuthorityContext.normalizeSelector(selector)
        bumpSingleLegConfigRev(prefs.edit().putString(IndexAuthorityContext.PREF_SELECTOR, v)).apply()
        return v
    }

    @JavascriptInterface
    fun getIndexSelector(): String =
        IndexAuthorityContext.normalizeSelector(prefs.getString(IndexAuthorityContext.PREF_SELECTOR, null))

    // R5 s2: explicit user choice between the index's allowed alternatives, validated by Python against the
    // CURRENT published brain result (same decision, allowed, executable) and persisted locally.
    @JavascriptInterface
    fun indexAuthorityChoose(index: String, decisionId: String, candidateId: String): String {
        if (!BnfScope.permitsNew(index)) return "{\"status\":\"REJECTED\",\"reason\":\"INDEX_RETIRED_BNF_ONLY\"}"
        return try {
            val current = getBrainResult()
            if (current == "null") return "{\"status\":\"REJECTED\",\"reason\":\"NO_CURRENT_RESULT\"}"
            val brain = com.chaquo.python.Python.getInstance().getModule("brain")
            PyTimeout.callWithTimeout("bridge.index_choice", PY_VALIDATE_TIMEOUT_MS) {
                brain.callAttr("index_authority_record_choice",
                    IndexAuthorityContext.stateDir(context.filesDir).absolutePath, current,
                    index, decisionId, candidateId, System.currentTimeMillis()).toString()
            } ?: "{\"status\":\"TIMEOUT\"}"
        } catch (e: Exception) {
            "{\"status\":\"ERROR\"}"
        }
    }

    // Delivery B s3 / R8 (Codex R7 s1-s2): explicit user admission of the CURRENT published single-leg proposal.
    // Non-blocking: returns {"status":"PENDING","request_id":...}; the page polls singleLegAdmitStatus(id).
    // The coordinator fetches the exact instrument's quote (and SELL margin), RE-READS the state after the fetch,
    // and Python re-reads it again through a StateProbe under the store lock with the trusted capital/risk.
    private fun singleLegState(ix: String): SingleLegAdmissionCoordinator.State {
        val current = getBrainResult().takeIf { it != "null" }
        val root = current?.let { try { JSONObject(it) } catch (e: Exception) { null } }
        val plan = root?.optJSONObject("single_leg_by_index")?.optJSONObject(ix)
        val dec = root?.optJSONObject("by_index")?.optJSONObject(ix)
        val pdid = plan?.optString("decision_id")?.takeIf { it.isNotEmpty() }
        val keys = plan?.optJSONArray("quote_needed")?.let { a -> (0 until a.length()).map { a.getString(it) } } ?: emptyList()
        return SingleLegAdmissionCoordinator.State(
            resultJson = current, index = ix,
            decisionId = if (pdid != null && pdid == dec?.optString("decision_id")) pdid else null,
            instrumentKey = plan?.optString("instrument_key")?.takeIf { it.isNotEmpty() },
            action = plan?.optString("action"), lotSize = plan?.optJSONObject("contract")?.optInt("lot_size", 0) ?: 0,
            quoteNeeded = keys,
            enabled = IndexAuthorityContext.legacySingleLegEntry(prefs),
            paper = EvAcceptance.executionMode(prefs) == "paper",
            selector = IndexAuthorityContext.normalizeSelector(prefs.getString(IndexAuthorityContext.PREF_SELECTOR, null)),
            openTrades = prefs.getString("open_trades", "[]") ?: "[]",
            capital = if (prefs.contains("capital")) EvAcceptance.capitalTotal(prefs) else null,   // never a default
            maxRiskPct = singleLegRiskPct(),
            configRevision = prefs.getLong(IndexAuthorityContext.PREF_SINGLE_LEG_CONFIG_REV, 0L))
    }

    @Volatile private var riskPctCache: Double? = null
    private fun singleLegRiskPct(): Double? = riskPctCache ?: try {
        val brain = com.chaquo.python.Python.getInstance().getModule("brain")
        JSONObject(brain.callAttr("single_leg_policy_config").toString()).optDouble("max_risk_pct", Double.NaN)
            .takeIf { it.isFinite() }?.also { riskPctCache = it }
    } catch (e: Exception) { null }

    private fun bumpSingleLegConfigRev(ed: android.content.SharedPreferences.Editor) =
        ed.putLong(IndexAuthorityContext.PREF_SINGLE_LEG_CONFIG_REV,
            prefs.getLong(IndexAuthorityContext.PREF_SINGLE_LEG_CONFIG_REV, 0L) + 1)

    private val singleLegCoordinator by lazy {
        SingleLegAdmissionCoordinator(
            readState = { singleLegState(it) },
            transport = {
                val tok = (prefs.getString("auth_token", "") ?: "").trim()
                if (tok.isEmpty()) null else ManagedReadAdapters.HttpTransport { tok }
            },
            clocks = ManagedReadAdapters.Clocks({ System.currentTimeMillis() }, { android.os.SystemClock.elapsedRealtime() }),
            admit = { c ->
                val brain = com.chaquo.python.Python.getInstance().getModule("brain")
                PyTimeout.callWithTimeout("bridge.single_leg_admit", PY_VALIDATE_TIMEOUT_MS) {
                    brain.callAttr("single_leg_admit", IndexAuthorityContext.singleLegDir(context.filesDir).absolutePath,
                        c.state.resultJson, c.state.index, c.state.openTrades, c.state.enabled, c.state.paper, c.state.selector,
                        c.quote?.requestedJson ?: "[]", c.quote?.body, c.quote?.requestStartMs, c.quote?.receiptMs,
                        c.quote?.receiptMonoMs, c.margin?.requestJson, c.margin?.body, c.margin?.receiptMs,
                        c.state.capital, c.state.maxRiskPct, c.configJson(), c.probe, c.requestId, c.deadlineMs, true).toString()
                }
            },
            reconcile = { id ->
                try {
                    val brain = com.chaquo.python.Python.getInstance().getModule("brain")
                    PyTimeout.callWithTimeout("bridge.single_leg_request_status", PY_VALIDATE_TIMEOUT_MS) {
                        brain.callAttr("single_leg_request_status",
                            IndexAuthorityContext.singleLegDir(context.filesDir).absolutePath, id).toString()
                    }
                } catch (e: Exception) { null }
            },
            cancel = { id ->
                try {
                    val brain = com.chaquo.python.Python.getInstance().getModule("brain")
                    PyTimeout.callWithTimeout("bridge.single_leg_request_cancel", PY_VALIDATE_TIMEOUT_MS) {
                        brain.callAttr("single_leg_request_cancel",
                            IndexAuthorityContext.singleLegDir(context.filesDir).absolutePath, id).toString()
                    }
                } catch (e: Exception) { null }
            },
            trace = { j -> singleLegTrace.append(j.toString()) })
    }

    // Codex reply 20 Nov 2026: bounded, allow-listed single-leg Trade trace (files/single_leg_trace_v1/<date>.json),
    // exported by session_evidence_v1 as the optional part `single_leg_trace`.  The page appends configuration,
    // rendered-row, tap, refusal and restart-recovery records; the coordinator appends submit / quote-started /
    // outcome records.  Never stores capital amounts, credentials, account details or quote bodies.
    private val singleLegTrace by lazy { SingleLegTradeTraceStore(context.filesDir) }

    @JavascriptInterface
    fun singleLegTraceAppend(recordJson: String): String = try {
        val j = JSONObject(recordJson.take(4096))
        if (j.optString("kind") == "CONFIG") {
            val paperMode = EvAcceptance.executionMode(prefs) == "paper"
            // configuration is stamped from native truth: build, effective single-leg Paper setting, selector,
            // execution mode and a capital-SET boolean (never the amount)
            j.put("app", "${BuildConfig.VERSION_NAME}/${BuildConfig.VERSION_CODE}")
                .put("enabled", paperMode && IndexAuthorityContext.legacySingleLegEntry(prefs))
                .put("index_selector", IndexAuthorityContext.normalizeSelector(prefs.getString(IndexAuthorityContext.PREF_SELECTOR, null)))
                .put("paper_mode", paperMode)
                .put("capital_set", prefs.contains("capital"))
                .put("source", "page+native")
        }
        singleLegTrace.append(j.toString())
    } catch (t: Throwable) {
        "{\"ok\":false,\"status\":\"TRACE_ERROR\"}"
    }

    // Codex review 17 Nov 2026 (A1): the tap carries the decision id and instrument key the page DISPLAYED; the
    // coordinator's first read must match both.  The index-only entry no longer admits anything: an unbound tap
    // (e.g. an older page) gets DISPLAYED_IDENTITY_REQUIRED and must be re-tapped from a page that sends identity.
    @JavascriptInterface
    fun singleLegAdmitDisplayed(index: String, decisionId: String, instrumentKey: String): String = try {
        if (!CloudRecovery.canMonitor()) "{\"status\":\"REJECTED\",\"reason\":\"CLOUD_RECOVERY_OR_DEVICE_LEASE_PENDING\"}"
        else if (!BnfScope.permitsNew(index)) "{\"status\":\"REJECTED\",\"reason\":\"INDEX_RETIRED_BNF_ONLY\"}"
        else singleLegCoordinator.submit(index, decisionId, instrumentKey)
    } catch (e: Exception) {
        "{\"status\":\"ERROR\"}"
    }

    @JavascriptInterface
    fun singleLegAdmit(index: String): String = try {
        if (!CloudRecovery.canMonitor()) "{\"status\":\"REJECTED\",\"reason\":\"CLOUD_RECOVERY_OR_DEVICE_LEASE_PENDING\"}"
        else if (!BnfScope.permitsNew(index)) "{\"status\":\"REJECTED\",\"reason\":\"INDEX_RETIRED_BNF_ONLY\"}"
        else singleLegCoordinator.submit(index, null, null)
    } catch (e: Exception) {
        "{\"status\":\"ERROR\"}"
    }

    @JavascriptInterface
    fun singleLegAdmitStatus(requestId: String): String = try {
        singleLegCoordinator.status(requestId)
    } catch (e: Exception) {
        "{\"status\":\"ERROR\"}"
    }

    // R8: the capital the managed policy context and single-leg admission both read ("capital" pref).
    // Unset = single-leg admission rejects CAPITAL_CONFIG_UNAVAILABLE (a default is never treated as verified).
    @JavascriptInterface
    fun setSingleLegCapital(rupees: Double): String {
        if (!rupees.isFinite() || rupees <= 0 || rupees > 1e9) return "{\"status\":\"REJECTED\",\"reason\":\"CAPITAL_CONFIG_INVALID\"}"
        val ed = prefs.edit().putInt("capital", rupees.toInt())
        bumpSingleLegConfigRev(ed).apply()
        return "{\"status\":\"OK\",\"capital\":${rupees.toInt()}}"
    }

    @JavascriptInterface
    fun getSingleLegCapital(): String =
        if (prefs.contains("capital")) "{\"status\":\"SET\",\"capital\":${EvAcceptance.capitalTotal(prefs)}}"
        else "{\"status\":\"UNSET\"}"

    @JavascriptInterface
    fun setSingleLegPaperEnabled(enabled: Boolean) {
        // Enabling is refused while the BNF authority owns entry; turning an old opt-in OFF is still honoured.
        if (enabled && !BnfScope.legacyEntryEnabled()) return
        bumpSingleLegConfigRev(prefs.edit().putBoolean(IndexAuthorityContext.PREF_SINGLE_LEG_PAPER, enabled)).apply()
    }

    @JavascriptInterface
    fun getSingleLegPaperEnabled(): Boolean = IndexAuthorityContext.legacySingleLegEntry(prefs)

    /** C1 capture pilot (research evidence only; default OFF; candidate builds only; captures only in Paper mode).
     *  Independent of single-leg admission: it does not bump the single-leg config revision and never enables or
     *  admits anything.  On a non-candidate build the setter writes nothing and the getter is always false. */
    @JavascriptInterface
    fun setC1CapturePilotEnabled(enabled: Boolean) {
        if (!BuildConfig.PWA_CANDIDATE) return
        prefs.edit().putBoolean(C1PilotIo.PREF_ENABLED, enabled).apply()
    }

    @JavascriptInterface
    fun getC1CapturePilotEnabled(): Boolean = BuildConfig.PWA_CANDIDATE && prefs.getBoolean(C1PilotIo.PREF_ENABLED, false)

    /** Candidate-only switch status for the PWA ({candidate_build, enabled, gate, ...}); CPU-only, reads prefs only. */
    @JavascriptInterface
    fun getC1CapturePilotStatus(): String = try {
        C1PilotIo.status(prefs)
    } catch (t: Throwable) {
        JSONObject().put("available", false).put("reason", "STATUS_ERROR").put("error", t.javaClass.simpleName).toString()
    }

    @JavascriptInterface
    fun singleLegRead(): String {
        return try {
            val brain = com.chaquo.python.Python.getInstance().getModule("brain")
            PyTimeout.callWithTimeout("bridge.single_leg_read", PY_VALIDATE_TIMEOUT_MS) {
                brain.callAttr("single_leg_read", IndexAuthorityContext.singleLegDir(context.filesDir).absolutePath).toString()
            } ?: "{\"status\":\"TIMEOUT\"}"
        } catch (e: Exception) {
            "{\"status\":\"STORE_UNAVAILABLE\"}"
        }
    }

    @JavascriptInterface
    fun dailyReviewLatest(sessionDate: String): String {
        return try {
            val brain = com.chaquo.python.Python.getInstance().getModule("brain")
            PyTimeout.callWithTimeout("bridge.daily_review_read", PY_VALIDATE_TIMEOUT_MS) {
                brain.callAttr("daily_review_read",
                    IndexAuthorityContext.reportDir(context.filesDir).absolutePath, sessionDate.take(10)).toString()
            } ?: "{\"status\":\"TIMEOUT\"}"
        } catch (e: Exception) {
            "{\"status\":\"STORE_UNAVAILABLE\"}"
        }
    }

    // Method 16: Trigger online update after trade closes
    @JavascriptInterface
    fun triggerMLOnlineUpdate(tradeJson: String) {
        try {
            val intent = android.content.Intent(context, MarketMLService::class.java).apply {
                action = "ACTION_ONLINE_UPDATE"
                putExtra("trade_json", tradeJson)
            }
            context.startForegroundService(intent)
        } catch (e: Exception) {
            android.util.Log.w("NativeBridge", "ML online update failed: ${e.message}")
        }
    }

    // Method 17: Check if model is loaded and ready
    @JavascriptInterface
    fun isMLModelReady(): Boolean {
        return File(context.filesDir, "ml_model.json").exists()
    }

    // Method 18: Manual ML retrain — checks trade count, shows confirmation notification
    @JavascriptInterface
    fun triggerMLRetrain() {
        try {
            val intent = android.content.Intent(context, MarketMLService::class.java).apply {
                action = "ACTION_CHECK_RETRAIN"
            }
            context.startForegroundService(intent)
        } catch (e: Exception) {
            android.util.Log.w("NativeBridge", "ML retrain trigger failed: ${e.message}")
        }
    }

    @JavascriptInterface
    fun triggerDayEvaluation(): String {
        return triggerDayEvaluationInternal(forceAnyway = false)
    }

    @JavascriptInterface
    fun triggerDayEvaluationForce(): String {
        return triggerDayEvaluationInternal(forceAnyway = true)
    }

    private fun triggerDayEvaluationInternal(forceAnyway: Boolean): String {
        return try {
            val today = todayIstDate()
            clearStaleEvaluationRunningIfNeeded()
            val targetDate = latestEligibleEvaluationDate(today)
                ?: return JSONObject().apply {
                    put("ok", false)
                    put("status", "blocked")
                    put("message", "No completed market session is available for teacher evaluation yet.")
                }.toString()
            val retryEvaluation = shouldRetryDayEvaluation(targetDate)
            val marketClock = MarketOpenScheduler.currentStatus()
            val coverage = currentPollCoverage(marketClock)
            val coverageIntegrity = currentCoverageIntegrity(targetDate, coverage)
            val coverageIntegrityIssue = currentCoverageIntegrityIssue(targetDate)
            if (coverageIntegrity == "CALENDAR_UNVERIFIED") return JSONObject().apply {
                put("ok", false)
                put("status", "blocked")
                put("message", "CALENDAR_UNVERIFIED: session cannot be certified for evaluation.")
            }.toString()
            val serviceRunning = isServiceRunning()
            if (serviceRunning) {
                return JSONObject().apply {
                    put("ok", false)
                    put("status", "blocked")
                    put("message", "Day evaluation is blocked while the live watch service is still active. Wait for the post-close handoff or retry after the service stops.")
                }.toString()
            }
            if (marketClock.marketOpen) {
                return JSONObject().apply {
                    put("ok", false)
                    put("status", "blocked")
                    put("message", "Day evaluation is available only after market close.")
                }.toString()
            }
            if (targetDate == today && coverage.actual <= 0) {
                return JSONObject().apply {
                    put("ok", false)
                    put("status", "blocked")
                    put("message", "No completed market session was found for today yet.")
                }.toString()
            }
            if (coverageIntegrity == "INTEGRITY_BROKEN" && !retryEvaluation && !forceAnyway) {
                return JSONObject().apply {
                    put("ok", false)
                    put("status", "blocked")
                    put("message", "Day evaluation is blocked because this session integrity is broken (${coverageIntegrityIssue.ifBlank { "UNKNOWN" }}). Normal teacher evaluation is disabled for incomplete sessions.")
                }.toString()
            }
            if (prefs.getString("evaluation_done_date", "") == targetDate && !retryEvaluation) {
                return JSONObject().apply {
                    put("ok", true)
                    put("status", "done")
                    put("target_date", targetDate)
                    put("message", if (targetDate == today) "Today's evaluation already done." else "Evaluation already done for $targetDate.")
                    put("outcomes", prefs.getInt("last_evaluation_outcome_count", 0))
                    put("produced", prefs.getInt("last_evaluation_produced_count", 0))
                }.toString()
            }
            if (prefs.getString("evaluation_running_date", "") == targetDate) {
                val phase = prefs.getString("evaluation_phase", "") ?: "RUNNING"
                val completed = prefs.getInt("evaluation_completed_snapshots", 0)
                val total = prefs.getInt("evaluation_total_snapshots", 0)
                return JSONObject().apply {
                    put("ok", true)
                    put("status", "running")
                    put("target_date", targetDate)
                    put("message", "Evaluation for $targetDate is already running (${phase.lowercase(Locale.US)} $completed/$total).")
                }.toString()
            }
            TeacherResearchPublication.setStatus(prefs, "PENDING", null) { e -> e
                .putString("evaluation_done_date", "")
                .putString("evaluation_running_date", targetDate)
                .putString("evaluation_phase", "QUEUED")
                .putString("evaluation_job_date", targetDate)
                .putLong("evaluation_job_updated_at_ms", System.currentTimeMillis())
                .putString(
                    "last_evaluation_message",
                    if (forceAnyway) {
                        "Forced evaluation queued for $targetDate. Results from incomplete sessions are advisory only and excluded from promotion gates."
                    } else if (retryEvaluation) {
                        "Evaluation recovery queued for $targetDate. It will resume from the last completed batch if local progress exists."
                    } else {
                        "Evaluation queued for $targetDate..."
                    }
                )
                }
            val intent = android.content.Intent(context, MarketMLService::class.java).apply {
                action = "ACTION_DAY_EVALUATION"
                putExtra("session_date", targetDate)
                putExtra("force_anyway", forceAnyway)
            }
            context.startForegroundService(intent)
            JSONObject().apply {
                put("ok", true)
                put("target_date", targetDate)
                put("status", if (forceAnyway) "forced" else if (retryEvaluation) "restarted" else "started")
                put("message", if (forceAnyway) "Forced day evaluation started for $targetDate." else if (retryEvaluation) "Day evaluation recovery started for $targetDate." else "Day evaluation started for $targetDate.")
            }.toString()
        } catch (e: Exception) {
            prefs.edit()
                .putString("evaluation_running_date", "")
                .putString("last_evaluation_message", "Evaluation trigger failed: ${e.message}")
                .commit()
            android.util.Log.w("NativeBridge", "Day evaluation trigger failed: ${e.message}", e)
            JSONObject().apply {
                put("ok", false)
                put("status", "failed")
                put("message", "Day evaluation trigger failed: ${e.message}")
            }.toString()
        }
    }

    @JavascriptInterface
    fun setExecutionSandboxEnabled(enabled: Boolean): Boolean {
        val ok = prefs.edit().putBoolean(PREF_SANDBOX_ENABLED, enabled).commit()
        if (!ok) return false
        return persistDerivedExecutionMode()
    }

    @JavascriptInterface
    fun getExecutionSandboxEnabled(): Boolean {
        return prefs.getBoolean(PREF_SANDBOX_ENABLED, false)
    }

    @JavascriptInterface
    fun setSandboxToken(token: String): Boolean {
        return prefs.edit().putString(PREF_SANDBOX_TOKEN, token.trim()).commit()
    }

    @JavascriptInterface
    fun getSandboxTokenReady(): Boolean {
        return !(prefs.getString(PREF_SANDBOX_TOKEN, "") ?: "").isBlank()
    }

    @JavascriptInterface
    fun runSandboxOrderDebugAction(payloadJson: String): String {
        return try {
            val payload = if (payloadJson.isBlank()) JSONObject() else JSONObject(payloadJson)
            val token = prefs.getString(PREF_SANDBOX_TOKEN, "") ?: ""
            OrderExecutionService.runDebugAction(payload, token).toString()
        } catch (e: Exception) {
            JSONObject()
                .put("ok", false)
                .put("mode", OrderExecutionService.EXECUTION_MODE)
                .put("error_code", "BRIDGE_EXCEPTION")
                .put("error_message", e.message ?: e.javaClass.simpleName)
                .toString()
        }
    }

    @JavascriptInterface
    fun setOrderProxyUrl(url: String): Boolean {
        val cleaned = url.trim()
        val ok = prefs.edit().putString(PREF_ORDER_PROXY_URL, cleaned).commit()
        if (!ok) return false
        return persistDerivedExecutionMode()
    }

    @JavascriptInterface
    fun getOrderProxyUrl(): String {
        return prefs.getString(PREF_ORDER_PROXY_URL, "") ?: ""
    }

    @JavascriptInterface
    fun getExecutionInfraStatus(): String {
        return try {
            val brainRaw = BrainResultStore.readBrainResult(context, prefs)
            val brainResult = try { JSONObject(brainRaw) } catch (e: Exception) { JSONObject() }
            val keyStats = extractInstrumentKeyStats(brainResult)

            val tokenReady = BrokerTokenState.usable(prefs, System.currentTimeMillis()).isNotBlank()
            val sandboxTokenReady = !(prefs.getString(PREF_SANDBOX_TOKEN, "") ?: "").isBlank()
            val sandboxEnabled = prefs.getBoolean(PREF_SANDBOX_ENABLED, false)
            // G4: token + HTTPS proxy = configured, not verified-capable (see ExecutionInfraStatus).
            ExecutionInfraStatus.build(
                instrumentKeyRows = keyStats.first,
                instrumentKeyPresentRows = keyStats.second,
                tokenReady = tokenReady,
                sandboxTokenReady = sandboxTokenReady,
                sandboxEnabled = sandboxEnabled,
                proxyUrlRaw = prefs.getString(PREF_ORDER_PROXY_URL, "")
            ).toString()
        } catch (e: Exception) {
            ExecutionInfraStatus.failure(e.message).toString()
        }
    }

    @JavascriptInterface
    fun getLogBuffer(filterJson: String?): String {
        // R2 phone route: the pinned PWA's Logs tab (refresh, CSV/TXT export, share) reads this buffer, so the
        // recovery diagnostics are appended here (rate-limited, bounded, never blocking). See CloudRecovery.exportDiagnostics.
        runCatching { CloudRecovery.exportDiagnostics(context) }
        val filter = if (filterJson.isNullOrBlank()) null else {
            try { JSONObject(filterJson).optString("filter", null) }
            catch (e: Exception) { null }
        }
        val limit = runCatching { JSONObject(filterJson ?: "{}").optInt("limit", 0) }.getOrDefault(0)
        val entries = LogBuffer.snapshot(filter, if (limit > 0) limit.coerceAtMost(500) else Int.MAX_VALUE)
        val arr = JSONArray()
        for (e in entries) {
            arr.put(JSONObject().apply {
                put("ts", e.timestampMs)
                put("level", e.level.toString())
                put("tag", e.tag)
                put("msg", e.message)
            })
        }
        return arr.toString()
    }

    @JavascriptInterface
    fun getLastCrashReport(): String {
        return try {
            (LogBuffer.lastCrashReport() ?: JSONObject()).toString()
        } catch (e: Exception) {
            JSONObject().put("error", e.message ?: e.javaClass.simpleName).toString()
        }
    }

    @JavascriptInterface
    fun clearLastCrashReport(): Boolean {
        LogBuffer.clearCrashReport()
        return true
    }

    @JavascriptInterface
    fun reportJsCrash(payloadJson: String?): Boolean {
        return try {
            val payload = if (payloadJson.isNullOrBlank()) JSONObject() else JSONObject(payloadJson)
            val message = buildString {
                append(payload.optString("type", "JS_ERROR"))
                val msg = payload.optString("message", "")
                if (msg.isNotBlank()) append(": $msg")
                val source = payload.optString("source", "")
                if (source.isNotBlank()) append(" @ $source")
                val line = payload.optInt("line", -1)
                if (line >= 0) append(":$line")
                val col = payload.optInt("column", -1)
                if (col >= 0) append(":$col")
                val stack = payload.optString("stack", "")
                if (stack.isNotBlank()) append("\n$stack")
            }
            LogBuffer.recordCrash("WebViewJS", message, extra = payload)
            true
        } catch (e: Exception) {
            LogBuffer.add('E', TAG, "reportJsCrash failed: ${e.message}")
            false
        }
    }

    @JavascriptInterface
    fun clearLogBuffer(): Boolean {
        LogBuffer.clear()
        LogBuffer.add('I', "NativeBridge", "Log buffer cleared by user")
        return true
    }

    @JavascriptInterface
    fun getLogCaptureMode(): String = LogBuffer.captureMode.name

    @JavascriptInterface
    fun getSignalAccuracyStats(): String {
        // Compatibility stub: afternoon positioning retired; old PWA may still call.
        return "{}"
    }

    @JavascriptInterface
    fun computeLiveFriction(tradeJson: String): String {
        return try {
            val py = Python.getInstance()
            val brain = py.getModule("brain")
            // H1: effective timeout (PyTimeout); the old coroutine timeout never fired around a blocking callAttr.
            PyTimeout.callWithTimeout("bridge.compute_live_friction", PY_SCORE_TIMEOUT_MS) {
                brain.callAttr("compute_live_friction_bridge", tradeJson.ifBlank { "{}" }).toString()
            } ?: JSONObject()
                .put("friction_cost", JSONObject.NULL)
                .put("friction_reason", "PYTHON_TIMEOUT")
                .put("friction_version", "G2_v1")
                .put("net_pnl", JSONObject.NULL)
                .put("net_won", JSONObject.NULL)
                .toString()
        } catch (e: Exception) {
            JSONObject()
                .put("friction_cost", JSONObject.NULL)
                .put("friction_reason", "BRIDGE_EXCEPTION:${e.message ?: e.javaClass.simpleName}")
                .put("friction_version", "G2_v1")
                .put("net_pnl", JSONObject.NULL)
                .put("net_won", JSONObject.NULL)
                .toString()
        }
    }

    private fun missingNumericFields(obj: JSONObject, fields: List<Pair<String, String>>): List<String> {
        return fields.mapNotNull { (key, label) ->
            val value = obj.optDouble(key, Double.NaN)
            if (!obj.has(key) || obj.isNull(key) || !java.lang.Double.isFinite(value)) label else null
        }
    }

    private fun extractInstrumentKeyStats(poll: JSONObject): Pair<Int, Int> {
        val candidateArrays = listOf("watchlist", "generated_candidates")
        var total = 0
        var withKey = 0
        for (name in candidateArrays) {
            val arr = poll.optJSONArray(name) ?: continue
            for (i in 0 until arr.length()) {
                val candidate = arr.optJSONObject(i) ?: continue
                val legKeys = listOf(
                    "sellInstrumentKey",
                    "buyInstrumentKey",
                    "sellInstrumentKey2",
                    "buyInstrumentKey2"
                )
                for (keyName in legKeys) {
                    if (!candidate.has(keyName) || candidate.isNull(keyName)) continue
                    total++
                    if (candidate.optString(keyName, "").trim().isNotEmpty()) withKey++
                }
            }
            if (total > 0) break
        }
        return Pair(total, withKey)
    }

    private fun persistDerivedExecutionMode(): Boolean {
        val sandboxEnabled = prefs.getBoolean(PREF_SANDBOX_ENABLED, false)
        val proxyUrl = (prefs.getString(PREF_ORDER_PROXY_URL, "") ?: "").trim()
        val mode = when {
            sandboxEnabled -> "sandbox"
            proxyUrl.startsWith("https://") -> "live"
            else -> "paper"
        }
        return prefs.edit().putString("execution_mode", mode).commit()
    }

    private data class LiveQuotes(val bnfSpot: Double, val nfSpot: Double, val vix: Double)

    private fun marketCloseMinuteOn(dateIso: String?): Int = SessionClock.pollCloseMinute(dateIso)
    private fun pollFullDaySlotsOn(dateIso: String?): Int = SessionClock.fullDaySlots(dateIso)

    private fun todayIstDate(): String {
        val ist = TimeZone.getTimeZone("Asia/Kolkata")
        return SimpleDateFormat("yyyy-MM-dd", Locale.US).apply { timeZone = ist }.format(Date())
    }

    private fun baselineDate(rawBaseline: String = prefs.getString("morning_baseline", "{}") ?: "{}"): String {
        return try {
            JSONObject(rawBaseline).optString("date", "")
        } catch (e: Exception) {
            ""
        }
    }

    private fun baselineHasCoreFields(rawBaseline: String = prefs.getString("morning_baseline", "{}") ?: "{}"): Boolean {
        return try {
            val baseline = JSONObject(rawBaseline)
            baseline.has("bnfSpot") && baseline.has("vix")
        } catch (_: Exception) {
            false
        }
    }

    private fun hasTodayBaseline(): Boolean {
        return baselineDate() == todayIstDate()
    }

    private fun hasTodaySession(): Boolean {
        if (hasTodayBaseline()) return true
        val today = todayIstDate()
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        val pollCount = prefs.getInt("poll_count", 0)
        return lastPollDate == today && pollCount > 0
    }

    private fun clearStaleEvaluationRunningIfNeeded(): Boolean {
        val runningDate = prefs.getString("evaluation_running_date", "") ?: ""
        if (runningDate.isBlank()) return false
        // A synchronous Chaquopy call may not cooperate with coroutine timeout.
        // Never unlock a retry based on an ageing preference heartbeat while the
        // in-process evaluator still owns this session.
        if (MarketMLService.isEvaluationSessionActive(runningDate)) return false
        val phase = prefs.getString("evaluation_phase", "") ?: ""
        val startedAtMs = prefs.getLong("evaluation_started_at_ms", 0L)
        val updatedAtMs = prefs.getLong("evaluation_job_updated_at_ms", startedAtMs)
        val heartbeatMs = maxOf(startedAtMs, updatedAtMs)
        val ageMs = if (heartbeatMs > 0L) System.currentTimeMillis() - heartbeatMs else Long.MAX_VALUE
        val staleAfterMs = MarketMLService.EVAL_STALE_AFTER_MS
        if (ageMs in 0 until staleAfterMs) return false
        val completed = prefs.getInt("evaluation_completed_snapshots", 0)
        val total = prefs.getInt("evaluation_total_snapshots", 0)
        prefs.edit()
            .putString("evaluation_running_date", "")
            .putLong("evaluation_started_at_ms", 0L)
            .putString("evaluation_phase", "STALLED")
            .putLong("evaluation_job_updated_at_ms", System.currentTimeMillis())
            .putString(
                "last_evaluation_message",
                "Evaluation stalled during ${if (phase.isBlank()) "processing" else phase.lowercase(Locale.US)} at $completed/$total snapshots. Retry will resume from the last completed batch."
            )
            .commit()
        Log.i(TAG, "Cleared stale evaluation_running_date for $runningDate after ${ageMs}ms")
        return true
    }

    /**
     * Detects a session saved as DONE whose teacher research artifact is missing
     * or unreadable, then persists FAILED_RESEARCH so retry unlocks on the same render.
     * Zero-output DONE sessions are not stale research; they carry drop telemetry
     * instead of a report artifact.
     */
    private fun repairStaleResearchStateIfNeeded(targetDate: String) {
        if (EvaluationStore.isDate(targetDate)) EvaluationStore.withRead(targetDate) {
            repairStaleResearchStatePinned(targetDate)
        } else repairStaleResearchStatePinned(targetDate)
    }

    private fun repairStaleResearchStatePinned(targetDate: String) {
        val phase = (prefs.getString("evaluation_phase", "") ?: "").uppercase(Locale.US)
        if (phase != "DONE") return

        val doneDate = prefs.getString("evaluation_done_date", "") ?: ""
        if (doneDate != targetDate) return

        val runningDate = prefs.getString("evaluation_running_date", "") ?: ""
        if (runningDate == targetDate) return

        val reportFile = File(MarketMLService.evaluationResearchReportPath(context, targetDate))
        if (!reportFile.exists() && ColdHistory.remoteOnly(context).has("files/day_evaluation/${reportFile.name}")) {
            try { ColdHistory.ensureFile(context, "files/day_evaluation/${reportFile.name}") }
            catch (_: java.io.IOException) {
                Log.i(TAG, "TEACHER_RESEARCH_HISTORY_UNAVAILABLE: date=$targetDate; completed run retained")
                return // unavailable cloud history is not evidence that the completed computation failed
            }
        }
        val hasValidReport = reportFile.exists() && try {
            val obj = JSONObject(reportFile.readText().trim())
            obj.optBoolean("ok", false)
        } catch (_: Exception) {
            false
        }
        if (hasValidReport) return

        val producedCount = prefs.getInt("last_evaluation_produced_count", 0)
        val persistedCount = prefs.getInt("last_evaluation_outcome_count", 0)
        val lastMessage = (prefs.getString("last_evaluation_message", "") ?: "").lowercase(Locale.US)
        val teacherDropReasons = prefs.getString("last_evaluation_teacher_drop_reasons", "") ?: ""
        val zeroOutcomeDone = producedCount <= 0 &&
            persistedCount <= 0 &&
            (
                lastMessage.contains("0 evaluable shadow teacher") ||
                    lastMessage.contains("no evaluable shadow teacher labels") ||
                    lastMessage.contains("teacher drops:") ||
                    teacherDropReasons.isNotBlank()
            )
        if (zeroOutcomeDone) {
            TeacherResearchPublication.setStatus(prefs, "NOT_APPLICABLE", null)
            Log.i(
                TAG,
                "repairStaleResearchStateIfNeeded: skipped FAILED_RESEARCH for zero-output DONE on $targetDate"
            )
            return
        }

        TeacherResearchPublication.setStatus(prefs, "FAILED", "REPORT_NOT_AVAILABLE_REPAIRED") { e -> e
            .putString("evaluation_phase", "FAILED_RESEARCH")
            }

        Log.i(
            TAG,
            "repairStaleResearchStateIfNeeded: repaired stale DONE→FAILED_RESEARCH for $targetDate (teacher report missing)"
        )
    }

    private fun repairIncompleteSessionStateIfNeeded(targetDate: String, coverage: PollCoverage) {
        val integrity = currentCoverageIntegrity(targetDate, coverage)
        val phase = (prefs.getString("evaluation_phase", "") ?: "").uppercase(Locale.US)
        if (integrity != "INTEGRITY_BROKEN") {
            if (phase == "INCOMPLETE_SESSION") {
                TeacherResearchPublication.setStatus(prefs, "PENDING", null) { e -> e
                    .remove("evaluation_last_error")
                    .putString("evaluation_phase", "READY")
                    .putString(
                        "last_evaluation_message",
                        "Session integrity rechecked as $integrity for $targetDate. Post-close evaluation can be retried."
                    )
                    .putLong("evaluation_job_updated_at_ms", System.currentTimeMillis())
                    }
                Log.i("NativeBridge", "repairIncompleteSessionStateIfNeeded: cleared stale incomplete state for $targetDate integrity=$integrity")
            }
            return
        }
        if (phase == "INCOMPLETE_SESSION") return
        val doneDate = prefs.getString("evaluation_done_date", "") ?: ""
        val runningDate = prefs.getString("evaluation_running_date", "") ?: ""
        if (runningDate == targetDate) return
        if (doneDate != targetDate && phase !in setOf("DONE", "FAILED_RESEARCH", "FAILED", "FAILED_SAVE", "STALLED", "INCOMPLETE_IDENTITY", "FAILED_IDENTITY_COVERAGE", "INCOMPLETE_H2_MARKET_DATA", "")) return
        val issue = currentCoverageIntegrityIssue(targetDate).ifBlank { "INTEGRITY_BROKEN" }
        TeacherResearchPublication.setStatus(prefs, "NOT_APPLICABLE", issue) { e -> e
            .remove("evaluation_done_date")
            .putString("evaluation_job_date", targetDate)
            .putString("evaluation_phase", "INCOMPLETE_SESSION")
            .putString("evaluation_last_error", issue)
            .putString(
                "last_evaluation_message",
                "Evaluation blocked for $targetDate because session integrity is broken ($issue). Normal teacher evaluation is disabled for this session."
            )
            .putLong("evaluation_job_updated_at_ms", System.currentTimeMillis())
            }
    }

    private fun latestEligibleEvaluationDate(today: String = todayIstDate()): String? {
        if (hasTodaySession()) return today
        val candidates = listOf(
            prefs.getString("evaluation_running_date", "") ?: "",
            prefs.getString("evaluation_job_date", "") ?: "",
            prefs.getString("last_poll_date", "") ?: "",
            baselineDate(),
            prefs.getString("evaluation_done_date", "") ?: ""
        )
        return candidates.firstOrNull { it.isNotBlank() && it <= today }
    }

    private fun shouldRetryDayEvaluation(targetDate: String): Boolean {
        clearStaleEvaluationRunningIfNeeded()
        val phase = (prefs.getString("evaluation_phase", "") ?: "").uppercase(Locale.US)
        if (
            phase == "FAILED" ||
            phase == "FAILED_SAVE" ||
            phase == "FAILED_RESEARCH" ||
            phase == "STALLED" ||
            phase == "INCOMPLETE_IDENTITY" ||
            phase == "FAILED_IDENTITY_COVERAGE" ||
            phase == "INCOMPLETE_H2_MARKET_DATA"
        ) {
            return true
        }
        val doneDate = prefs.getString("evaluation_done_date", "") ?: ""
        if (doneDate != targetDate) return false
        val runningDate = prefs.getString("evaluation_running_date", "") ?: ""
        if (runningDate == targetDate) return false
        val teacherResearchStatus = (prefs.getString("teacher_research_report_status", "") ?: "").uppercase(Locale.US)
        if (teacherResearchStatus == "FAILED") return true
        val lastMessage = (prefs.getString("last_evaluation_message", "") ?: "").lowercase(Locale.US)
        val produced = prefs.getInt("last_evaluation_produced_count", 0)
        if (
            produced <= 0 &&
            (
                lastMessage.contains("0 evaluable shadow teacher outcomes") ||
                    lastMessage.contains("no evaluable shadow teacher labels")
            )
        ) {
            return true
        }
        if (!lastMessage.contains("no brain snapshots found")) return false
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        val pollCount = prefs.getInt("poll_count", 0)
        val latestPoll = prefs.getString("latest_poll", "null") ?: "null"
        return lastPollDate == targetDate && (pollCount > 0 || latestPoll != "null")
    }

    private data class PollCoverage(
        val expectedByNow: Int,
        val expectedFullDay: Int,
        val actual: Int,
        val missed: Int,
        val state: String
    )

    private fun currentCoverageIntegrity(targetDate: String, coverage: PollCoverage): String {
        val calendarVerified = runCatching { NseHolidayAuthority.isSession(java.time.LocalDate.parse(targetDate)) != null &&
            SessionClock.regimeVerified(java.time.LocalDate.parse(targetDate)) }.getOrDefault(false)
        if (!calendarVerified) return "CALENDAR_UNVERIFIED"
        val integrityDate = prefs.getString("coverage_integrity_date", "") ?: ""
        if (integrityDate == targetDate) {
            val stored = prefs.getString("coverage_integrity", "") ?: ""
            if (stored.isNotBlank()) {
                val issue = currentCoverageIntegrityIssue(targetDate)
                return when (stored.uppercase(Locale.US)) {
                    "CLEAN" -> "COMPLETE"
                    "PARTIAL_COVERAGE" -> "PARTIAL"
                    "INTEGRITY_BROKEN" -> normalizeBrokenCoverageIntegrity(issue)
                    else -> stored
                }
            }
        }
        val derivedIssue = deriveCoverageIntegrityIssue(targetDate)
        if (derivedIssue.isNotBlank()) {
            return when (derivedIssue) {
                "MISSED_SLOTS" -> "PARTIAL"
                "COUNTER_DRIFT" -> "COMPLETE_WITH_RETRIES"
                "SNAPSHOT_OVERRUN" -> "COMPLETE_WITH_RETRIES"
                "NONE" -> "COMPLETE"
                else -> "INTEGRITY_BROKEN"
            }
        }
        return when {
            coverage.actual <= 0 -> "NONE"
            coverage.missed > 0 -> "PARTIAL"
            else -> "COMPLETE"
        }
    }

    private fun currentCoverageIntegrityIssue(targetDate: String): String {
        val integrityDate = prefs.getString("coverage_integrity_date", "") ?: ""
        if (integrityDate == targetDate) {
            val storedIssue = prefs.getString("coverage_integrity_issue", "") ?: ""
            return storedIssue.ifBlank { deriveCoverageIntegrityIssue(targetDate) }
        }
        return deriveCoverageIntegrityIssue(targetDate)
    }

    private fun normalizeBrokenCoverageIntegrity(issue: String): String {
        return when (issue.uppercase(Locale.US)) {
            "", "NONE" -> "COMPLETE"
            "SNAPSHOT_OVERRUN" -> "COMPLETE_WITH_RETRIES"
            else -> "INTEGRITY_BROKEN"
        }
    }

    private fun deriveCoverageIntegrityIssue(targetDate: String): String {
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        if (lastPollDate != targetDate) return ""
        val pollCount = countDistinctSlotOrdinalsForDate(targetDate)
        val rawPollCount = prefs.getInt("poll_count", 0)
        val finalSlotCount = countSlotOccurrencesForDate(targetDate, pollFullDaySlotsOn(targetDate))
        val snapshotRows = countLocalSnapshotRows(targetDate)
        return when {
            finalSlotCount > 1 -> "FINAL_SLOT_DUPLICATE"
            finalSlotCount == 0 -> "FINAL_SLOT_MISSING"
            pollCount in 1 until pollFullDaySlotsOn(targetDate) -> "MISSED_SLOTS"
            rawPollCount > pollFullDaySlotsOn(targetDate) -> "COUNTER_DRIFT"
            snapshotRows > pollFullDaySlotsOn(targetDate) -> "SNAPSHOT_OVERRUN"
            pollCount > 0 -> "NONE"
            else -> ""
        }
    }

    private fun countSlotOccurrencesForDate(targetDate: String, slotOrdinal: Int): Int {
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        if (lastPollDate != targetDate) return 0
        return try {
            val history = JSONArray(prefs.getString("poll_history", "[]") ?: "[]")
            var count = 0
            for (i in 0 until history.length()) {
                val row = history.optJSONObject(i) ?: continue
                if (slotOrdinalFromPollTime(pollSlotTime(row)) == slotOrdinal) count++
            }
            count
        } catch (_: Exception) {
            0
        }
    }

    private fun countDistinctSlotOrdinalsForDate(targetDate: String): Int {
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        if (lastPollDate != targetDate) return 0
        return try {
            val history = JSONArray(prefs.getString("poll_history", "[]") ?: "[]")
            val slots = mutableSetOf<Int>()
            for (i in 0 until history.length()) {
                val row = history.optJSONObject(i) ?: continue
                val slot = slotOrdinalFromPollTime(pollSlotTime(row)) ?: continue
                slots.add(slot)
            }
            slots.size
        } catch (_: Exception) {
            0
        }
    }

    private fun countLocalSnapshotRows(sessionDate: String): Int =
        EvaluationLocalCache.countBrainSnapshotRows(context, sessionDate)


    private fun currentPollCoverage(clock: MarketOpenScheduler.MarketClockStatus): PollCoverage {
        val rawActual = if (hasTodaySession()) prefs.getInt("poll_count", 0) else 0
        val expectedFullDay = pollFullDaySlotsOn(todayIstDate())
        if (clock.reason.startsWith("CALENDAR_UNVERIFIED")) {
            return PollCoverage(0, expectedFullDay, rawActual.coerceAtMost(expectedFullDay), 0, "CALENDAR_UNVERIFIED")
        }
        if (!clock.marketDay) {
            return PollCoverage(0, expectedFullDay, rawActual.coerceAtMost(expectedFullDay), 0, clock.reason)
        }
        val actual = rawActual.coerceAtMost(expectedFullDay)

        val ist = TimeZone.getTimeZone("Asia/Kolkata")
        val cal = Calendar.getInstance(ist)
        val currentMinutes = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        cal.add(Calendar.MINUTE, -2)
        val minutes = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        val rawExpectedByNow = when {
            currentMinutes >= marketCloseMinuteOn(todayIstDate()) -> expectedFullDay
            minutes < MARKET_OPEN_MINUTE -> 0
            else -> ((minutes - MARKET_OPEN_MINUTE) / POLL_SLOT_MINUTES) + 1
        }.coerceIn(0, expectedFullDay)
        val firstSlot = firstPollSlotOrdinalToday()
        val expectedByNow = when {
            actual <= 0 -> rawExpectedByNow
            firstSlot != null -> (rawExpectedByNow - firstSlot + 1).coerceAtLeast(actual).coerceAtMost(expectedFullDay)
            else -> rawExpectedByNow
        }
        val missed = (expectedByNow - actual).coerceAtLeast(0)
        val state = when {
            actual <= 0 && expectedByNow <= 0 -> "PRE_OPEN"
            actual <= 0 && expectedByNow > 0 -> "NO_POLLS"
            missed == 0 -> "COMPLETE"
            actual > 0 -> "PARTIAL"
            else -> "NO_POLLS"
        }
        return PollCoverage(expectedByNow, expectedFullDay, actual, missed, state)
    }

    private fun firstPollSlotOrdinalToday(): Int? {
        val today = todayIstDate()
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        if (lastPollDate != today) return null
        return try {
            val history = JSONArray(prefs.getString("poll_history", "[]") ?: "[]")
            if (history.length() <= 0) return null
            val first = history.optJSONObject(0) ?: return null
            slotOrdinalFromPollTime(pollSlotTime(first))
        } catch (_: Exception) {
            null
        }
    }

    private fun slotOrdinalFromPollTime(time: String): Int? {
        val match = Regex("""(\d{1,2}):(\d{2})""").find(time) ?: return null
        val parts = match.value.split(":")
        if (parts.size != 2) return null
        val hour = parts[0].toIntOrNull() ?: return null
        val minute = parts[1].toIntOrNull() ?: return null
        val totalMinutes = hour * 60 + minute
        // time of day only: bounded by the widest dated grid; the date-specific ordinal range is enforced where the date is known
        if (totalMinutes < MARKET_OPEN_MINUTE || totalMinutes > SessionClock.MAX_POLL_CLOSE_MINUTE) return null
        return ((totalMinutes - MARKET_OPEN_MINUTE) / POLL_SLOT_MINUTES) + 1
    }

    private fun pollSlotTime(row: JSONObject): String {
        return row.optString("t", "").ifBlank {
            row.optString("time", "").ifBlank {
                row.optString("poll_time", "").ifBlank {
                    row.optString("poll_ts", "")
                }
            }
        }
    }

    private fun clearStaleSessionStateIfNeeded() {
        val today = todayIstDate()
        val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
        val rawBaseline = prefs.getString("morning_baseline", "{}") ?: "{}"
        val baselineIsToday = baselineDate(rawBaseline) == today
        val baselineHasCoreFields = baselineHasCoreFields(rawBaseline)
        val hasActiveTodaySession = lastPollDate == today && prefs.getInt("poll_count", 0) > 0
        // b507 (condition 2): no healing of an undated/stale baseline by stamping today's date; a legacy
        // baseline is simply not today's and requires re-entry.
        if (!baselineIsToday && baselineHasCoreFields && hasActiveTodaySession) {
            LogBuffer.add('W', TAG, "BASELINE_NOT_TODAY_REENTRY_REQUIRED: date=${baselineDate(rawBaseline).ifEmpty { "none" }}")
        }
        val effectiveBaselineIsToday = hasTodayBaseline()
        if (hasActiveTodaySession) return
        val hasStaleMorningState = !effectiveBaselineIsToday && (
            prefs.contains("morning_baseline") ||
            prefs.contains("morning_input") ||
            prefs.contains("expiry_bnf") ||
            prefs.contains("expiry_nf")
        )

        val hasStalePollState =
            lastPollDate != today && (
            prefs.getString("poll_history", "[]") != "[]" ||
            prefs.getInt("poll_count", 0) != 0 ||
            prefs.getString("latest_poll", "null") != "null" ||
            prefs.contains("last_poll_time"))
        val hasStaleDerivedState = !effectiveBaselineIsToday && lastPollDate != today && (
            BrainResultStore.hasBrainResult(context, prefs) ||
            BrainResultStore.readCandidates(context, prefs) != "[]" ||
            prefs.getBoolean("service_running", false)
        )
        if (!hasStalePollState && !hasStaleDerivedState && !hasStaleMorningState) return

        val editor = prefs.edit()
        if (hasStalePollState) {
            editor
                .remove("poll_history")
                .remove("poll_count")
                .remove("latest_poll")
                .remove("last_poll_time")
                .remove("last_poll_dispatch_slot")
                .remove("last_successful_poll_slot")
                .putString("last_poll_date", today)
        }
        if (hasStaleDerivedState) {
            BrainResultStore.clear(context, editor)
                .putBoolean("service_running", false)
        }
        if (hasStaleMorningState && !effectiveBaselineIsToday) {
            editor
                .remove("morning_baseline")
                .remove("morning_input")
                .remove("expiry_bnf")
                .remove("expiry_nf")
        }
        editor.commit()
        Log.i("NativeBridge", "DAILY_RESET_BRIDGE: cleared stale session state for $today")
    }

    private fun clearDerivedSessionStateForToday() {
        prefs.edit()
            .remove("poll_history")
            .remove("poll_count")
            .remove("latest_poll")
            .remove("last_poll_time")
            .remove("last_poll_dispatch_slot")
            .remove("last_successful_poll_slot")
            .putString("last_poll_date", todayIstDate())
            .also { BrainResultStore.clear(context, it) }
            .commit()
    }

    private fun fetchJson(url: String, token: String): JSONObject? {
        val req = Request.Builder()
            .url(url)
            .addHeader("Authorization", "Bearer $token")
            .addHeader("Accept", "application/json")
            .build()
        return try {
            httpClient.newCall(req).execute().use { resp ->
                val body = resp.body?.string() ?: "{}"
                if (!resp.isSuccessful) {
                    Log.w("NativeBridge", "Upstox fetch failed: code=${resp.code}, url=$url, body=${body.take(240)}")
                    return null
                }
                JSONObject(body)
            }
        } catch (e: Exception) {
            Log.w("NativeBridge", "Upstox fetch exception: url=$url, error=${e.message}")
            null
        }
    }

    private fun parseExpiryDate(rawExpiry: String): Date? {
        val trimmed = rawExpiry.trim()
        if (!Regex("\\d{4}-\\d{2}-\\d{2}").matches(trimmed)) return null
        return try {
            SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
                isLenient = false
                timeZone = TimeZone.getTimeZone("Asia/Kolkata")
            }.parse(trimmed)
        } catch (_: Exception) {
            null
        }
    }

    private fun isUsableExpiry(rawExpiry: String, today: String = todayIstDate()): Boolean {
        val trimmed = rawExpiry.trim()
        return trimmed.isNotBlank() && trimmed >= today && parseExpiryDate(trimmed) != null
    }

    private fun resolveNearestExpiry(instrumentKey: String, token: String): String? {
        val today = todayIstDate()

        val encodedKey = URLEncoder.encode(instrumentKey, Charsets.UTF_8.name())
        val url = "https://api.upstox.com/v2/option/contract?instrument_key=$encodedKey"
        val json = fetchJson(url, token)
        val arr = json?.optJSONArray("data")

        var nearest: String? = null
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val date = arr.optJSONObject(i)?.optString("expiry", "") ?: ""
                if (date.length != 10) continue
                if (date < today) continue
                if (nearest == null || date < nearest) nearest = date
            }
        }
        if (nearest != null && isUsableExpiry(nearest, today)) {
            return nearest
        }
        val contractCount = arr?.length() ?: -1
        Log.w("NativeBridge", "No live expiry found for $instrumentKey; contracts=$contractCount, today=$today")
        return null
    }

    private fun fetchLiveIndexQuotes(token: String): LiveQuotes? {
        val url = "https://api.upstox.com/v2/market-quote/quotes?instrument_key=NSE_INDEX|Nifty Bank,NSE_INDEX|India VIX"
        val json = fetchJson(url, token) ?: return null
        val data = json.optJSONObject("data") ?: return null

        val bnf = data.optJSONObject("NSE_INDEX:Nifty Bank")?.optDouble("last_price", 0.0) ?: 0.0
        val nf = 0.0 // legacy signature only, not a fetched input
        val vix = data.optJSONObject("NSE_INDEX:India VIX")?.optDouble("last_price", 0.0) ?: 0.0
        return LiveQuotes(bnf, nf, vix)
    }

    private fun bridgeOk(): String = JSONObject().put("ok", true).toString()

    private fun bridgeFail(error: String): String = JSONObject()
        .put("ok", false)
        .put("error", error)
        .toString()

    private fun oracleGet(path: String): String {
        val request = Request.Builder()
            .url("$ORACLE_BASE_URL$path")
            .get()
            .build()
        return httpClient.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw IllegalStateException("Oracle ${response.code}: ${body.ifBlank { response.message }}")
            }
            body
        }
    }

    private fun oraclePost(path: String, bodyJson: String): String {
        val request = Request.Builder()
            .url("$ORACLE_BASE_URL$path")
            .post(bodyJson.toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return httpClient.newCall(request).execute().use { response ->
            val body = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw IllegalStateException("Oracle ${response.code}: ${body.ifBlank { response.message }}")
            }
            body
        }
    }

    private fun getCachedEvaluationJobObject(): JSONObject {
        val raw = prefs.getString(PREF_LAST_EVALUATOR_JOB, "{}") ?: "{}"
        return try {
            JSONObject(raw)
        } catch (_: Exception) {
            JSONObject()
        }
    }

    private fun saveEvaluationJobObject(job: JSONObject) {
        prefs.edit().putString(PREF_LAST_EVALUATOR_JOB, job.toString()).commit()
    }

    private fun readApprovedBranchProposals(force: Boolean = false): JSONArray {
        val now = System.currentTimeMillis()
        val cached = prefs.getString(PREF_APPROVED_BRANCH_PROPOSALS, "[]") ?: "[]"
        val lastSync = prefs.getLong(PREF_APPROVED_BRANCH_PROPOSALS_SYNC_MS, 0L)
        if (!force && (now - lastSync) < APPROVED_BRANCH_PROPOSALS_TTL_MS) {
            return try {
                JSONArray(cached)
            } catch (_: Exception) {
                JSONArray()
            }
        }
        val page = SupabaseClient.selectPage("ai_branch_proposals", "status=eq.approved", "approved_at.desc", 50)
        check(page.status == "success") { "APPROVED_PROPOSALS_UNAVAILABLE" }
        val rows = page.rows
        prefs.edit()
            .putString(PREF_APPROVED_BRANCH_PROPOSALS, rows.toString())
            .putLong(PREF_APPROVED_BRANCH_PROPOSALS_SYNC_MS, now)
            .commit()
        return rows
    }

    private fun updateBranchProposalStatusInternal(rowId: String, status: String): String {
        val trimmed = rowId.trim()
        if (trimmed.isBlank()) return bridgeFail("Proposal row id missing")
        return try {
            val body = JSONObject()
                .put("status", status)
                .put("approved_by", "market_radar_app")
                .put("approved_at", if (status == "approved") nowUtcIso() else JSONObject.NULL)
            val ok = SupabaseClient.update("ai_branch_proposals", body, "id=eq.$trimmed")
            if (!ok) return bridgeFail("Proposal status update failed")
            val rows = readApprovedBranchProposals(force = true)
            JSONObject()
                .put("ok", true)
                .put("status", status)
                .put("approvedCount", rows.length())
                .put("message", when (status) {
                    "approved" -> "Proposal approved and synced."
                    "rejected" -> "Proposal removed from the live brain."
                    else -> "Proposal status updated."
                })
                .toString()
        } catch (e: Exception) {
            bridgeFail("Proposal update failed: ${e.message}")
        }
    }

    private fun normalizeTradeMode(raw: String?): String {
        val m = (raw ?: "").trim().lowercase(Locale.US)
        return when (m) {
            "intraday", "intra", "day" -> "intraday"
            "swing", "carry", "positional" -> "swing"
            else -> ""
        }
    }

    /**
     * Open trades: the LOCAL state, immediately. Post-b549: never a network wait on the bridge thread. When local state is empty
     * (fresh install / cleared data) a single background bootstrap consults Supabase through the existing path and applies the
     * result only if local state is still empty ([OpenTradesBootstrap]); see [getOpenTradesState] for whether "[]" is
     * authoritative or the cloud question is still pending/failed.
     */
    @JavascriptInterface
    fun getOpenTrades(): String = OpenTradesBootstrap.read(prefs)

    /** LOCAL / PENDING / APPLIED / CLOUD_EMPTY (authoritative) / FAILED (unknown): what an empty open-trades list means. */
    @JavascriptInterface
    fun getOpenTradesState(): String = try { OpenTradesBootstrap.state(prefs).toString() } catch (t: Throwable) {
        JSONObject().put("state", "FAILED").put("error", t.javaClass.simpleName).toString()
    }

    /**
     * Strict executable position marks owned by PositionTickService. Kept
     * separate from open_trades because a Brain chain gap must not overwrite a
     * previously validated Paper mark. Consumers receive an explicit
     * display-only state and must never treat STALE_LAST_VALID as an order or
     * close authority.
     */
    @JavascriptInterface
    fun getPositionMarkStates(): String = PositionMarkStore.presentationJson(prefs)

    // ---------------- Implied-EV v1.2 Paper experiment ----------------
    @JavascriptInterface
    fun evGetMode(): String = EvExperiment.mode(prefs)

    /**
     * Explicit user change only (never called on load). 2.6.74: native authority - Paper execution only, Off and
     * Observe only (Active entry awaits its separate acceptance stage). Returns the mode READ BACK after the write;
     * callers compare it with the request (evGetStatus gives the full bounded status).
     */
    @JavascriptInterface
    fun evSetMode(mode: String): String = try {
        EvExperiment.setMode(prefs, mode, EvAcceptance.executionMode(prefs)).mode
    } catch (e: Exception) { EvExperiment.mode(prefs) }

    /**
     * 2.6.74 checked setter (Codex b505 R1): bounded acknowledgment (schema ev_set_ack_v1: ok, reason, requested,
     * previous_mode, effective_mode, persisted, in_memory_changed). ok requires commit() success AND matching
     * readback. No sensitive data.
     */
    @JavascriptInterface
    fun evSetModeChecked(mode: String): String = try {
        EvExperiment.setMode(prefs, mode, EvAcceptance.executionMode(prefs)).toAck(mode.trim().lowercase()).toString()
    } catch (e: Exception) {
        JSONObject().put("schema", EvExperiment.SET_ACK_SCHEMA).put("ok", false).put("reason", "SETTER_FAILED")
            .put("effective_mode", try { EvExperiment.mode(prefs) } catch (x: Exception) { JSONObject.NULL }).toString()
    }

    /** 2.6.74 read-only bounded EV status (schema ev_native_status_v1); no publication body, quotes or keys. */
    @JavascriptInterface
    fun evGetStatus(): String = try {
        EvExperiment.status(prefs, EvAcceptance.executionMode(prefs), BuildConfig.VERSION_NAME).toString()
    } catch (e: Exception) {
        JSONObject().put("schema", EvExperiment.STATUS_SCHEMA).put("error", "STATUS_UNAVAILABLE").toString()
    }

    /**
     * Codex R1 step 1: PREPARE. Native fetches fresh source-timed exact-key quotes and Python revalidates at the
     * actual instant (tau, EV, fees, risk, capital, duplicate/max-two from the authoritative acceptance ledger and
     * native open trades). Mode and capital come from native prefs, never from the PWA. Nothing is consumed: the
     * reservation lapses unless confirmed within 45 s. Poll evGetAcceptance(request_id).
     */
    @JavascriptInterface
    fun evPrepareAcceptance(sessionDate: String, decisionId: String): String {
        val requestId = java.util.UUID.randomUUID().toString()
        context.getSharedPreferences(PositionTickService.EV_ACCEPT_PREFS, Context.MODE_PRIVATE).edit()
            .putString(requestId, JSONObject().put("status", "PENDING").put("request_id", requestId)
                .put("created_ms", System.currentTimeMillis()).toString()).commit()
        return try {
            val intent = Intent(context, PositionTickService::class.java).apply {
                action = PositionTickService.ACTION_EV_ACCEPT
                putExtra(PositionTickService.EXTRA_EV_REQUEST_ID, requestId)
                putExtra(PositionTickService.EXTRA_EV_SESSION_DATE, sessionDate.trim())
                putExtra(PositionTickService.EXTRA_EV_DECISION_ID, decisionId.trim())
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(intent) else context.startService(intent)
            JSONObject().put("ok", true).put("request_id", requestId).put("status", "PENDING").toString()
        } catch (t: Throwable) {
            JSONObject().put("ok", false).put("status", "FAILED").put("reason", t.javaClass.simpleName).toString()
        }
    }

    @JavascriptInterface
    fun evGetAcceptance(requestId: String): String =
        context.getSharedPreferences(PositionTickService.EV_ACCEPT_PREFS, Context.MODE_PRIVATE)
            .getString(requestId.trim(), null) ?: JSONObject().put("status", "UNKNOWN").toString()

    /** R1 step 2: CONFIRM after the user's explicit confirmation. Consumes the decision; persists the full record. */
    @JavascriptInterface
    fun evConfirmAcceptance(decisionId: String, reservationId: String): String =
        EvAcceptance.confirm(EvExperiment.stateDir(context.filesDir), decisionId.trim(), reservationId.trim(),
            System.currentTimeMillis(), prefs)

    /** R1: user declined the confirmation; only a RESERVED entry is removed (COMMITTED is never undone). */
    @JavascriptInterface
    fun evCancelAcceptance(decisionId: String, reservationId: String): String =
        EvAcceptance.cancel(EvExperiment.stateDir(context.filesDir), decisionId.trim(), reservationId.trim(),
            System.currentTimeMillis())

    /** R1 step 3: the trades_v2 row stamped entry_snapshot.ev_trade_uid exists (insert ACK or readback). */
    @JavascriptInterface
    fun evMarkTradePersisted(decisionId: String, tradeId: String, tradeUid: String): String =
        EvAcceptance.markPersisted(EvExperiment.stateDir(context.filesDir), decisionId.trim(), tradeId.trim(),
            tradeUid.trim(), System.currentTimeMillis())

    /**
     * R1/C3: nonterminal acceptances (complete frozen records): COMMITTED for idempotent re-insert, PERSISTED for
     * open-position reconciliation (reinstall into open_trades, or reconcile a CLOSED remote row).
     */
    @JavascriptInterface
    fun evAcceptanceRecovery(): String = EvAcceptance.recovery(EvExperiment.stateDir(context.filesDir))

    /** R3: terminal Rule B entries not yet delivered (PENDING_APPLY, or REMOTE_PENDING with the journaled patch). */
    @JavascriptInterface
    fun evRuleBPending(): String = RuleBFillLedger.pending(EvExperiment.stateDir(context.filesDir)).toString()

    /** R3: journal the exact close patch BEFORE the remote write (retried verbatim after a restart). */
    @JavascriptInterface
    fun evRuleBJournal(tradeId: String, patchJson: String): String =
        RuleBFillLedger.journal(EvExperiment.stateDir(context.filesDir), tradeId.trim(), patchJson, System.currentTimeMillis())

    /** R3: a remote attempt failed; the entry stays REMOTE_PENDING. */
    @JavascriptInterface
    fun evRuleBRemoteFailed(tradeId: String, detail: String): Boolean =
        RuleBFillLedger.noteRemoteAttempt(EvExperiment.stateDir(context.filesDir), tradeId.trim(), System.currentTimeMillis(), detail)

    /**
     * R3: ACK only with remote proof. state = REMOTE_CONFIRMED (row read back with the patch) or
     * MANUAL_CLOSE_CONFLICT (the conditional update found a manual close). Confirmed closes mark the
     * acceptance CLOSED.
     */
    @JavascriptInterface
    fun evRuleBAckState(tradeId: String, state: String): Boolean {
        val dir = EvExperiment.stateDir(context.filesDir)
        val now = System.currentTimeMillis()
        val e = RuleBFillLedger.entry(dir, tradeId.trim())
        val ok = RuleBFillLedger.ack(dir, tradeId.trim(), state.trim(), now)
        if (ok && e != null) {
            val did = e.optString("decision_id")
            val kind = if (state.trim() == RuleBFillLedger.MANUAL_CLOSE_CONFLICT) "MANUAL_CLOSE"
                else e.optJSONObject("fill")?.optString("kind") ?: e.optString("state")
            if (did.isNotBlank() && e.optString("state") == "EXIT_FILLED") EvAcceptance.markClosed(dir, did, kind, now)
        }
        return ok
    }

    /** Older PWA builds acknowledged without remote proof; that is refused now (fail closed). */
    @JavascriptInterface
    fun evRuleBAck(tradeId: String): Boolean = false

    /**
     * Codex C2: the user closed a Rule B trade manually. Rule B stops natively, but the close is only MANUAL_PENDING
     * until the PWA proves its conditional remote write (evManualCloseResult). Returns RULE_B_ALREADY_CONFIRMED when
     * the Rule B close already won (the manual writer must not write).
     */
    @JavascriptInterface
    fun evNoteManualClose(tradeId: String, decisionId: String): String =
        writeFromCurrentPage("RESTORE_IN_PROGRESS") {
            RuleBFillLedger.noteManualClose(EvExperiment.stateDir(context.filesDir), tradeId.trim(),
                decisionId.trim().ifBlank { null }, System.currentTimeMillis())
        }

    /** Codex D1: manual intent + its complete frozen retry patch in ONE durable transaction. */
    @JavascriptInterface
    fun evManualCloseRequest(tradeId: String, decisionId: String, patchJson: String): String =
        writeFromCurrentPage("RESTORE_IN_PROGRESS") {
            RuleBFillLedger.manualCloseRequest(EvExperiment.stateDir(context.filesDir), tradeId.trim(),
                decisionId.trim().ifBlank { null }, patchJson, System.currentTimeMillis())
        }

    /** Codex D1: withdraw a patchless (pre-D1, interrupted) manual intent after the remote row was read back OPEN. */
    @JavascriptInterface
    fun evManualIntentAbandon(tradeId: String): String =
        writeFromCurrentPage("RESTORE_IN_PROGRESS") {
            RuleBFillLedger.abandonUnjournaledManual(EvExperiment.stateDir(context.filesDir), tradeId.trim(), System.currentTimeMillis())
        }

    /** Codex C2: journal the exact manual close patch before the conditional remote write. */
    @JavascriptInterface
    fun evManualCloseJournal(tradeId: String, patchJson: String): String =
        writeFromCurrentPage("RESTORE_IN_PROGRESS") {
            RuleBFillLedger.manualJournal(EvExperiment.stateDir(context.filesDir), tradeId.trim(), patchJson, System.currentTimeMillis())
        }

    /** Codex C2: remote readback decided the shared arbitration (MANUAL_WON | RULE_B_WON). */
    @JavascriptInterface
    fun evManualCloseResult(tradeId: String, result: String): String =
        writeFromCurrentPage("RESTORE_IN_PROGRESS") { evManualCloseResultLocal(tradeId, result) }

    private fun evManualCloseResultLocal(tradeId: String, result: String): String {
        val dir = EvExperiment.stateDir(context.filesDir)
        val now = System.currentTimeMillis()
        val e = RuleBFillLedger.entry(dir, tradeId.trim())
        val r = RuleBFillLedger.manualResult(dir, tradeId.trim(), result.trim(), now) ?: return "REFUSED"
        val did = e?.optString("decision_id").orEmpty()
        if (result.trim() == RuleBFillLedger.MANUAL_WON && did.isNotBlank() && did != "null")
            EvAcceptance.markClosed(dir, did, "MANUAL_CLOSE", now)
        return r
    }

    /** Codex C3: a PERSISTED acceptance whose remote row is already CLOSED (reconciled, not reinstalled). */
    @JavascriptInterface
    fun evAcceptanceReconciledClosed(decisionId: String): String =
        EvAcceptance.markClosed(EvExperiment.stateDir(context.filesDir), decisionId.trim(), "RECONCILED_REMOTE_CLOSED",
            System.currentTimeMillis())

    /** Codex C3: durable acceptance-ledger quarantine status (null when healthy). */
    @JavascriptInterface
    fun evAcceptanceQuarantine(): String = EvAcceptance.quarantineStatus(EvExperiment.stateDir(context.filesDir))

    /** Start a request-scoped fresh Paper-close quote capture. */
    @JavascriptInterface
    fun requestPaperCloseQuote(tradeId: String): String {
        val cleanTradeId = tradeId.trim()
        if (cleanTradeId.isBlank()) {
            return JSONObject().apply {
                put("ok", false)
                put("status", "FAILED")
                put("reason_code", PositionTickService.PAPER_CLOSE_TRADE_NOT_FOUND)
            }.toString()
        }
        val requestId = java.util.UUID.randomUUID().toString()
        PaperCloseQuoteStore.createPending(prefs, requestId, cleanTradeId, System.currentTimeMillis())
        return try {
            val intent = Intent(context, PositionTickService::class.java).apply {
                action = PositionTickService.ACTION_CAPTURE_PAPER_CLOSE_QUOTE
                putExtra(PositionTickService.EXTRA_PAPER_CLOSE_REQUEST_ID, requestId)
                putExtra(PositionTickService.EXTRA_PAPER_CLOSE_TRADE_ID, cleanTradeId)
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
            JSONObject().apply {
                put("ok", true)
                put("request_id", requestId)
                put("trade_id", cleanTradeId)
                put("status", "PENDING")
            }.toString()
        } catch (t: Throwable) {
            PaperCloseQuoteStore.completeFailed(
                prefs,
                requestId,
                cleanTradeId,
                PositionTickService.PAPER_CLOSE_INTERNAL_ERROR,
                t.javaClass.simpleName
            )
            JSONObject().apply {
                put("ok", false)
                put("request_id", requestId)
                put("trade_id", cleanTradeId)
                put("status", "FAILED")
                put("reason_code", PositionTickService.PAPER_CLOSE_INTERNAL_ERROR)
            }.toString()
        }
    }

    @JavascriptInterface
    fun getPaperCloseQuote(requestId: String): String =
        PaperCloseQuoteStore.read(prefs, requestId.trim()).toString()

    @JavascriptInterface
    fun getClosedTrades(limit: Int): String {
        return try {
            BridgeAsyncCache.read("closed_trades:$limit", "[]") {
                SupabaseClient.selectPage("trades_v2", "status=eq.CLOSED", "exit_date.desc", limit.coerceIn(1, 500)).let { page ->
                    if (page.status == "success") page.rows.toString() else null
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "getClosedTrades failed", e)
            "[]"
        }
    }

    /**
     * 7-day premium history, from memory. Post-b549: never a network wait on the bridge thread (it used to be a Supabase
     * `select` per render for a debug count). "[]" here can mean UNKNOWN: see [getPremiumHistoryState].
     */
    @JavascriptInterface
    fun getPremiumHistory(days: Int): String = try { PremiumHistoryCache.read(days) } catch (t: Throwable) { "[]" }

    /** UNKNOWN (never fetched / failing: the count is not zero) / FRESH / STALE, with the count and its age. */
    @JavascriptInterface
    fun getPremiumHistoryState(): String = try { PremiumHistoryCache.stateForConsumer().toString() } catch (t: Throwable) {
        JSONObject().put("state", "UNKNOWN").put("error", t.javaClass.simpleName).toString()
    }

    @JavascriptInterface
    fun getMorningSnapshot(date: String): String {
        // Compatibility stub: retired chain_snapshots morning path. Callers must
        // use morning_input / morning_baseline instead.
        return "{}"
    }

    @JavascriptInterface
    fun getYesterdayHistory(days: Int): String {
        // Compatibility stub: retired chain_snapshots history path.
        return "[]"
    }

    @JavascriptInterface
    fun getChainSnapshot(date: String, session: String): String {
        // Compatibility stub: retired exact chain_snapshots table path.
        return "{}"
    }

    @JavascriptInterface
    fun getBaseline(): String {
        return try {
            clearStaleSessionStateIfNeeded()
            val baselineRaw = prefs.getString("morning_baseline", "{}") ?: "{}"
            val today = todayIstDate()
            if (baselineDate(baselineRaw) == today) return baselineRaw

            // b507 (condition 2): legacy undated baselines are NOT healed by date replacement; re-entry required.
            "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    @JavascriptInterface
    fun getConfig(key: String): String {
        return try {
            BridgeAsyncCache.read("config:$key", "{}") {
                val page = SupabaseClient.selectPage("app_config", "key=eq.$key")
                if (page.status != "success") null else {
                    val res = page.rows
                    if (res.length() > 0) res.getJSONObject(0).optString("value", "{}") else "{}"
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "getConfig failed", e)
            "{}"
        }
    }

    @JavascriptInterface
    fun getAllConfig(): String {
        return try {
            BridgeAsyncCache.read("all_config", "{}") {
                val res = SupabaseClient.selectAppConfigLiteOrNull() ?: return@read null
                val obj = JSONObject()
                for (i in 0 until res.length()) {
                    val item = res.getJSONObject(i)
                    obj.put(item.getString("key"), item.opt("value"))
                }
                obj.toString()
            }
        } catch (e: Exception) {
            Log.e(TAG, "getAllConfig failed", e)
            "{}"
        }
    }

    @JavascriptInterface
    fun getTeacherTruthConfig(): String {
        return try {
            TeacherTruthConfig.toJson().toString()
        } catch (e: Exception) {
            Log.e(TAG, "getTeacherTruthConfig failed", e)
            "{}"
        }
    }

    /** Dated NSE lot authority for an explicitly entered Paper contract. No broker request. */
    @JavascriptInterface
    fun resolveManualPaperLot(expiry: String, lots: Int): String = try {
        val date = java.time.LocalDate.parse(expiry)
        val today = java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata"))
        require(!date.isBefore(today)) { "EXPIRED_CONTRACT" }
        require(lots > 0) { "INVALID_LOT_COUNT" }
        val resolved = ContractLotTable.resolve("BNF", asOf = today, expiry = date,
            numberOfLots = lots.toDouble(), allowOperationalCurrent = false)
        JSONObject().apply {
            put("resolved", resolved.resolved && resolved.authoritative && !resolved.lotConflict)
            put("reason", resolved.unavailableReason ?: "")
            ContractLotTable.stampOnto(this, resolved)
        }.toString()
    } catch (e: IllegalArgumentException) {
        JSONObject().put("resolved", false).put("reason", e.message).toString()
    } catch (_: Exception) { """{"resolved":false,"reason":"INVALID_MANUAL_CONTRACT"}""" }

    private val manualContractChains = java.util.concurrent.ConcurrentHashMap<String, String>()
    private val manualContractFetches = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()

    /** Fetch identity for another listed expiry without changing the active market chain. */
    @JavascriptInterface
    @Synchronized
    fun requestManualPaperContracts(expiry: String): Boolean {
        if (!isUsableExpiry(expiry) || expiry != expiry.trim()) return false
        val token = prefs.getString("auth_token", "").orEmpty().trim()
        if (token.isEmpty() || manualContractFetches.isNotEmpty()) return false
        manualContractFetches.add(expiry)
        manualContractChains.remove(expiry)
        if (manualContractChains.size >= 8) manualContractChains.clear()
        try {
            BnfPaperAndroidWiring.runInBackground {
                try {
                    val key = URLEncoder.encode("NSE_INDEX|Nifty Bank", "UTF-8")
                    val chain = fetchJson("https://api.upstox.com/v2/option/chain?instrument_key=$key&expiry_date=$expiry", token)
                    val formatted = if (chain?.optString("status") == "success") {
                        OptionChainBrainFormatter.format(chain, 0.0)
                    } else JSONObject()
                    manualContractChains[expiry] = formatted.optJSONObject("strikes")
                        ?.let { JSONObject().put("strikes", it).toString() } ?: "{}"
                } finally {
                    manualContractFetches.remove(expiry)
                }
            }
            return true
        } catch (_: Exception) {
            manualContractFetches.remove(expiry)
            return false
        }
    }

    @JavascriptInterface
    fun getManualPaperContracts(expiry: String): String =
        if (expiry in manualContractFetches) """{"queued":true}""" else manualContractChains[expiry] ?: "{}"

    @JavascriptInterface
    fun getBnfChain(): String {
        return try {
            val ctx = JSONObject(prefs.getString("context", "{}") ?: "{}")
            ctx.optJSONObject("bnfChain")?.toString() ?: "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    @JavascriptInterface
    fun getNfChain(): String {
        return try {
            val ctx = JSONObject(prefs.getString("context", "{}") ?: "{}")
            ctx.optJSONObject("nfChain")?.toString() ?: "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    @JavascriptInterface
    fun getBnfBreadth(): String {
        return try {
            val ctx = JSONObject(prefs.getString("context", "{}") ?: "{}")
            ctx.optJSONObject("bnfBreadth")?.toString() ?: "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    @JavascriptInterface
    fun getNf50Breadth(): String {
        return try {
            val ctx = JSONObject(prefs.getString("context", "{}") ?: "{}")
            ctx.optJSONObject("nf50Breadth")?.toString() ?: "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    @JavascriptInterface
    fun getGlobalDirection(): String {
        return try {
            // b507: same authority as analysis — today's morning record + today's dated live quotes.
            val today = todayIstDate()
            SessionInputs.globalDirection(SessionInputs.read(prefs.getString(SessionInputs.PREF_KEY, null)), today,
                SessionInputs.read(prefs.getString(SessionInputs.PREF_LIVE_KEY, null)))?.toString() ?: "{}"
        } catch (e: Exception) {
            "{}"
        }
    }

    private fun mlDisplayData(key: String, limit: Int, fallback: String): String {
        val data = JSONObject(getMLDisplaySnapshot(key, limit)).opt("data")
        return if (data == null || data == JSONObject.NULL) fallback else data.toString()
    }

    @JavascriptInterface
    fun getMLDisplaySnapshot(key: String, limit: Int): String = mlDisplaySnapshot(key, limit, true)

    @JavascriptInterface
    fun getMLDisplayState(key: String, limit: Int): String = mlDisplaySnapshot(key, limit, false)

    private fun mlDisplaySnapshot(key: String, limit: Int, includeData: Boolean): String {
        if (key !in setOf("model", "decisions", "outcomes", "lanes", "teacher", "snapshots", "proposals")) {
            return JSONObject().put("state", "FAILED").put("error", "UNKNOWN_RESOURCE").toString()
        }
        val safeLimit = limit.coerceIn(1, if (key == "snapshots") 5 else 1000)
        val date = latestEligibleEvaluationDate(todayIstDate()) ?: todayIstDate()
        val scope = listOf(date, safeLimit.toString(), prefs.getString("evaluation_done_date", ""),
            prefs.getString("evaluation_phase", ""), prefs.getString("teacher_research_report_status", "")).joinToString("|")
        val app = context.applicationContext
        return MLDisplayCache.read(key, scope, includeData) {
            // Capture application context only. A queued refresh cannot retain a destroyed Activity.
            val bridge = NativeBridge(app)
            SupabaseClient.withDisplayReadTracking {
                when (key) {
                    "model" -> bridge.loadMLModelStatus()
                    "decisions" -> bridge.loadMLDecisions(safeLimit)
                    "outcomes" -> bridge.loadMLEvaluationOutcomes(safeLimit)
                    "lanes" -> bridge.loadMLEvaluationLaneSummary(safeLimit)
                    "teacher" -> bridge.loadMLTeacherResearchReport()
                    "proposals" -> bridge.readApprovedBranchProposals(force = true).toString()
                    else -> bridge.loadMLBrainSnapshots(safeLimit)
                }
            }
        }
    }

    @JavascriptInterface
    fun getRecentSignals(limit: Int): String {
        // Compatibility stub: afternoon positioning signals retired.
        return "[]"
    }

    @JavascriptInterface
    fun getMLDecisions(limit: Int): String = mlDisplayData("decisions", limit, "[]")

    private fun loadMLDecisions(limit: Int): String {
        return try {
            SupabaseClient.select("ml_decisions", null, "created_at.desc", limit).toString()
        } catch (e: Exception) {
            Log.e(TAG, "getMLDecisions failed", e)
            "[]"
        }
    }

    @JavascriptInterface
    fun getMLEvaluationOutcomes(limit: Int): String = mlDisplayData("outcomes", limit, "[]")

    private fun loadMLEvaluationOutcomes(limit: Int): String {
        return try {
            SupabaseClient.fetchRecentEvaluationOutcomes(limit).toString()
        } catch (e: Exception) {
            Log.e(TAG, "getMLEvaluationOutcomes failed", e)
            "[]"
        }
    }

    @JavascriptInterface
    fun getMLEvaluationLaneSummary(limit: Int): String = mlDisplayData("lanes", limit, "{}")

    private fun loadMLEvaluationLaneSummary(limit: Int): String {
        val targetDate = latestEligibleEvaluationDate(todayIstDate()) ?: todayIstDate()
        return try {
            // Ledger gate for this exact session only; absent run => labelsSaved null (fail closed).
            val doneDate = prefs.getString("evaluation_done_date", "") ?: ""
            val phase = if (doneDate == targetDate) prefs.getString("evaluation_phase", "") ?: "" else ""
            val run = EvaluationRunLedger.loadLocal(context, prefs, targetDate)
            // R2: gate carries the exact run's id/session and its verified identity set.
            SupabaseClient.fetchEvaluationLaneSummary(
                targetDate,
                limit,
                TrainingLabelCountContract.gateFromRun(phase, run)
            ).toString()
        } catch (e: Exception) {
            Log.e(TAG, "getMLEvaluationLaneSummary failed", e)
            JSONObject()
                .put("session_date", targetDate)
                .put("rowsFetched", 0)
                .put("rowsToday", 0)
                .put("attributedRows", 0)
                .put("lanes", JSONObject())
                .put("error", e.message ?: e.javaClass.simpleName)
                .toString()
        }
    }

    @JavascriptInterface
    fun getMLTeacherResearchReport(): String = mlDisplayData("teacher", 0, "{}")

    private fun loadMLTeacherResearchReport(): String {
        val date = runCatching { latestEligibleEvaluationDate(todayIstDate()) }.getOrNull() ?: todayIstDate()
        return if (EvaluationStore.isDate(date)) EvaluationStore.withRead(date) { getMLTeacherResearchReportPinned(date) }
        else getMLTeacherResearchReportPinned(date)
    }

    private fun getMLTeacherResearchReportPinned(targetDate: String): String {
        return try {
            // b553 R5: date and JSON from one snapshot under the publication lock (was two separate prefs reads).
            TeacherResearchPublication.cachedReportFor(prefs, targetDate)?.let { return it }
            val file = java.io.File(MarketMLService.evaluationResearchReportPath(context, targetDate))
            ColdHistory.ensureFile(context, "files/day_evaluation/${file.name}")
            if (!file.exists()) {
                scheduleTeacherResearchRebuild(targetDate)
                val snap = TeacherResearchPublication.snapshot(prefs)
                val reportStatus = snap.status.uppercase(Locale.US)
                val status = when {
                    teacherResearchRebuildInFlight.get() -> "rebuilding"
                    reportStatus == "FAILED" -> "failed"
                    reportStatus == "REBUILDING" -> "rebuilding"
                    else -> "pending"
                }
                val error = if (status == "failed") {
                    snap.error ?: "REPORT_NOT_AVAILABLE"
                } else {
                    "REPORT_REBUILDING"
                }
                return JSONObject()
                    .put("ok", false)
                    .put("session_date", targetDate)
                    .put("status", status)
                    .put("error", error)
                    .toString()
            }
            val obj = TeacherResearchPublication.loadAndCache(prefs, file, targetDate)
                ?: throw java.io.FileNotFoundException("teacher research report vanished")
            obj.toString()
        } catch (e: Throwable) {
            logTeacherResearchThrowable("getMLTeacherResearchReport", e)
            try {
                val error = "${e.javaClass.simpleName}: ${e.message ?: e.javaClass.name}"
                JSONObject()
                    .put("ok", false)
                    .put("session_date", targetDate)
                    .put("error", error)
                    .toString()
            } catch (_: Throwable) {
                "{\"ok\":false,\"session_date\":\"unknown\",\"error\":\"getMLTeacherResearchReport failed\"}"
            }
        }
    }

    @JavascriptInterface
    fun getMLBrainSnapshots(limit: Int): String = mlDisplayData("snapshots", limit, "[]")

    private fun loadMLBrainSnapshots(limit: Int): String {
        var targetDate = "unknown"
        return try {
            targetDate = latestEligibleEvaluationDate(todayIstDate()) ?: todayIstDate()
            val maxRows = limit.coerceIn(1, ML_BRAIN_SNAPSHOT_JS_MAX_ROWS)
            val file = File(MarketMLService.evaluationSnapshotsPath(context, targetDate))
            val now = System.currentTimeMillis()
            val cacheKey = listOf(
                targetDate,
                maxRows.toString(),
                file.length().toString(),
                file.lastModified().toString()
            ).joinToString(":")
            if (
                cacheKey == mlBrainSnapshotsBridgeCacheKey &&
                now - mlBrainSnapshotsBridgeCacheMs < ML_BRAIN_SNAPSHOT_JS_CACHE_TTL_MS
            ) {
                return mlBrainSnapshotsBridgeCacheValue
            }
            val rows = EvaluationLocalCache.readRecentBrainSnapshotSummaries(
                context,
                targetDate,
                maxRows,
                ML_BRAIN_SNAPSHOT_JS_MAX_BYTES
            )
            val capped = JSONArray()
            for (i in 0 until minOf(rows.length(), maxRows)) {
                rows.optJSONObject(i)?.let(capped::put)
            }
            val payload = capped.toString()
            mlBrainSnapshotsBridgeCacheKey = cacheKey
            mlBrainSnapshotsBridgeCacheValue = payload
            mlBrainSnapshotsBridgeCacheMs = now
            LogBuffer.add('I', TAG, "ML_BRAIN_SNAPSHOTS_BRIDGE: date=$targetDate source=summary rows=${capped.length()} requested=$limit maxRows=$maxRows payloadBytes=${payload.toByteArray(Charsets.UTF_8).size}")
            payload
        } catch (e: Throwable) {
            logTeacherResearchThrowable("getMLBrainSnapshots", e)
            "[]"
        }
    }

    @JavascriptInterface
    fun saveExportFile(fileName: String, mimeType: String, base64Data: String): String {
        return try {
            saveExportBytes(fileName, mimeType, Base64.decode(base64Data, Base64.DEFAULT)).toString()
        } catch (e: Exception) {
            Log.e(TAG, "saveExportFile failed", e)
            LogBuffer.add('E', TAG, "saveExportFile failed: ${e.message}")
            JSONObject()
                .put("ok", false)
                .put("error", e.message ?: e.javaClass.simpleName)
                .toString()
        }
    }

    @JavascriptInterface
    fun beginExportFile(fileName: String, mimeType: String): String {
        return try {
            exportSessionId = "${System.currentTimeMillis()}_${fileName.hashCode()}"
            exportSessionName = fileName
            exportSessionMime = mimeType
            exportSessionBase64 = StringBuilder()
            Log.i(TAG, "beginExportFile ok: name=$fileName mime=$mimeType session=$exportSessionId")
            LogBuffer.add('I', TAG, "beginExportFile ok: name=$fileName mime=$mimeType session=$exportSessionId")
            JSONObject().put("ok", true).put("sessionId", exportSessionId).toString()
        } catch (e: Exception) {
            Log.e(TAG, "beginExportFile failed", e)
            LogBuffer.add('E', TAG, "beginExportFile failed: ${e.message}")
            JSONObject().put("ok", false).put("error", e.message ?: e.javaClass.simpleName).toString()
        }
    }

    @JavascriptInterface
    fun appendExportFileChunk(sessionId: String, base64Chunk: String): String {
        return try {
            if (sessionId != exportSessionId || sessionId.isBlank()) {
                throw IllegalStateException("Invalid export session")
            }
            exportSessionBase64.append(base64Chunk)
            JSONObject()
                .put("ok", true)
                .put("chars", exportSessionBase64.length)
                .toString()
        } catch (e: Exception) {
            Log.e(TAG, "appendExportFileChunk failed", e)
            LogBuffer.add('E', TAG, "appendExportFileChunk failed: ${e.message}")
            JSONObject().put("ok", false).put("error", e.message ?: e.javaClass.simpleName).toString()
        }
    }

    @JavascriptInterface
    fun finishExportFile(sessionId: String): String {
        return try {
            if (sessionId != exportSessionId || sessionId.isBlank()) {
                throw IllegalStateException("Invalid export session")
            }
            val bytes = Base64.decode(exportSessionBase64.toString(), Base64.DEFAULT)
            val result = saveExportBytes(exportSessionName, exportSessionMime, bytes)
            Log.i(TAG, "finishExportFile ok: name=$exportSessionName bytes=${bytes.size}")
            LogBuffer.add('I', TAG, "finishExportFile ok: name=$exportSessionName bytes=${bytes.size}")
            result.toString()
        } catch (e: Exception) {
            Log.e(TAG, "finishExportFile failed", e)
            LogBuffer.add('E', TAG, "finishExportFile failed: ${e.message}")
            JSONObject()
                .put("ok", false)
                .put("error", e.message ?: e.javaClass.simpleName)
                .toString()
        } finally {
            exportSessionId = ""
            exportSessionName = ""
            exportSessionMime = ""
            exportSessionBase64 = StringBuilder()
        }
    }

    private fun saveExportBytes(fileName: String, mimeType: String, bytes: ByteArray): JSONObject {
        val safeName = fileName
            .replace(Regex("""[\\/:*?"<>|]"""), "_")
            .ifBlank { "MarketRadar_Export.xlsx" }
        val resolver = context.applicationContext.contentResolver

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                put(MediaStore.Downloads.MIME_TYPE, mimeType.ifBlank { "application/octet-stream" })
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("Downloads insert returned empty URI")
            resolver.openOutputStream(uri)?.use { out ->
                out.write(bytes)
                out.flush()
            } ?: throw IllegalStateException("Unable to open Downloads output stream")
            values.clear()
            values.put(MediaStore.Downloads.IS_PENDING, 0)
            resolver.update(uri, values, null, null)
        } else {
            @Suppress("DEPRECATION")
            val downloads = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
            if (!downloads.exists() && !downloads.mkdirs()) {
                throw IllegalStateException("Unable to create Downloads directory")
            }
            File(downloads, safeName).writeBytes(bytes)
        }

        Log.i(TAG, "saveExportFile ok: name=$safeName bytes=${bytes.size}")
        LogBuffer.add('I', TAG, "saveExportFile ok: name=$safeName bytes=${bytes.size}")
        showToast("Saved to Downloads: $safeName")
        return JSONObject()
            .put("ok", true)
            .put("fileName", safeName)
            .put("bytes", bytes.size)
            .put("location", "Downloads")
    }

    private fun showToast(message: String) {
        Handler(Looper.getMainLooper()).post {
            Toast.makeText(context.applicationContext, message, Toast.LENGTH_SHORT).show()
        }
    }

    private fun scoreCandidate(cand: JSONObject): JSONObject? {
        return try {
            val py = com.chaquo.python.Python.getInstance()
            val brain = py.getModule("brain")
            // H1: effective timeout (PyTimeout); the old coroutine timeout never fired around a blocking callAttr.
            val result = PyTimeout.callWithTimeout("bridge.ml_score", PY_SCORE_TIMEOUT_MS) {
                brain.callAttr("ml_score_bridge", cand.toString()).toString()
            } ?: return null
            JSONObject(result)
        } catch (e: Exception) {
            null
        }
    }

    private fun finiteDouble(obj: JSONObject, key: String, fallback: Double): Double {
        if (!obj.has(key) || obj.isNull(key)) return fallback
        val value = obj.optDouble(key, fallback)
        return if (value.isFinite()) value else fallback
    }

    private fun todayIsoDate(): String =
        SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }.format(Date())

    private fun nowUtcIso(): String =
        SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }.format(Date())
}
