package com.marketradar.app

import android.util.Log
import com.marketradar.app.util.LogBuffer
import okhttp3.OkHttpClient
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.LinkedHashMap
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.TimeUnit

object SupabaseClient {
    private const val TAG = "SupabaseClient"
    private const val URL = BuildConfig.SUPABASE_URL
    private const val ANON_KEY = BuildConfig.SUPABASE_ANON_KEY
    // Supabase REST caps page payloads at 1000 rows in this project, so using
    // a larger requested limit causes offset-based pagination gaps.
    private const val CHAIN_PAGE_SIZE = 1000
    private const val EVALUATION_SNAPSHOT_PAGE_SIZE = 1
    private const val EVALUATION_CHAIN_EXACT_MAX_PAGES = 200
    private const val EVALUATION_CHAIN_RECENT_FALLBACK_MAX_PAGES = 30
    private const val PC2_CALIBRATION_POPULATION_SCOPE = "generated_plus_rejected_candidate_population"
    private const val PC2_CALIBRATION_POPULATION_VERSION = "pc2_generated_rejected_union_v1"
    private const val PC2_SUPPLY_POPULATION_SCOPE = "uncapped_generated_plus_rejected_live_memory"
    private const val PC2_SUPPLY_POPULATION_VERSION = "pc2_uncapped_generated_rejected_union_v1"

    private val client = OkHttpClient.Builder()
        .addInterceptor(LegacyCloudWriteAuth(URL, ANON_KEY))
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS)
        .build()

    private data class PostResult(
        val success: Boolean,
        val table: String? = null,
        val code: Int? = null,
        val message: String? = null,
        val errorBody: String? = null,
        val exceptionMessage: String? = null
    )

    private data class ArrayPostResult(
        val success: Boolean,
        val table: String,
        val code: Int? = null,
        val message: String? = null,
        val errorBody: String? = null,
        val exceptionMessage: String? = null,
        val failedChunkIndex: Int? = null,
        val failedChunkRows: Int = 0,
        val totalChunks: Int = 0
    )

    private fun getBaseRequest(path: String, bearerOverride: String? = null): Request.Builder {
        // apikey stays the publishable anon key. Authorization uses a stored
        // user JWT only when the G1 session flag is on; otherwise anon.
        // bearerOverride: an explicit account token for callers (the BNF Paper authority) that sign in through CloudSession, not the legacy
        // flag. A service-role/secret credential is refused here exactly as it is everywhere else; null = the unchanged legacy resolution.
        require(bearerOverride == null || !AuthAccess.isDisallowedClientSecret(bearerOverride)) { "BEARER_REFUSED" }
        val bearer = bearerOverride ?: AuthAccess.resolveBearerToken(ANON_KEY)
        return Request.Builder()
            .url("$URL/rest/v1/$path")
            .tag(LegacyCloudWriteAuth.Scope::class.java, if (bearerOverride == null) LegacyCloudWriteAuth.Scope() else null)
            .addHeader("apikey", ANON_KEY)
            .addHeader("Authorization", "Bearer $bearer")
            .addHeader("Content-Type", "application/json")
    }

    /** Embedded PWA writes use native credentials without exposing a token to JavaScript. */
    fun legacyCloudWrite(raw: String): String = try {
        val input = JSONObject(raw)
        val path = input.getString("path")
        val method = input.getString("method").uppercase(Locale.ROOT)
        require(path.substringBefore('?') in setOf("app_config", "trades_v2", "ml_decisions") &&
            !path.contains('#') && !path.contains('\\') && method in setOf("POST", "PATCH", "DELETE")) { "LEGACY_WRITE_REQUEST_INVALID" }
        val builder = getBaseRequest(path)
        val prefer = input.optString("prefer", "")
        require(!prefer.contains('\r') && !prefer.contains('\n')) { "LEGACY_WRITE_HEADERS_INVALID" }
        if (prefer.isNotBlank()) builder.header("Prefer", prefer)
        val accept = input.optString("accept", "application/json")
        require(!accept.contains('\r') && !accept.contains('\n')) { "LEGACY_WRITE_HEADERS_INVALID" }
        builder.header("Accept", accept)
        val body = input.optString("body", "")
        val request = builder.method(method, if (method == "DELETE" && body.isEmpty()) null else
            body.toRequestBody("application/json".toMediaTypeOrNull())).build()
        client.newCall(request).execute().use { response ->
            JSONObject().put("status", response.code).put("body", response.body?.string() ?: "")
                .put("contentRange", response.header("Content-Range") ?: "").toString()
        }
    } catch (_: Exception) {
        JSONObject().put("status", 503).put("body", "{\"message\":\"CLOUD_WRITE_PENDING_SIGN_IN_OR_NETWORK\"}").toString()
    }

    private val shadowTeacherKeys = listOf(
        "managed_pnl",
        "managed_gross_pnl",
        "friction_cost",
        "exit_reason",
        "exit_step",
        "exit_ts",
        "r_multiple",
        "captured_pct",
        "peak_pnl",
        "trough_pnl",
        "max_capture_pct",
        "near_target_pct",
        "target_gap_pnl",
        "time_to_peak_step",
        "target_was_reached",
        "is_success",
        "risk_at_entry",
        "regime_bucket",
        "label_version",
        "teacher_config_version",
        "tp_threshold",
        "sl_threshold",
        "break_even_win_rate_pct",
        "price_integrity",
        "h2_price_integrity_reason",
        "h2_later_value_points",
        "h2_entry_basis_points",
        "h2_bound_width_points",
        "h2_formula"
    )

    private val rejectedOutcomeColumns = listOf(
        "id", "snapshot_id", "session_date", "poll_ts", "candidate_id", "lane", "index_key",
        "trade_mode", "strategy_type", "role", "sim_pnl_h2", "outcome_h2", "canonical_won",
        "managed_pnl", "managed_gross_pnl", "friction_cost", "exit_reason", "exit_step",
        "exit_ts", "path_points_count", "r_multiple", "captured_pct", "is_success",
        "peak_pnl", "trough_pnl", "max_capture_pct", "near_target_pct", "target_gap_pnl",
        "time_to_peak_step", "target_was_reached", "risk_at_entry", "regime_bucket", "label_version", "teacher_config_version",
        "tp_threshold", "sl_threshold", "break_even_win_rate_pct", "price_integrity",
        "h2_price_integrity_reason", "premium_edge", "credit_width_ratio", "sigma_otm",
        "iv_richness", "width", "prob_profit", "rejection_stage", "rejection_reason",
        "gate_name", "gate_field", "observed_value",
        "threshold_value", "margin", "margin_pct", "rejected_rank_in_snapshot",
        "rejected_eval_rank", "rejected_eval_cap", "rejected_eval_source",
        "stage_sample_fraction", "stage_total_rejected", "stage_normalizable",
        "stage_skipped_not_evaluable", "rejected_eval_selection", "source_record_type",
        "outcome_json", "app_version", "created_at"
    )
    private val rejectedOutcomeColumnSet = rejectedOutcomeColumns.toSet()
    private val rejectedOutcomeLegacyColumns = rejectedOutcomeColumns.filterNot {
        it == "iv_richness" || it == "width" || it == "prob_profit"
    }
    private val outcomeBaseColumns = listOf(
        "snapshot_id",
        "session_date",
        "candidate_id",
        "lane",
        "index_key",
        "trade_mode",
        "strategy_type",
        "role",
        "sim_pnl_h2",
        "outcome_h2",
        "canonical_won"
    )
    // contract_identity is local-only until schema capability proves the column exists.
    // Draft SQL lives in docs/design/ (NOT active supabase/migrations). Prod untouched.
    private val outcomeFullColumnsWithoutIdentity = outcomeBaseColumns + shadowTeacherKeys + listOf("created_at")
    private val outcomeFullColumnsWithIdentity = outcomeBaseColumns + shadowTeacherKeys + listOf("contract_identity", "created_at")
    // Per-table capability; default false under publishing pause. Never invent remote persistence.
    @Volatile private var evalContractIdentityCapable: Boolean? = false
    @Volatile private var recommendationContractIdentityCapable: Boolean? = false
    @Volatile private var remoteContractIdentityCapable: Boolean? = false // aggregate OR — fail-closed
    @Volatile private var remoteContractIdentityPersisted: Boolean = false // true only after confirmed write
    @Volatile private var remoteContractIdentityReadbackVerified: Boolean = false

    data class PersistenceTruth(
        val payloadIncluded: Boolean = false,
        val writeSucceeded: Boolean = false,
        val readbackVerified: Boolean = false
    )

    private fun fetchSync(request: Request): String? {
        return try {
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    val errorBody = response.body?.string() ?: ""
                    Log.e(TAG, "Request failed: ${response.code} ${response.message} | URL: ${request.url} | Body: $errorBody")
                    null
                } else {
                    response.body?.string()
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Exception: ${e.message}")
            null
        }
    }

    /**
     * Schema capability per table. Default false under publishing pause.
     * Fail closed — missing/unknown ⇒ do not send the column on remote writers.
     * No production probe is authorized in this pass; forceRefresh remains local-test only.
     */
    fun remoteContractIdentityCapabilityForTable(table: String, forceRefresh: Boolean = false): Boolean {
        val key = table.trim().lowercase()
        val cached = when {
            key.contains("recommendation") -> recommendationContractIdentityCapable
            else -> evalContractIdentityCapable
        }
        if (!forceRefresh) return cached == true
        // Local/test probe only — never authorized against production from this gate.
        val capable = try {
            val request = getBaseRequest(
                "$table?select=contract_identity&limit=0"
            ).get().build()
            val result = fetchSyncTyped(request)
            result.status == "success"
        } catch (_: Exception) {
            false
        }
        if (key.contains("recommendation")) {
            recommendationContractIdentityCapable = capable
        } else {
            evalContractIdentityCapable = capable
        }
        remoteContractIdentityCapable =
            (evalContractIdentityCapable == true) || (recommendationContractIdentityCapable == true)
        if (!capable) {
            // Do not clear the other table's capability; only clear aggregate persistence flags
            // when neither table is capable.
            if (evalContractIdentityCapable != true && recommendationContractIdentityCapable != true) {
                remoteContractIdentityPersisted = false
                remoteContractIdentityReadbackVerified = false
            }
        }
        return capable
    }

    fun remoteContractIdentityCapability(forceRefresh: Boolean = false): Boolean {
        // Aggregate: true only if evaluation table is capable (primary writer).
        // Prefer table-specific checks for writers.
        if (!forceRefresh) return evalContractIdentityCapable == true
        return remoteContractIdentityCapabilityForTable("ml_evaluation_outcomes", forceRefresh = true)
    }

    fun remoteContractIdentityPersistedFlag(): Boolean = remoteContractIdentityPersisted
    fun remoteContractIdentityReadbackVerifiedFlag(): Boolean = remoteContractIdentityReadbackVerified

    fun markContractIdentityWriteSucceeded(succeeded: Boolean) {
        // Never report persisted=true until remote response confirms the write.
        remoteContractIdentityPersisted = succeeded
        if (!succeeded) remoteContractIdentityReadbackVerified = false
    }

    fun markContractIdentityReadbackVerified(verified: Boolean) {
        remoteContractIdentityReadbackVerified = verified
    }

    /** Test seam: simulate missing/present column without hitting network. */
    internal fun setRemoteContractIdentityCapabilityForTest(capable: Boolean?) {
        evalContractIdentityCapable = capable
        recommendationContractIdentityCapable = capable
        remoteContractIdentityCapable = capable
        if (capable != true) {
            remoteContractIdentityPersisted = false
            remoteContractIdentityReadbackVerified = false
        }
    }

    internal fun setRemoteContractIdentityCapabilityPerTableForTest(
        evaluation: Boolean?,
        recommendation: Boolean?
    ) {
        evalContractIdentityCapable = evaluation
        recommendationContractIdentityCapable = recommendation
        remoteContractIdentityCapable = (evaluation == true) || (recommendation == true)
        if (evalContractIdentityCapable != true && recommendationContractIdentityCapable != true) {
            remoteContractIdentityPersisted = false
            remoteContractIdentityReadbackVerified = false
        }
    }

    fun shouldIncludeContractIdentity(table: String): Boolean =
        remoteContractIdentityCapabilityForTable(table)

    fun persistenceTruth(
        payloadIncluded: Boolean,
        writeSucceeded: Boolean,
        readbackVerified: Boolean
    ): PersistenceTruth = PersistenceTruth(payloadIncluded, writeSucceeded, readbackVerified)



    // ML schema can differ across environments. Try multiple table names safely.
    private fun fetchArrayFromTables(paths: List<String>): JSONArray {
        for (path in paths) {
            val request = getBaseRequest(path).get().build()
            val json = fetchSync(request) ?: continue
            try {
                return JSONArray(json)
            } catch (_: Exception) {
            }
        }
        return JSONArray()
    }

    private fun filterRowsByIstSessionDate(rows: JSONArray, date: String): JSONArray {
        val out = JSONArray()
        for (i in 0 until rows.length()) {
            val obj = rows.optJSONObject(i) ?: continue
            if (rowBelongsToIstSessionDate(obj, date)) out.put(obj)
        }
        return out
    }

    private fun rowBelongsToIstSessionDate(obj: JSONObject, date: String): Boolean {
        val istTsFormats = listOf(
            SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssZ", Locale.US),
            SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSSX", Locale.US),
            SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ssX", Locale.US)
        ).onEach { fmt -> fmt.timeZone = TimeZone.getTimeZone("Asia/Kolkata") }
        val istDateFmt = SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }

        val sessionDate = obj.optString("session_date", "").trim()
        if (sessionDate == date) return true

        val pollTs = obj.optString("poll_ts", "").trim()
        if (pollTs.startsWith(date)) return true
        if (pollTs.isNotBlank()) {
            for (fmt in istTsFormats) {
                try {
                    if (istDateFmt.format(fmt.parse(pollTs) ?: continue) == date) return true
                } catch (_: Exception) {
                }
            }
        }

        val legacyDate = obj.optString("date", "").trim()
        return legacyDate == date
    }

    private fun istSessionUtcWindow(date: String): UtcWindow? {
        return try {
            val sessionDate = LocalDate.parse(date, DateTimeFormatter.ISO_LOCAL_DATE)
            val istZone = ZoneId.of("Asia/Kolkata")
            UtcWindow(
                startIso = sessionDate.atStartOfDay(istZone).toInstant().toString(),
                endIso = sessionDate.plusDays(1).atStartOfDay(istZone).toInstant().toString()
            )
        } catch (_: Exception) {
            null
        }
    }

    private fun postToFirstWorkingTableDetailed(
        tableNames: List<String>,
        body: String,
        preferHeader: String = "resolution=merge-duplicates"
    ): PostResult {
        var lastResult = PostResult(success = false)
        for (table in tableNames) {
            val request = getBaseRequest(table)
                .header("Prefer", preferHeader)
                .post(body.toRequestBody("application/json".toMediaTypeOrNull()))
                .build()
            try {
                client.newCall(request).execute().use { response ->
                    if (response.isSuccessful) {
                        return PostResult(
                            success = true,
                            table = table,
                            code = response.code,
                            message = response.message
                        )
                    }
                    val err = response.body?.string() ?: ""
                    lastResult = PostResult(
                        success = false,
                        table = table,
                        code = response.code,
                        message = response.message,
                        errorBody = err
                    )
                    when (response.code) {
                        404 -> {
                            Log.e(TAG, "Post missing ($table): ${response.code} ${response.message} | $err")
                        }
                        400 -> {
                            Log.e(TAG, "Post rejected ($table): ${response.code} ${response.message} | $err")
                        }
                        else -> {
                            Log.e(TAG, "Post failed ($table): ${response.code} ${response.message} | $err")
                        }
                    }
                }
            } catch (e: Exception) {
                lastResult = PostResult(
                    success = false,
                    table = table,
                    exceptionMessage = e.message
                )
                Log.e(TAG, "Post exception ($table): ${e.message}")
            }
        }
        return lastResult
    }

    private fun postToFirstWorkingTable(
        tableNames: List<String>,
        body: String,
        preferHeader: String = "resolution=merge-duplicates"
    ): Boolean {
        return postToFirstWorkingTableDetailed(tableNames, body, preferHeader).success
    }

    data class EvaluationSaveResult(
        val success: Boolean,
        val producedCount: Int,
        val persistedCount: Int,
        val primaryPersistedCount: Int,
        val evaluationPersistedCount: Int,
        val message: String,
        val rejectedPersistedCount: Int = 0,
        val rejectedExpectedCount: Int = 0,
        val rejectedSaveMode: String = "not_attempted",
        val evaluationSaved: Boolean = false,
        val recommendationSaved: Boolean = false,
        val rejectedSaved: Boolean = false
    )

    data class C3PercentileWriteResult(
        val success: Boolean,
        val expectedRows: Int,
        val alreadyPresentRows: Int,
        val verifiedRows: Int,
        val message: String = ""
    )

    private data class OutcomePostResult(
        val success: Boolean,
        val expectedRows: Int,
        val mode: String
    )

    data class ChainFeedResult(
        val source: String,
        val rows: JSONArray
    )

    data class ChainStreamResult(
        val source: String,
        val rowCount: Int,
        val pageCount: Int,
        val capped: Boolean = false,
        val h2Required: Int = 0,
        val h2Present: Int = 0,
        val h2MissingPreview: String = ""
    )

    data class SnapshotStreamResult(
        val source: String,
        val count: Int,
        val pageCount: Int,
        val complete: Boolean,
        val completePath: String
    )

    private data class ChainSource(
        val path: String,
        val source: String,
        val filterDate: String?,
        val maxPages: Int,
        val reverseOutput: Boolean = false
    )

    data class EvaluationLegKey(
        val indexKey: String,
        val expiry: String,
        val strike: Double,
        val optionType: String
    )

    private data class UtcWindow(
        val startIso: String,
        val endIso: String
    )

    private fun postArrayToTableDetailed(
        table: String,
        body: JSONArray,
        preferHeader: String = "resolution=merge-duplicates",
        logFailures: Boolean = true
    ): ArrayPostResult {
        if (body.length() == 0) return ArrayPostResult(success = true, table = table)
        val request = getBaseRequest(table)
            .header("Prefer", preferHeader)
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return try {
            client.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    ArrayPostResult(success = true, table = table, code = response.code, message = response.message)
                } else {
                    val err = response.body?.string() ?: ""
                    if (logFailures) {
                        Log.e(TAG, "Post failed ($table): ${response.code} ${response.message} | $err")
                        LogBuffer.add('E', TAG, "POST_ARRAY_FAILED: table=$table status=${response.code} message=${response.message} body=${err.take(700)}")
                    }
                    ArrayPostResult(
                        success = false,
                        table = table,
                        code = response.code,
                        message = response.message,
                        errorBody = err
                    )
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Post exception ($table): ${e.message}")
            if (logFailures) {
                LogBuffer.add('E', TAG, "POST_ARRAY_EXCEPTION: table=$table error=${e.message}")
            }
            ArrayPostResult(success = false, table = table, exceptionMessage = e.message)
        }
    }

    private fun postArrayToTable(table: String, body: JSONArray): Boolean {
        return postArrayToTableDetailed(table, body).success
    }

    private fun splitJSONArray(body: JSONArray, chunkSize: Int): List<JSONArray> {
        if (body.length() == 0) return emptyList()
        val safeChunkSize = if (chunkSize > 0) chunkSize else 100
        val chunks = mutableListOf<JSONArray>()
        var index = 0
        while (index < body.length()) {
            val chunk = JSONArray()
            val end = minOf(body.length(), index + safeChunkSize)
            for (i in index until end) {
                body.optJSONObject(i)?.let(chunk::put)
            }
            if (chunk.length() > 0) chunks.add(chunk)
            index = end
        }
        return chunks
    }

    private fun postArrayToTableChunked(
        table: String,
        body: JSONArray,
        chunkSize: Int = 250
    ): Boolean {
        return postArrayToTableChunkedDetailed(table, body, chunkSize).success
    }

    private fun postArrayToTableChunkedDetailed(
        table: String,
        body: JSONArray,
        chunkSize: Int = 250
    ): ArrayPostResult {
        if (body.length() == 0) return ArrayPostResult(success = true, table = table)
        val chunks = splitJSONArray(body, chunkSize)
        if (chunks.isEmpty()) return ArrayPostResult(success = true, table = table)
        var chunkIndex = 0
        for (chunk in chunks) {
            chunkIndex += 1
            val result = postArrayToTableDetailed(table, chunk)
            if (!result.success) {
                Log.e(TAG, "Chunked post failed ($table) chunk=$chunkIndex/${chunks.size} rows=${chunk.length()}")
                LogBuffer.add(
                    'E',
                    TAG,
                    "CHUNKED_POST_FAILED: table=$table chunk=$chunkIndex/${chunks.size} rows=${chunk.length()} " +
                        "status=${result.code ?: "exception"} body=${result.errorBody?.take(700) ?: result.exceptionMessage.orEmpty()}"
                )
                return result.copy(
                    failedChunkIndex = chunkIndex,
                    failedChunkRows = chunk.length(),
                    totalChunks = chunks.size
                )
            }
        }
        return ArrayPostResult(success = true, table = table, totalChunks = chunks.size)
    }

    private fun countRows(table: String, filter: String? = null): Int {
        val queryParams = mutableListOf<String>()
        if (filter != null) queryParams.add(filter)
        queryParams.add("select=id")
        queryParams.add("limit=0")
        val url = "$table?${queryParams.joinToString("&")}"
        return try {
            val request = getBaseRequest(url)
                .addHeader("Prefer", "count=exact")
                .get()
                .build()
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) {
                    val errorBody = response.body?.string() ?: ""
                    Log.e(TAG, "Count request failed: ${response.code} ${response.message} | URL: ${request.url} | Body: $errorBody")
                    return@use 0
                }
                val contentRange = response.header("Content-Range")
                val exactCount = contentRange
                    ?.substringAfter("/", "")
                    ?.trim()
                    ?.takeIf { it != "*" }
                    ?.toIntOrNull()
                if (exactCount != null) {
                    return@use exactCount
                }
                Log.w(TAG, "Count request missing exact Content-Range for $table filter=$filter; falling back to body count")
                val json = response.body?.string() ?: "[]"
                JSONArray(json).length()
            }
        } catch (e: Exception) {
            Log.e(TAG, "Count rows failed for $table filter=$filter: ${e.message}")
            0
        }
    }

    private fun fetchArray(path: String): JSONArray? {
        val request = getBaseRequest(path).get().build()
        val json = fetchSync(request) ?: return null
        return try {
            JSONArray(json)
        } catch (oom: OutOfMemoryError) {
            Log.e(TAG, "FETCH_ARRAY_OOM: path=$path bytes=${json.length} error=${oom.message}")
            LogBuffer.add('E', TAG, "FETCH_ARRAY_OOM: path=${path.take(180)} bytes=${json.length}")
            System.gc()
            null
        } catch (_: Exception) {
            null
        } finally {
            System.gc()
        }
    }

    private fun fetchPagedArray(
        basePath: String,
        pageSize: Int = CHAIN_PAGE_SIZE,
        maxPages: Int = 30
    ): JSONArray {
        val out = JSONArray()
        var offset = 0
        repeat(maxPages) {
            val separator = if (basePath.contains("?")) "&" else "?"
            val page = fetchArray("$basePath${separator}limit=$pageSize&offset=$offset") ?: return out
            if (page.length() == 0) return out
            for (i in 0 until page.length()) {
                page.optJSONObject(i)?.let(out::put)
            }
            if (page.length() < pageSize) return out
            offset += page.length()
        }
        return out
    }

    private fun fetchPagedArrayFromTables(
        paths: List<String>,
        pageSize: Int,
        maxPages: Int
    ): JSONArray {
        for (path in paths) {
            val rows = fetchPagedArray(path, pageSize = pageSize, maxPages = maxPages)
            if (rows.length() > 0) return rows
        }
        return JSONArray()
    }

    internal fun normalizedChainRow(src: JSONObject): JSONObject? {
        val indexKey = src.optString("index_key")
            .ifBlank { src.optString("index") }
            .ifBlank { src.optString("symbol") }
            .trim()
        if (indexKey.isBlank()) return null

        val pollTs = src.optString("poll_ts")
            .ifBlank { src.optString("created_at") }
            .ifBlank { src.optString("timestamp") }
            .trim()
        if (pollTs.isBlank()) return null

        val expiry = src.optString("expiry")
            .ifBlank { src.optString("expiry_date") }
            .trim()

        val optionType = src.optString("option_type")
            .ifBlank { src.optString("type") }
            .ifBlank { src.optString("opt_type") }
            .trim()
        if (optionType.isBlank()) return null

        val strikeValue = when {
            src.has("strike") && !src.isNull("strike") -> src.opt("strike")
            src.has("strike_price") && !src.isNull("strike_price") -> src.opt("strike_price")
            else -> null
        } ?: return null

        val ltpValue = when {
            src.has("ltp") && !src.isNull("ltp") -> src.optDouble("ltp", Double.NaN)
            src.has("last_price") && !src.isNull("last_price") -> src.optDouble("last_price", Double.NaN)
            else -> Double.NaN
        }
        if (ltpValue.isNaN()) return null

        // Executable quotes must survive normalisation. The teacher/friction path
        // (brain.py _teacher_round_trip_cost) runs with require_executable_quotes=true
        // and allow_ltp_quote_fallback=false since v2.6.3, so a chain row that arrives
        // without bid/ask makes every close-side price unresolvable, which fails the
        // round-trip cost closed and drops the candidate with
        // `entry_round_trip_cost_unavailable` — i.e. zero evaluation outcomes for the
        // whole session (the 2026-08-31 blackout: 77 complete snapshots, 38,688
        // complete chain rows, 0 rows in ml_evaluation_outcomes). Missing values stay
        // JSON null (never 0.0): absence of a quote must remain absence, not a
        // fabricated executable price the friction path would silently price off.
        val bidValue = firstQuoteValue(src, "bid", "bid_price", "bestBid", "best_bid")
        val askValue = firstQuoteValue(src, "ask", "ask_price", "bestAsk", "best_ask")

        return JSONObject().apply {
            put("index_key", indexKey)
            put("strike", strikeValue)
            put("option_type", optionType)
            put("expiry", expiry)
            put("poll_ts", pollTs)
            put("ltp", ltpValue)
            if (bidValue != null) put("bid", bidValue) else put("bid", JSONObject.NULL)
            if (askValue != null) put("ask", askValue) else put("ask", JSONObject.NULL)
            if (src.has("session_date") && !src.isNull("session_date")) put("session_date", src.opt("session_date"))
        }
    }

    /**
     * Returns the first present, non-null, positive finite quote value among [names], or null.
     * Never substitutes LTP — a missing bid/ask must stay missing so the Python
     * friction path can fail closed instead of pricing off a display mid.
     */
    private fun firstQuoteValue(src: JSONObject, vararg names: String): Double? {
        for (name in names) {
            if (!src.has(name) || src.isNull(name)) continue
            val value = src.optDouble(name, Double.NaN)
            if (!value.isNaN() && !value.isInfinite() && value > 0.0) return value
        }
        return null
    }

    private fun buildEvaluationRows(body: JSONArray): JSONArray {
        val nowIso = java.time.Instant.now().toString()
        val rows = JSONArray()
        for (i in 0 until body.length()) {
            val src = body.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary")
                .trim()
                .lowercase(Locale.US)
                .ifBlank { "secondary" }
            // The production teacher table intentionally permits only these
            // roles. The below-cap research cohort uses the secondary role
            // for schema compatibility; its durable provenance lives in the
            // snapshot context and the teacher-research report.
            if (role != "primary" && role != "secondary") continue
            val row = JSONObject()
            row.put("snapshot_id", src.opt("snapshot_id"))
            row.put("session_date", src.opt("session_date"))
            row.put("candidate_id", src.opt("candidate_id"))
            row.put("lane", src.opt("lane"))
            row.put("index_key", src.opt("index_key"))
            row.put("trade_mode", src.opt("trade_mode"))
            row.put("strategy_type", src.opt("strategy_type"))
            row.put("role", role)
            row.put("sim_pnl_h2", src.opt("sim_pnl_h2"))
            if (!src.isNull("outcome_h2")) row.put("outcome_h2", src.opt("outcome_h2"))
            if (!src.isNull("canonical_won")) row.put("canonical_won", src.opt("canonical_won"))
            shadowTeacherKeys.forEach { key ->
                if (!src.isNull(key)) row.put(key, src.opt(key))
            }
            // Keep full identity locally on src; remote column only when capability proves it exists.
            val localIdentity = ContractIdentityPayload.extractForUpload(src)
            if (localIdentity != null) {
                src.put("contract_identity", localIdentity)
                src.put("remote_contract_identity_persisted", false)
            }
            val includeRemote = shouldIncludeContractIdentity("ml_evaluation_outcomes") && localIdentity != null
            if (includeRemote) {
                row.put("contract_identity", localIdentity)
                row.put("remote_contract_identity_payload_included", true)
                // write_succeeded / readback_verified remain false until confirmed post-write.
                row.put("remote_contract_identity_persisted", false)
                row.put("remote_contract_identity_write_succeeded", false)
                row.put("remote_contract_identity_readback_verified", false)
            } else {
                row.put("remote_contract_identity_payload_included", false)
                row.put("remote_contract_identity_persisted", false)
                row.put("remote_contract_identity_write_succeeded", false)
                row.put("remote_contract_identity_readback_verified", false)
            }
            sanitizeFailedIntegrityTeacherRow(row)
            row.put("created_at", nowIso)
            rows.put(row)
        }
        val cols = if (shouldIncludeContractIdentity("ml_evaluation_outcomes")) outcomeFullColumnsWithIdentity else outcomeFullColumnsWithoutIdentity
        return canonicalizeRows(rows, cols)
    }

    private fun hasValue(src: JSONObject, key: String): Boolean = src.has(key) && !src.isNull(key)

    private fun putIfPresent(row: JSONObject, src: JSONObject, key: String, dest: String = key) {
        if (hasValue(src, key)) row.put(dest, src.opt(key))
    }

    private fun putOptionalDouble(row: JSONObject, src: JSONObject, key: String, dest: String = key) {
        if (!hasValue(src, key)) return
        val value = src.optDouble(key, Double.NaN)
        if (java.lang.Double.isFinite(value)) row.put(dest, value)
    }

    private fun putOptionalInt(row: JSONObject, src: JSONObject, key: String, dest: String = key) {
        if (!hasValue(src, key)) return
        row.put(dest, src.optInt(key))
    }

    private fun optBooleanish(src: JSONObject, key: String): Boolean? {
        if (!hasValue(src, key)) return null
        return when (val raw = src.opt(key)) {
            is Boolean -> raw
            is Number -> raw.toInt() != 0
            is String -> when (raw.trim().lowercase(Locale.US)) {
                "true", "t", "yes", "y", "1", "win", "success" -> true
                "false", "f", "no", "n", "0", "loss", "fail" -> false
                else -> null
            }
            else -> null
        }
    }

    private fun putOptionalBoolean(row: JSONObject, src: JSONObject, key: String, dest: String = key) {
        optBooleanish(src, key)?.let { row.put(dest, it) }
    }

    private fun jsonKeys(obj: JSONObject): Set<String> {
        val keys = linkedSetOf<String>()
        val iterator = obj.keys()
        while (iterator.hasNext()) {
            keys.add(iterator.next())
        }
        return keys
    }

    private fun rejectedPayloadKeyDiff(rows: JSONArray): String {
        val keys = linkedSetOf<String>()
        var keysetMismatches = 0
        var firstMismatch = ""
        for (i in 0 until rows.length()) {
            rows.optJSONObject(i)?.let { row ->
                val rowKeys = jsonKeys(row)
                keys.addAll(rowKeys)
                if (rowKeys != rejectedOutcomeColumnSet) {
                    keysetMismatches += 1
                    if (firstMismatch.isBlank()) {
                        val missing = rejectedOutcomeColumns.filterNot(rowKeys::contains)
                        val extra = rowKeys.filterNot(rejectedOutcomeColumnSet::contains).sorted()
                        firstMismatch = " firstMismatchRow=$i missing=${missing.take(8)} missingCount=${missing.size} extra=$extra"
                    }
                }
            }
        }
        val unknown = keys.filterNot(rejectedOutcomeColumnSet::contains).sorted()
        val missingRequired = listOf("id", "snapshot_id", "session_date", "candidate_id", "role")
            .filterNot(keys::contains)
        return "keys=${keys.size}/${rejectedOutcomeColumns.size} unknown=$unknown missingRequired=$missingRequired keysetMismatches=$keysetMismatches$firstMismatch"
    }

    private fun canonicalizeRows(rows: JSONArray, columns: List<String>): JSONArray {
        val normalized = JSONArray()
        for (i in 0 until rows.length()) {
            val src = rows.optJSONObject(i) ?: continue
            val row = JSONObject()
            columns.forEach { key ->
                if (src.has(key) && !src.isNull(key)) {
                    row.put(key, src.opt(key))
                } else {
                    row.put(key, JSONObject.NULL)
                }
            }
            normalized.put(row)
        }
        return normalized
    }

    private fun copyRowsExcluding(
        rows: JSONArray,
        excludeKeys: Set<String> = emptySet(),
        skipRejectedResearch: Boolean = false
    ): JSONArray {
        val copied = JSONArray()
        for (i in 0 until rows.length()) {
            val src = rows.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary").trim().lowercase(Locale.US)
            if (skipRejectedResearch && role == "rejected") continue
            val row = JSONObject()
            val keys = src.keys()
            while (keys.hasNext()) {
                val key = keys.next()
                if (!excludeKeys.contains(key)) row.put(key, src.opt(key))
            }
            copied.put(row)
        }
        return copied
    }

    private fun canonicalizeRejectedOutcomeRows(rows: JSONArray): JSONArray =
        canonicalizeRows(rows, rejectedOutcomeColumns)

    private fun isMissingRejectedContextColumnError(result: ArrayPostResult): Boolean {
        if (result.code != 400) return false
        val body = result.errorBody.orEmpty()
        if (!body.contains("PGRST204")) return false
        return body.contains("iv_richness") ||
            body.contains("prob_profit") ||
            body.contains("\"width\"") ||
            body.contains("'width'")
    }

    private const val REJECTED_SNAPSHOT_UNKNOWN = "snapshot_unknown"

    /**
     * Prepare rejected rows for an `on_conflict=id` POST.
     *
     * Two distinct cases, deliberately handled differently:
     *
     *  - **Unkeyable rows** (no usable `snapshot_id`). `rejectedOutcomeId` collapses
     *    these onto the shared `snapshot_unknown` constant, so unrelated candidates
     *    share one id and overwrite each other. b460 kept "the last row per id",
     *    which silently discarded genuinely distinct evaluations — the same class of
     *    defect as the 8,296 null-`snapshot_id` rows found in
     *    `ml_recommendation_outcomes` for 2026-09-10. These rows have no canonical
     *    identity and are not uploaded at all; they are counted loudly instead.
     *
     *  - **True duplicates** (identical fully-keyed id, i.e. same session, snapshot,
     *    candidate and label version). These are the same logical row, usually a
     *    retry artifact, and collapsing them is exactly what the upsert would do.
     *    The pre-b460 `check()` aborted the whole upload on these, which was
     *    stricter than the data warrants and is why it was removed.
     */
    private fun prepareRejectedRowsForUpload(rows: JSONArray): JSONArray {
        val byId = linkedMapOf<String, JSONObject>()
        var unkeyable = 0
        var collapsed = 0
        for (i in 0 until rows.length()) {
            val row = rows.optJSONObject(i) ?: continue
            val snapshotId = row.optString("snapshot_id", "").trim()
            val id = row.optString("id", "").trim()
            if (id.isEmpty() || snapshotId.isEmpty() || snapshotId == REJECTED_SNAPSHOT_UNKNOWN) {
                unkeyable += 1
                continue
            }
            if (byId.put(id, row) != null) collapsed += 1
        }
        if (unkeyable > 0 || collapsed > 0) {
            val line = "REJECTED_RESEARCH_ROWS_FILTERED: input=${rows.length()} upload=${byId.size} " +
                "unkeyableDropped=$unkeyable duplicatesCollapsed=$collapsed"
            Log.w(TAG, line)
            LogBuffer.add('W', TAG, line)
        }
        if (unkeyable <= 0 && collapsed <= 0) return rows
        return JSONArray().also { out -> byId.values.forEach(out::put) }
    }

    private fun rejectedOutcomeId(sessionDate: String, src: JSONObject, rowIndex: Int): String {
        val snapshotId = src.optString("snapshot_id").ifBlank { REJECTED_SNAPSHOT_UNKNOWN }
        val candidateId = src.optString("candidate_id").ifBlank { "candidate_$rowIndex" }
        val labelVersion = src.optString("label_version").ifBlank { "teacher_v1" }
        return "$sessionDate:$snapshotId:$candidateId:$labelVersion"
            .replace(Regex("\\s+"), "_")
            .take(300)
    }

    private fun buildRejectedEvaluationRows(sessionDate: String, body: JSONArray): JSONArray {
        val nowIso = java.time.Instant.now().toString()
        val rows = JSONArray()
        for (i in 0 until body.length()) {
            val src = body.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary").trim().lowercase(Locale.US)
            if (role != "rejected") continue
            val row = JSONObject()
            row.put("id", rejectedOutcomeId(sessionDate, src, i))
            row.put("snapshot_id", src.optString("snapshot_id").ifBlank { REJECTED_SNAPSHOT_UNKNOWN })
            row.put("session_date", sessionDate)
            row.put("candidate_id", src.optString("candidate_id").ifBlank { "candidate_$i" })
            row.put("role", "rejected")

            listOf(
                "poll_ts",
                "lane",
                "index_key",
                "trade_mode",
                "strategy_type",
                "exit_reason",
                "exit_ts",
                "regime_bucket",
                "label_version",
                "teacher_config_version",
                "price_integrity",
                "h2_price_integrity_reason",
                "rejection_stage",
                "rejection_reason",
                "gate_name",
                "gate_field",
                "rejected_eval_source",
                "source_record_type",
                "app_version"
            ).forEach { key -> putIfPresent(row, src, key) }

            listOf(
                "sim_pnl_h2",
                "managed_pnl",
                "managed_gross_pnl",
                "friction_cost",
                "r_multiple",
                "captured_pct",
                "peak_pnl",
                "trough_pnl",
                "max_capture_pct",
                "near_target_pct",
                "target_gap_pnl",
                "risk_at_entry",
                "tp_threshold",
                "sl_threshold",
                "break_even_win_rate_pct",
                "premium_edge",
                "credit_width_ratio",
                "sigma_otm",
                "iv_richness",
                "width",
                "prob_profit",
                "observed_value",
                "threshold_value",
                "margin",
                "margin_pct",
                "stage_sample_fraction"
            ).forEach { key -> putOptionalDouble(row, src, key) }
            putOptionalDouble(row, src, "ivRichness", "iv_richness")
            putOptionalDouble(row, src, "probProfit", "prob_profit")
            putOptionalDouble(row, src, "width", "width")

            listOf(
                "exit_step",
                "path_points_count",
                "time_to_peak_step",
                "rejected_rank_in_snapshot",
                "rejected_eval_rank",
                "rejected_eval_cap",
                "stage_total_rejected",
                "stage_normalizable",
                "stage_skipped_not_evaluable"
            ).forEach { key -> putOptionalInt(row, src, key) }

            listOf("outcome_h2", "canonical_won", "is_success", "target_was_reached").forEach { key ->
                putOptionalBoolean(row, src, key)
            }

            val selection = src.optJSONObject("rejected_eval_selection")
            if (selection != null) row.put("rejected_eval_selection", selection)
            row.put("outcome_json", src)
            row.put("created_at", nowIso)
            rows.put(row)
        }
        return canonicalizeRejectedOutcomeRows(rows)
    }

    private fun buildRecommendationRows(sessionDate: String, body: JSONArray): JSONArray {
        val nowIso = java.time.Instant.now().toString()
        val rows = JSONArray()
        for (i in 0 until body.length()) {
            val src = body.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary").ifBlank { "secondary" }.lowercase(Locale.US)
            if (role == "rejected") continue
            val row = JSONObject()
            row.put("snapshot_id", src.opt("snapshot_id"))
            row.put("session_date", sessionDate)
            row.put("candidate_id", src.opt("candidate_id"))
            row.put("role", role)
            row.put("lane", src.opt("lane"))
            row.put("index_key", src.opt("index_key"))
            row.put("trade_mode", src.opt("trade_mode"))
            row.put("strategy_type", src.opt("strategy_type"))
            row.put("sim_pnl_h2", src.opt("sim_pnl_h2"))
            if (!src.isNull("outcome_h2")) row.put("outcome_h2", src.opt("outcome_h2"))
            if (!src.isNull("canonical_won")) row.put("canonical_won", src.opt("canonical_won"))
            shadowTeacherKeys.forEach { key ->
                if (!src.isNull(key)) row.put(key, src.opt(key))
            }
            val localIdentity = ContractIdentityPayload.extractForUpload(src)
            if (localIdentity != null) {
                src.put("contract_identity", localIdentity)
                src.put("remote_contract_identity_persisted", false)
            }
            val includeRemote = shouldIncludeContractIdentity("ml_recommendation_outcomes") && localIdentity != null
            if (includeRemote) {
                row.put("contract_identity", localIdentity)
                row.put("remote_contract_identity_payload_included", true)
                row.put("remote_contract_identity_persisted", false)
                row.put("remote_contract_identity_write_succeeded", false)
                row.put("remote_contract_identity_readback_verified", false)
            } else {
                row.put("remote_contract_identity_payload_included", false)
                row.put("remote_contract_identity_persisted", false)
            }
            sanitizeFailedIntegrityTeacherRow(row)
            row.put("created_at", nowIso)
            rows.put(row)
        }
        return canonicalizeRows(
            rows,
            if (shouldIncludeContractIdentity("ml_recommendation_outcomes")) outcomeFullColumnsWithIdentity
            else outcomeFullColumnsWithoutIdentity
        )
    }

    private fun sanitizeFailedIntegrityTeacherRow(row: JSONObject) {
        if (!row.optString("price_integrity").equals("FAIL", ignoreCase = true)) return
        listOf(
            "managed_pnl",
            "managed_gross_pnl",
            "friction_cost",
            "r_multiple",
            "captured_pct",
            "peak_pnl",
            "trough_pnl",
            "max_capture_pct",
            "near_target_pct",
            "target_gap_pnl",
            "time_to_peak_step",
            "target_was_reached",
            "is_success"
        ).forEach(row::remove)
    }

    /**
     * Reads app_config where key = morning_baseline
     */
    fun getBaseline(): JSONObject? {
        val request = getBaseRequest("app_config?key=eq.morning_baseline&select=value")
            .get()
            .build()
        val json = fetchSync(request) ?: return null
        return try {
            val array = JSONArray(json)
            if (array.length() > 0) array.getJSONObject(0).optJSONObject("value") else null
        } catch (e: Exception) {
            Log.e(TAG, "Error parsing baseline: ${e.message}")
            null
        }
    }

    /** One app_config value serialized as a JSON string (objects/arrays), or null when absent/unreachable. */
    fun getAppConfigString(key: String): String? {
        if (!key.matches(Regex("^[A-Za-z0-9_\\-]{1,80}$"))) return null
        val request = getBaseRequest("app_config?key=eq.$key&select=value").get().build()
        val json = fetchSync(request) ?: return null
        return try {
            // BnfAppConfigCodec returns a string value byte-for-byte (sealed bundles must not be re-serialised).
            BnfAppConfigCodec.extractValue(json)
        } catch (e: Exception) { Log.e(TAG, "Error parsing app_config $key: ${e.message}"); null }
    }

    /**
     * Reads trades_v2 where status = OPEN
     */
    fun getOpenTrades(): JSONArray = getOpenTradesOrNull() ?: JSONArray()

    /** Typed variant: null = UNKNOWN (the request failed or the body did not parse); an empty array = the server said there are none. */
    fun getOpenTradesOrNull(): JSONArray? {
        val request = getBaseRequest("trades_v2?status=eq.OPEN&select=*&order=created_at.desc")
            .get()
            .build()
        val json = fetchSync(request) ?: return null
        return try {
            JSONArray(json)
        } catch (e: Exception) {
            Log.e(TAG, "Error parsing open trades: ${e.message}")
            null
        }
    }

    /** Full recovery history: deterministic keyset pages, never a silent latest-200 truncation.
     * A failed page returns unknown, preserving the existing local closed-trade ledger.
     */
    fun getClosedTradesOrNull(): JSONArray? {
        val all = JSONArray()
        var after: String? = null
        return try {
            while (true) {
                val suffix = after?.let { "&id=gt." + java.net.URLEncoder.encode(it, "UTF-8") } ?: ""
                val request = getBaseRequest("trades_v2?status=eq.CLOSED&select=*&order=id.asc&limit=500" + suffix).get().build()
                val page = JSONArray(fetchSync(request) ?: return null)
                if (page.length() == 0) break
                val next = page.getJSONObject(page.length() - 1).getString("id")
                require(next != after) { "CLOSED_TRADE_CURSOR_STALLED" }
                for (i in 0 until page.length()) all.put(page.getJSONObject(i))
                after = next
            }
            val ordered = (0 until all.length()).map { all.getJSONObject(it) }
                .sortedByDescending { it.optString("exit_date", "") }
            JSONArray(ordered)
        } catch (e: Exception) {
            Log.e(TAG, "Full closed-trade read unavailable: ${e.javaClass.simpleName}")
            null
        }
    }

    /**
     * Reads app_config where key = poll_history_YYYY-MM-DD
     */
    fun getPollHistory(date: String): JSONArray {
        val request = getBaseRequest("app_config?key=eq.poll_history_$date&select=value")
            .get()
            .build()
        val json = fetchSync(request) ?: return JSONArray()
        return try {
            val array = JSONArray(json)
            if (array.length() > 0) array.getJSONObject(0).optJSONArray("value") ?: JSONArray() else JSONArray()
        } catch (e: Exception) {
            Log.e(TAG, "Error parsing poll history: ${e.message}")
            JSONArray()
        }
    }

    /**
     * Daily VIX closes for the brain's relative VIX regime, oldest first.
     *
     * Reads the prior-session poll histories (`app_config` keys
     * `poll_history_<date>`, from [VixDailyHistory.fetchFloorDate] up to but
     * excluding [today]) a few rows at a time and keeps only each session's
     * close, so the ~85 KB-per-day raw polls are never all held in memory.
     * Returns null if any page fails, so the caller keeps its previous history
     * instead of replacing it with a partial one; an empty array is a genuine
     * "no rows".
     */
    fun getVixDailyCloses(today: String, maxDays: Int = VixDailyHistory.DEFAULT_MAX_DAYS): JSONArray? {
        val floor = VixDailyHistory.fetchFloorDate(today) ?: return null
        if (maxDays <= 0) return null
        val prefix = VixDailyHistory.KEY_PREFIX
        val pageSize = VixDailyHistory.FETCH_PAGE_SIZE
        val closes = ArrayList<JSONObject>()
        for (page in 0 until VixDailyHistory.FETCH_MAX_PAGES) {
            val path = "app_config?select=key,value" +
                "&key=like.$prefix*" +
                "&key=gte.$prefix$floor" +
                "&key=lt.$prefix$today" +
                "&order=key.desc&limit=$pageSize&offset=${page * pageSize}"
            val json = fetchSync(getBaseRequest(path).get().build()) ?: return null
            val rows = try {
                JSONArray(json)
            } catch (e: Exception) {
                Log.e(TAG, "Error parsing VIX daily close page=$page: ${e.message}")
                return null
            }
            closes.addAll(VixDailyHistory.closesFromAppConfigRows(rows, today))
            if (rows.length() < pageSize) break
        }
        return VixDailyHistory.assemble(closes, today, maxDays)
    }

    /**
     * Reads premium_history, order by date desc, limit 60
     */
    fun getPremiumHistory(): JSONArray {
        val request = getBaseRequest("premium_history?select=*&order=date.desc&limit=60")
            .get()
            .build()
        val json = fetchSync(request) ?: return JSONArray()
        return try {
            JSONArray(json)
        } catch (e: Exception) {
            Log.e(TAG, "Error parsing premium history: ${e.message}")
            JSONArray()
        }
    }

    /**
     * Reads daily-grain context percentile history and collapses it to one
     * enriched row per session date using the latest recorded value for each
     * variable on that day. This preserves the existing ctx premiumHistory
     * contract while making the persisted percentile-era variables available
     * to the live brain.
     *
     * Daily rows have poll_ts = NULL. Legacy poll-level backfills share the
     * same history_source label, so the reader must pin grain structurally.
     */
    fun getContextPercentileDailyHistory(maxDays: Int = 60): JSONArray {
        fun isVerifiedDailyCalibrationRow(row: JSONObject): Boolean {
            if (row.optString("source_quality", "").trim() != "DAILY_CALIBRATION_UNION_VERIFIED") return false
            val extra = row.optJSONObject("extra_json") ?: return false
            return extra.optString("candidate_population_scope", "").trim() == PC2_CALIBRATION_POPULATION_SCOPE &&
                extra.optString("calibration_population_version", "").trim() == PC2_CALIBRATION_POPULATION_VERSION
        }

        fun sourceRank(row: JSONObject): Int {
            return when (row.optString("history_source", "").trim().lowercase(Locale.US)) {
                "live" -> 2
                "backfill" -> 1
                else -> 0
            }
        }

        fun betterContextPercentileRow(candidate: JSONObject, existing: JSONObject?): Boolean {
            if (existing == null) return true
            val candidateRank = sourceRank(candidate)
            val existingRank = sourceRank(existing)
            if (candidateRank != existingRank) return candidateRank > existingRank
            val candidateWindow = candidate.optString("history_window_end", "")
            val existingWindow = existing.optString("history_window_end", "")
            return candidateWindow > existingWindow
        }

        val pageSize = 1000
        val maxPages = 8
        val allRows = JSONArray()
        for (page in 0 until maxPages) {
            val offset = page * pageSize
            val path =
                "ml_context_percentile_history" +
                    "?select=session_date,poll_ts,variable_name,value,history_window_end,history_source,pre_t_clean,source_table,source_quality,support_count,support_count_30,support_count_60,extra_json" +
                    "&poll_ts=is.null" +
                    "&source_quality=eq.DAILY_CALIBRATION_UNION_VERIFIED" +
                    "&order=session_date.desc,history_window_end.desc,variable_name.asc" +
                    "&limit=$pageSize&offset=$offset"
            val request = getBaseRequest(path).get().build()
            val json = fetchSync(request) ?: break
            val pageRows = try {
                JSONArray(json)
            } catch (e: Exception) {
                Log.e(TAG, "Error parsing context percentile history page=$page: ${e.message}")
                break
            }
            if (pageRows.length() == 0) break
            for (i in 0 until pageRows.length()) {
                allRows.put(pageRows.optJSONObject(i) ?: continue)
            }
            if (pageRows.length() < pageSize) break
        }
        if (allRows.length() == 0) return JSONArray()

        val dayOrder = LinkedHashSet<String>()
        val selectedByDayVariable = LinkedHashMap<String, JSONObject>()
        for (i in 0 until allRows.length()) {
            val row = allRows.optJSONObject(i) ?: continue
            if (!isVerifiedDailyCalibrationRow(row)) continue
            val sessionDate = row.optString("session_date", "").trim()
            val variableName = row.optString("variable_name", "").trim()
            if (sessionDate.isEmpty() || variableName.isEmpty()) continue
            if (!dayOrder.contains(sessionDate) && dayOrder.size >= maxDays) {
                continue
            }
            dayOrder.add(sessionDate)
            val key = "$sessionDate|$variableName"
            val existing = selectedByDayVariable[key]
            if (betterContextPercentileRow(row, existing)) {
                selectedByDayVariable[key] = row
            }
        }

        val dayRows = LinkedHashMap<String, JSONObject>()
        for ((_, row) in selectedByDayVariable) {
            val sessionDate = row.optString("session_date", "").trim()
            val variableName = row.optString("variable_name", "").trim()
            val dayObj = dayRows.getOrPut(sessionDate) {
                JSONObject().put("date", sessionDate).put("session_date", sessionDate)
            }
            if (!dayObj.has("pre_t_clean") && row.has("pre_t_clean")) {
                dayObj.put("pre_t_clean", row.optBoolean("pre_t_clean", false))
            }
            if (!dayObj.has("history_window_end")) {
                val historyWindowEnd = row.optString("history_window_end", "").trim()
                if (historyWindowEnd.isNotEmpty()) {
                    dayObj.put("history_window_end", historyWindowEnd)
                }
            }
            val extra = row.optJSONObject("extra_json")
            if (extra != null) {
                val populationScope = extra.optString("candidate_population_scope", "").trim()
                val calibrationVersion = extra.optString("calibration_population_version", "").trim()
                if (populationScope.isNotEmpty()) {
                    dayObj.put("pct_${variableName}_population_scope", populationScope)
                }
                if (calibrationVersion.isNotEmpty()) {
                    dayObj.put("pct_${variableName}_population_version", calibrationVersion)
                    dayObj.put("calibration_population_version", calibrationVersion)
                }
            }
            val quality = extra?.optJSONObject("market_context_quality")
            if (quality?.optInt("market_context_version", 0) == 2 &&
                variableName in setOf("realized_day_range", "realized_vs_implied_range_ratio", "overnight_gap")) {
                dayObj.put("market_context_version", 2)
                for (key in listOf("bnfDayRangeStatus", "bnfPreviousCloseStatus")) {
                    if (quality.has(key)) dayObj.put(key, quality.opt(key))
                }
            }
            val percentileKey = "pct_$variableName"
            if (!dayObj.has(percentileKey) && row.has("value") && !row.isNull("value")) {
                dayObj.put(percentileKey, row.optDouble("value"))
                dayObj.put("${percentileKey}_history_source", row.optString("history_source", ""))
                dayObj.put("${percentileKey}_support_count", row.optInt("support_count", 0))
            }
        }

        val out = JSONArray()
        for ((_, value) in dayRows) {
            out.put(value)
            if (out.length() >= maxDays) break
        }
        return out
    }

    /**
     * Reads prior-session C3 candidate-supply slices for shadow analysis.
     * These poll-level rows are intentionally separate from premiumHistory so
     * they cannot silently influence the active percentile gates.
     */
    fun getPc2SupplyQualityHistory(targetDate: String, maxRows: Int = 2400): JSONArray {
        if (targetDate.isBlank() || maxRows <= 0) return JSONArray()
        val pageSize = 1000
        val maxPages = (maxRows + pageSize - 1) / pageSize
        val out = JSONArray()
        for (page in 0 until maxPages) {
            val offset = page * pageSize
            val limit = minOf(pageSize, maxRows - offset)
            if (limit <= 0) break
            val path = "ml_context_percentile_history" +
                "?select=session_date,poll_ts,index_key,lane,trade_mode,variable_name,value,support_count,history_window_end,history_source,extra_json" +
                "&poll_ts=not.is.null&session_date=lt.$targetDate&index_key=neq.MARKET" +
                "&history_source=in.(backfill,live)" +
                "&order=poll_ts.desc,variable_name.asc&limit=$limit&offset=$offset"
            val raw = fetchSync(getBaseRequest(path).get().build()) ?: break
            val rows = try { JSONArray(raw) } catch (e: Exception) {
                Log.e(TAG, "Error parsing PC2 supply history page=$page: ${e.message}")
                break
            }
            if (rows.length() == 0) break
            for (i in 0 until rows.length()) {
                out.put(rows.optJSONObject(i) ?: continue)
            }
            if (rows.length() < limit) break
        }
        return out
    }

    /**
     * C3 uses only completed sessions before targetDate.  A bounded recent
     * poll window is sufficient for the 30/60 sample windows and prevents a
     * post-close job from loading the entire history table on a phone.
     */
    fun fetchC3PercentileHistorySeed(targetDate: String, maxPages: Int = 8): JSONObject {
        fun isVerifiedC3SeedRow(row: JSONObject): Boolean {
            val extra = row.optJSONObject("extra_json") ?: return false
            val indexKey = row.optString("index_key", "MARKET").trim().uppercase(Locale.US)
            val expectedScope = if (indexKey == "MARKET") {
                PC2_CALIBRATION_POPULATION_SCOPE
            } else {
                PC2_SUPPLY_POPULATION_SCOPE
            }
            val expectedVersion = if (indexKey == "MARKET") {
                PC2_CALIBRATION_POPULATION_VERSION
            } else {
                PC2_SUPPLY_POPULATION_VERSION
            }
            return extra.optString("candidate_population_scope", "").trim() == expectedScope &&
                extra.optString("calibration_population_version", "").trim() == expectedVersion
        }

        val valuesByVariable = LinkedHashMap<String, MutableList<Double>>()
        val dailyValuesByVariable = LinkedHashMap<String, MutableList<Double>>()
        val dailySeen = linkedSetOf<String>()
        val pageSize = 1000
        for (page in 0 until maxPages) {
            val offset = page * pageSize
            val path = "ml_context_percentile_history" +
                "?select=variable_name,value,poll_ts,index_key,lane,trade_mode,source_quality,extra_json" +
                "&poll_ts=not.is.null&session_date=lt.$targetDate" +
                "&history_source=in.(backfill,live)" +
                "&source_quality=eq.PRE_T_CLEAN" +
                "&order=poll_ts.desc,variable_name.asc&limit=$pageSize&offset=$offset"
            val raw = fetchSync(getBaseRequest(path).get().build()) ?: break
            val pageRows = try { JSONArray(raw) } catch (_: Exception) { break }
            if (pageRows.length() == 0) break
            for (i in 0 until pageRows.length()) {
                val row = pageRows.optJSONObject(i) ?: continue
                if (!isVerifiedC3SeedRow(row)) continue
                val name = row.optString("variable_name", "").trim()
                if (name.isEmpty() || row.isNull("value")) continue
                val indexKey = row.optString("index_key", "MARKET").trim().uppercase(Locale.US)
                val historyKey = if (indexKey == "MARKET") {
                    name
                } else {
                    val direction = row.optString("lane", "UNKNOWN").trim().uppercase(Locale.US)
                    val tradeMode = row.optString("trade_mode", "UNKNOWN").trim().lowercase(Locale.US)
                    "$name|$indexKey|$direction|$tradeMode"
                }
                val value = row.optDouble("value", Double.NaN)
                if (value.isNaN() || value.isInfinite()) continue
                val values = valuesByVariable.getOrPut(historyKey) { mutableListOf() }
                if (values.size < 60) values.add(value)
            }
            if (pageRows.length() < pageSize) break
        }
        for (page in 0 until maxPages) {
            val offset = page * pageSize
            val path = "ml_context_percentile_history" +
                "?select=session_date,variable_name,value,history_source,index_key,source_quality,extra_json" +
                "&poll_ts=is.null&session_date=lt.$targetDate" +
                "&history_source=in.(backfill,live)" +
                "&source_quality=eq.DAILY_CALIBRATION_UNION_VERIFIED" +
                "&order=session_date.desc,history_source.desc,variable_name.asc&limit=$pageSize&offset=$offset"
            val raw = fetchSync(getBaseRequest(path).get().build()) ?: break
            val pageRows = try { JSONArray(raw) } catch (_: Exception) { break }
            if (pageRows.length() == 0) break
            for (i in 0 until pageRows.length()) {
                val row = pageRows.optJSONObject(i) ?: continue
                if (!isVerifiedC3SeedRow(row)) continue
                val day = row.optString("session_date", "").trim()
                val name = row.optString("variable_name", "").trim()
                val dedupeKey = "$day|$name"
                if (day.isEmpty() || name.isEmpty() || row.isNull("value") || !dailySeen.add(dedupeKey)) continue
                val value = row.optDouble("value", Double.NaN)
                if (value.isNaN() || value.isInfinite()) continue
                val values = dailyValuesByVariable.getOrPut(name) { mutableListOf() }
                if (values.size < 60) values.add(value)
            }
            if (pageRows.length() < pageSize) break
        }
        return JSONObject().apply {
            for ((name, newestFirst) in valuesByVariable) {
                val ordered = JSONArray()
                newestFirst.asReversed().forEach(ordered::put)
                put(name, ordered)
            }
            for ((name, newestFirst) in dailyValuesByVariable) {
                val ordered = JSONArray()
                newestFirst.asReversed().forEach(ordered::put)
                put("daily::$name", ordered)
            }
        }
    }

    /**
     * C3 R2 transport for [C3SnapshotPager]: distinguishes HTTP/transport
     * failure from a successful body. Logs carry only status code and exception
     * class (no response bodies, no URLs with data).
     */
    private fun fetchC3Page(path: String): C3PageFetch {
        return try {
            client.newCall(getBaseRequest(path).get().build()).execute().use { response ->
                if (!response.isSuccessful) {
                    C3PageFetch.Failed(httpCode = response.code, detail = "http_${response.code}")
                } else {
                    val body = response.body?.string()
                    if (body == null) C3PageFetch.Failed(httpCode = response.code, detail = "null_body")
                    else C3PageFetch.Ok(body)
                }
            }
        } catch (oom: OutOfMemoryError) {
            C3PageFetch.Failed(detail = "oom")
        } catch (e: Exception) {
            C3PageFetch.Failed(detail = e.javaClass.simpleName)
        }
    }

    /**
     * Page remote ml_brain_snapshots and invoke [onCompact] with compact C3
     * snapshots only (R1 memory design). Returns an explicit
     * COMPLETE / EMPTY / FAILED result; on FAILED the caller must discard every
     * compact already delivered. See [C3SnapshotPager] for the contract.
     */
    fun forEachC3FinalizationCompactSnapshot(
        sessionDate: String,
        onCompact: (JSONObject) -> Unit
    ): C3PagingResult {
        val result = C3SnapshotPager.fetchAll(sessionDate, ::fetchC3Page, onCompact)
        val level = if (result is C3PagingResult.Failed) 'W' else 'I'
        LogBuffer.add(level, TAG, "C3_FETCH_COMPACT: date=$sessionDate ${C3SnapshotPager.describe(result)}")
        return result
    }

    /**
     * Compatibility collector: compact C3 snapshots only. Fail-closed: returns
     * an empty array unless paging is COMPLETE. Prefer
     * [forEachC3FinalizationCompactSnapshot].
     */
    fun fetchC3FinalizationSnapshots(sessionDate: String): JSONArray {
        val out = JSONArray()
        val result = forEachC3FinalizationCompactSnapshot(sessionDate) { out.put(it) }
        return if (result is C3PagingResult.Complete) out else JSONArray()
    }

    fun fetchC3OutcomePrior(targetDate: String, maxPages: Int = 20): JSONObject {
        var pnlSum = 0.0
        var pnlCount = 0
        var rSum = 0.0
        var rCount = 0
        var successes = 0
        var successCount = 0
        val pageSize = 1000
        for (page in 0 until maxPages) {
            val offset = page * pageSize
            val path = "ml_evaluation_outcomes?select=managed_pnl,r_multiple,is_success" +
                "&session_date=lt.$targetDate&label_version=eq.teacher_v1&price_integrity=eq.OK" +
                "&order=session_date.asc,id.asc&limit=$pageSize&offset=$offset"
            val raw = fetchSync(getBaseRequest(path).get().build()) ?: break
            val rows = try { JSONArray(raw) } catch (_: Exception) { break }
            for (i in 0 until rows.length()) {
                val row = rows.optJSONObject(i) ?: continue
                if (!row.isNull("managed_pnl")) {
                    val value = row.optDouble("managed_pnl", Double.NaN)
                    if (!value.isNaN() && !value.isInfinite()) {
                        pnlSum += value
                        pnlCount += 1
                        successCount += 1
                        if (row.optBoolean("is_success", false)) successes += 1
                    }
                }
                if (!row.isNull("r_multiple")) {
                    val value = row.optDouble("r_multiple", Double.NaN)
                    if (!value.isNaN() && !value.isInfinite()) {
                        rSum += value
                        rCount += 1
                    }
                }
            }
            if (rows.length() < pageSize) break
        }
        return JSONObject().apply {
            put("menu_mean_pnl_prior_sessions_only", if (pnlCount > 0) pnlSum / pnlCount else JSONObject.NULL)
            put("realized_r_prior_sessions_only", if (rCount > 0) rSum / rCount else JSONObject.NULL)
            put("menu_win_rate_prior_sessions_only", if (successCount > 0) successes * 100.0 / successCount else JSONObject.NULL)
        }
    }

    private fun fetchC3ExistingIds(sessionDate: String): Set<String> {
        val ids = linkedSetOf<String>()
        val pageSize = 1000
        var page = 0
        while (true) {
            val offset = page * pageSize
            val path = "ml_context_percentile_history?select=id" +
                "&session_date=eq.$sessionDate&history_source=eq.live" +
                "&order=id.asc&limit=$pageSize&offset=$offset"
            val raw = fetchSync(getBaseRequest(path).get().build()) ?: break
            val rows = try { JSONArray(raw) } catch (_: Exception) { break }
            val before = ids.size
            for (i in 0 until rows.length()) {
                rows.optJSONObject(i)?.optString("id", "")?.takeIf { it.isNotBlank() }?.let(ids::add)
            }
            if (rows.length() < pageSize || ids.size == before) break
            page += 1
        }
        return ids
    }

    /**
     * Upsert C3 rows in recoverable chunks. Before retrying a failed request we
     * re-read row IDs, so an acknowledged-but-lost response is never assumed
     * to be a failed write. A final read verifies every expected stable ID.
     */
    fun saveC3PercentileRows(sessionDate: String, body: JSONArray): C3PercentileWriteResult {
        if (body.length() == 0) return C3PercentileWriteResult(true, 0, 0, 0)
        val expectedIds = linkedSetOf<String>()
        for (i in 0 until body.length()) body.optJSONObject(i)?.optString("id", "")?.takeIf { it.isNotBlank() }?.let(expectedIds::add)
        if (expectedIds.isEmpty()) return C3PercentileWriteResult(false, 0, 0, 0, "C3 rows have no stable IDs")
        var present = fetchC3ExistingIds(sessionDate)
        val alreadyPresent = expectedIds.count(present::contains)
        val pending = JSONArray()
        for (i in 0 until body.length()) {
            val row = body.optJSONObject(i) ?: continue
            if (!present.contains(row.optString("id"))) pending.put(row)
        }
        for (chunk in splitJSONArray(pending, 120)) {
            var writeChunk = chunk
            var result = postArrayToTableDetailed("ml_context_percentile_history?on_conflict=id", writeChunk)
            if (!result.success) {
                // Mandatory reconciliation before retry: the server may have
                // committed the first request while the client lost its ACK.
                present = fetchC3ExistingIds(sessionDate)
                val retry = JSONArray()
                for (i in 0 until writeChunk.length()) {
                    val row = writeChunk.optJSONObject(i) ?: continue
                    if (!present.contains(row.optString("id"))) retry.put(row)
                }
                if (retry.length() > 0) result = postArrayToTableDetailed("ml_context_percentile_history?on_conflict=id", retry)
                if (!result.success) {
                    return C3PercentileWriteResult(false, expectedIds.size, alreadyPresent, expectedIds.count(fetchC3ExistingIds(sessionDate)::contains), "C3 write failed: ${result.errorBody ?: result.exceptionMessage ?: result.message.orEmpty()}")
                }
            }
        }
        val verified = expectedIds.count(fetchC3ExistingIds(sessionDate)::contains)
        return C3PercentileWriteResult(
            success = verified == expectedIds.size,
            expectedRows = expectedIds.size,
            alreadyPresentRows = alreadyPresent,
            verifiedRows = verified,
            message = if (verified == expectedIds.size) "C3 rows verified." else "C3 verification incomplete: $verified/${expectedIds.size}"
        )
    }

    /**
     * Stream NDJSON C3 rows into the existing chunked stable-ID write/verify
     * path. Holds at most one upload chunk in memory besides the ID set.
     * Idempotent: re-reads existing IDs before retry; uncertain HTTP is never
     * assumed to be a failed write.
     */
    fun saveC3PercentileRowsFromNdjson(sessionDate: String, ndjsonFile: File): C3PercentileWriteResult {
        if (!ndjsonFile.exists()) {
            return C3PercentileWriteResult(false, 0, 0, 0, "C3 NDJSON missing: ${ndjsonFile.name}")
        }
        val expectedIds = linkedSetOf<String>()
        var present = fetchC3ExistingIds(sessionDate)
        var alreadyPresent = 0
        var pending = JSONArray()
        var parsedRows = 0

        fun flushPending(): C3PercentileWriteResult? {
            if (pending.length() == 0) return null
            for (chunk in splitJSONArray(pending, 120)) {
                var result = postArrayToTableDetailed("ml_context_percentile_history?on_conflict=id", chunk)
                if (!result.success) {
                    present = fetchC3ExistingIds(sessionDate)
                    val retry = JSONArray()
                    for (i in 0 until chunk.length()) {
                        val row = chunk.optJSONObject(i) ?: continue
                        if (!present.contains(row.optString("id"))) retry.put(row)
                    }
                    if (retry.length() > 0) {
                        result = postArrayToTableDetailed("ml_context_percentile_history?on_conflict=id", retry)
                    }
                    if (!result.success) {
                        return C3PercentileWriteResult(
                            false,
                            expectedIds.size,
                            alreadyPresent,
                            expectedIds.count(fetchC3ExistingIds(sessionDate)::contains),
                            "C3 write failed: ${result.errorBody ?: result.exceptionMessage ?: result.message.orEmpty()}"
                        )
                    }
                }
            }
            pending = JSONArray()
            return null
        }

        var failure: C3PercentileWriteResult? = null
        ndjsonFile.bufferedReader().use { reader ->
            for (line in reader.lineSequence()) {
                val trimmed = line.trim()
                if (trimmed.isEmpty()) continue
                val row = try {
                    JSONObject(trimmed)
                } catch (_: Exception) {
                    continue
                }
                val id = row.optString("id", "").trim()
                if (id.isEmpty()) continue
                expectedIds.add(id)
                parsedRows += 1
                if (present.contains(id)) {
                    alreadyPresent += 1
                } else {
                    pending.put(row)
                    if (pending.length() >= 120) {
                        failure = flushPending()
                        if (failure != null) break
                    }
                }
            }
        }
        if (failure != null) return failure as C3PercentileWriteResult
        failure = flushPending()
        if (failure != null) return failure as C3PercentileWriteResult
        if (expectedIds.isEmpty()) {
            return C3PercentileWriteResult(false, 0, 0, 0, "C3 NDJSON had no stable IDs (parsedRows=$parsedRows)")
        }
        val verified = expectedIds.count(fetchC3ExistingIds(sessionDate)::contains)
        LogBuffer.add(
            'I', TAG,
            "C3_WRITE_NDJSON: date=$sessionDate parsed=$parsedRows expected=${expectedIds.size} " +
                "already=$alreadyPresent verified=$verified"
        )
        return C3PercentileWriteResult(
            success = verified == expectedIds.size,
            expectedRows = expectedIds.size,
            alreadyPresentRows = alreadyPresent,
            verifiedRows = verified,
            message = if (verified == expectedIds.size) "C3 rows verified." else "C3 verification incomplete: $verified/${expectedIds.size}"
        )
    }

    /**
     * Saves a brain snapshot to ml_brain_snapshots (ML Arch V2).
     * Requires ALTER TABLE ml_brain_snapshots ADD COLUMN top_candidates_json JSONB;
     */
    fun saveBrainSnapshot(body: JSONObject): Boolean {
        return saveBrainSnapshotPayload(BrainSnapshotPayloadSanitizer.sanitize(body).toString())
    }

    /** Frozen outbox bytes. The poll_ts unique index must be deployed before this client version. */
    fun saveBrainSnapshotPayload(payload: String): Boolean =
        uploadBrainSnapshotPayload(payload) == BrainSnapshotOutbox.Outcome.ACKNOWLEDGED

    fun uploadBrainSnapshotPayload(payload: String): BrainSnapshotOutbox.Outcome {
        val result = postToFirstWorkingTableDetailed(
            listOf("ml_brain_snapshots?on_conflict=poll_ts"),
            payload,
            preferHeader = "resolution=ignore-duplicates,return=minimal"
        )
        if (result.success) return BrainSnapshotOutbox.Outcome.ACKNOWLEDGED
        if (!result.success) {
            val details = buildString {
                append("ML_BRAIN_SNAPSHOT_SAVE_FAIL: table=")
                append(result.table ?: "ml_brain_snapshots")
                append(" code=")
                append(result.code ?: -1)
                append(" message=")
                append(result.message ?: result.exceptionMessage ?: "")
                if (!result.errorBody.isNullOrBlank()) {
                    append(" body=")
                    append(result.errorBody.take(800))
                }
                append(" payloadChars=")
                append(payload.length)
            }
            LogBuffer.add('E', TAG, details)
            Log.e(TAG, details)
        }
        // A malformed payload cannot succeed unchanged. Authentication, throttle,
        // and transport failures remain retryable after configuration or network recovery.
        return BrainSnapshotOutbox.classifyHttpFailure(result.code)
    }

    /**
     * Persist the normalized PC2 authority decisions captured with one brain
     * snapshot. This is telemetry only: a missing table or failed write must
     * never interfere with live snapshot/candidate capture.
     */
    fun savePc2AuthorityDecisions(snapshot: JSONObject): Boolean {
        val built = Pc2LegacyAuthorityRows.build(snapshot)
        if (!built.ok) return false
        val rows = built.rows ?: return true
        return uploadPc2AuthorityDecisionRows(rows, built.pollTs) == FrozenEvidenceOutbox.Outcome.ACKNOWLEDGED
    }

    /**
     * b503: upload of frozen legacy rows (restart-safe outbox). Same table, unique key and
     * ignore-duplicates upsert as before; a 409 duplicate is the existing "treated as saved".
     */
    fun uploadPc2AuthorityDecisionRows(rows: JSONArray, pollTs: String): FrozenEvidenceOutbox.Outcome {
        if (rows.length() == 0) return FrozenEvidenceOutbox.Outcome.ACKNOWLEDGED
        val result = postArrayToTableDetailed(
            "ml_pc2_authority_decisions?on_conflict=poll_ts,policy_version,authority_diagnostics_version,decision_index",
            rows,
            preferHeader = "resolution=ignore-duplicates,return=minimal",
            logFailures = false
        )
        if (!result.success && result.code == 409 && (result.errorBody ?: "").contains("duplicate", ignoreCase = true)) {
            LogBuffer.add(
                'W',
                TAG,
                "PC2_AUTHORITY_TELEMETRY_DUPLICATE: treated_as_saved rows=${rows.length()} pollTs=$pollTs"
            )
            return FrozenEvidenceOutbox.Outcome.ACKNOWLEDGED
        }
        if (!result.success) {
            Log.w(TAG, "PC2_AUTHORITY_TELEMETRY_SAVE_FAIL: ${result.errorBody ?: result.exceptionMessage ?: result.message.orEmpty()}")
        }
        if (result.success) return FrozenEvidenceOutbox.Outcome.ACKNOWLEDGED
        val code = result.code
        return if (code != null && code in 400..499 && code !in listOf(401, 403, 404, 408, 409, 429))
            FrozenEvidenceOutbox.Outcome.QUARANTINE else FrozenEvidenceOutbox.Outcome.RETRY
    }

    /**
     * Codex round-2 finding B4: registration check for this device's ingestion
     * credential. Returns true only when the server reports the credential as
     * registered AND active; false when it answered otherwise; null when the
     * question could not be answered (network, function not deployed yet).
     */
    fun pc2IngestDeviceActive(deviceKey: String): Boolean? {
        if (!Pc2IngestCredential.isValidKey(deviceKey)) return false
        val body = Pc2IngestCredential.statusRequestBody(deviceKey).toString()
        val response = fetchSync(
            getBaseRequest("rpc/pc2_ingest_device_status")
                .post(body.toRequestBody("application/json".toMediaTypeOrNull()))
                .build()
        ) ?: return null
        return Pc2IngestCredential.statusIsActive(response)
    }

    /** Outcome of one Paper decision-menu upload attempt (R4). */
    data class PaperMenuUploadResult(
        /** ACKNOWLEDGED | RETRY | READBACK_INCOMPLETE | CONFLICT | MISMATCH | REJECTED_PERMANENT */
        val disposition: String,
        val outcome: String,
        val completeness: String? = null,
        val detail: String? = null
    )

    private data class RpcResponse(val code: Int?, val body: String?, val exception: String?) {
        val ok get() = code != null && code in 200..299
        val pgCode: String? get() = body?.let { Pc2TelemetryOutbox.errorCodeOf(it) }
    }

    private fun postRpc(fn: String, body: JSONObject): RpcResponse = try {
        val request = getBaseRequest("rpc/$fn")
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        client.newCall(request).execute().use { r -> RpcResponse(r.code, r.body?.string(), null) }
    } catch (e: Exception) {
        RpcResponse(null, null, e.message)
    }

    // ---------------- Implied-EV v1.2 Paper experiment (20261013150000_ev_v12_paper_experiment.sql) ----------------
    /**
     * Submit one exact decision envelope. Returns the RAW response; EvTelemetryOutbox.classify decides
     * (PT429/23503 are retries, not conflicts). Never logs the device key.
     */
    fun evSubmitDecision(deviceKey: String, envelopeText: String): EvTelemetryOutbox.Response {
        val r = postRpc("ev_submit_decision", JSONObject().put("p_device_key", deviceKey).put("p_envelope_text", envelopeText))
        return EvTelemetryOutbox.Response(r.code, r.body)
    }

    fun evSubmitOutcome(deviceKey: String, decisionId: String, outcomeText: String): EvTelemetryOutbox.Response {
        val r = postRpc("ev_submit_outcome", JSONObject().put("p_device_key", deviceKey).put("p_decision_id", decisionId)
            .put("p_outcome_text", outcomeText))
        return EvTelemetryOutbox.Response(r.code, r.body)
    }

    /** Latest published calibration payload (SELECT-only table); Python validates digest/version/staleness. */
    fun fetchEvCalibration(): String? = try {
        val req = getBaseRequest("ev_calibration_published?select=payload&order=available_at.desc&limit=1").get().build()
        client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) null else {
                val arr = org.json.JSONArray(r.body?.string() ?: "[]")
                if (arr.length() == 0) null else arr.getJSONObject(0).optJSONObject("payload")?.toString()
            }
        }
    } catch (e: Exception) { null }

    /** R2-review Blocker A: the paper-menu uploader talks to PostgREST through this transport (same client/headers). */
    private val paperMenuTransport by lazy {
        PaperMenuUploader.OkHttpTransport(client, "$URL/rest/v1") {
            mapOf("apikey" to ANON_KEY, "Authorization" to "Bearer ${AuthAccess.resolveBearerToken(ANON_KEY)}",
                "Content-Type" to "application/json")
        }
    }

    /**
     * Evidence batch 1 (R4): upload one frozen Paper decision menu through the authorized RPCs of
     * 20261009120000_paper_decision_menu_evidence.sql with this install's registered device credential
     * (Pc2IngestCredential; the server also requires it to be the single designated collector).
     *
     * ACKNOWLEDGED is returned only when the server declared COMPLETE / NO_ROWS_EXPECTED, its durable
     * content digest equals the local digest, AND a complete keyset-paginated readback of every row's
     * (candidate_id, generated_rank, content_sha256) equals the frozen local rows (PaperMenuUploader.readback;
     * a server page cap below the requested limit is handled, never treated as end-of-data). An unproven or
     * partial readback is READBACK_INCOMPLETE (retryable), distinct from an established MISMATCH. A conflicting
     * server answer (another payload already accepted for this menu id, or a changed candidate) is CONFLICT and
     * never retried automatically.
     */
    fun savePaperDecisionMenu(
        deviceKey: String,
        manifestRow: JSONObject,
        canonicalRowsInRankOrder: List<String>,
        payloadSha256: String
    ): PaperMenuUploadResult {
        val r = PaperMenuUploader.upload(paperMenuTransport, deviceKey, manifestRow, canonicalRowsInRankOrder, payloadSha256)
        return PaperMenuUploadResult(r.disposition, r.outcome, r.completeness, r.detail)
    }

    /**
     * b503: one capture event through public.capture_event_record (migration 20261013120000).
     * Authorized by the same registered, active PC2 ingest device credential; no table writes.
     * A missing function (server capability not yet deployed) keeps the event queued.
     */
    fun recordCaptureEvent(deviceKey: String, eventJson: String): CaptureEventProtocol.Response {
        if (!Pc2IngestCredential.isValidKey(deviceKey)) return CaptureEventProtocol.Response(null, null)
        val event = runCatching { JSONObject(eventJson) }.getOrNull()
            ?: return CaptureEventProtocol.Response(400, "{\"code\":\"22P02\",\"message\":\"local_event_unparseable\"}")
        val r = postRpc("capture_event_record", JSONObject().put("p_device_key", deviceKey).put("p_event", event))
        return CaptureEventProtocol.Response(r.code, r.body)
    }

    /** True only when the server reports this key as a registered device AND the active collector. */
    fun paperMenuCollectorActive(deviceKey: String): Boolean? {
        if (!Pc2IngestCredential.isValidKey(deviceKey)) return false
        val r = postRpc("paper_decision_menu_collector_status", JSONObject().put("p_device_key", deviceKey))
        if (!r.ok) return null
        val j = runCatching { JSONObject(r.body ?: "") }.getOrNull() ?: return null
        return j.optBoolean("registered_device", false) && j.optBoolean("active_collector", false)
    }

    /**
     * Dual-write target for the lossless compact PC2 format. The outbox caller
     * may acknowledge a file only when this method has verified both rows by
     * readback. Missing tables, denied writes, or mismatched content fail closed.
     *
     * Round 3 (B4): rows are written only through the authorised ingestion
     * function, never by table INSERT. The readbacks are unchanged and remain
     * the acknowledgement evidence.
     */
    fun savePc2CompactBatch(envelope: JSONObject, deviceKey: String): Pc2TelemetryOutbox.Outcome {
        val quarantine = Pc2TelemetryOutbox.Outcome.QUARANTINE
        val retry = Pc2TelemetryOutbox.Outcome.RETRY
        val policyRow = envelope.optJSONObject("policy_row") ?: return quarantine
        val batchRow = envelope.optJSONObject("batch_row") ?: return quarantine
        val policyHash = policyRow.optString("policy_hash", "")
        val batchId = batchRow.optString("batch_id", "")
        if (!policyHash.matches(Regex("[0-9a-f]{64}")) ||
            !batchId.matches(Regex("[0-9a-f]{64}"))) return quarantine

        // R5: the registry row carries the exact canonical bytes the hash is
        // taken over, so both sides - and the database CHECK - derive the same
        // identity from the same bytes.
        val canonicalPolicy = policyRow.optString("canonical_policy", "")
        if (canonicalPolicy.isEmpty()) return quarantine
        if (Pc2CompactBatch.sha256(canonicalPolicy) != policyHash) return quarantine

        // B1: the version the client acknowledges must be the one the database
        // derives from the same bytes. A local disagreement is a builder defect
        // that no retry can fix.
        val derivedVersion = runCatching {
            Pc2CompactBatch.derivePolicyVersion(JSONObject(canonicalPolicy))
        }.getOrNull() ?: return quarantine
        if (policyRow.optString("policy_version") != derivedVersion ||
            batchRow.optString("policy_version") != derivedVersion ||
            policyRow.optString("schema_version") != Pc2CompactBatch.GROUPING_SCHEMA_VERSION
        ) return quarantine

        // B4: one authorised call inserts both rows atomically. An unregistered
        // or revoked device (PT403) and a spent daily quota (PT429) retry; the
        // evidence stays queued until the owner registers the device or the
        // IST day turns.
        if (!Pc2IngestCredential.isValidKey(deviceKey)) return retry
        val ingest = postToFirstWorkingTableDetailed(
            listOf("rpc/pc2_ingest_compact_batch"),
            Pc2IngestCredential.ingestRequestBody(deviceKey, envelope).toString(),
            preferHeader = "return=representation"
        )
        if (!ingest.success) return classifyPc2PostFailure(ingest, batchId, "ingest")

        val policyReadback = fetchSync(
            getBaseRequest(
                "ml_pc2_policy_registry?policy_hash=eq.$policyHash&" +
                    "select=policy_hash,policy_version,schema_version,canonical_policy&limit=1"
            ).get().build()
        ) ?: return retry
        val storedPolicy = runCatching { JSONArray(policyReadback).optJSONObject(0) }.getOrNull()
            ?: return retry
        val storedCanonicalPolicy = storedPolicy.optString("canonical_policy", "")
        val policyVerified = storedPolicy.optString("policy_hash") == policyHash &&
            storedPolicy.optString("policy_version") == policyRow.optString("policy_version") &&
            storedPolicy.optString("schema_version") == policyRow.optString("schema_version") &&
            storedCanonicalPolicy == canonicalPolicy &&
            Pc2CompactBatch.sha256(storedCanonicalPolicy) == policyHash
        if (!policyVerified) {
            // A registry row already exists under this hash whose content does not
            // hash back to it. Retrying can never fix that and the primary key
            // blocks a correct replacement, so it must not stall the queue.
            LogBuffer.add('E', TAG, "PC2_COMPACT_POLICY_MISMATCH: policyHash=$policyHash batchId=$batchId")
            return quarantine
        }

        val batchReadback = fetchSync(
            getBaseRequest(
                "ml_pc2_decision_batches?batch_id=eq.$batchId&" +
                    "select=batch_id,policy_hash,policy_version,decision_count," +
                    "distinct_decision_count,decision_digest,grouped_digest," +
                    "grouping_schema_version,grouped_canonical,complete&limit=1"
            ).get().build()
        ) ?: return retry
        val storedBatch = runCatching { JSONArray(batchReadback).optJSONObject(0) }.getOrNull()
            ?: return retry
        val reconstructed = runCatching {
            Pc2CompactBatch.reconstructOrderedDecisions(storedBatch)
        }.getOrNull()
        if (reconstructed == null) {
            LogBuffer.add('E', TAG, "PC2_COMPACT_RECONSTRUCT_FAIL: batchId=$batchId")
            return quarantine
        }
        // Codex review correction R4: the digest covers the decisions, not the
        // completeness metadata beside them. A row with the right decisions but
        // missing or contradictory truncation metadata would otherwise be
        // acknowledged, and a capped source could later be read as full-poll
        // evidence. Verify the contract explicitly before acknowledging.
        val metadataVerified = Pc2CompactBatch.completenessMetadataMatches(
            Pc2CompactBatch.groupedOf(batchRow),
            Pc2CompactBatch.groupedOf(storedBatch)
        )
        if (!metadataVerified) {
            LogBuffer.add(
                'E',
                TAG,
                "PC2_COMPACT_COMPLETENESS_MISMATCH: batchId=$batchId " +
                    "contract=${Pc2CompactBatch.COMPACT_CONTRACT_VERSION}"
            )
            return quarantine
        }
        // R5: the stored bytes must hash to the stored digest, and that digest is
        // one of the inputs to the batch id, so a row cannot carry a legitimate
        // identity over content the writer never produced.
        val storedGroupedCanonical = storedBatch.optString("grouped_canonical", "")
        val groupedBytesVerified = storedGroupedCanonical.isNotEmpty() &&
            storedGroupedCanonical == batchRow.optString("grouped_canonical") &&
            Pc2CompactBatch.sha256(storedGroupedCanonical) == batchRow.optString("grouped_digest") &&
            storedBatch.optString("grouped_digest") == batchRow.optString("grouped_digest")
        if (!groupedBytesVerified) {
            LogBuffer.add('E', TAG, "PC2_COMPACT_CONTENT_BINDING_MISMATCH: batchId=$batchId")
            return quarantine
        }
        val verified = storedBatch.optString("batch_id") == batchId &&
            storedBatch.optString("policy_hash") == policyHash &&
            storedBatch.optString("policy_version") == batchRow.optString("policy_version") &&
            storedBatch.optInt("decision_count", -1) == batchRow.optInt("decision_count", -2) &&
            storedBatch.optInt("distinct_decision_count", -1) == batchRow.optInt("distinct_decision_count", -2) &&
            storedBatch.optString("decision_digest") == batchRow.optString("decision_digest") &&
            storedBatch.optString("grouping_schema_version") == Pc2CompactBatch.GROUPING_SCHEMA_VERSION &&
            storedBatch.optBoolean("complete", false) &&
            Pc2CompactBatch.digestOrderedDecisions(reconstructed) == batchRow.optString("decision_digest")
        if (!verified) {
            LogBuffer.add('E', TAG, "PC2_COMPACT_READBACK_MISMATCH: batchId=$batchId")
            return quarantine
        }
        return Pc2TelemetryOutbox.Outcome.ACKNOWLEDGED
    }

    /** Delegates to the outbox contract so the rule is unit-testable in isolation. */
    private fun classifyPc2PostFailure(
        result: PostResult,
        batchId: String,
        stage: String
    ): Pc2TelemetryOutbox.Outcome {
        val body = (result.errorBody ?: "") + " " + (result.message ?: "")
        val outcome = Pc2TelemetryOutbox.classifyPostFailure(result.code, body)
        LogBuffer.add(
            if (outcome == Pc2TelemetryOutbox.Outcome.QUARANTINE) 'E' else 'W',
            TAG,
            "PC2_COMPACT_POST_FAIL: stage=$stage batchId=$batchId code=${result.code} outcome=$outcome"
        )
        return outcome
    }

    /**
     * Best-effort compact candidate persistence for offline ML evaluation breadth.
     *
     * The table may not exist yet in every environment; fail closed without
     * affecting the live poll path.
     */
    fun saveGeneratedCandidates(rows: JSONArray): Boolean {
        if (rows.length() == 0) return true
        val pollTs = rows.optJSONObject(0)?.optString("snapshot_poll_ts").orEmpty()
        val envelope = JSONObject().put("poll_ts", pollTs).put("rows", rows).toString()
        return replayGeneratedCandidateEnvelope(envelope).outcome == GeneratedCandidateOutbox.Outcome.ACKNOWLEDGED
    }

    /**
     * b512: plain INSERT + SELECT read-back reconciliation (GeneratedCandidateReplay). No on_conflict / merge-duplicates:
     * live RLS has no UPDATE policy, so an upsert of an already-committed row fails 401/42501 for ever.
     */
    private val generatedCandidateTransport = object : GeneratedCandidateReplay.Transport {
        private fun exec(request: Request): GeneratedCandidateReplay.Http = try {
            client.newCall(request).execute().use { r -> GeneratedCandidateReplay.Http(r.code, r.body?.string()) }
        } catch (e: Exception) {
            GeneratedCandidateReplay.Http(null, null, e.javaClass.simpleName)
        }

        override fun insert(rows: JSONArray): GeneratedCandidateReplay.Http {
            val body = rows.toString()
            val h = exec(getBaseRequest(GeneratedCandidateReplay.TABLE)
                .header("Prefer", GeneratedCandidateReplay.INSERT_PREFER)
                .post(body.toRequestBody("application/json".toMediaTypeOrNull())).build())
            if (!h.ok) logGeneratedHttp("insert", h, "payloadBytes=${body.toByteArray().size} rows=${rows.length()}")
            return h
        }

        override fun readBack(path: String): GeneratedCandidateReplay.Http {
            val h = exec(getBaseRequest(path).get().build())
            if (!h.ok) logGeneratedHttp("readback", h, "")
            return h
        }
    }

    /** Status, SQLSTATE and a short PostgREST error message only; never headers, tokens or row values. */
    private fun logGeneratedHttp(op: String, h: GeneratedCandidateReplay.Http, extra: String) {
        val msg = runCatching { JSONObject(h.body ?: "").optString("message") }.getOrDefault("").take(160)
        val line = "ML_GENERATED_CANDIDATES_HTTP: op=$op table=${GeneratedCandidateReplay.TABLE} code=${h.code ?: -1} " +
            "pg=${h.pgCode ?: "none"} message=$msg" + (h.exception?.let { " exception=$it" } ?: "") +
            (if (extra.isBlank()) "" else " $extra")
        // 409/23505 on insert is the expected start of reconciliation, not an error.
        LogBuffer.add(if (h.code == 409 && op == "insert") 'I' else 'E', TAG, line)
        Log.w(TAG, line)
    }

    fun replayGeneratedCandidateEnvelope(payload: String): GeneratedCandidateReplay.Attempt =
        GeneratedCandidateReplay.replay(payload, generatedCandidateTransport)

    fun saveBuild3AbDecision(row: JSONObject): Boolean {
        val result = postToFirstWorkingTableDetailed(
            listOf("ab_week1_decisions?on_conflict=snapshot_poll_ts,experiment_name"),
            row.toString(),
            preferHeader = "resolution=merge-duplicates,return=minimal"
        )
        if (!result.success) {
            val details = buildString {
                append("BUILD3_AB_SAVE_HTTP: table=")
                append(result.table ?: "ab_week1_decisions")
                append(" code=")
                append(result.code ?: -1)
                append(" message=")
                append(result.message ?: "")
                if (!result.errorBody.isNullOrBlank()) {
                    append(" body=")
                    append(result.errorBody.take(800))
                }
                if (!result.exceptionMessage.isNullOrBlank()) {
                    append(" exception=")
                    append(result.exceptionMessage)
                }
                append(" payloadBytes=")
                append(row.toString().toByteArray().size)
            }
            LogBuffer.add('W', TAG, details)
            Log.w(TAG, details)
        }
        return result.success
    }

    fun fetchBrainSnapshots(date: String): JSONArray {
        val exact = fetchArrayFromTables(
            listOf(
                "ml_brain_snapshots?session_date=eq.$date&order=poll_ts.desc"
            )
        )
        if (exact.length() > 0) return exact

        // Recovery path: older or partially migrated rows may have a valid poll_ts
        // but a null/missing session_date, which makes the exact server-side filter
        // look empty and causes day evaluation to skip.
        val recent = fetchArrayFromTables(
            listOf(
                "ml_brain_snapshots?select=*&order=poll_ts.desc&limit=500"
            )
        )
        return filterRowsByIstSessionDate(recent, date)
    }

    fun fetchEvaluationSnapshots(
        date: String,
        outputFile: File,
        onRow: ((JSONObject) -> Unit)? = null,
        maxPages: Int = 80
    ): SnapshotStreamResult {
        val select = "id,poll_ts,primary_candidate_json,context_json,top_candidates_json,is_labelable,session_date"
        val sources = listOf(
            "ml_brain_snapshots?session_date=eq.$date&select=$select&order=poll_ts.desc" to false,
            "ml_brain_snapshots?select=$select&order=poll_ts.desc" to true
        )

        for ((basePath, requiresDateFallbackFilter) in sources) {
            val writerFile = outputFile
            writerFile.parentFile?.mkdirs()
            var total = 0
            var pages = 0
            var offset = 0
            var reachedEnd = false
            var complete = false

            try {
                writerFile.writeText("")
            } catch (_: Exception) {
            }

            writerFile.bufferedWriter().use { writer ->
                writer.write("[")
                var first = true

                while (pages < maxPages) {
                    val separator = if (basePath.contains("?")) "&" else "?"
                    val page = fetchArray("$basePath${separator}limit=$EVALUATION_SNAPSHOT_PAGE_SIZE&offset=$offset") ?: break
                    if (page.length() == 0) {
                        reachedEnd = true
                        complete = true
                        break
                    }

                    pages += 1
                    for (i in 0 until page.length()) {
                        val row = page.optJSONObject(i) ?: continue
                        if (requiresDateFallbackFilter && !rowBelongsToIstSessionDate(row, date)) continue

                        if (!first) writer.write(",")
                        writer.write(row.toString())
                        writer.flush()
                        first = false
                        total += 1

                        try {
                            onRow?.invoke(row)
                        } catch (_: Exception) {
                        }
                    }

                    if (page.length() < EVALUATION_SNAPSHOT_PAGE_SIZE) {
                        reachedEnd = true
                        complete = true
                        break
                    }

                    offset += page.length()
                }

                writer.write("]")
            }

            if (reachedEnd && total > 0) {
                val finalPath = writerFile.absolutePath
                return SnapshotStreamResult(basePath, total, pages, complete, finalPath)
            }
        }

        return SnapshotStreamResult("none", 0, 0, false, "")
    }

    /** Small, complete identity lookup. A failed/capped read must not look complete. */
    internal fun fetchEvaluationSnapshotIdentities(sessionDate: String): JSONArray {
        require(Regex("\\d{4}-\\d{2}-\\d{2}").matches(sessionDate))
        val rows = JSONArray()
        val pageSize = 250
        repeat(80) { pageIndex ->
            val page = fetchArray(
                "ml_brain_snapshots?session_date=eq.$sessionDate" +
                    "&select=id,poll_ts,session_date,recommendation_id&order=id.asc" +
                    "&limit=$pageSize&offset=${pageIndex * pageSize}"
            ) ?: throw IllegalStateException("EVAL_IDENTITY_LOOKUP_FAILED: local inputs and results retained")
            for (i in 0 until page.length()) rows.put(page.getJSONObject(i))
            if (page.length() < pageSize) return rows
        }
        throw IllegalStateException("EVAL_IDENTITY_LOOKUP_CAPPED: local inputs and results retained")
    }

    fun fetchEvaluationChainSlices(date: String): JSONArray {
        return fetchEvaluationChainCandles(date).rows
    }

    fun fetchEvaluationChainCandles(date: String): ChainFeedResult {
        val pollWindow = istSessionUtcWindow(date)
        val exactPreferred = fetchPagedArray(
            "ml_option_chain_snapshots?session_date=eq.$date&order=poll_ts.asc"
        )
        if (exactPreferred.length() > 0) {
            return ChainFeedResult("ml_option_chain_snapshots.exact", normalizeChainRows(exactPreferred))
        }

        val exactFallback = fetchPagedArray(
            "chain_slices?session_date=eq.$date&order=poll_ts.asc"
        )
        if (exactFallback.length() > 0) {
            return ChainFeedResult("chain_slices.exact", normalizeChainRows(exactFallback))
        }

        if (pollWindow != null) {
            val windowPreferred = fetchPagedArray(
                "ml_option_chain_snapshots?poll_ts=gte.${pollWindow.startIso}&poll_ts=lt.${pollWindow.endIso}&order=poll_ts.asc",
                maxPages = EVALUATION_CHAIN_EXACT_MAX_PAGES
            )
            if (windowPreferred.length() > 0) {
                return ChainFeedResult("ml_option_chain_snapshots.poll_window", normalizeChainRows(windowPreferred))
            }

            val windowFallback = fetchPagedArray(
                "chain_slices?poll_ts=gte.${pollWindow.startIso}&poll_ts=lt.${pollWindow.endIso}&order=poll_ts.asc",
                maxPages = EVALUATION_CHAIN_EXACT_MAX_PAGES
            )
            if (windowFallback.length() > 0) {
                return ChainFeedResult("chain_slices.poll_window", normalizeChainRows(windowFallback))
            }
        }

        val recentPreferred = reverseJsonArray(
            filterRowsByIstSessionDate(
                fetchPagedArray(
                    "ml_option_chain_snapshots?select=*&order=poll_ts.desc",
                    maxPages = EVALUATION_CHAIN_RECENT_FALLBACK_MAX_PAGES
                ),
                date
            )
        )
        if (recentPreferred.length() > 0) {
            return ChainFeedResult("ml_option_chain_snapshots.filtered_recent", normalizeChainRows(recentPreferred))
        }

        val recentFallback = reverseJsonArray(
            filterRowsByIstSessionDate(
                fetchPagedArray(
                    "chain_slices?select=*&order=poll_ts.desc",
                    maxPages = EVALUATION_CHAIN_RECENT_FALLBACK_MAX_PAGES
                ),
                date
            )
        )
        return ChainFeedResult("chain_slices.filtered_recent", normalizeChainRows(recentFallback))
    }

    private fun reverseJsonArray(rows: JSONArray): JSONArray {
        val out = JSONArray()
        for (i in rows.length() - 1 downTo 0) {
            out.put(rows.opt(i))
        }
        return out
    }

    fun writeEvaluationChainCandlesForLegs(
        date: String,
        legKeys: List<EvaluationLegKey>,
        outputFile: File,
        onPage: ((source: String, pages: Int, rows: Int) -> Unit)? = null
    ): ChainStreamResult {
        outputFile.parentFile?.mkdirs()
        outputFile.delete()
        if (legKeys.isEmpty()) {
            outputFile.writeText("[]")
            return ChainStreamResult("no_candidate_legs", 0, 0)
        }

        val pollWindow = istSessionUtcWindow(date)
        val sources = mutableListOf(
            ChainSource(
                "ml_option_chain_snapshots?session_date=eq.$date&order=poll_ts.asc",
                "ml_option_chain_snapshots.exact.filtered_stream",
                null,
                EVALUATION_CHAIN_EXACT_MAX_PAGES
            ),
            ChainSource(
                "chain_slices?session_date=eq.$date&order=poll_ts.asc",
                "chain_slices.exact.filtered_stream",
                null,
                EVALUATION_CHAIN_EXACT_MAX_PAGES
            )
        )
        if (pollWindow != null) {
            sources.add(
                ChainSource(
                    "ml_option_chain_snapshots?poll_ts=gte.${pollWindow.startIso}&poll_ts=lt.${pollWindow.endIso}&order=poll_ts.asc",
                    "ml_option_chain_snapshots.poll_window.filtered_stream",
                    null,
                    EVALUATION_CHAIN_EXACT_MAX_PAGES
                )
            )
            sources.add(
                ChainSource(
                    "chain_slices?poll_ts=gte.${pollWindow.startIso}&poll_ts=lt.${pollWindow.endIso}&order=poll_ts.asc",
                    "chain_slices.poll_window.filtered_stream",
                    null,
                    EVALUATION_CHAIN_EXACT_MAX_PAGES
                )
            )
        }
        sources.addAll(
            listOf(
                ChainSource(
                    "ml_option_chain_snapshots?select=*&order=poll_ts.desc",
                    "ml_option_chain_snapshots.filtered_recent.filtered_stream",
                    date,
                    EVALUATION_CHAIN_RECENT_FALLBACK_MAX_PAGES,
                    reverseOutput = true
                ),
                ChainSource(
                    "chain_slices?select=*&order=poll_ts.desc",
                    "chain_slices.filtered_recent.filtered_stream",
                    date,
                    EVALUATION_CHAIN_RECENT_FALLBACK_MAX_PAGES,
                    reverseOutput = true
                )
            )
        )

        val tmpFile = File(outputFile.parentFile, "${outputFile.name}.tmp")
        var lastResult = ChainStreamResult("no_chain_source", 0, 0)
        var bestPartialResult: ChainStreamResult? = null
        var bestPartialFile: File? = null
        for (candidateSource in sources) {
            tmpFile.delete()
            val result = writePagedFilteredChain(
                basePath = candidateSource.path,
                source = candidateSource.source,
                legKeys = legKeys,
                outputFile = tmpFile,
                onPage = onPage,
                istSessionDate = candidateSource.filterDate,
                maxPages = candidateSource.maxPages,
                reverseOutput = candidateSource.reverseOutput
            )
            lastResult = result
            if (result.rowCount > 0) {
                if (result.h2Required == 0 || result.h2Present >= result.h2Required) {
                    replaceFile(tmpFile, outputFile)
                    return result
                }
                if (bestPartialResult == null || result.h2Present > (bestPartialResult?.h2Present ?: -1)) {
                    val partial = File(outputFile.parentFile, "${outputFile.name}.${candidateSource.source.hashCode()}.partial")
                    replaceFile(tmpFile, partial)
                    bestPartialFile?.delete()
                    bestPartialFile = partial
                    bestPartialResult = result
                }
                Log.w(TAG, "EVAL_CHAIN_SOURCE_H2_INCOMPLETE: source=${result.source} h2=${result.h2Present}/${result.h2Required}; trying next source")
                LogBuffer.add('W', TAG, "EVAL_CHAIN_SOURCE_H2_INCOMPLETE: source=${result.source} h2=${result.h2Present}/${result.h2Required}; trying next source")
                continue
            }
            if (result.capped) {
                Log.w(TAG, "EVAL_CHAIN_SOURCE_CAPPED_EMPTY: source=${result.source} pages=${result.pageCount}; trying next source")
                LogBuffer.add('W', TAG, "EVAL_CHAIN_SOURCE_CAPPED_EMPTY: source=${result.source} pages=${result.pageCount}; trying next source")
            }
            tmpFile.delete()
        }

        bestPartialResult?.let { result ->
            bestPartialFile?.let { file ->
                if (file.exists()) replaceFile(file, outputFile)
            }
            return result
        }
        outputFile.writeText("[]")
        return lastResult
    }

    private fun replaceFile(source: File, target: File) {
        target.delete()
        if (!source.renameTo(target)) {
            source.copyTo(target, overwrite = true)
            source.delete()
        }
    }

    private fun writePagedFilteredChain(
        basePath: String,
        source: String,
        legKeys: List<EvaluationLegKey>,
        outputFile: File,
        onPage: ((source: String, pages: Int, rows: Int) -> Unit)? = null,
        istSessionDate: String? = null,
        pageSize: Int = CHAIN_PAGE_SIZE,
        maxPages: Int = EVALUATION_CHAIN_EXACT_MAX_PAGES,
        reverseOutput: Boolean = false
    ): ChainStreamResult {
        outputFile.parentFile?.mkdirs()
        var offset = 0
        var pages = 0
        var rows = 0
        var reachedEnd = false
        var first = true
        val requiredH2Legs = legKeys.distinctBy { evaluationLegKeyToken(it) }
        val h2Present = linkedSetOf<String>()
        val bufferedRows = if (reverseOutput) mutableListOf<String>() else null

        outputFile.bufferedWriter().use { writer ->
            writer.write("[")
            while (pages < maxPages) {
                val separator = if (basePath.contains("?")) "&" else "?"
                val page = fetchArray("$basePath${separator}limit=$pageSize&offset=$offset") ?: break
                if (page.length() == 0) {
                    reachedEnd = true
                    break
                }
                pages += 1
                for (i in 0 until page.length()) {
                    val raw = page.optJSONObject(i) ?: continue
                    if (istSessionDate != null && !rowBelongsToIstSessionDate(raw, istSessionDate)) continue
                    val normalized = normalizedChainRow(raw) ?: continue
                    if (!matchesEvaluationLeg(normalized, legKeys)) continue
                    val rowText = normalized.toString()
                    if (isH2EvaluationWindow(normalized.optString("poll_ts"))) {
                        requiredH2Legs.firstOrNull { chainRowMatchesEvaluationLeg(normalized, it) }?.let { key ->
                            h2Present.add(evaluationLegKeyToken(key))
                        }
                    }
                    if (bufferedRows != null) {
                        bufferedRows.add(rowText)
                    } else {
                        if (!first) writer.write(",")
                        writer.write(rowText)
                        first = false
                    }
                    rows += 1
                }
                writer.flush()
                onPage?.invoke(source, pages, rows)
                if (page.length() < pageSize) {
                    reachedEnd = true
                    break
                }
                offset += page.length()
            }
            if (bufferedRows != null) {
                for (i in bufferedRows.size - 1 downTo 0) {
                    if (!first) writer.write(",")
                    writer.write(bufferedRows[i])
                    first = false
                }
            }
            writer.write("]")
        }

        return ChainStreamResult(
            source = source,
            rowCount = rows,
            pageCount = pages,
            capped = !reachedEnd && pages >= maxPages,
            h2Required = requiredH2Legs.size,
            h2Present = h2Present.size,
            h2MissingPreview = requiredH2Legs
                .filterNot { h2Present.contains(evaluationLegKeyToken(it)) }
                .take(8)
                .joinToString(";") { evaluationLegKeyToken(it) }
        )
    }

    private fun matchesEvaluationLeg(row: JSONObject, legKeys: List<EvaluationLegKey>): Boolean {
        return legKeys.any { key -> chainRowMatchesEvaluationLeg(row, key) }
    }

    private fun chainRowMatchesEvaluationLeg(row: JSONObject, key: EvaluationLegKey): Boolean {
        val indexKey = row.optString("index_key").trim()
        val expiry = row.optString("expiry").trim()
        val optionType = normalizeOptionType(row.optString("option_type"))
        val strike = row.optDouble("strike", Double.NaN)
        if (indexKey.isBlank() || optionType.isBlank() || strike.isNaN()) return false

        return key.indexKey.equals(indexKey, ignoreCase = true) &&
            (key.expiry.isBlank() || expiry.isBlank() || key.expiry == expiry) &&
            normalizeOptionType(key.optionType) == optionType &&
            kotlin.math.abs(key.strike - strike) < 0.01
    }

    private fun evaluationLegKeyToken(key: EvaluationLegKey): String =
        listOf(
            key.indexKey.trim().uppercase(Locale.US),
            key.expiry.trim(),
            normalizeOptionType(key.optionType),
            "%.2f".format(Locale.US, key.strike)
        ).joinToString("|")

    private fun isH2EvaluationWindow(pollTs: String): Boolean {
        if (pollTs.isBlank()) return false
        return try {
            val zoned = OffsetDateTime.parse(pollTs).atZoneSameInstant(ZoneId.of("Asia/Kolkata"))
            zoned.hour == 15 && zoned.minute in 15..40
        } catch (_: Exception) {
            false
        }
    }

    private fun normalizeOptionType(value: String): String {
        return when (value.trim().uppercase(Locale.US)) {
            "CALL", "C" -> "CE"
            "PUT", "P" -> "PE"
            else -> value.trim().uppercase(Locale.US)
        }
    }

    private fun normalizeChainRows(rows: JSONArray): JSONArray {
        val normalized = JSONArray()
        for (i in 0 until rows.length()) {
            val src = rows.optJSONObject(i) ?: continue
            normalizedChainRow(src)?.let(normalized::put)
        }
        return normalized
    }

    /** Same client/REST transport as existing captures; no second service or table fallback. */
    @Volatile var lastMarketSourceCaptureError: String? = null

    fun saveMarketSourceCapture(row: JSONObject, userToken: String): Boolean {
        lastMarketSourceCaptureError = null
        return try {
            require(!AuthAccess.isDisallowedClientSecret(userToken))
            val id = row.getString("capture_id")
            require(id.matches(Regex("[0-9]+_[0-9a-fA-F-]{36}")))
            fun request(path: String) = getBaseRequest(path).header("Authorization", "Bearer $userToken")
            val insert = request("mr_market_source_captures?on_conflict=capture_id")
                .header("Prefer", "return=minimal,resolution=ignore-duplicates")
                .post(row.toString().toRequestBody("application/json".toMediaTypeOrNull())).build()
            val saved = client.newCall(insert).execute().use {
                if (!it.isSuccessful) {
                    lastMarketSourceCaptureError = "CAPTURE_HTTP_${it.code}"
                    LogBuffer.add('E', TAG, "MARKET_SOURCE_INSERT_HTTP=${it.code} id=$id")
                }
                it.isSuccessful
            }
            if (!saved) false else {
                val verify = request("mr_market_source_captures?select=capture_id,original_sha256,stored_bytes&capture_id=eq.$id").get().build()
                client.newCall(verify).execute().use { response ->
                    if (!response.isSuccessful) {
                        lastMarketSourceCaptureError = "CAPTURE_READBACK_HTTP_${response.code}"
                        LogBuffer.add('E', TAG, "MARKET_SOURCE_READBACK_HTTP=${response.code} id=$id")
                    }
                    val rows = if (response.isSuccessful) JSONArray(response.body?.string() ?: "[]") else JSONArray()
                    val matched = rows.length() == 1 && rows.getJSONObject(0).let {
                        it.optString("original_sha256") == row.optString("original_sha256") &&
                            it.optInt("stored_bytes", -1) == row.optInt("stored_bytes", -1)
                    }
                    if (!matched && lastMarketSourceCaptureError == null) {
                        lastMarketSourceCaptureError = if (rows.length() == 0) "CAPTURE_READBACK_MISSING" else "CAPTURE_READBACK_MISMATCH"
                    }
                    matched
                }
            }
        } catch (e: java.net.SocketTimeoutException) {
            lastMarketSourceCaptureError = "CAPTURE_NETWORK_TIMEOUT"
            false
        } catch (e: javax.net.ssl.SSLException) {
            lastMarketSourceCaptureError = "CAPTURE_SSL_ERROR"
            false
        } catch (e: java.io.IOException) {
            lastMarketSourceCaptureError = "CAPTURE_IO_ERROR"
            false
        } catch (e: Exception) {
            lastMarketSourceCaptureError = "CAPTURE_ERR_${e.javaClass.simpleName.uppercase().replace(Regex("[^A-Z0-9_]"), "_")}"
            false
        }
    }

    /** Eviction proof: batch actual owner-scoped payload readback, bounded to 40 rows / 10 MiB. */
    fun verifyMarketSourceCapturePayloads(expected: List<JSONObject>, userToken: String): Set<String> = try {
        require(!AuthAccess.isDisallowedClientSecret(userToken))
        require(expected.size in 1..40)
        val byId = expected.associateBy { it.getString("capture_id") }
        require(byId.size == expected.size && byId.keys.all { it.matches(Regex("[0-9]+_[0-9a-fA-F-]{36}")) })
        val ids = byId.keys.joinToString(",")
        val request = getBaseRequest("mr_market_source_captures?select=capture_id,owner_id,original_sha256,stored_bytes,original_body,http_status,notes&capture_id=in.($ids)&limit=40")
            .header("Authorization", "Bearer $userToken").get().build()
        client.newCall(request).execute().use { response ->
            require(response.isSuccessful)
            val body = requireNotNull(response.body)
            require(body.contentLength() <= 10L * 1024 * 1024)
            val bytes = java.io.ByteArrayOutputStream()
            body.byteStream().use { input ->
                val buffer = ByteArray(8192)
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    require(bytes.size() + n <= 10 * 1024 * 1024)
                    bytes.write(buffer, 0, n)
                }
            }
            val rows = JSONArray(bytes.toString("UTF-8"))
            require(rows.length() <= 40)
            val seen = hashSetOf<String>(); val verified = hashSetOf<String>()
            for (i in 0 until rows.length()) {
                val saved = rows.getJSONObject(i); val id = saved.getString("capture_id")
                require(seen.add(id))
                val row = byId[id] ?: error("UNEXPECTED_CAPTURE_READBACK")
                if (saved.getString("owner_id") == row.getString("owner_id") &&
                    saved.optString("original_sha256") == row.optString("original_sha256") &&
                    saved.optInt("stored_bytes", -1) == row.optInt("stored_bytes", -1) &&
                    (if (row.isNull("original_body")) saved.isNull("original_body") else
                        ByteaHex.sameBytes(saved.getString("original_body"), row.getString("original_body"))) &&
                    saved.getInt("http_status") == row.getInt("http_status") &&
                    saved.getJSONObject("notes").getString("url") == row.getJSONObject("notes").getString("url")) verified.add(id)
            }
            verified
        }
    } catch (_: Exception) { emptySet() }

    fun saveChainRows(rows: JSONArray): Boolean {
        if (rows.length() == 0) return true
        return saveChainRowsDetailed(rows) != null
    }

    /**
     * Evidence batch 1 (R1): same writes as [saveChainRows], but reports WHICH table acknowledged them
     * (null when none did), so a fallback `chain_slices` save is never mistaken for rows that a
     * `ml_option_chain_snapshots` quote reference can resolve.
     */
    fun saveChainRowsDetailed(rows: JSONArray): String? {
        if (rows.length() == 0) return null
        val payload = rows.toString()
        // The primary table has ml_ocs_unique on these four columns. Naming the
        // conflict target makes a replay of a fetched poll genuinely idempotent;
        // relying on the id primary key would reject the duplicate business key.
        val primary = postToFirstWorkingTableDetailed(
            listOf(
                "ml_option_chain_snapshots?on_conflict=poll_ts,index_key,strike,option_type"
            ),
            payload
        )
        if (primary.success) return primary.table
        val fallback = postToFirstWorkingTableDetailed(listOf("chain_slices"), payload)
        return if (fallback.success) fallback.table else null
    }

    /** End-of-computation persistence, replayable from disk after partial HTTP failure. */
    internal fun saveEvaluationOutcomes(
        sessionDate: String, input: EvaluationOutcomeFile.Validated,
        saveBatch: (String, JSONArray) -> EvaluationSaveResult = { date, rows -> saveEvaluationOutcomes(date, rows) }
    ): EvaluationSaveResult {
        var evaluation = 0
        var recommendation = 0
        var rejected = 0
        var batches = 0
        val modes = linkedSetOf<String>()
        EvaluationOutcomeFile.batches(input.file) { rows ->
            val result = saveBatch(sessionDate, rows)
            check(result.success) { "EVAL_BATCH_SAVE_FAILED: batch=$batches ${result.message}; local results retained" }
            evaluation = maxOf(evaluation, result.evaluationPersistedCount)
            recommendation = maxOf(recommendation, result.primaryPersistedCount)
            rejected = maxOf(rejected, result.rejectedPersistedCount)
            modes.add(result.rejectedSaveMode)
            batches++
        }
        return EvaluationSaveResult(success = true, producedCount = input.count,
            persistedCount = evaluation + rejected, primaryPersistedCount = recommendation,
            evaluationPersistedCount = evaluation, rejectedPersistedCount = rejected,
            rejectedExpectedCount = input.rejectedCount, rejectedSaveMode = modes.joinToString(","),
            evaluationSaved = true, recommendationSaved = true, rejectedSaved = true,
            message = "Persisted outcome batches=$batches; exact session identity readback remains required.")
    }

    fun saveEvaluationOutcomes(sessionDate: String, body: JSONArray): EvaluationSaveResult {
        // Validate the complete batch before *any* table write. Identical retry
        // copies are collapsed, while conflicting identities retain the local file.
        val distinct = EvaluationIdentity.validatedDistinctOutcomes(sessionDate, body)
        val evaluationRows = buildEvaluationRows(distinct)
        val recommendationRows = buildRecommendationRows(sessionDate, distinct)
        val rejectedRowsRaw = buildRejectedEvaluationRows(sessionDate, distinct)
        val rejectedRows = prepareRejectedRowsForUpload(rejectedRowsRaw)

        fun outcomeWritePath(table: String): String {
            return when (table) {
                "ml_evaluation_outcomes" ->
                    "ml_evaluation_outcomes?on_conflict=snapshot_id,candidate_id,role"
                "ml_recommendation_outcomes" ->
                    "ml_recommendation_outcomes?on_conflict=snapshot_id,candidate_id,role"
                else -> table
            }
        }

        val shadowTeacherKeySet = shadowTeacherKeys.toSet()
        val canonicalKeySet = setOf("canonical_won")
        val attributionKeySet = setOf("session_date", "lane", "index_key", "trade_mode", "strategy_type")

        fun postOutcomeRowsWithFallback(
            table: String,
            fullRows: JSONArray,
            attempts: List<Pair<String, () -> JSONArray>>
        ): OutcomePostResult {
            for ((mode, buildRows) in attempts) {
                val rows = buildRows()
                if (rows.length() == 0) {
                    if (mode != "full") {
                        LogBuffer.add(
                            'W',
                            TAG,
                            "OUTCOME_FALLBACK_EMPTY_PAYLOAD: table=$table mode=$mode fullRows=${fullRows.length()}"
                        )
                    }
                    return OutcomePostResult(success = true, expectedRows = 0, mode = mode)
                }
                if (!postArrayToTableChunked(outcomeWritePath(table), rows)) continue
                if (mode == "full") return OutcomePostResult(success = true, expectedRows = rows.length(), mode = mode)
                LogBuffer.add(
                    'W',
                    TAG,
                    "S1_PRICE_INTEGRITY_FALLBACK_STRIPPED: table=$table mode=$mode rows=${fullRows.length()} persistedTarget=${rows.length()} migration_required_before_release"
                )
                return OutcomePostResult(success = true, expectedRows = rows.length(), mode = mode)
            }
            return OutcomePostResult(success = false, expectedRows = fullRows.length(), mode = "failed")
        }

        val evaluationWriteResult = postOutcomeRowsWithFallback(
            "ml_evaluation_outcomes",
            evaluationRows,
            listOf(
                "full" to { evaluationRows },
                "no_rejected_research" to { copyRowsExcluding(evaluationRows, skipRejectedResearch = true) },
                "no_shadow" to { copyRowsExcluding(evaluationRows, shadowTeacherKeySet) },
                "no_rejected_research_no_shadow" to {
                    copyRowsExcluding(evaluationRows, shadowTeacherKeySet, skipRejectedResearch = true)
                },
                "no_shadow_no_canonical" to {
                    copyRowsExcluding(evaluationRows, shadowTeacherKeySet + canonicalKeySet)
                },
                "no_rejected_research_no_shadow_no_canonical" to {
                    copyRowsExcluding(
                        evaluationRows,
                        shadowTeacherKeySet + canonicalKeySet,
                        skipRejectedResearch = true
                    )
                },
                "legacy" to {
                    copyRowsExcluding(evaluationRows, shadowTeacherKeySet + canonicalKeySet + attributionKeySet)
                },
                "no_rejected_research_legacy" to {
                    copyRowsExcluding(
                        evaluationRows,
                        shadowTeacherKeySet + canonicalKeySet + attributionKeySet,
                        skipRejectedResearch = true
                    )
                }
            )
        )
        val recommendationWriteResult = postOutcomeRowsWithFallback(
            "ml_recommendation_outcomes",
            recommendationRows,
            listOf(
                "full" to { recommendationRows },
                "no_rejected_research" to { recommendationRows },
                "no_shadow" to { copyRowsExcluding(recommendationRows, shadowTeacherKeySet) },
                "no_rejected_research_no_shadow" to { copyRowsExcluding(recommendationRows, shadowTeacherKeySet) },
                "no_shadow_no_canonical" to {
                    copyRowsExcluding(recommendationRows, shadowTeacherKeySet + canonicalKeySet)
                },
                "no_rejected_research_no_shadow_no_canonical" to {
                    copyRowsExcluding(recommendationRows, shadowTeacherKeySet + canonicalKeySet)
                },
                "legacy" to {
                    copyRowsExcluding(recommendationRows, shadowTeacherKeySet + canonicalKeySet + attributionKeySet)
                },
                "no_rejected_research_legacy" to {
                    copyRowsExcluding(recommendationRows, shadowTeacherKeySet + canonicalKeySet + attributionKeySet)
                }
            )
        )
        var rejectedWriteMode = if (rejectedRows.length() > 0) "separate_table" else "not_applicable"
        var rejectedWriteResult = if (rejectedRows.length() > 0) {
            val keyDiff = rejectedPayloadKeyDiff(rejectedRows)
            LogBuffer.add('I', TAG, "REJECTED_RESEARCH_PAYLOAD_AUDIT: rows=${rejectedRows.length()} $keyDiff")
            postArrayToTableChunkedDetailed(
                "ml_rejected_candidate_outcomes?on_conflict=id",
                rejectedRows,
                chunkSize = 100
            )
        } else {
            ArrayPostResult(success = true, table = "ml_rejected_candidate_outcomes")
        }
        if (rejectedRows.length() > 0 && !rejectedWriteResult.success && isMissingRejectedContextColumnError(rejectedWriteResult)) {
            val legacyRejectedRows = canonicalizeRows(rejectedRows, rejectedOutcomeLegacyColumns)
            rejectedWriteMode = "separate_table_context_stripped"
            LogBuffer.add(
                'W',
                TAG,
                "REJECTED_RESEARCH_CONTEXT_COLUMN_FALLBACK: rows=${rejectedRows.length()} stripping=iv_richness,width,prob_profit migration_required"
            )
            rejectedWriteResult = postArrayToTableChunkedDetailed(
                "ml_rejected_candidate_outcomes?on_conflict=id",
                legacyRejectedRows,
                chunkSize = 100
            )
        }

        val evaluationPersisted = countRows("ml_evaluation_outcomes", "session_date=eq.$sessionDate")
        val recommendationPersisted = countRows("ml_recommendation_outcomes", "session_date=eq.$sessionDate")
        val rejectedPersisted = if (rejectedRows.length() > 0) {
            countRows("ml_rejected_candidate_outcomes", "session_date=eq.$sessionDate")
        } else {
            0
        }
        val evaluationSaved = evaluationWriteResult.success && evaluationPersisted >= evaluationWriteResult.expectedRows
        val recommendationSaved = recommendationWriteResult.success &&
            (recommendationWriteResult.expectedRows == 0 ||
                recommendationPersisted >= recommendationWriteResult.expectedRows)
        val rejectedSaved = rejectedRows.length() == 0 ||
            (rejectedWriteResult.success && rejectedPersisted >= rejectedRows.length())
        // A locally completed evaluation is not a fully saved outcome if any
        // required companion output failed. Return explicit component state so
        // callers retry truthfully instead of reporting a misleading DONE.
        val success = evaluationSaved && recommendationSaved && rejectedSaved
        val baseMessage = when {
            evaluationSaved && recommendationSaved ->
                "Persisted $evaluationPersisted evaluation rows; $recommendationPersisted recommendation rows persisted separately. evalMode=${evaluationWriteResult.mode} recoMode=${recommendationWriteResult.mode}"
            evaluationSaved ->
                "Persisted $evaluationPersisted evaluation rows to Supabase; recommendation rows were not fully verified. evalMode=${evaluationWriteResult.mode} recoMode=${recommendationWriteResult.mode}"
            recommendationSaved ->
                "Persisted $recommendationPersisted recommendation rows to Supabase; evaluation rows were not saved. evalMode=${evaluationWriteResult.mode} recoMode=${recommendationWriteResult.mode}"
            else -> "Supabase persistence failed for evaluation outcomes."
        }
        val rejectedMessage = when {
            rejectedRows.length() == 0 ->
                " rejectedResearch=0/0 mode=not_applicable"
            rejectedSaved ->
                " rejectedResearch=$rejectedPersisted/${rejectedRows.length()} mode=$rejectedWriteMode"
            else -> {
                val status = rejectedWriteResult.code?.toString() ?: "exception"
                val detail = rejectedWriteResult.errorBody
                    ?.replace(Regex("\\s+"), " ")
                    ?.take(500)
                    ?: rejectedWriteResult.exceptionMessage?.take(500)
                    ?: "unknown_error"
                val keyDiff = rejectedPayloadKeyDiff(rejectedRows)
                val warning = " REJECTED_RESEARCH_SAVE_FAILED expected=${rejectedRows.length()} persisted=$rejectedPersisted " +
                    "table=ml_rejected_candidate_outcomes status=$status chunk=${rejectedWriteResult.failedChunkIndex ?: 0}/${rejectedWriteResult.totalChunks} " +
                    "$keyDiff error=$detail"
                LogBuffer.add('E', TAG, warning.trim())
                Log.e(TAG, warning.trim())
                warning
            }
        }
        val message = baseMessage + rejectedMessage

        return EvaluationSaveResult(
            success = success,
            producedCount = body.length(),
            persistedCount = evaluationPersisted + rejectedPersisted,
            primaryPersistedCount = recommendationPersisted,
            evaluationPersistedCount = evaluationPersisted,
            message = message,
            rejectedPersistedCount = rejectedPersisted,
            rejectedExpectedCount = rejectedRows.length(),
            rejectedSaveMode = if (rejectedSaved) rejectedWriteMode else "failed",
            evaluationSaved = evaluationSaved,
            recommendationSaved = recommendationSaved,
            rejectedSaved = rejectedSaved
        )
    }


    data class OutcomeIdentityReadback(
        val ok: Boolean,
        val compositeKeys: Set<String> = emptySet(),
        val recommendationCompositeKeys: Set<String> = emptySet(),
        val pagesFetched: Int = 0,
        val status: String = "",
        val error: String? = null,
        val httpStatus: Int? = null,
        val failedPage: Int? = null,
        /** b513: which reader failed, with privacy-safe classification; null on success. */
        val failure: EvaluationReadbackDiagnostics.Failure? = null,
        /** b513: created_at upper bound shared by every stage and every bounded retry attempt. */
        val cutoffIso: String? = null,
        val attempts: Int = 1
    )

    /**
     * Exact post-upsert identity proof for Batch C.
     * Reads snapshot_id+candidate_id+role with fail-closed pagination.
     * Aggregate session counts are intentionally not used here.
     * Injectable via [pageFetchSeam] for unit tests — never writes.
     * b513: all three readers share ONE frozen created_at cutoff, and every failure names its stage/table/page and a
     * nonblank classification (see [EvaluationReadbackDiagnostics]).
     */
    fun readEvaluationOutcomeIdentityKeys(
        sessionDate: String,
        includeRejected: Boolean = false,
        cutoffIso: String? = null
    ): OutcomeIdentityReadback {
        val date = sessionDate.trim()
        if (date.isEmpty()) {
            return OutcomeIdentityReadback(ok = false, status = "invalid_session", error = "empty_session_date")
        }
        val cutoff = cutoffIso ?: exportFreezeCutoffIso()
        fun stageFailure(stage: String, table: String, paged: JSONObject, pagesBefore: Int,
                         evalKeys: Set<String> = emptySet(), recoKeys: Set<String> = emptySet()): OutcomeIdentityReadback {
            val f = EvaluationReadbackDiagnostics.fromPaged(stage, table, date, paged)
            return OutcomeIdentityReadback(
                ok = false, compositeKeys = evalKeys, recommendationCompositeKeys = recoKeys,
                pagesFetched = pagesBefore + paged.optInt("pages_fetched", 0),
                status = paged.optString("status", "").ifBlank { "unknown" },
                error = f.line(), httpStatus = f.httpStatus, failedPage = f.failedPage, failure = f, cutoffIso = cutoff
            )
        }
        // Column projection travels in the filter query string (PostgREST select=).
        val evalFilter = "session_date=eq.$date&select=snapshot_id,candidate_id,role"
        val evalPaged = selectAllPages(
            table = "ml_evaluation_outcomes",
            filter = evalFilter,
            order = "snapshot_id.asc,candidate_id.asc,role.asc,id.asc",
            pageSize = 500,
            maxPages = 40,
            freezeCutoffIso = cutoff
        )
        val evalStatus = evalPaged.optString("status", "")
        if (evalStatus !in setOf("complete", "empty")) {
            return stageFailure(EvaluationReadbackDiagnostics.STAGE_EVALUATION, "ml_evaluation_outcomes", evalPaged, 0)
        }
        val evalPages = evalPaged.optInt("pages_fetched", 0)
        val evalKeys = linkedSetOf<String>()
        val evalRows = evalPaged.optJSONArray("rows") ?: JSONArray()
        for (i in 0 until evalRows.length()) {
            val row = evalRows.optJSONObject(i) ?: continue
            EvaluationIdentityCoverage.fromRowOrNull(row)?.let { evalKeys.add(it.encoded()) }
        }

        // Companion recommendation identities — fail closed on page errors, but an
        // empty companion table is allowed when no recommendation rows were expected.
        // Only chosen (primary) rows are required from the companion table.
        // Secondary identities are already proven above against ml_evaluation_outcomes.
        // Reading the full companion menu can time out while sorting historical
        // rows (57014); the session_date+role index serves this bounded proof.
        val recoFilter = "session_date=eq.$date&role=eq.primary&select=snapshot_id,candidate_id,role"
        val recoPaged = selectAllPages(
            table = "ml_recommendation_outcomes",
            filter = recoFilter,
            order = "snapshot_id.asc,candidate_id.asc,role.asc,id.asc",
            pageSize = 500,
            maxPages = 40,
            freezeCutoffIso = cutoff
        )
        val recoStatus = recoPaged.optString("status", "")
        if (recoStatus !in setOf("complete", "empty")) {
            // Missing recommendation table is not auto-OK — only exact missing-table
            // codes may be treated as empty companion when evaluation rows exist.
            val code = recoPaged.opt("postgrest_code")?.toString()
            val missingTable = code.equals("PGRST205", true) || code.equals("42P01", true)
            if (recoStatus == "incomplete_error" || recoStatus == "incomplete_truncated" || !missingTable) {
                return stageFailure(EvaluationReadbackDiagnostics.STAGE_PRIMARY_COMPANION, "ml_recommendation_outcomes",
                    recoPaged, evalPages, evalKeys)
            }
        }
        val recoPages = recoPaged.optInt("pages_fetched", 0)
        val recoKeys = linkedSetOf<String>()
        val recoRows = recoPaged.optJSONArray("rows") ?: JSONArray()
        for (i in 0 until recoRows.length()) {
            val row = recoRows.optJSONObject(i) ?: continue
            EvaluationIdentityCoverage.fromRowOrNull(row)?.let { recoKeys.add(it.encoded()) }
        }
        var rejectedPages = 0
        if (includeRejected) {
            val rejectedPaged = selectAllPages(
                table = "ml_rejected_candidate_outcomes", filter = evalFilter,
                order = "snapshot_id.asc,candidate_id.asc,role.asc,id.asc", pageSize = 500, maxPages = 40,
                freezeCutoffIso = cutoff
            )
            rejectedPages = rejectedPaged.optInt("pages_fetched", 0)
            val rejectedStatus = rejectedPaged.optString("status", "")
            if (rejectedStatus !in setOf("complete", "empty")) {
                return stageFailure(EvaluationReadbackDiagnostics.STAGE_REJECTED, "ml_rejected_candidate_outcomes",
                    rejectedPaged, evalPages + recoPages, evalKeys, recoKeys)
            }
            val rows = rejectedPaged.optJSONArray("rows") ?: JSONArray()
            for (i in 0 until rows.length()) {
                rows.optJSONObject(i)?.let { row ->
                    EvaluationIdentityCoverage.fromRowOrNull(row)?.let { evalKeys.add(it.encoded()) }
                }
            }
        }
        return OutcomeIdentityReadback(
            ok = true,
            compositeKeys = evalKeys,
            recommendationCompositeKeys = recoKeys,
            pagesFetched = evalPages + recoPages + rejectedPages,
            status = evalStatus,
            cutoffIso = cutoff
        )
    }

    /** b513 test seam for the bounded-retry backoff; null = Thread.sleep. */
    internal var readbackSleepSeam: ((Long) -> Unit)? = null

    /**
     * b513 bounded read-back: retries ONLY transient classifications (statement timeout, 429, 5xx, transport), at most
     * [maxAttempts] times, re-reading the SAME frozen cutoff. Never recomputes or re-uploads anything; never writes.
     */
    fun readEvaluationOutcomeIdentityKeysBounded(
        sessionDate: String,
        includeRejected: Boolean = false,
        cutoffIso: String? = null,
        maxAttempts: Int = 3,
        backoffMs: Long = 2_000L,
        onAttemptFailed: ((attempt: Int, failure: EvaluationReadbackDiagnostics.Failure?) -> Unit)? = null
    ): OutcomeIdentityReadback {
        val cutoff = cutoffIso ?: exportFreezeCutoffIso()
        val attemptsMax = maxAttempts.coerceIn(1, 5)
        var last: OutcomeIdentityReadback? = null
        for (attempt in 1..attemptsMax) {
            val rb = readEvaluationOutcomeIdentityKeys(sessionDate, includeRejected, cutoff).copy(attempts = attempt)
            if (rb.ok) return rb
            last = rb
            onAttemptFailed?.invoke(attempt, rb.failure)
            val transient = rb.failure?.retryable == true
            if (!transient || attempt == attemptsMax) break
            val delay = backoffMs * attempt
            (readbackSleepSeam ?: { ms -> Thread.sleep(ms) })(delay)
        }
        return last!!
    }

    fun fetchRecentEvaluationOutcomes(limit: Int = 1000): JSONArray {
        val shadowRows = normalizeShadowOutcomeRows(
            select("ml_evaluation_outcomes_s1", null, "effective_session_date.desc,created_at.desc", limit)
        )
        if (shadowRows.length() > 0) return shadowRows
        val evaluationRows = normalizeLegacyOutcomeRows(select("ml_evaluation_outcomes", null, "created_at.desc", limit))
        if (evaluationRows.length() > 0) return evaluationRows
        return normalizeLegacyOutcomeRows(select("ml_decisions", null, "created_at.desc", limit))
    }

    /**
     * Injectable page seam for tests — production uses selectPage.
     * Returning a non-success status must never be coerced to empty-success.
     */
    @Volatile
    internal var pageFetchSeam: ((table: String, filter: String?, order: String?, limit: Int?, offset: Int?) -> PageResult)? = null

    internal fun resetPageFetchSeam() {
        pageFetchSeam = null
    }

    private fun selectPageViaSeam(
        table: String,
        filter: String? = null,
        order: String? = null,
        limit: Int? = null,
        offset: Int? = null
    ): PageResult {
        val seam = pageFetchSeam
        return if (seam != null) seam(table, filter, order, limit, offset)
        else selectPage(table, filter, order, limit, offset)
    }

    internal fun preservePageFailure(fetched: PageResult): PageResult {
        return PageResult(
            status = fetched.status,
            httpCode = fetched.httpCode,
            error = fetched.error,
            body = fetched.body,
            exceptionClass = fetched.exceptionClass
        )
    }


    /**
     * R3.4: Permit table fallback ONLY for exact missing-table / schema-cache codes.
     * Never for generic 400/404, bad column/order, auth, timeout, parse, or transport.
     */
    internal fun extractPostgrestCode(page: PageResult): String? {
        val body = page.body ?: page.error ?: return null
        // Only a top-level PostgREST error code can authorize schema fallback.
        // A regex would also match arbitrary nested/user payloads such as
        // {"details":{"code":"PGRST205"}}, which is not an error contract.
        return try {
            JSONObject(body).optString("code", "")
                .trim()
                .takeIf { it.matches(Regex("^[A-Za-z0-9]+$")) }
        } catch (_: Exception) {
            null
        }
    }

    internal fun isExactMissingTableError(page: PageResult): Boolean {
        val code = extractPostgrestCode(page)?.uppercase()
        // Structured PostgREST/Postgres code only. Message-text heuristics can
        // misclassify bad columns, proxies, or translated errors as a missing
        // table and silently change the authoritative dataset.
        return code == "PGRST205" || code == "42P01"
    }

    /** Freeze export boundary before page 0. */
    internal fun exportFreezeCutoffIso(): String =
        java.time.Instant.now().toString()

    internal fun withCreatedAtFreeze(filter: String?, cutoffIso: String): String {
        val freeze = "created_at=lte.$cutoffIso"
        return if (filter.isNullOrBlank()) freeze else "$filter&$freeze"
    }

    /**
     * Multi-page evaluation-outcome export via typed page API.
     * Explicit preferred source; network/parse errors ⇒ incomplete_error (no table fallback).
     * Residual limitation: offset pagination with frozen cutoff; prefer keyset when available.
     */
    fun fetchRecentEvaluationOutcomesPaged(
        pageSize: Int = 500,
        maxPages: Int = 20,
        cutoffIso: String? = null,
    ): JSONObject {
        val safePage = if (pageSize > 0) pageSize else 500
        val safeMax = if (maxPages > 0) maxPages else 1
        val cutoff = cutoffIso ?: exportFreezeCutoffIso()
        // Preferred source first. Fallback only on exact missing-table codes — never on network error.
        val candidates = listOf(
            Triple("ml_evaluation_outcomes_s1", null as String?, "effective_session_date.desc,created_at.desc,id.asc"),
            Triple("ml_evaluation_outcomes", null, "created_at.desc,id.asc"),
            Triple("ml_decisions", null, "created_at.desc,id.asc")
        )
        var lastEmptyTable: String? = null
        var selectionReason = "none"
        for ((table, baseFilter, order) in candidates) {
            val filter = withCreatedAtFreeze(baseFilter, cutoff)
            val first = selectPageViaSeam(table, filter, order, safePage, 0)
            if (first.status != "success") {
                if (isExactMissingTableError(first)) {
                    selectionReason = "schema_unavailable:$table"
                    lastEmptyTable = table
                    continue // exact missing-table codes only
                }
                // Network / parse / cancelled / generic 400/404 / auth — never fall through.
                return JSONObject()
                    .put("rows", JSONArray())
                    .put("source_table", table)
                    .put("pages_fetched", 1)
                    .put("page_size", safePage)
                    .put("max_pages", safeMax)
                    .put("returned", 0)
                    .put("truncated_at_max_pages", false)
                    .put("page_error", first.error ?: first.status)
                    .put("page_error_status", first.status)
                    .put("http_status", first.httpCode ?: JSONObject.NULL)
                    .put("postgrest_code", extractPostgrestCode(first) ?: JSONObject.NULL)
                    .put("failed_page", 0)
                    .put("selection_reason", "preferred_source_error_no_fallback")
                    .put("order", order)
                    .put("cursor_mode", "frozen_offset")
                    .put("export_cutoff", cutoff)
                    .put("status", "incomplete_error")
            }
            if (first.rows.length() == 0) {
                return JSONObject()
                    .put("rows", JSONArray())
                    .put("source_table", table)
                    .put("pages_fetched", 1)
                    .put("page_size", safePage)
                    .put("max_pages", safeMax)
                    .put("returned", 0)
                    .put("truncated_at_max_pages", false)
                    .put("selection_reason", "authoritative_empty:$table")
                    .put("order", order)
                    .put("cursor_mode", "frozen_offset")
                    .put("export_cutoff", cutoff)
                    .put("status", "empty")
            }
            selectionReason = "preferred_or_fallback:$table"
            val all = JSONArray()
            for (i in 0 until first.rows.length()) first.rows.optJSONObject(i)?.let(all::put)
            var pagesFetched = 1
            var truncated = false
            var pageError: String? = null
            var pageErrorStatus: String? = null
            var failedPage: Int? = null
            if (first.rows.length() >= safePage) {
                for (pageIndex in 1 until safeMax) {
                    val page = selectPageViaSeam(table, filter, order, safePage, pageIndex * safePage)
                    pagesFetched += 1
                    if (page.status != "success") {
                        pageError = page.error ?: page.status
                        pageErrorStatus = page.status
                        failedPage = pageIndex
                        break
                    }
                    for (i in 0 until page.rows.length()) page.rows.optJSONObject(i)?.let(all::put)
                    if (page.rows.length() < safePage) break
                    if (pageIndex == safeMax - 1) truncated = true
                }
            }
            if (pageErrorStatus != null) {
                return JSONObject()
                    .put("rows", all) // partial retained for diagnostics only
                    .put("source_table", table)
                    .put("pages_fetched", pagesFetched)
                    .put("page_size", safePage)
                    .put("max_pages", safeMax)
                    .put("returned", all.length())
                    .put("truncated_at_max_pages", false)
                    .put("page_error", pageError)
                    .put("page_error_status", pageErrorStatus)
                    .put("failed_page", failedPage)
                    .put("selection_reason", selectionReason)
                    .put("order", order)
                    .put("cursor_mode", "frozen_offset")
                    .put("export_cutoff", cutoff)
                    .put("status", "incomplete_error")
            }
            val normalized = if (table == "ml_evaluation_outcomes_s1") {
                normalizeShadowOutcomeRows(all)
            } else {
                normalizeLegacyOutcomeRows(all)
            }
            return JSONObject()
                .put("rows", normalized)
                .put("source_table", table)
                .put("pages_fetched", pagesFetched)
                .put("page_size", safePage)
                .put("max_pages", safeMax)
                .put("returned", normalized.length())
                .put("truncated_at_max_pages", truncated)
                .put("selection_reason", selectionReason)
                .put("order", order)
                .put("cursor_mode", "frozen_offset")
                .put("export_cutoff", cutoff)
                .put(
                    "status",
                    when {
                        normalized.length() == 0 -> "empty"
                        truncated -> "incomplete_truncated"
                        else -> "complete"
                    }
                )
        }
        return JSONObject()
            .put("rows", JSONArray())
            .put("source_table", lastEmptyTable ?: "none")
            .put("pages_fetched", if (lastEmptyTable != null) 1 else 0)
            .put("page_size", safePage)
            .put("max_pages", safeMax)
            .put("returned", 0)
            .put("truncated_at_max_pages", false)
            .put("selection_reason", selectionReason)
            .put("cursor_mode", "frozen_offset")
            .put("export_cutoff", cutoff)
            .put("status", "empty")
    }

    fun fetchRecentBrainSnapshotsPaged(
        pageSize: Int = 500,
        maxPages: Int = 20,
        cutoffIso: String? = null,
    ): JSONObject {
        val safePage = if (pageSize > 0) pageSize else 500
        val safeMax = if (maxPages > 0) maxPages else 1
        val cutoff = cutoffIso ?: exportFreezeCutoffIso()
        val order = "poll_ts.desc,id.asc"
        val table = "ml_brain_snapshots"
        val frozenFilter = withCreatedAtFreeze(null, cutoff)
        val out = JSONArray()
        var pagesFetched = 0
        var truncated = false
        for (pageIndex in 0 until safeMax) {
            val page = selectPageViaSeam(table, frozenFilter, order, safePage, pageIndex * safePage)
            pagesFetched += 1
            if (page.status != "success") {
                return JSONObject()
                    .put("rows", out)
                    .put("pages_fetched", pagesFetched)
                    .put("page_size", safePage)
                    .put("max_pages", safeMax)
                    .put("returned", out.length())
                    .put("truncated_at_max_pages", false)
                    .put("page_error", page.error ?: page.status)
                    .put("page_error_status", page.status)
                    .put("failed_page", pageIndex)
                    .put("source_table", table)
                    .put("order", order)
                    .put("cursor_mode", "frozen_offset")
                    .put("export_cutoff", cutoff)
                    .put("status", "incomplete_error")
            }
            if (page.rows.length() == 0) break
            for (i in 0 until page.rows.length()) page.rows.optJSONObject(i)?.let(out::put)
            if (page.rows.length() < safePage) {
                truncated = false
                break
            }
            if (pageIndex == safeMax - 1) truncated = true
        }
        return JSONObject()
            .put("rows", out)
            .put("pages_fetched", pagesFetched)
            .put("page_size", safePage)
            .put("max_pages", safeMax)
            .put("returned", out.length())
            .put("truncated_at_max_pages", truncated)
            .put("source_table", table)
            .put("order", order)
            .put("cursor_mode", "frozen_offset")
            .put("export_cutoff", cutoff)
            .put(
                "status",
                when {
                    out.length() == 0 -> "empty"
                    truncated -> "incomplete_truncated"
                    else -> "complete"
                }
            )
    }

    fun fetchEvaluationOutcomesForDate(sessionDate: String, limit: Int = 5000): JSONArray {
        val filter = "session_date=eq.$sessionDate"
        val shadowRows = normalizeShadowOutcomeRows(
            select("ml_evaluation_outcomes_s1", "effective_session_date=eq.$sessionDate", "created_at.desc", limit)
        )
        if (shadowRows.length() > 0) return shadowRows
        val evaluationRows = normalizeLegacyOutcomeRows(select("ml_evaluation_outcomes", filter, "created_at.desc", limit))
        if (evaluationRows.length() > 0) return evaluationRows
        val legacyRows = normalizeLegacyOutcomeRows(select("ml_decisions", filter, "created_at.desc", limit))
        if (legacyRows.length() > 0) return legacyRows
        return JSONArray()
    }

    /** Row source seam (table, filter, order, limit); production uses [select]. R4: lets tests drive the real fetch path. */
    internal fun interface OutcomeRowSource {
        fun rows(table: String, filter: String, order: String, limit: Int): JSONArray
    }

    private val liveOutcomeRowSource = OutcomeRowSource { t, f, o, l -> select(t, f, o, l) }

    private fun fetchAttributedRecommendationOutcomes(sessionDate: String, limit: Int = 1000): JSONArray =
        fetchAttributedRecommendationOutcomes(sessionDate, limit, liveOutcomeRowSource)

    internal fun fetchAttributedRecommendationOutcomes(sessionDate: String, limit: Int, source: OutcomeRowSource): JSONArray {
        val filter = "session_date=eq.$sessionDate&snapshot_id=not.is.null"
        val shadowRows = normalizeShadowOutcomeRows(
            source.rows("ml_recommendation_outcomes_s1", "effective_session_date=eq.$sessionDate", "created_at.desc", limit)
        )
        // R3: shadow presence must never short-circuit the canonical fetch; the
        // count contract excludes s1_shadow rows, so canonical rows are always fetched.
        return mergeShadowWithCanonical(shadowRows, fetchCanonicalAttributedOutcomes(filter, limit, source))
    }

    internal fun mergeShadowWithCanonical(shadowRows: JSONArray, canonicalRows: JSONArray): JSONArray {
        if (shadowRows.length() == 0) return canonicalRows
        val out = JSONArray()
        for (i in 0 until canonicalRows.length()) out.put(canonicalRows.opt(i))
        for (i in 0 until shadowRows.length()) out.put(shadowRows.opt(i))
        return out
    }

    /** Prior display preference: shadow rows only when any exist, else canonical. */
    internal fun researchDisplayRows(merged: JSONArray): JSONArray {
        val shadow = JSONArray()
        for (i in 0 until merged.length()) {
            val r = merged.optJSONObject(i) ?: continue
            if (r.optString("source_table", "") == "s1_shadow") shadow.put(r)
        }
        return if (shadow.length() > 0) shadow else merged
    }

    private fun fetchCanonicalAttributedOutcomes(filter: String, limit: Int, source: OutcomeRowSource): JSONArray {
        val rows = normalizeLegacyOutcomeRows(source.rows("ml_recommendation_outcomes", filter, "created_at.desc", limit))
        if (rows.length() > 0) {
            var hasNonPrimary = false
            for (i in 0 until rows.length()) {
                val role = rows.optJSONObject(i)?.optString("role", "primary") ?: "primary"
                if (!role.equals("primary", ignoreCase = true)) {
                    hasNonPrimary = true
                    break
                }
            }
            if (hasNonPrimary) return rows
        }
        val evalRows = normalizeLegacyOutcomeRows(source.rows("ml_evaluation_outcomes", filter, "created_at.desc", limit))
        if (evalRows.length() > 0) return evalRows
        // R4: primary-only recommendation rows are the fallback; never discard them.
        return rows
    }

    private fun normalizeLegacyOutcomeRows(rows: JSONArray): JSONArray {
        for (i in 0 until rows.length()) {
            rows.optJSONObject(i)?.let(::sanitizeFailedIntegrityTeacherRow)
        }
        return rows
    }

    private fun normalizeShadowOutcomeRows(rows: JSONArray): JSONArray {
        val out = JSONArray()
        for (i in 0 until rows.length()) {
            val src = rows.optJSONObject(i) ?: continue
            val row = JSONObject(src.toString())
            if (!src.isNull("effective_session_date")) row.put("session_date", src.opt("effective_session_date"))
            if (!src.isNull("new_sim_pnl_h2")) row.put("sim_pnl_h2", src.opt("new_sim_pnl_h2"))
            if (!src.isNull("new_outcome_h2")) row.put("outcome_h2", src.opt("new_outcome_h2"))
            if (!src.isNull("new_canonical_won")) row.put("canonical_won", src.opt("new_canonical_won"))
            if (!src.isNull("new_price_integrity")) row.put("price_integrity", src.opt("new_price_integrity"))
            if (!src.isNull("new_h2_price_integrity_reason")) row.put("h2_price_integrity_reason", src.opt("new_h2_price_integrity_reason"))
            if (!src.isNull("new_raw_data_status")) row.put("raw_data_status", src.opt("new_raw_data_status"))
            if (!src.isNull("new_teacher_success")) row.put("is_success", src.opt("new_teacher_success"))
            if (!src.isNull("new_teacher_expectancy_r")) row.put("r_multiple", src.opt("new_teacher_expectancy_r"))
            row.put("source_table", "s1_shadow")
            out.put(row)
        }
        return out
    }

    fun fetchEvaluationLaneSummary(
        sessionDate: String,
        limit: Int = 1000,
        ledgerGate: TrainingLabelCountContract.LedgerGate = TrainingLabelCountContract.LedgerGate(null, null)
    ): JSONObject {
        // R3: merged = canonical + shadow; training contract always sees canonical rows.
        val mergedAttributedRows = fetchAttributedRecommendationOutcomes(sessionDate, limit)
        // Research/menu aggregates keep the prior source preference (shadow when present).
        val attributedRecommendationRows = researchDisplayRows(mergedAttributedRows)
        val rows = if (attributedRecommendationRows.length() > 0) {
            attributedRecommendationRows
        } else {
            fetchRecentEvaluationOutcomes(limit)
        }
        val todayRows = if (attributedRecommendationRows.length() > 0) {
            attributedRecommendationRows
        } else {
            filterRowsByIstSessionDate(rows, sessionDate)
        }
        val lanes = linkedMapOf(
            "NF_intraday" to intArrayOf(0, 0, 0),
            "NF_swing" to intArrayOf(0, 0, 0),
            "BNF_intraday" to intArrayOf(0, 0, 0),
            "BNF_swing" to intArrayOf(0, 0, 0)
        )
        val primaryLegacyLanes = linkedMapOf(
            "NF_intraday" to intArrayOf(0, 0, 0),
            "NF_swing" to intArrayOf(0, 0, 0),
            "BNF_intraday" to intArrayOf(0, 0, 0),
            "BNF_swing" to intArrayOf(0, 0, 0)
        )
        val teacherLaneAggregates = linkedMapOf(
            "NF_intraday" to mutableListOf<JSONObject>(),
            "NF_swing" to mutableListOf<JSONObject>(),
            "BNF_intraday" to mutableListOf<JSONObject>(),
            "BNF_swing" to mutableListOf<JSONObject>()
        )
        val teacherBucketAggregates = linkedMapOf<String, MutableList<JSONObject>>()
        val recommendationMixLanes = linkedMapOf(
            "NF_intraday" to intArrayOf(0, 0, 0),
            "NF_swing" to intArrayOf(0, 0, 0),
            "BNF_intraday" to intArrayOf(0, 0, 0),
            "BNF_swing" to intArrayOf(0, 0, 0)
        )

        fun normalizeWon(value: Any?): Int? = when (value) {
            is Boolean -> if (value) 1 else 0
            is Number -> {
                val n = value.toInt()
                if (n == 0 || n == 1) n else null
            }
            is String -> when (value.trim().lowercase(Locale.US)) {
                "1", "true", "yes" -> 1
                "0", "false", "no" -> 0
                else -> null
            }
            else -> null
        }

        fun normalizeBool(value: Any?): Boolean? = when (value) {
            is Boolean -> value
            is Number -> when (value.toInt()) {
                1 -> true
                0 -> false
                else -> null
            }
            is String -> when (value.trim().lowercase(Locale.US)) {
                "1", "true", "yes" -> true
                "0", "false", "no" -> false
                else -> null
            }
            else -> null
        }

        fun normalizeDouble(value: Any?): Double? = when (value) {
            is Number -> value.toDouble()
            is String -> value.toDoubleOrNull()
            else -> null
        }

        fun buildTeacherSummary(items: List<JSONObject>): JSONObject =
            TeacherReportingSummary.build(items)

        var attributedRows = 0
        var teacherRows = 0
        var primaryLegacyRows = 0
        var primaryLegacyLabeled = 0
        var primaryLegacyWins = 0
        var rejectedResearchRows = 0
        for (i in 0 until todayRows.length()) {
            val row = todayRows.optJSONObject(i) ?: continue
            val role = row.optString("role", "").trim().lowercase(Locale.US)
            if (role == "rejected") {
                rejectedResearchRows += 1
                continue
            }
            val lane = row.optString("lane", "").trim()
            val bucket = lanes[lane] ?: continue
            bucket[0] += 1 // rows
            attributedRows += 1
            val mixBucket = recommendationMixLanes[lane]
            if (mixBucket != null) {
                mixBucket[0] += 1
                when (role) {
                    "primary" -> mixBucket[1] += 1
                    "secondary" -> mixBucket[2] += 1
                }
            }
            val isPrimaryLike = role != "secondary" && role != "rejected"
            val won = normalizeWon(
                when {
                    !row.isNull("canonical_won") -> row.opt("canonical_won")
                    !row.isNull("outcome_h2") -> row.opt("outcome_h2")
                    !row.isNull("won") -> row.opt("won")
                    else -> null
                }
            )
            if (won == 0 || won == 1) {
                bucket[1] += 1 // labeled
                if (won == 1) bucket[2] += 1 // wins
            }
            if (isPrimaryLike) {
                val legacyBucket = primaryLegacyLanes[lane]
                if (legacyBucket != null) {
                    legacyBucket[0] += 1
                    primaryLegacyRows += 1
                    if (won == 0 || won == 1) {
                        legacyBucket[1] += 1
                        primaryLegacyLabeled += 1
                        if (won == 1) {
                            legacyBucket[2] += 1
                            primaryLegacyWins += 1
                        }
                    }
                }
            }

            if (TeacherReportingSummary.isChosenTeacherRow(row)) {
                teacherRows += 1
                teacherLaneAggregates[lane]?.add(row)
                val strategyType = row.optString("strategy_type", "unknown").ifBlank { "unknown" }
                val regimeBucket = row.optString("regime_bucket", "unknown").ifBlank { "unknown" }
                val bucketKey = "$lane|$strategyType|$regimeBucket"
                teacherBucketAggregates.getOrPut(bucketKey) { mutableListOf() }.add(row)
            }
        }

        val lanesJson = JSONObject()
        for ((key, counts) in lanes) {
            lanesJson.put(
                key,
                JSONObject()
                    .put("rows", counts[0])
                    .put("labeled", counts[1])
                    .put("wins", counts[2])
            )
        }

        val primaryLegacyJson = JSONObject()
        for ((key, counts) in primaryLegacyLanes) {
            val winRatePct = if (counts[1] > 0) {
                String.format(Locale.US, "%.2f", (counts[2] * 100.0) / counts[1]).toDouble()
            } else {
                0.0
            }
            primaryLegacyJson.put(
                key,
                JSONObject()
                    .put("rows", counts[0])
                    .put("labeled", counts[1])
                    .put("wins", counts[2])
                    .put("winRatePct", winRatePct)
            )
        }

        val teacherLanesJson = JSONObject()
        for ((key, items) in teacherLaneAggregates) {
            teacherLanesJson.put(key, buildTeacherSummary(items))
        }

        val teacherBucketsJson = JSONObject()
        var tradeableBucketCount = 0
        for ((key, items) in teacherBucketAggregates) {
            val bucketSummary = buildTeacherSummary(items)
            if (bucketSummary.optBoolean("worthTrading", false)) tradeableBucketCount += 1
            teacherBucketsJson.put(key, bucketSummary)
        }

        val teacherSummary = buildTeacherSummary(
            teacherLaneAggregates.values.flatten()
        )
            .put("labelVersion", TeacherTruthConfig.LABEL_VERSION)
            .put("bucketCount", teacherBucketAggregates.size)
            .put("tradeableBucketCount", tradeableBucketCount)
            .put("scope", "primary_only_shadow")

        val comparisonLanesJson = JSONObject()
        for ((key, legacy) in primaryLegacyLanes) {
            val teacherLane = teacherLanesJson.optJSONObject(key) ?: JSONObject()
            val legacyWinRatePct = if (legacy[1] > 0) {
                String.format(Locale.US, "%.2f", (legacy[2] * 100.0) / legacy[1]).toDouble()
            } else {
                0.0
            }
            val teacherSuccessRatePct = teacherLane.optDouble("successRatePct", 0.0)
            comparisonLanesJson.put(
                key,
                JSONObject()
                    .put("legacyRows", legacy[0])
                    .put("legacyLabeled", legacy[1])
                    .put("legacyWins", legacy[2])
                    .put("legacyWinRatePct", legacyWinRatePct)
                    .put("teacherRows", teacherLane.optInt("rows", 0))
                    .put("teacherSuccesses", teacherLane.optInt("successes", 0))
                    .put("teacherSuccessRatePct", teacherSuccessRatePct)
                    .put("teacherExpectancyR", teacherLane.optDouble("expectancyR", 0.0))
                    .put("teacherBreakEvenWinRatePct", teacherLane.optDouble("breakEvenWinRatePct", 0.0))
                    .put("teacherWorthTrading", teacherLane.optBoolean("worthTrading", false))
                    .put(
                        "winRateDeltaPts",
                        String.format(Locale.US, "%.2f", teacherSuccessRatePct - legacyWinRatePct).toDouble()
                    )
            )
        }

        val primaryLegacyWinRatePct = if (primaryLegacyLabeled > 0) {
            String.format(Locale.US, "%.2f", (primaryLegacyWins * 100.0) / primaryLegacyLabeled).toDouble()
        } else {
            0.0
        }
        val comparisonSummaryJson = JSONObject()
            .put("legacyPrimaryRows", primaryLegacyRows)
            .put("legacyPrimaryLabeled", primaryLegacyLabeled)
            .put("legacyPrimaryWins", primaryLegacyWins)
            .put("legacyWinRatePct", primaryLegacyWinRatePct)
            .put("teacherPrimaryRows", teacherSummary.optInt("rows", 0))
            .put("teacherSuccesses", teacherSummary.optInt("successes", 0))
            .put("teacherSuccessRatePct", teacherSummary.optDouble("successRatePct", 0.0))
            .put("teacherExpectancyR", teacherSummary.optDouble("expectancyR", 0.0))
            .put("teacherBreakEvenWinRatePct", teacherSummary.optDouble("breakEvenWinRatePct", 0.0))
            .put("teacherWorthTrading", teacherSummary.optBoolean("worthTrading", false))
            .put(
                "winRateDeltaPts",
                String.format(
                    Locale.US,
                    "%.2f",
                    teacherSummary.optDouble("successRatePct", 0.0) - primaryLegacyWinRatePct
                ).toDouble()
            )
            .put("scope", "primary_only_old_vs_teacher_shadow")

        val recommendationMixJson = JSONObject()
        for ((key, counts) in recommendationMixLanes) {
            recommendationMixJson.put(
                key,
                JSONObject()
                    .put("rows", counts[0])
                    .put("primaryRows", counts[1])
                    .put("secondaryRows", counts[2])
            )
        }

        // Training progress uses only the documented chosen-primary contract.
        // `lanes` below still counts primary+secondary rows and is research/menu scope only.
        val trainingLabelProgress = TrainingLabelCountContract.build(
            if (mergedAttributedRows.length() > 0) mergedAttributedRows else todayRows,
            sessionDate,
            ledgerGate,
            if (mergedAttributedRows.length() > 0) TrainingLabelCountContract.SCOPE_SESSION_ATTRIBUTED
            else TrainingLabelCountContract.SCOPE_RECENT_FALLBACK
        )

        return JSONObject()
            .put("session_date", sessionDate)
            .put("training_label_progress", trainingLabelProgress)
            .put("lanes_scope", "primary_and_secondary_research_rows_not_training_labels")
            .put("rowsFetched", rows.length())
            .put("rowsToday", todayRows.length())
            .put("attributedRows", attributedRows)
            .put("rejectedResearchRows", rejectedResearchRows)
            .put("primary_legacy_lanes", primaryLegacyJson)
            .put("recommendation_mix_lanes", recommendationMixJson)
            .put("teacherRows", teacherRows)
            .put("lanes", lanesJson)
            .put("teacher_lanes", teacherLanesJson)
            .put("teacher_summary", teacherSummary)
            .put("teacher_buckets", teacherBucketsJson)
            .put("comparison_lanes", comparisonLanesJson)
            .put("comparison_summary", comparisonSummaryJson)
    }

    fun fetchRecentBrainSnapshots(limit: Int = 200): JSONArray {
        return fetchArrayFromTables(
            listOf(
                "ml_brain_snapshots?select=*&order=poll_ts.desc&limit=$limit"
            )
        )
    }

    fun fetchNf50ConstituentRows(): JSONArray {
        val tableRows = fetchArrayFromTables(
            listOf(
                "config_nf50_constituents?select=*&active=eq.true&order=effective_date.desc,symbol.asc",
                "nf50_constituents?select=*&active=eq.true&order=effective_date.desc,symbol.asc"
            )
        )
        if (tableRows.length() > 0) return tableRows

        return try {
            val appConfig = select("app_config", "key=eq.nf50_constituents")
            if (appConfig.length() <= 0) return JSONArray()
            val value = appConfig.optJSONObject(0)?.opt("value")
            when (value) {
                is JSONArray -> value
                is String -> JSONArray(value)
                else -> JSONArray()
            }
        } catch (e: Exception) {
            Log.e(TAG, "fetchNf50ConstituentRows failed: ${e.message}")
            JSONArray()
        }
    }

    /**
     * Upserts poll history for a specific date to app_config
     */
    fun upsertPollHistory(date: String, history: JSONArray): Boolean {
        val body = JSONObject()
        body.put("key", "poll_history_$date")
        body.put("value", history)
        body.put("updated_at", java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", java.util.Locale.US).apply {
            timeZone = java.util.TimeZone.getTimeZone("UTC")
        }.format(java.util.Date()))

        val request = getBaseRequest("app_config")
            .header("Prefer", "resolution=merge-duplicates")
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        
        return try {
            client.newCall(request).execute().use { it.isSuccessful }
        } catch (e: Exception) {
            Log.e(TAG, "Upsert poll history failed: ${e.message}")
            false
        }
    }

    // --- Generic REST Methods ---

    fun upsert(table: String, body: JSONObject, onConflict: String? = null): Boolean {
        val path = if (onConflict != null) "$table?on_conflict=$onConflict" else table
        val request = getBaseRequest(path)
            .header("Prefer", "resolution=merge-duplicates")
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        
        return try {
            client.newCall(request).execute().use { it.isSuccessful }
        } catch (e: Exception) {
            Log.e(TAG, "Upsert to $table failed: ${e.message}")
            false
        }
    }

    /** Same upsert, returning the HTTP status (-1 when the request itself failed). Callers that must tell an expired or
     *  missing session (401/403) from an outage need the code, not just a Boolean. */
    fun upsertStatus(table: String, body: JSONObject, onConflict: String? = null): Int {
        val path = if (onConflict != null) "$table?on_conflict=$onConflict" else table
        val request = getBaseRequest(path)
            .header("Prefer", "resolution=merge-duplicates")
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return try {
            client.newCall(request).execute().use { it.code }
        } catch (e: Exception) {
            Log.e(TAG, "Upsert to $table failed: ${e.message}")
            -1
        }
    }

    /** Upsert with a body that is ALREADY JSON text, sent byte-for-byte. Used for sealed lifecycle events: parsing and re-printing through
     *  org.json would turn 64300.0 into 64300 and change the canonical text the seals were computed over. HTTP status, -1 on failure. */
    fun upsertRawJsonStatus(table: String, rawJsonBody: String, onConflict: String? = null, bearer: String? = null): Int {
        val path = if (onConflict != null) "$table?on_conflict=$onConflict" else table
        val request = getBaseRequest(path, bearer)
            .header("Prefer", "resolution=merge-duplicates")
            .post(rawJsonBody.toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return try {
            client.newCall(request).execute().use { it.code }
        } catch (e: Exception) {
            Log.e(TAG, "Raw upsert to $table failed: ${e.message}")
            -1
        }
    }

    /** Like [upsertRawJsonStatus] but returns the HTTP status AND the response text (the database's own refusal message, e.g.
     *  BNF_EVENT_PAYLOAD_IMMUTABLE), so a permanent refusal is recorded with its ACTUAL cause. code -1 = transport failure. */
    fun upsertRawJsonResult(table: String, rawJsonBody: String, onConflict: String? = null, bearer: String? = null): Pair<Int, String?> {
        val path = if (onConflict != null) "$table?on_conflict=$onConflict" else table
        val request = getBaseRequest(path, bearer)
            .header("Prefer", "resolution=merge-duplicates")
            .post(rawJsonBody.toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return try {
            client.newCall(request).execute().use { it.code to (if (it.isSuccessful) null else it.body?.string()?.take(400)) }
        } catch (e: Exception) {
            Log.e(TAG, "Raw upsert to $table failed: ${e.message}")
            -1 to null
        }
    }

    /** POST /rpc/<name> with a body that is ALREADY JSON text (sent byte-for-byte; the sealed event is embedded verbatim). The response text
     *  comes back unparsed in PageResult.body; httpCode -1 means the transport failed. */
    fun rpcRawJson(name: String, rawJsonBody: String, bearer: String? = null): PageResult {
        val request = getBaseRequest("rpc/$name", bearer).post(rawJsonBody.toRequestBody("application/json".toMediaTypeOrNull())).build()
        return fetchSyncTyped(request)
    }

    /** The server's EXACT row count for what the caller's token may read (RLS applies), from ONE statement: PostgREST `Prefer: count=exact`
     *  answers in `Content-Range: <range>/<total>` (a total of 0 when there are no rows). No rows are transferred beyond one key column. */
    data class CountResult(val status: String, val count: Long? = null, val httpCode: Int? = null, val error: String? = null)

    fun countOwnerRows(table: String, keyColumn: String, bearer: String? = null): CountResult {
        val request = getBaseRequest("$table?select=$keyColumn&limit=1", bearer).header("Prefer", "count=exact").get().build()
        return try {
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) return@use CountResult("http_error", httpCode = response.code, error = "HTTP_${response.code}")
                val total = response.header("Content-Range")?.substringAfterLast('/')?.toLongOrNull()
                if (total == null || total < 0) CountResult("http_error", httpCode = response.code, error = "CONTENT_RANGE_UNREADABLE")
                else CountResult("success", total, response.code)
            }
        } catch (e: Exception) {
            CountResult("http_error", httpCode = null, error = EvaluationReadbackDiagnostics.describeException(e))
        }
    }

    /** One page as the server's own TEXT (never parsed here; see upsertRawJsonStatus). status success | http_error | ... as PageResult. */
    fun selectRawPage(table: String, filter: String? = null, order: String? = null, limit: Int? = null, offset: Int? = null, bearer: String? = null): PageResult {
        val q = mutableListOf<String>()
        if (filter != null) q.add(filter)
        if (order != null) q.add("order=$order")
        if (limit != null) q.add("limit=$limit")
        if (offset != null) q.add("offset=$offset")
        val request = getBaseRequest(if (q.isNotEmpty()) "$table?${q.joinToString("&")}" else table, bearer).get().build()
        return fetchSyncTyped(request)
    }

    fun update(table: String, body: JSONObject, filter: String): Boolean {
        // SC3: Use return=representation and check for empty array to detect 0 rows affected
        val request = getBaseRequest("$table?$filter")
            .header("Prefer", "return=representation")
            .patch(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        
        return try {
            client.newCall(request).execute().use { response ->
                if (!response.isSuccessful) return@use false
                val respBody = response.body?.string() ?: "[]"
                // If representation is [], then 0 rows affected
                respBody.trim().length > 2
            }
        } catch (e: Exception) {
            Log.e(TAG, "Update to $table failed: ${e.message}")
            false
        }
    }

    /**
     * Insert pending position_ticks. Returns a privacy-safe diagnostic result.
     * Queue drain must use [PositionTickInsertResult.persisted] — HTTP/transport
     * failure is never reported as persisted.
     *
     * HTTP 409 is fail-closed ([POSITION_TICK_FLUSH_CONFLICT_UNVERIFIED]) unless the
     * caller can prove every requested tick is already persisted with matching
     * immutable contents. This path does NOT perform production readback or add
     * schema constraints; without that proof, 409 retains the queue.
     * Does not clear caller queues. Never logs raw response bodies or tick values.
     */
    fun insertPositionTicks(rows: JSONArray): Boolean {
        return insertPositionTicksDetailed(rows).persisted
    }

    fun insertPositionTicksDetailed(rows: JSONArray): PositionTickInsertResult {
        if (rows.length() == 0) {
            return PositionTickInsertResult(
                success = true,
                persisted = true,
                failureClass = POSITION_TICK_FLUSH_OK,
                httpStatus = null,
                exceptionType = null,
                detail = POSITION_TICK_DETAIL_EMPTY,
                rowCount = 0
            )
        }

        // A durable queue can span APK schema versions. PostgREST bulk JSON
        // requires uniform object keys (PGRST102 otherwise), so normalize every
        // row to the audited production column contract and pin ?columns=.
        // Identity presence must also be uniform: mixed identity/no-identity is a
        // local contract failure and must retain the queue without a network call.
        val upload = normalizePositionTickUploadBatch(rows)
        if (upload.errorDetail != null) {
            return PositionTickInsertResult(
                success = false,
                persisted = false,
                failureClass = POSITION_TICK_FLUSH_SCHEMA_PAYLOAD,
                httpStatus = null,
                exceptionType = null,
                detail = upload.errorDetail,
                rowCount = rows.length()
            )
        }
        val normalizedRows = upload.rows
        val request = getBaseRequest(positionTickInsertPath(upload.sendClientEventId))
            .header("Prefer", "return=minimal")
            .post(normalizedRows.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()

        return try {
            client.newCall(request).execute().use { response ->
                val rawBody = response.body?.string().orEmpty()
                // Privacy: extract allowlisted server code only — never pass raw body
                // (even truncated) into diagnostics or LogBuffer.
                val serverCode = extractAllowlistedServerErrorCode(rawBody)
                val diag = classifyPositionTickFlushFailure(
                    httpStatus = response.code,
                    httpMessage = response.message,
                    exceptionType = null,
                    exceptionMessage = null,
                    allowlistedServerErrorCode = serverCode,
                    rowCount = normalizedRows.length(),
                    // No safe exact-identity readback against current schema (no unique
                    // (trade_id, tick_ts) constraint). Fail closed on 409.
                    verifiedExactDuplicates = false
                ).let { d ->
                    // B1.1: expose ONLY the client_event_id unique-index name (or null)
                    // so the drain can prove an exact-identity duplicate per row.
                    if (response.code == 409) {
                        d.copy(allowlistedConstraint = extractAllowlistedConflictConstraint(rawBody))
                    } else {
                        d
                    }
                }
                if (!diag.persisted) {
                    val line = formatPositionTickInsertFailLog(diag)
                    Log.e(TAG, line)
                    LogBuffer.add('E', TAG, line)
                } else if (diag.failureClass == POSITION_TICK_FLUSH_IDEMPOTENT_CONFLICT) {
                    Log.w(
                        TAG,
                        "POSITION_TICK_INSERT_IDEMPOTENT: class=${diag.failureClass} " +
                            "status=${diag.httpStatus} rows=${diag.rowCount} server_code=${diag.allowlistedServerCode ?: "-"}"
                    )
                    LogBuffer.add(
                        'W',
                        TAG,
                        "POSITION_TICK_INSERT_IDEMPOTENT: class=${diag.failureClass} " +
                            "status=${diag.httpStatus} rows=${diag.rowCount} server_code=${diag.allowlistedServerCode ?: "-"}"
                    )
                }
                diag
            }
        } catch (e: Exception) {
            val diag = classifyPositionTickFlushFailure(
                httpStatus = null,
                httpMessage = null,
                exceptionType = e.javaClass.name,
                exceptionMessage = e.message,
                allowlistedServerErrorCode = null,
                rowCount = normalizedRows.length(),
                verifiedExactDuplicates = false
            )
            val line = formatPositionTickInsertFailLog(diag)
            Log.e(TAG, line)
            LogBuffer.add('E', TAG, line)
            diag
        }
    }

    /**
     * B1.1 producer-key gate, runtime half: read-only column-existence probe.
     * `GET position_ticks?select=client_event_id&limit=0` returns 200 with an empty
     * array when the column exists (RLS filters rows, not columns) and 400
     * (42703 / PGRST*) when it does not. true = confirmed, false = absent,
     * null = could not tell (network/auth) — callers treat null as NOT confirmed.
     * Only called when POSITION_TICK_CLIENT_EVENT_ID_SEND_COMPILED is true.
     */
    fun probePositionTickClientEventIdColumn(): Boolean? {
        val request = getBaseRequest("position_ticks?select=$POSITION_TICK_CLIENT_EVENT_ID_KEY&limit=0")
            .get()
            .build()
        return try {
            client.newCall(request).execute().use { response ->
                when {
                    response.code == 200 -> true
                    response.code == 400 -> false
                    else -> null
                }
            }
        } catch (_: Exception) {
            null
        }
    }

    fun insertSandboxOrder(row: JSONObject): Boolean {
        val request = getBaseRequest("sandbox_orders")
            .header("Prefer", "return=minimal")
            .post(row.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()

        return try {
            client.newCall(request).execute().use { response ->
                if (response.isSuccessful) {
                    true
                } else {
                    val err = response.body?.string() ?: ""
                    Log.e(TAG, "Sandbox order insert failed: ${response.code} ${response.message} | $err")
                    false
                }
            }
        } catch (e: Exception) {
            Log.e(TAG, "Sandbox order insert exception: ${e.message}")
            false
        }
    }


    data class PageResult(
        val status: String, // success | http_error | parse_error | cancelled
        val rows: JSONArray = JSONArray(),
        val httpCode: Int? = null,
        val error: String? = null,
        val body: String? = null,
        /** b513: exception simple class name for transport/parse failures (never the message alone). */
        val exceptionClass: String? = null
    )

    private fun fetchSyncTyped(request: Request): PageResult {
        return try {
            client.newCall(request).execute().use { response ->
                val body = response.body?.string()
                if (!response.isSuccessful) {
                    Log.e(TAG, "Request failed: ${response.code} ${response.message} | URL: ${request.url} | Body: ${body ?: ""}")
                    // b513: HTTP/2 reason phrases are empty; keep a nonblank status+code classification.
                    return PageResult(status = "http_error", httpCode = response.code,
                        error = EvaluationReadbackDiagnostics.describeHttpFailure(response.code, response.message, body), body = body)
                }
                PageResult(status = "success", rows = JSONArray(), httpCode = response.code, body = body)
            }
        } catch (e: java.io.IOException) {
            if (e.message?.contains("Canceled", true) == true || e.message?.contains("Cancelled", true) == true) {
                PageResult(status = "cancelled", error = EvaluationReadbackDiagnostics.describeException(e), exceptionClass = e.javaClass.simpleName)
            } else {
                PageResult(status = "http_error", error = EvaluationReadbackDiagnostics.describeException(e), exceptionClass = e.javaClass.simpleName)
            }
        } catch (e: Exception) {
            PageResult(status = "http_error", error = EvaluationReadbackDiagnostics.describeException(e), exceptionClass = e.javaClass.simpleName)
        }
    }

    private val displayReadFailure = ThreadLocal<Boolean?>()

    internal fun withDisplayReadTracking(read: () -> String): String {
        displayReadFailure.set(false)
        return try {
            val result = read()
            check(displayReadFailure.get() != true) { "DISPLAY_READ_FAILED" }
            result
        } finally {
            displayReadFailure.remove()
        }
    }

    fun selectPage(
        table: String,
        filter: String? = null,
        order: String? = null,
        limit: Int? = null,
        offset: Int? = null
    ): PageResult {
        val queryParams = mutableListOf<String>()
        if (filter != null) queryParams.add(filter)
        if (order != null) queryParams.add("order=$order")
        if (limit != null) queryParams.add("limit=$limit")
        if (offset != null) queryParams.add("offset=$offset")

        val url = if (queryParams.isNotEmpty()) "$table?${queryParams.joinToString("&")}" else table
        val request = getBaseRequest(url).get().build()
        val fetched = fetchSyncTyped(request)
        if (fetched.status != "success") {
            // Preserve the structured PostgREST body. Missing-table fallback
            // is authorized only from a top-level code in this body; dropping
            // it turns a known schema error into an indistinguishable generic
            // failure and can also make tests miss unsafe fallback behavior.
            if (displayReadFailure.get() != null) displayReadFailure.set(true)
            return preservePageFailure(fetched)
        }
        val raw = fetched.body
        return try {
            val arr = if (raw.isNullOrBlank()) JSONArray() else JSONArray(raw)
            PageResult(status = "success", rows = arr, httpCode = fetched.httpCode)
        } catch (e: Exception) {
            Log.e(TAG, "Select parse from $table failed: ${e.message}")
            if (displayReadFailure.get() != null) displayReadFailure.set(true)
            PageResult(status = "parse_error", httpCode = fetched.httpCode,
                error = EvaluationReadbackDiagnostics.describeException(e), exceptionClass = e.javaClass.simpleName)
        }
    }

    /** Legacy wrapper — empty array on error (prefer selectPage / selectAllPages). */
    fun select(
        table: String,
        filter: String? = null,
        order: String? = null,
        limit: Int? = null,
        offset: Int? = null
    ): JSONArray {
        val page = selectPage(table, filter, order, limit, offset)
        return if (page.status == "success") page.rows else JSONArray()
    }

    /**
     * Deterministic pagination with typed page errors.
     * Failed page ⇒ status incomplete_error (never empty-success / complete).
     * Stable order should end with unique id tie-break (caller-provided).
     */
    fun selectAllPages(
        table: String,
        filter: String? = null,
        order: String? = null,
        pageSize: Int = 500,
        maxPages: Int = 40,
        freezeCutoffIso: String? = null
    ): JSONObject {
        val out = JSONArray()
        var pagesFetched = 0
        var truncated = false
        var pageError: String? = null
        var pageStatus = "success"
        var failedPage: Int? = null
        var lastHttp: Int? = null
        var lastCode: String? = null
        var lastExceptionClass: String? = null
        val startedNs = System.nanoTime()
        val safePage = if (pageSize > 0) pageSize else 500
        val safeMax = if (maxPages > 0) maxPages else 1
        // R3.4: freeze created_at<=cutoff before page 0; include on every page.
        val cutoff = freezeCutoffIso ?: exportFreezeCutoffIso()
        val frozenFilter = withCreatedAtFreeze(filter, cutoff)
        // R4.3: use frozen offset for arbitrary order tuples. A partial
        // (created_at,id) keyset is unsafe for orders such as
        // (exit_date,created_at,id), so keyset mode is reserved until the full
        // tuple predicate is implemented.
        val stableOrder = when {
            order.isNullOrBlank() -> "created_at.asc,id.asc"
            order.contains("id.") -> order
            else -> "$order,id.asc"
        }
        for (pageIndex in 0 until safeMax) {
            val offset = pageIndex * safePage
            val page = selectPageViaSeam(table, frozenFilter, stableOrder, safePage, offset)
            pagesFetched += 1
            if (page.status != "success") {
                pageStatus = page.status
                pageError = page.error ?: page.status
                failedPage = pageIndex
                lastHttp = page.httpCode
                lastCode = extractPostgrestCode(page)
                lastExceptionClass = page.exceptionClass
                break
            }
            for (i in 0 until page.rows.length()) {
                page.rows.optJSONObject(i)?.let(out::put)
            }
            if (page.rows.length() < safePage) {
                truncated = false
                break
            }
            if (pageIndex == safeMax - 1) {
                truncated = true
            }
        }
        val status = when {
            pageStatus != "success" -> "incomplete_error"
            out.length() == 0 -> "empty"
            truncated -> "incomplete_truncated"
            else -> "complete"
        }
        return JSONObject()
            .put("rows", out)
            .put("pages_fetched", pagesFetched)
            .put("page_size", safePage)
            .put("max_pages", safeMax)
            .put("returned", out.length())
            .put("truncated_at_max_pages", truncated)
            .put("order", stableOrder)
            .put("export_cutoff", cutoff)
            .put("filter", frozenFilter)
            .put("cursor_mode", "frozen_offset")
            .put("page_error", pageError ?: JSONObject.NULL)
            .put("page_error_status", if (pageStatus == "success") JSONObject.NULL else pageStatus)
            .put("failed_page", failedPage ?: JSONObject.NULL)
            .put("http_status", lastHttp ?: JSONObject.NULL)
            .put("postgrest_code", lastCode ?: JSONObject.NULL)
            .put("exception_class", lastExceptionClass ?: JSONObject.NULL)
            .put("elapsed_ms", (System.nanoTime() - startedNs) / 1_000_000L)
            .put("status", status)
    }

    /**
     * Lightweight app_config fetch used by WebView boot.
     * Excludes large poll_history_* keys to keep startup payload small.
     */
    fun selectAppConfigLite(): JSONArray = selectAppConfigLiteOrNull() ?: JSONArray()

    fun selectAppConfigLiteOrNull(): JSONArray? {
        val request = getBaseRequest(
            "app_config?key=not.like.poll_history_*&select=key,value,updated_at"
        ).get().build()
        val json = fetchSync(request) ?: return null
        return try {
            JSONArray(json)
        } catch (e: Exception) {
            Log.e(TAG, "Select app_config lite failed: ${e.message}")
            null
        }
    }

fun getSignalReliabilityRows(): JSONArray {
        return select("signal_reliability", null, "lane.asc,signal_name.asc", 200)
    }

    /**
     * Saves candlestick pattern data for a trading date to app_config.
     * Key: candle_data_YYYY-MM-DD. Value: { bnf: {...}, nf: {...} }
     * Used for historical candlestick review.
     */
    fun upsertCandleData(date: String, bnfData: JSONObject, nfData: JSONObject): Boolean {
        val value = JSONObject()
        value.put("bnf", bnfData)
        value.put("nf", nfData)
        val body = JSONObject()
        body.put("key", "candle_data_$date")
        body.put("value", value)
        body.put("updated_at", java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", java.util.Locale.US).apply {
            timeZone = java.util.TimeZone.getTimeZone("UTC")
        }.format(java.util.Date()))
        val request = getBaseRequest("app_config")
            .header("Prefer", "resolution=merge-duplicates")
            .post(body.toString().toRequestBody("application/json".toMediaTypeOrNull()))
            .build()
        return try {
            client.newCall(request).execute().use { it.isSuccessful }
        } catch (e: Exception) {
            Log.e(TAG, "Upsert candle data failed: ${e.message}")
            false
        }
    }
}
