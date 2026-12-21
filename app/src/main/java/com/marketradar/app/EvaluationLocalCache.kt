package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.LocalDate
import java.time.ZoneOffset
import java.time.format.DateTimeParseException
import java.time.temporal.ChronoUnit

object EvaluationLocalCache {
    private const val TAG = "EvaluationLocalCache"
    private const val DIR_NAME = "evaluation_local_cache"
    private const val RETENTION_DAYS = 45L
    private const val MAX_ROWS_PER_SESSION = 60
    private const val TARGET_ROWS_PER_SESSION = 36
    private const val MAX_SUMMARY_ROWS_PER_SESSION = 120
    private const val MAX_SUMMARY_BYTES_PER_SESSION = 4L * 1024L * 1024L
    private const val MAX_COMPACT_SNAPSHOT_BYTES = 2L * 1024L * 1024L
    internal val IA_SNAPSHOT_CONTEXT_KEYS = arrayOf("snapshot_index_authority_primary", "snapshot_managed_policy")
    // Keep in sync with brain.py _compact_android_snapshot_context Batch A
    // evidence-contract survivors (scalar_keys, object_keys, array_keys).
    // One list feeds both local persistence and the cloud upload compactor.
    internal val BATCH_A_CONTEXT_KEYS = arrayOf(
        "nfDTE", "bnfDTE", "snapshot_open_trades_json",
        "snapshot_closed_trades_json", "snapshot_capture_completeness",
        "snapshot_capture_failure_reason", "marketPhase",
        "snapshot_position_verdicts", "snapshot_position_marks",
        "advice_parity_observed", "position_state_observed",
        "snapshot_manual_exit_provenance", "snapshot_capture_field_status",
        "snapshot_market_profiles", "bnfDteMeta", "nfDteMeta",
        "snapshot_watchlist", "snapshot_open_trades"
    )
    // Cloud snapshots are the durable evidence path. Keep local full snapshots
    // as a bounded recent cache, and trim with hysteresis so polling does not
    // rewrite a near-100 MiB file every few minutes after the cap is reached.
    private const val MAX_BYTES_PER_SESSION = 64L * 1024L * 1024L
    private const val TARGET_BYTES_PER_SESSION = 48L * 1024L * 1024L

    private data class SnapshotFileState(
        val rows: LinkedHashMap<String, String>,
        var totalBytes: Long,
        var needsRewrite: Boolean
    )

    private data class FullSnapshotIndex(
        val rows: LinkedHashMap<String, Long>,
        var totalBytes: Long,
        var needsRewrite: Boolean,
        // C3 R4: malformed lines a rewrite will drop (recorded in the trim marker).
        var malformedLines: Int = 0
    )

    private val snapshotStateByPath = mutableMapOf<String, SnapshotFileState>()
    private val fullSnapshotIndexByPath = mutableMapOf<String, FullSnapshotIndex>()

    private inline fun <T> withSessionPin(date: String, block: () -> T): T =
        if (EvaluationStore.isDate(date)) EvaluationStore.withRead(date, block) else block()

    private fun cacheDir(context: Context): File {
        return File(context.applicationContext.filesDir, DIR_NAME).apply { mkdirs() }
    }

    private fun safeDate(date: String): String {
        return date.filter { it.isDigit() || it == '-' }.ifBlank { "unknown" }
    }

    private fun brainSnapshotFile(context: Context, sessionDate: String): File {
        val path = "files/evaluation_local_cache/brain_snapshots_${safeDate(sessionDate)}.jsonl"
        ColdHistory.ensureFile(context, path)
        return File(context.filesDir, path.removePrefix("files/"))
    }

    /** C3 R4: durable per-session trim marker sidecar for the full snapshot cache. */
    private fun brainSnapshotTrimMarkerFile(context: Context, sessionDate: String): File {
        return File(cacheDir(context), "brain_snapshot_trim_${safeDate(sessionDate)}.jsonl")
    }

    internal fun trimMarkerFileFor(snapshotFile: File): File {
        val date = snapshotFile.name.removePrefix("brain_snapshots_").removeSuffix(".jsonl")
        return File(snapshotFile.parentFile, "brain_snapshot_trim_$date.jsonl")
    }

    private fun brainSnapshotSummaryFile(context: Context, sessionDate: String): File {
        return File(cacheDir(context), "brain_snapshot_summaries_${safeDate(sessionDate)}.jsonl")
    }

    private fun build3AbFile(context: Context, sessionDate: String): File {
        return File(cacheDir(context), "build3_ab_${safeDate(sessionDate)}.jsonl")
    }

    private fun snapshotKey(row: JSONObject): String {
        return row.optString("id").ifBlank {
            "${row.optString("poll_ts")}|${row.optString("recommendation_id")}"
        }.ifBlank {
            row.toString()
        }
    }

    // Full snapshot files use ColdHistory: expiry alone is not proof of cloud recoverability.
    private fun pruneExpiredCacheFiles(context: Context) {
        val today = LocalDate.now(ZoneOffset.UTC)
        cacheDir(context).listFiles { file ->
            file.isFile &&
                (
                    file.name.startsWith("brain_snapshot_summaries_") ||
                        file.name.startsWith("brain_snapshot_trim_") ||
                        file.name.startsWith("build3_ab_")
                    ) &&
                file.name.endsWith(".jsonl")
        }?.forEach { file ->
            val sessionDate = file.name
                .removePrefix("brain_snapshot_summaries_")
                .removePrefix("brain_snapshot_trim_")
                .removePrefix("brain_snapshots_")
                .removePrefix("build3_ab_")
                .removeSuffix(".jsonl")
            val keep = try {
                val ageDays = ChronoUnit.DAYS.between(LocalDate.parse(sessionDate), today)
                ageDays in 0..RETENTION_DAYS
            } catch (_: DateTimeParseException) {
                val ageMs = today.plusDays(1).atStartOfDay().toInstant(ZoneOffset.UTC).toEpochMilli() - file.lastModified()
                ageMs <= RETENTION_DAYS * 24L * 60L * 60L * 1000L
            }
            if (!keep && CloudArchive.preserveBeforeDiscard(file) && file.delete()) {
                snapshotStateByPath.remove(file.absolutePath)
                fullSnapshotIndexByPath.remove(file.absolutePath)
                LogBuffer.add('I', TAG, "LOCAL_SNAPSHOT_PRUNE: removed=${file.name}")
            }
        }
    }

    private fun rowBytes(json: String): Long {
        return json.toByteArray(Charsets.UTF_8).size.toLong() + 1L
    }

    private fun trimToRecentLimit(rows: LinkedHashMap<String, String>, totalBytesRef: LongArray): Boolean {
        var trimmed = false
        while (rows.size > MAX_ROWS_PER_SESSION) {
            val oldest = rows.entries.firstOrNull() ?: break
            rows.remove(oldest.key)
            totalBytesRef[0] -= rowBytes(oldest.value)
            if (totalBytesRef[0] < 0L) totalBytesRef[0] = 0L
            trimmed = true
        }
        return trimmed
    }

    private fun trimToLimit(
        rows: LinkedHashMap<String, String>,
        totalBytesRef: LongArray,
        maxRows: Int,
        maxBytes: Long
    ): Boolean {
        var trimmed = false
        while (rows.size > maxRows) {
            val oldest = rows.entries.firstOrNull() ?: break
            rows.remove(oldest.key)
            totalBytesRef[0] -= rowBytes(oldest.value)
            if (totalBytesRef[0] < 0L) totalBytesRef[0] = 0L
            trimmed = true
        }
        while (rows.isNotEmpty() && totalBytesRef[0] > maxBytes) {
            val oldest = rows.entries.firstOrNull() ?: break
            rows.remove(oldest.key)
            totalBytesRef[0] -= rowBytes(oldest.value)
            if (totalBytesRef[0] < 0L) totalBytesRef[0] = 0L
            trimmed = true
        }
        return trimmed
    }

    private fun trimToByteLimit(rows: LinkedHashMap<String, String>, totalBytesRef: LongArray): Boolean {
        var trimmed = false
        while (rows.isNotEmpty() && totalBytesRef[0] > MAX_BYTES_PER_SESSION) {
            val oldest = rows.entries.firstOrNull() ?: break
            rows.remove(oldest.key)
            totalBytesRef[0] -= rowBytes(oldest.value)
            if (totalBytesRef[0] < 0L) totalBytesRef[0] = 0L
            trimmed = true
        }
        return trimmed
    }

    private fun rewriteCanonicalFile(file: File, rows: LinkedHashMap<String, String>) {
        if (rows.isEmpty()) {
            if (file.exists()) file.writeText("")
            return
        }
        val tmp = File(file.parentFile, "${file.name}.tmp")
        tmp.bufferedWriter(Charsets.UTF_8).use { writer ->
            rows.values.forEach { row ->
                writer.write(row)
                writer.newLine()
            }
        }
        if (!tmp.renameTo(file)) {
            tmp.copyTo(file, overwrite = true)
            tmp.delete()
        }
    }

    private fun loadSnapshotState(file: File): SnapshotFileState {
        snapshotStateByPath[file.absolutePath]?.let { return it }

        val rows = linkedMapOf<String, String>()
        val totalBytesRef = longArrayOf(0L)
        var needsRewrite = false
        if (file.exists()) {
            file.forEachLine { line ->
                val trimmed = line.trim()
                if (trimmed.isBlank()) {
                    needsRewrite = true
                    return@forEachLine
                }
                val row = try { JSONObject(trimmed) } catch (_: Exception) {
                    needsRewrite = true
                    return@forEachLine
                }
                val key = snapshotKey(row)
                if (rows.putIfAbsent(key, row.toString()) != null) {
                    needsRewrite = true
                } else {
                    totalBytesRef[0] += rowBytes(row.toString())
                }
            }
        }
        if (trimToRecentLimit(rows, totalBytesRef)) {
            needsRewrite = true
        }
        if (trimToByteLimit(rows, totalBytesRef)) {
            needsRewrite = true
        }
        val state = SnapshotFileState(rows, totalBytesRef[0], needsRewrite)
        snapshotStateByPath[file.absolutePath] = state
        return state
    }

    private fun loadFullSnapshotIndex(file: File): FullSnapshotIndex {
        fullSnapshotIndexByPath[file.absolutePath]?.let { return it }
        val rows = linkedMapOf<String, Long>()
        var totalBytes = 0L
        var needsRewrite = false
        var malformed = 0
        if (file.exists()) {
            file.forEachLine { line ->
                val trimmed = line.trim()
                if (trimmed.isBlank()) {
                    needsRewrite = true
                    return@forEachLine
                }
                val row = try { JSONObject(trimmed) } catch (_: Exception) {
                    needsRewrite = true
                    malformed += 1
                    return@forEachLine
                }
                val key = snapshotKey(row)
                val bytes = rowBytes(trimmed)
                if (rows.putIfAbsent(key, bytes) != null) {
                    needsRewrite = true
                } else {
                    totalBytes += bytes
                }
            }
        }
        val index = FullSnapshotIndex(rows, totalBytes, needsRewrite, malformed)
        fullSnapshotIndexByPath[file.absolutePath] = index
        return index
    }

    private fun trimFullSnapshotIndex(index: FullSnapshotIndex): Boolean {
        if (index.rows.size <= MAX_ROWS_PER_SESSION && index.totalBytes <= MAX_BYTES_PER_SESSION) {
            return false
        }
        var trimmed = false
        while (index.rows.size > TARGET_ROWS_PER_SESSION || index.totalBytes > TARGET_BYTES_PER_SESSION) {
            val oldest = index.rows.entries.firstOrNull() ?: break
            index.rows.remove(oldest.key)
            index.totalBytes = (index.totalBytes - oldest.value).coerceAtLeast(0L)
            trimmed = true
        }
        return trimmed
    }

    private fun rewriteFullSnapshotFile(file: File, keepKeys: Set<String>) {
        val tmp = File(file.parentFile, "${file.name}.tmp")
        val written = mutableSetOf<String>()
        tmp.bufferedWriter(Charsets.UTF_8).use { writer ->
            if (file.exists()) {
                file.forEachLine { line ->
                    val trimmed = line.trim()
                    if (trimmed.isBlank()) return@forEachLine
                    val row = try { JSONObject(trimmed) } catch (_: Exception) { return@forEachLine }
                    val key = snapshotKey(row)
                    if (key in keepKeys && written.add(key)) {
                        writer.write(trimmed)
                        writer.newLine()
                    }
                }
            }
        }
        if (!tmp.renameTo(file)) {
            tmp.copyTo(file, overwrite = true)
            tmp.delete()
        }
    }

    private fun parseJsonObject(raw: Any?): JSONObject? {
        return when (raw) {
            is JSONObject -> raw
            is String -> {
                val trimmed = raw.trim()
                if (!trimmed.startsWith("{")) null else try { JSONObject(trimmed) } catch (_: Exception) { null }
            }
            else -> null
        }
    }

    private fun parseJsonArray(raw: Any?): JSONArray? {
        return when (raw) {
            is JSONArray -> raw
            is String -> {
                val trimmed = raw.trim()
                if (!trimmed.startsWith("[")) null else try { JSONArray(trimmed) } catch (_: Exception) { null }
            }
            else -> null
        }
    }

    private fun compactObject(raw: Any?, keys: Array<String>): JSONObject? {
        val src = parseJsonObject(raw) ?: return null
        val out = JSONObject()
        for (key in keys) {
            val value = src.opt(key)
            if (value != null && value != JSONObject.NULL) out.put(key, value)
        }
        return if (out.length() > 0) out else null
    }

    private fun compactStringArray(raw: Any?, limit: Int, maxChars: Int): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val out = JSONArray()
        for (i in 0 until minOf(source.length(), limit)) {
            val value = source.opt(i)
            if (value == null || value == JSONObject.NULL) continue
            var text = value.toString()
            if (maxChars > 0 && text.length > maxChars) {
                text = text.substring(0, maxChars)
            }
            out.put(text)
        }
        return out
    }

    private fun compactLegs(raw: Any?): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val keys = arrayOf(
            "action", "option_type", "strike", "ltp", "bid", "ask",
            "expiry", "instrument_key", "leg_schema_version",
            // G1: quote time + depth needed to audit managed freshness (present-only).
            "exchange_ts", "bid_qty", "ask_qty"
        )
        val out = JSONArray()
        for (i in 0 until source.length()) {
            compactObject(source.opt(i), keys)?.let(out::put)
        }
        return out
    }

    private fun compactPc2GateBasis(raw: Any?): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val keys = arrayOf(
            "gate_name", "gate_field", "gate_basis", "passed",
            "live_percentile_authority", "pct_target", "slice_key",
            "basis_support_count", "basis_stability_ratio", "basis_stability_bar",
            "basis_stability_pass", "observed_value", "threshold_value", "margin", "margin_pct"
        )
        val out = JSONArray()
        for (i in 0 until minOf(source.length(), 12)) {
            compactObject(source.opt(i), keys)?.let(out::put)
        }
        return out
    }

    private fun compactStrategyMarketFitComponents(raw: Any?): JSONObject? {
        return compactObject(
            raw,
            arrayOf(
                "regime_type",
                "sigma",
                "trend_persistence",
                "sigma_fit",
                "persistence_fit",
                "cross_index_fit"
            )
        )
    }

    private fun compactEntryEligibility(raw: Any?): JSONObject? {
        val out = compactObject(
            raw,
            arrayOf(
                "schema",
                "version",
                "eligible",
                "gate",
                "market_confidence",
                "candidate_ml_probability",
                "candidate_ml_action",
                "candidate_ml_ood",
                "premium_edge",
                "net_premium_edge",
                "gross_premium_edge",
                "friction_cost",
                "rank_economics_basis",
                "build3_ev_pass",
                "entry_confidence",
                "entry_confidence_minimum",
                "strategy_direction",
                "strategy_market_fit_confidence",
                "confidence_contract",
                "economics_contract",
                "pc2_quality_failure_count",
                "pc2_quality_contract"
            )
        ) ?: JSONObject()
        val src = parseJsonObject(raw) ?: return null
        val reasons = compactStringArray(src.opt("reasons"), limit = 12, maxChars = 160)
        if (reasons.length() > 0) out.put("reasons", reasons)
        val failureStages = compactStringArray(
            src.opt("pc2_quality_failure_stages"),
            limit = 16,
            maxChars = 120
        )
        if (failureStages.length() > 0) out.put("pc2_quality_failure_stages", failureStages)
        compactStrategyMarketFitComponents(src.opt("strategy_market_fit_components"))
            ?.let { out.put("strategy_market_fit_components", it) }
        return if (out.length() > 0) out else null
    }

    private fun compactCandidate(raw: Any?): JSONObject? {
        val src = parseJsonObject(raw) ?: return null
        val out = JSONObject()
        val keys = arrayOf(
            "candidate_id",
            "id",
            "type",
            "strategy",
            "strategy_type",
            "index",
            "index_key",
            "mode",
            "trade_mode",
            "lane",
            "role",
            "expiry",
            "tDTE",
            "dte",
            "legCount",
            "leg_schema_version",
            "candidate_schema_version",
            "poll_ts",
            "score",
            "probability",
            "probProfit",
            "prob_source",
            "probSource",
            "prob_status",
            "trueProb",
            "expected_r",
            "ev",
            "premiumEdge",
            "riskReward",
            "build3ExpectedWin",
            "build3ExpectedLoss",
            "build3EvFloor",
            "build3EvFloorMult",
            "build3EvPass",
            "marketConfidence",
            "strategyMarketFitConfidence",
            "entryConfidence",
            "entryEligible",
            "entryGate",
            "executionReady",
            "executionGate",
            "entryAction",
            "directionSafe",
            "brainScore",
            "contextPercentileScore",
            "contextPercentileRawScore",
            "contextPercentileSchemaVersion",
            "contextPercentileRecordingVersion",
            "contextPercentileLiveRanking",
            "p_ml",
            "mlAction",
            "mlEdge",
            "mlOod",
            "mlOodFlag",
            "mlOodConf",
            "mlOodBlocked",
            "mlRegime",
            "mlUnsure",
            "pc2PaperRank",
            "pc2PaperResearchRank",
            "pc2PaperPrimaryEligible",
            "pc2PaperSelectorVersion",
            "pc2PaperMode",
            "pc2PaperSortComponents",
            "pc2SupplyWidthSource",
            "pc2SupplyWidthExpanded",
            "pc2SupplyLadderVersion",
            "pc2BatchFCandleScore",
            "pc2BatchFCandleComponents",
            "pc2BatchFCandleExcludedPatterns",
            "pc2BatchFCandleScoringMethod",
            "teacher_shadow_rank",
            "stage2a_live_rank",
            "teacher_bucket_key",
            "teacher_bucket_n",
            "teacher_r_score",
            "teacher_success_rate_pct",
            "teacher_coverage",
            "teacher_recommendable",
            "netPremium",
            "entry_credit",
            "estCost",
            "max_profit",
            "maxProfit",
            "max_loss",
            "maxLoss",
            "width",
            "sell_strike",
            "sellStrike",
            "buy_strike",
            "buyStrike",
            "sell_strike2",
            "sellStrike2",
            "buy_strike2",
            "buyStrike2",
            "sell_type",
            "sellType",
            "buy_type",
            "buyType",
            "sell_type2",
            "sellType2",
            "buy_type2",
            "buyType2",
            "sellLTP",
            "buyLTP",
            "sellLTP2",
            "buyLTP2",
            "isCredit",
            "is_credit",
            "lotSize",
            "sigmaOTM",
            "ivRichness",
            "creditWidthRatio",
            "rank",
            "final_rank",
            "evidence_source",
            "ranked_population_size",
            "ranked_evidence_retention_cap",
            "sampling_rule_version",
            "sampling_frame",
            "sampling_frame_size",
            "sampling_frame_digest",
            "sampling_sample_cap",
            "sampling_selected_count",
            "sampling_sample_rank",
            "sampling_inclusion_probability",
            "sampling_included",
            "sampling_hash_prefix",
            "deterministic_rank",
            "varsityTier",
            "targetProfit",
            "stopLoss",
            "marginRequired",
            "marginForSizing",
            "marginSource",
            "marginFallbackUsed",
            "marginFallbackValue",
            "marginFallbackReason",
            "marginModelVersion",
            "brainMaxLoss",
            "marginSizingBehavior",
            "marginQuoteStatus",
            "marginQuoteSource",
            "marginQuotedAt",
            "realMargin",
            "upstoxRequiredMargin",
            "upstoxFinalMargin",
            "upstoxSpanMargin",
            "upstoxExposureMargin",
            "upstoxNetBuyPremium",
            "rejection_stage",
            "rejection_reason",
            "reason_code",
            "reject_reason",
            "gate_name",
            "gate_field",
            "gate_basis",
            "gate_basis_summary",
            "pct_target",
            "slice_key",
            "basis_support_count",
            "basis_stability_ratio",
            "basis_stability_bar",
            "basis_stability_pass",
            "counterfactual_basis",
            "observed_value",
            "threshold_value",
            "margin",
            "margin_pct",
            "marginRequestUrl",
            "marginQuoteError",
            "expected_win",
            "expected_loss",
            "ev_floor",
            "ev_ratio"
        )
        for (key in keys) {
            val value = src.opt(key)
            if (value != null && value != JSONObject.NULL) out.put(key, value)
        }
        val compactLegs = compactLegs(src.opt("legs"))
        if (compactLegs.length() > 0) out.put("legs", compactLegs)
        val compactGateBasis = compactPc2GateBasis(src.opt("pc2_gate_basis"))
        if (compactGateBasis.length() > 0) out.put("pc2_gate_basis", compactGateBasis)
        compactObject(
            src.opt("generationQualityShadow"),
            arrayOf("quality_flags", "would_suppress", "credit_to_risk", "premium_edge")
        )?.let { out.put("generationQualityShadow", it) }
        compactObject(
            src.opt("pc2CompositeShadow"),
            arrayOf("score", "raw_score", "context_score", "economics_percentile", "teacher_modifier", "version")
        )?.let { out.put("pc2CompositeShadow", it) }
        compactStrategyMarketFitComponents(src.opt("strategyMarketFitComponents"))
            ?.let { out.put("strategyMarketFitComponents", it) }
        compactEntryEligibility(src.opt("entryEligibility"))
            ?.let { out.put("entryEligibility", it) }
        putAuthorityLineage(src, out)
        return if (out.length() > 0) out else null
    }

    /** G1: index-authority lineage keys copied only when present (no null bloat on legacy menus). */
    internal val AUTHORITY_LINEAGE_KEYS = arrayOf(
        "authorityPolicyVersion", "policySelectorVersion", "indexDecisionId",
        "constructionVersion", "constructionStatus", "constructionReason",
        "authorityOrder", "indexPolicyAllowed", "maxProfitPoints", "maxLossPoints", "k0"
    )

    private fun putAuthorityLineage(src: JSONObject, out: JSONObject) {
        for (key in AUTHORITY_LINEAGE_KEYS) {
            val value = src.opt(key)
            if (value != null && value != JSONObject.NULL) out.put(key, value)
        }
        val lot = parseJsonObject(src.opt("lotEvidence")) ?: return
        val compactLot = compactObject(lot, arrayOf("schema", "status", "source", "session_date", "leg_count"))
            ?: JSONObject()
        if (lot.has("reasons")) compactLot.put("reasons", compactStringArray(lot.opt("reasons"), limit = 8, maxChars = 120))
        parseJsonArray(lot.opt("legs"))?.let { compactLot.put("leg_count", it.length()) }
        if (compactLot.length() > 0) out.put("lotEvidence", compactLot)
    }

    private fun compactCandidates(raw: Any?, limit: Int = Int.MAX_VALUE): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val out = JSONArray()
        for (i in 0 until minOf(source.length(), limit)) {
            compactCandidate(source.opt(i))?.let(out::put)
        }
        return out
    }

    private fun compactSummaryCandidate(raw: Any?): JSONObject? {
        val src = parseJsonObject(raw) ?: return null
        val out = JSONObject()
        val keys = arrayOf(
            "candidate_id",
            "id",
            "type",
            "strategy",
            "strategy_type",
            "index",
            "index_key",
            "mode",
            "trade_mode",
            "lane",
            "expiry",
            "tDTE",
            "legCount",
            "legs",
            "leg_schema_version",
            "candidate_schema_version",
            "rank",
            "pc2PaperRank",
            "pc2PaperResearchRank",
            "entryEligible",
            "entryConfidence",
            "entryGate",
            "premiumEdge",
            "expected_r",
            "ev",
            "probProfit",
            "netPremium",
            "maxProfit",
            "maxLoss",
            "width",
            "sellStrike",
            "buyStrike",
            "sellStrike2",
            "buyStrike2",
            "sellType",
            "buyType",
            "sellType2",
            "buyType2",
            "sellLTP",
            "buyLTP",
            "sellLTP2",
            "buyLTP2",
            "isCredit",
            "is_credit",
            "lotSize"
        )
        for (key in keys) {
            val value = src.opt(key)
            if (value != null && value != JSONObject.NULL) out.put(key, value)
        }
        putAuthorityLineage(src, out)
        return if (out.length() > 0) out else null
    }

    private fun compactSummaryCandidates(raw: Any?, limit: Int): JSONArray {
        val source = parseJsonArray(raw) ?: return JSONArray()
        val out = JSONArray()
        for (i in 0 until minOf(source.length(), limit)) {
            compactSummaryCandidate(source.opt(i))?.let(out::put)
        }
        return out
    }

    private fun compactBrainSnapshot(snapshot: JSONObject): JSONObject {
        val compact = JSONObject()
        val scalarKeys = arrayOf(
            "id",
            "recommendation_id",
            "session_date",
            "poll_ts",
            "action",
            "strategy",
            "confidence",
            "is_labelable",
            "b1a_rv_status",
            "b1a_bnf_rv_to_iv_daily_ratio",
            "b1a_nf_rv_to_iv_daily_ratio"
        )
        for (key in scalarKeys) {
            val value = snapshot.opt(key)
            if (value != null && value != JSONObject.NULL) compact.put(key, value)
        }

        compactCandidate(snapshot.opt("primary_candidate_json"))?.let {
            compact.put("primary_candidate_json", it)
        }
        arrayOf(
            "verdict_json",
            "market_forces_json",
            "poll_summary_json",
            "b1a_intraday_rv_json"
        ).forEach { key ->
            parseJsonObject(snapshot.opt(key))?.let { compact.put(key, it) }
        }

        val context = parseJsonObject(snapshot.opt("context_json")) ?: JSONObject()
        val generated = parseJsonArray(context.opt("snapshot_generated_candidates"))
            ?: parseJsonArray(snapshot.opt("top_candidates_json"))
            ?: JSONArray()
        val rankedFull = parseJsonArray(context.opt("snapshot_ranked_candidates_full"))
        val rankedBelowCapSample = parseJsonArray(context.opt("snapshot_ranked_below_cap_sample"))
        val rejectedFull = parseJsonArray(context.opt("snapshot_rejected_candidates_full"))
        val rejected = rejectedFull
            ?: parseJsonArray(context.opt("snapshot_rejected_candidates"))

        val compactContext = JSONObject()
        val contextKeys = arrayOf(
            "vix",
            "bnfSpot",
            "nfSpot",
            "significant_move",
            "bias_net",
            "morningBias",
            "snapshot_generation_skip_reason",
            "snapshot_supply_state"
        )
        for (key in contextKeys) {
            val value = context.opt(key)
            if (value != null && value != JSONObject.NULL) compactContext.put(key, value)
        }
        for (key in BATCH_A_CONTEXT_KEYS) {
            val value = context.opt(key)
            if (value != null && value != JSONObject.NULL) compactContext.put(key, value)
        }

        parseJsonArray(context.opt("snapshot_generation_skip_reasons"))?.let {
            if (it.length() > 0) compactContext.put("snapshot_generation_skip_reasons", it)
        }
        parseJsonObject(context.opt("snapshot_rejected_candidate_stats"))?.let {
            compactContext.put("snapshot_rejected_candidate_stats", it)
        }
        parseJsonObject(context.opt("snapshot_rejected_candidate_selection"))?.let {
            compactContext.put("snapshot_rejected_candidate_selection", it)
        }
        arrayOf(
            "effective_bias",
            "snapshot_phase3_expected_r_shadow",
            "snapshot_phase4_ev_ladder_shadow",
            "snapshot_phase5_gate_registry",
            "snapshot_c3_const_inventory",
            "snapshot_pc2_parameter_authority",
            "snapshot_pc2_authority_capture",
            "snapshot_pc2_batch_a_width_wall",
            "snapshot_pc2_batch_b_regime_sigma",
            "snapshot_pc2_vix_regime_context",
            "snapshot_pc2_batch_c_cross_market",
            "snapshot_pc2_batch_d_exit_policy",
            "snapshot_pc2_batch_e_alert_timing",
            "snapshot_pc2_batch_f_supply_pattern",
            "snapshot_shadow_selector_suite",
            "snapshot_menu_abstention_shadow",
            "snapshot_brain_notification",
            "snapshot_latest_poll",
            "snapshot_android_compaction",
            "signal_independence",
            "candidate_generation_trace",
            "context_percentiles"
        ).forEach { key ->
            parseJsonObject(context.opt(key))?.let { compactContext.put(key, it) }
        }
        parseJsonObject(context.opt("snapshot_build3_gate"))?.let {
            compactContext.put("snapshot_build3_gate", it)
        }
        parseJsonObject(context.opt("snapshot_build3_lane_gate"))?.let {
            compactContext.put("snapshot_build3_lane_gate", it)
        }
        parseJsonObject(context.opt("snapshot_build3_flow"))?.let {
            compactContext.put("snapshot_build3_flow", it)
        }
        parseJsonObject(context.opt("snapshot_ranked_below_cap_sampling"))?.let {
            compactContext.put("snapshot_ranked_below_cap_sampling", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_paper_primary"))?.let {
            compactContext.put("snapshot_pc2_paper_primary", it)
        }
        // G1: bounded index-authority snapshot record + managed-policy summary. Deliberately NOT in
        // enforceSnapshotBudget's removable list: they are small and are the only per-poll proof of the
        // authority decision/selection on uploaded snapshots.
        IA_SNAPSHOT_CONTEXT_KEYS.forEach { key ->
            parseJsonObject(context.opt(key))?.let { compactContext.put(key, it) }
        }
        parseJsonObject(context.opt("snapshot_daily_risk_state"))?.let {
            compactContext.put("snapshot_daily_risk_state", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_composite_shadow"))?.let {
            compactContext.put("snapshot_pc2_composite_shadow", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_supply_quality_shadow"))?.let {
            compactContext.put("snapshot_pc2_supply_quality_shadow", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_batch_f_paper_context"))?.let {
            compactContext.put("snapshot_pc2_batch_f_paper_context", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_authority_policy"))?.let {
            compactContext.put("snapshot_pc2_authority_policy", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_authority_compact_ref"))?.let {
            compactContext.put("snapshot_pc2_authority_compact_ref", it)
        }
        parseJsonArray(context.opt("snapshot_pc2_authority_decisions"))?.let {
            if (it.length() > 0) compactContext.put("snapshot_pc2_authority_decisions", it)
        }
        arrayOf(
            "snapshot_supply_states",
            "snapshot_evaluation_legs"
        ).forEach { key ->
            parseJsonArray(context.opt(key))?.let {
                if (it.length() > 0) compactContext.put(key, it)
            }
        }
        val snapshotBrainVersion = context.opt("snapshot_brain_version")
        if (snapshotBrainVersion != null && snapshotBrainVersion != JSONObject.NULL) {
            compactContext.put("snapshot_brain_version", snapshotBrainVersion)
        }
        // This small, immutable frame is the post-close C3 source of truth.
        // Keep it even when the full context is compacted for local fallback.
        parseJsonObject(context.opt("c3_finalization_frame"))?.let {
            compactContext.put("c3_finalization_frame", it)
        }

        val gap = parseJsonObject(context.opt("gap"))
        if (gap != null) {
            val gapType = gap.opt("type")
            if (gapType != null && gapType != JSONObject.NULL) {
                compactContext.put("gap", JSONObject().put("type", gapType))
            }
        }

        val compactGenerated = compactCandidates(generated)
        val compactRankedFull = compactCandidates(rankedFull)
        val compactRankedBelowCapSample = compactCandidates(rankedBelowCapSample)
        val compactRejected = compactCandidates(rejected)

        compactContext.put("snapshot_generated_candidates", compactGenerated)
        if (compactRankedFull.length() > 0) {
            compactContext.put("snapshot_ranked_candidates_full", compactRankedFull)
        }
        if (compactRankedBelowCapSample.length() > 0) {
            compactContext.put("snapshot_ranked_below_cap_sample", compactRankedBelowCapSample)
        }
        if (compactRejected.length() > 0) {
            compactContext.put(
                if (rejectedFull != null) "snapshot_rejected_candidates_full"
                else "snapshot_rejected_candidates",
                compactRejected
            )
        }

        compact.put("context_json", compactContext)
        compact.put("top_candidates_json", compactGenerated)
        return enforceSnapshotBudget(compact)
    }

    private fun enforceSnapshotBudget(snapshot: JSONObject): JSONObject {
        var bytes = snapshot.toString().toByteArray(Charsets.UTF_8).size.toLong()
        if (bytes <= MAX_COMPACT_SNAPSHOT_BYTES) return snapshot
        val context = snapshot.optJSONObject("context_json") ?: return snapshot
        val removable = arrayOf(
            "snapshot_phase3_expected_r_shadow",
            "snapshot_phase4_ev_ladder_shadow",
            "snapshot_phase5_gate_registry",
            "snapshot_shadow_selector_suite",
            "snapshot_menu_abstention_shadow",
            "snapshot_pc2_supply_quality_shadow",
            "snapshot_pc2_composite_shadow",
            "snapshot_evaluation_legs",
            "snapshot_pc2_authority_decisions"
        )
        val removed = mutableListOf<String>()
        for (key in removable) {
            if (!context.has(key)) continue
            context.remove(key)
            removed.add(key)
            bytes = snapshot.toString().toByteArray(Charsets.UTF_8).size.toLong()
            if (bytes <= MAX_COMPACT_SNAPSHOT_BYTES) break
        }
        LogBuffer.add(
            if (bytes <= MAX_COMPACT_SNAPSHOT_BYTES) 'W' else 'E',
            TAG,
            "LOCAL_SNAPSHOT_BUDGET: bytes=$bytes cap=$MAX_COMPACT_SNAPSHOT_BYTES removed=${removed.joinToString(",")}"
        )
        return snapshot
    }

    fun compactBrainSnapshotForPersistence(snapshot: JSONObject): JSONObject {
        return compactBrainSnapshot(snapshot)
    }

    /**
     * Ownership audit, b546 -> this change. NEITHER map is a UI cache.
     *
     *  - `snapshotStateByPath` holds the de-duplicated summary ROWS the writer appends to
     *    (`appendSnapshotSummary` -> `loadSnapshotState`).
     *  - `fullSnapshotIndexByPath` holds the per-row byte index the full-snapshot writer appends
     *    to (`appendFullSnapshotRow` -> `loadFullSnapshotIndex`).
     *
     * Both are reached from the background five-minute poll:
     * `MarketWatchService` -> `CaptureRuntime.appendLocalCache` -> `appendBrainSnapshot`.
     * Clearing them on every UI-hidden trim therefore made the NEXT background poll re-read and
     * re-parse the whole JSONL for that date, which is the opposite of relieving memory pressure.
     *
     * No UI-only cache that a rebuild could reconstruct for free exists in this object, so none
     * is dropped. What IS safely disposable is every date the next poll will not touch: pass the
     * current session date to keep its writer state and release the rest. `keepSessionDate = null`
     * — the process-level trim, where the process is being reclaimed anyway — still releases
     * everything, exactly as before.
     */
    @Synchronized
    fun releaseMemory(keepSessionDate: String? = null) {
        val keep = keepSessionDate?.takeIf { EvaluationStore.isDate(it) }
        val before = snapshotStateByPath.size + fullSnapshotIndexByPath.size
        if (keep == null) {
            snapshotStateByPath.clear()
            fullSnapshotIndexByPath.clear()
        } else {
            snapshotStateByPath.keys.removeAll { !it.contains(keep) }
            fullSnapshotIndexByPath.keys.removeAll { !it.contains(keep) }
        }
        val after = snapshotStateByPath.size + fullSnapshotIndexByPath.size
        LogBuffer.add(
            'I', TAG,
            "LOCAL_SNAPSHOT_MEMORY_RELEASED: kept=${keep ?: "none"} entries=$before->$after " +
                "basis=writer_state_not_ui_cache"
        )
    }

    private fun compactSnapshotSummary(snapshot: JSONObject): JSONObject {
        val compact = JSONObject()
        val scalarKeys = arrayOf(
            "id",
            "session_date",
            "poll_ts",
            "action",
            "strategy",
            "confidence",
            "is_labelable",
            "brain_version",
            "app_version",
            "b1a_rv_status",
            "b1a_bnf_rv_to_iv_daily_ratio",
            "b1a_nf_rv_to_iv_daily_ratio"
        )
        for (key in scalarKeys) {
            val value = snapshot.opt(key)
            if (value != null && value != JSONObject.NULL) compact.put(key, value)
        }
        compactCandidate(snapshot.opt("primary_candidate_json"))?.let {
            compact.put("primary_candidate_json", it)
        }
        arrayOf(
            "verdict_json",
            "market_forces_json",
            "poll_summary_json",
            "b1a_intraday_rv_json"
        ).forEach { key ->
            parseJsonObject(snapshot.opt(key))?.let { compact.put(key, it) }
        }

        val context = parseJsonObject(snapshot.opt("context_json")) ?: JSONObject()
        val generated = parseJsonArray(context.opt("snapshot_generated_candidates"))
            ?: parseJsonArray(snapshot.opt("top_candidates_json"))
            ?: JSONArray()
        val rankedFull = parseJsonArray(context.opt("snapshot_ranked_candidates_full"))
        val compactGenerated = compactSummaryCandidates(generated, 5)
        val compactRankedFull = compactSummaryCandidates(rankedFull, 12)
        val compactContext = JSONObject()
        val contextKeys = arrayOf(
            "vix",
            "bnfSpot",
            "nfSpot",
            "significant_move",
            "snapshot_generation_skip_reason"
        )
        for (key in contextKeys) {
            val value = context.opt(key)
            if (value != null && value != JSONObject.NULL) compactContext.put(key, value)
        }
        parseJsonArray(context.opt("snapshot_generation_skip_reasons"))?.let {
            if (it.length() > 0) compactContext.put("snapshot_generation_skip_reasons", it)
        }
        parseJsonObject(context.opt("snapshot_rejected_candidate_stats"))?.let {
            compactContext.put("snapshot_rejected_candidate_stats", it)
        }
        parseJsonObject(context.opt("snapshot_build3_gate"))?.let {
            compactContext.put("snapshot_build3_gate", it)
        }
        parseJsonObject(context.opt("snapshot_build3_lane_gate"))?.let {
            compactContext.put("snapshot_build3_lane_gate", it)
        }
        parseJsonObject(context.opt("snapshot_build3_flow"))?.let {
            compactContext.put("snapshot_build3_flow", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_paper_primary"))?.let {
            compactContext.put("snapshot_pc2_paper_primary", it)
        }
        // G1: bounded index-authority snapshot record + managed-policy summary. Deliberately NOT in
        // enforceSnapshotBudget's removable list: they are small and are the only per-poll proof of the
        // authority decision/selection on uploaded snapshots.
        IA_SNAPSHOT_CONTEXT_KEYS.forEach { key ->
            parseJsonObject(context.opt(key))?.let { compactContext.put(key, it) }
        }
        parseJsonObject(context.opt("snapshot_daily_risk_state"))?.let {
            compactContext.put("snapshot_daily_risk_state", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_composite_shadow"))?.let {
            compactContext.put("snapshot_pc2_composite_shadow", it)
        }
        parseJsonObject(context.opt("snapshot_pc2_supply_quality_shadow"))?.let {
            compactContext.put("snapshot_pc2_supply_quality_shadow", it)
        }
        parseJsonObject(context.opt("c3_finalization_frame"))?.let {
            compactContext.put("c3_finalization_frame", it)
        }
        compactContext.put("snapshot_generated_candidates", compactGenerated)
        if (compactRankedFull.length() > 0) {
            compactContext.put("snapshot_ranked_candidates_full", compactRankedFull)
        }
        compact.put("context_json", compactContext)
        compact.put("top_candidates_json", compactGenerated)
        return compact
    }

    private fun appendSnapshotSummary(context: Context, sessionDate: String, snapshot: JSONObject): Boolean {
        val file = brainSnapshotSummaryFile(context, sessionDate)
        val state = loadSnapshotState(file)
        val summary = compactSnapshotSummary(snapshot)
        val key = snapshotKey(summary)
        val json = summary.toString()
        val previous = state.rows.put(key, json)
        if (previous != null) {
            state.totalBytes -= rowBytes(previous)
            if (state.totalBytes < 0L) state.totalBytes = 0L
        }
        state.totalBytes += rowBytes(json)
        val byteCounterRef = longArrayOf(state.totalBytes)
        val trimmed = trimToLimit(
            state.rows,
            byteCounterRef,
            MAX_SUMMARY_ROWS_PER_SESSION,
            MAX_SUMMARY_BYTES_PER_SESSION
        )
        state.totalBytes = byteCounterRef[0]
        rewriteCanonicalFile(file, state.rows)
        state.needsRewrite = false
        if (trimmed) {
            LogBuffer.add(
                'I',
                TAG,
                "LOCAL_SNAPSHOT_SUMMARY_TRIM: date=$sessionDate rows=${state.rows.size} bytes=${state.totalBytes} rowCap=$MAX_SUMMARY_ROWS_PER_SESSION byteCap=$MAX_SUMMARY_BYTES_PER_SESSION"
            )
        }
        LogBuffer.add('D', TAG, "LOCAL_SNAPSHOT_SUMMARY_APPEND: date=$sessionDate bytes=${file.length()}")
        return true
    }

    @Synchronized
    fun appendBrainSnapshot(context: Context, sessionDate: String, snapshot: JSONObject): Boolean =
        StageTelemetry.stage(StageTelemetry.POLL_PERSIST, "brain_snapshot_$sessionDate") {
            appendBrainSnapshotMeasured(context, sessionDate, snapshot)
        }

    private fun appendBrainSnapshotMeasured(context: Context, sessionDate: String, snapshot: JSONObject): Boolean {
        withSessionPin(sessionDate) {
            return try {
                pruneExpiredCacheFiles(context)
                val file = brainSnapshotFile(context, sessionDate)
                val compactSnapshot = compactBrainSnapshot(snapshot)
                if (!appendFullSnapshotRow(file, brainSnapshotTrimMarkerFile(context, sessionDate), sessionDate, compactSnapshot)) {
                    return true // duplicate key: unchanged behaviour
                }
                try {
                    appendSnapshotSummary(context, sessionDate, compactSnapshot)
                } catch (summaryError: Throwable) {
                    LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_SUMMARY_APPEND_FAIL: date=$sessionDate error=${summaryError.message}")
                }
                true
            } catch (e: Throwable) {
                if (e is java.io.IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
                LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_APPEND_FAIL: date=$sessionDate error=${e.message}")
                false
            }

        }
    }

    /**
     * Full-snapshot append + (unchanged) trim/compaction policy. Extracted so
     * the C3 R4 trim marker is testable on plain files. Returns false for a
     * duplicate key (no write), true after appending.
     *
     * C3 R4: whenever a rewrite drops session rows — cap trim, or malformed
     * lines discarded by compaction — a durable marker is written to
     * [markerFile] BEFORE the rewrite, so a crash in between still leaves
     * evidence. Trim caps/targets are not changed.
     */
    @Synchronized
    internal fun appendFullSnapshotRow(
        file: File,
        markerFile: File,
        sessionDate: String,
        compactSnapshot: JSONObject,
        log: (Char, String) -> Unit = { level, message -> LogBuffer.add(level, TAG, message) }
    ): Boolean {
        val index = loadFullSnapshotIndex(file)
        val key = snapshotKey(compactSnapshot)
        if (index.rows.containsKey(key)) {
            log('I', "LOCAL_SNAPSHOT_SKIP_DUP: date=$sessionDate key=$key")
            return false
        }
        val json = compactSnapshot.toString()
        val compactBytes = rowBytes(json)
        file.appendText(json + "\n")
        index.rows[key] = compactBytes
        index.totalBytes += compactBytes
        val rowsBefore = index.rows.size
        if ((index.needsRewrite || index.rows.size > MAX_ROWS_PER_SESSION || index.totalBytes > MAX_BYTES_PER_SESSION) &&
            !CloudArchive.preserveBeforeDiscard(file)) {
            log('W', "CLOUD_ARCHIVE_PENDING: retained full snapshot before trim")
            return true
        }
        val trimmed = trimFullSnapshotIndex(index)
        if (index.needsRewrite || trimmed) {
            val droppedByTrim = if (trimmed) rowsBefore - index.rows.size else 0
            val droppedMalformed = if (index.needsRewrite) index.malformedLines else 0
            if (droppedByTrim > 0 || droppedMalformed > 0) {
                try {
                    var marker = C3LocalCacheTrimMarker.readRaw(markerFile)
                    val now = java.time.Instant.now().toString()
                    if (droppedByTrim > 0) {
                        marker = C3LocalCacheTrimMarker.merge(
                            marker, sessionDate, C3LocalCacheTrimMarker.REASON_ROW_OR_BYTE_CAP,
                            droppedByTrim, rowsBefore, index.rows.size, now
                        )
                    }
                    if (droppedMalformed > 0) {
                        marker = C3LocalCacheTrimMarker.merge(
                            marker, sessionDate, C3LocalCacheTrimMarker.REASON_MALFORMED_DROPPED,
                            droppedMalformed, rowsBefore + droppedMalformed, index.rows.size, now
                        )
                    }
                    C3LocalCacheTrimMarker.write(markerFile, marker!!)
                } catch (markerError: Throwable) {
                    // Policy unchanged; the C3 exact expected-count check still protects.
                    log('W', "LOCAL_SNAPSHOT_TRIM_MARKER_FAIL: date=$sessionDate error=${markerError.javaClass.simpleName}")
                }
            }
            rewriteFullSnapshotFile(file, index.rows.keys)
            index.needsRewrite = false
            index.malformedLines = 0
            if (trimmed) {
                log(
                    'I',
                    "LOCAL_SNAPSHOT_TRIM: date=$sessionDate rows=${index.rows.size} bytes=${index.totalBytes} rowCap=$MAX_ROWS_PER_SESSION rowTarget=$TARGET_ROWS_PER_SESSION byteCap=$MAX_BYTES_PER_SESSION byteTarget=$TARGET_BYTES_PER_SESSION dropped=$droppedByTrim"
                )
            } else {
                log('I', "LOCAL_SNAPSHOT_COMPACT_ONCE: file=${file.name} rows=${index.rows.size}")
            }
        }
        log('I', "LOCAL_SNAPSHOT_COMPACTED: date=$sessionDate compactBytes=$compactBytes")
        log('D', "LOCAL_SNAPSHOT_APPEND: date=$sessionDate bytes=${file.length()}")
        return true
    }

    /** C3 R4: trim evidence for the session's full snapshot cache. */
    @Synchronized
    fun readC3TrimEvidence(context: Context, sessionDate: String): C3TrimEvidence {
        return try {
            C3LocalCacheTrimMarker.evidence(brainSnapshotTrimMarkerFile(context, sessionDate))
        } catch (_: Throwable) {
            C3TrimEvidence(C3TrimEvidence.STATUS_UNREADABLE)
        }
    }

    @Synchronized
    fun readBrainSnapshots(context: Context, sessionDate: String): JSONArray =
        StageTelemetry.stage(StageTelemetry.HISTORY_READ, "brain_snapshots_$sessionDate") {
            readBrainSnapshotsMeasured(context, sessionDate)
        }

    private fun readBrainSnapshotsMeasured(context: Context, sessionDate: String): JSONArray {
        withSessionPin(sessionDate) {
            val out = JSONArray()
            val seen = linkedSetOf<String>()

            try {
                pruneExpiredCacheFiles(context)
                val file = brainSnapshotFile(context, sessionDate)
                if (!file.exists()) return out
                file.forEachLine { line ->
                    val row = try { JSONObject(line) } catch (_: Exception) { return@forEachLine }
                    val key = snapshotKey(row)
                    if (key.isBlank() || seen.add(key)) out.put(row)
                }
                LogBuffer.add('I', TAG, "LOCAL_SNAPSHOT_READ: date=$sessionDate rows=${out.length()} bytes=${file.length()}")
            } catch (e: Throwable) {
                if (e is java.io.IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
                LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_READ_FAIL: date=$sessionDate error=${e.message}")
            }
            return out

        }
    }

    @Synchronized
    fun forEachBrainSnapshot(
        context: Context,
        sessionDate: String,
        onRow: (JSONObject) -> Unit
    ): Int {
        withSessionPin(sessionDate) {
            val seen = linkedSetOf<String>()
            var count = 0
            try {
                pruneExpiredCacheFiles(context)
                val file = brainSnapshotFile(context, sessionDate)
                if (!file.exists()) return 0
                file.forEachLine { line ->
                    val row = try { JSONObject(line) } catch (_: Exception) { return@forEachLine }
                    val key = snapshotKey(row)
                    if (key.isNotBlank() && !seen.add(key)) return@forEachLine
                    onRow(row)
                    count += 1
                }
                LogBuffer.add('I', TAG, "LOCAL_SNAPSHOT_STREAM: date=$sessionDate rows=$count bytes=${file.length()}")
            } catch (e: Throwable) {
                if (e is java.io.IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
                LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_STREAM_FAIL: date=$sessionDate rows=$count error=${e.message}")
            }
            return count

        }
    }

    /**
     * C3 R3 strict variant for C3 percentile finalization ONLY. Malformed lines
     * or read errors yield FAILED (never a partial count). The lenient
     * [forEachBrainSnapshot] above is intentionally unchanged because
     * [streamBrainSnapshotsToJsonArrayFile] (evaluation input) relies on it.
     */
    @Synchronized
    fun forEachBrainSnapshotStrict(
        context: Context,
        sessionDate: String,
        onRow: (JSONObject) -> Unit
    ): C3LocalReadResult {
        withSessionPin(sessionDate) {
            val result = try {
                pruneExpiredCacheFiles(context)
                val file = brainSnapshotFile(context, sessionDate)
                C3LocalSnapshotReader.readStrict(
                    open = { if (file.exists()) file.bufferedReader() else null },
                    onRow = onRow
                )
            } catch (e: Throwable) {
                C3LocalReadResult.Failed(C3LocalReadFailure.LOCAL_READ_ERROR, 0, 0, e.javaClass.simpleName)
            }
            LogBuffer.add(
                if (result is C3LocalReadResult.Failed) 'W' else 'I', TAG,
                "LOCAL_SNAPSHOT_STRICT: date=$sessionDate ${C3LocalSnapshotReader.describe(result)}"
            )
            return result

        }
    }

    @Synchronized
    fun streamBrainSnapshotsToJsonArrayFile(
        context: Context,
        sessionDate: String,
        target: File,
        onRow: (JSONObject) -> Unit
    ): Int {
        withSessionPin(sessionDate) {
            target.parentFile?.mkdirs()
            val temp = File("${target.absolutePath}.local.tmp")
            temp.delete()
            var count = 0
            try {
                temp.bufferedWriter().use { writer ->
                    writer.write("[")
                    count = forEachBrainSnapshot(context, sessionDate) { row ->
                        onRow(row)
                        if (count > 0) writer.write(",")
                        writer.write(row.toString())
                        count += 1
                    }
                    writer.write("]")
                }
                if (count == 0) {
                    temp.delete()
                    target.delete()
                    return 0
                }
                if (target.exists() && !target.delete()) {
                    throw IllegalStateException("Unable to replace ${target.name}")
                }
                if (!temp.renameTo(target)) {
                    temp.copyTo(target, overwrite = true)
                    temp.delete()
                }
                LogBuffer.add('I', TAG, "LOCAL_SNAPSHOT_STREAM_WRITE: date=$sessionDate rows=$count bytes=${target.length()}")
            } catch (e: Throwable) {
                temp.delete()
                if (e is java.io.IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
                target.delete()
                LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_STREAM_WRITE_FAIL: date=$sessionDate rows=$count error=${e.message}")
                return 0
            }
            return count

        }
    }

    @Synchronized
    fun readRecentBrainSnapshotSummaries(
        context: Context,
        sessionDate: String,
        limit: Int,
        maxBytes: Long
    ): JSONArray = StageTelemetry.stage(StageTelemetry.SUMMARY_READ, "summaries_$sessionDate") {
        readRecentBrainSnapshotSummariesMeasured(context, sessionDate, limit, maxBytes)
    }

    private fun readRecentBrainSnapshotSummariesMeasured(
        context: Context,
        sessionDate: String,
        limit: Int,
        maxBytes: Long
    ): JSONArray {
        val out = JSONArray()
        val safeLimit = limit.coerceAtLeast(1)
        val safeMaxBytes = maxBytes.coerceAtLeast(1024L)
        val cappedRows = linkedMapOf<String, String>()
        var cappedBytes = 0L

        try {
            pruneExpiredCacheFiles(context)
            val file = brainSnapshotSummaryFile(context, sessionDate)
            if (!file.exists()) return out

            readRecentLinesFromEnd(file, safeLimit, safeMaxBytes).forEach { line ->
                val trimmed = line.trim()
                if (trimmed.isBlank()) return@forEach
                val row = try { JSONObject(trimmed) } catch (_: Exception) { return@forEach }
                val key = snapshotKey(row)
                val json = row.toString()
                val previous = cappedRows.remove(key)
                if (previous != null) {
                    cappedBytes -= rowBytes(previous)
                    if (cappedBytes < 0L) cappedBytes = 0L
                }
                cappedRows[key] = json
                cappedBytes += rowBytes(json)
                while (cappedRows.size > safeLimit || (cappedRows.size > 1 && cappedBytes > safeMaxBytes)) {
                    val oldest = cappedRows.entries.firstOrNull() ?: break
                    cappedRows.remove(oldest.key)
                    cappedBytes -= rowBytes(oldest.value)
                    if (cappedBytes < 0L) cappedBytes = 0L
                }
            }

            cappedRows.values.toList().asReversed().forEach { json ->
                val row = try { JSONObject(json) } catch (_: Exception) { return@forEach }
                out.put(row)
            }
            LogBuffer.add(
                'I',
                TAG,
                "LOCAL_SNAPSHOT_SUMMARY_READ_RECENT: date=$sessionDate rows=${out.length()} bytes=$cappedBytes fileBytes=${file.length()} limit=$safeLimit byteCap=$safeMaxBytes"
            )
        } catch (e: Exception) {
            LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_SUMMARY_READ_RECENT_FAIL: date=$sessionDate error=${e.message}")
        }
        return out
    }

    @Synchronized
    fun readRecentBrainSnapshots(
        context: Context,
        sessionDate: String,
        limit: Int,
        maxBytes: Long
    ): JSONArray {
        withSessionPin(sessionDate) {
            val out = JSONArray()
            val safeLimit = limit.coerceAtLeast(1)
            val safeMaxBytes = maxBytes.coerceAtLeast(1024L)
            val cappedRows = linkedMapOf<String, String>()
            var cappedBytes = 0L

            try {
                pruneExpiredCacheFiles(context)
                val file = brainSnapshotFile(context, sessionDate)
                if (!file.exists()) return out

                readRecentLinesFromEnd(file, safeLimit, safeMaxBytes).forEach { line ->
                    val trimmed = line.trim()
                    if (trimmed.isBlank()) return@forEach
                    val row = try { JSONObject(trimmed) } catch (_: Exception) { return@forEach }
                    val key = snapshotKey(row)
                    val json = row.toString()
                    val previous = cappedRows.remove(key)
                    if (previous != null) {
                        cappedBytes -= rowBytes(previous)
                        if (cappedBytes < 0L) cappedBytes = 0L
                    }
                    cappedRows[key] = json
                    cappedBytes += rowBytes(json)

                    while (cappedRows.size > safeLimit || (cappedRows.size > 1 && cappedBytes > safeMaxBytes)) {
                        val oldest = cappedRows.entries.firstOrNull() ?: break
                        cappedRows.remove(oldest.key)
                        cappedBytes -= rowBytes(oldest.value)
                        if (cappedBytes < 0L) cappedBytes = 0L
                    }
                }

                cappedRows.values.toList().asReversed().forEach { json ->
                    val row = try { JSONObject(json) } catch (_: Exception) { return@forEach }
                    out.put(row)
                }
                LogBuffer.add(
                    'I',
                    TAG,
                    "LOCAL_SNAPSHOT_READ_RECENT: date=$sessionDate rows=${out.length()} bytes=$cappedBytes fileBytes=${file.length()} limit=$safeLimit byteCap=$safeMaxBytes"
                )
            } catch (e: Exception) {
                if (e is java.io.IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
                LogBuffer.add('W', TAG, "LOCAL_SNAPSHOT_READ_RECENT_FAIL: date=$sessionDate error=${e.message}")
            }
            return out

        }
    }

    @Synchronized
    fun countBrainSnapshotRows(context: Context, sessionDate: String): Int = withSessionPin(sessionDate) {
        val file = brainSnapshotFile(context, sessionDate)
        if (!file.exists()) 0 else file.useLines { lines -> lines.count { it.trim().isNotBlank() } }
    }

    private fun readRecentLinesFromEnd(file: File, limit: Int, maxBytes: Long): List<String> =
        RecentLines.read(file, limit, maxBytes)

    @Synchronized
    fun appendBuild3AbDecision(context: Context, sessionDate: String, row: JSONObject): Boolean {
        return try {
            pruneExpiredCacheFiles(context)
            val file = build3AbFile(context, sessionDate)
            file.appendText(row.toString() + "\n")
            LogBuffer.add('D', TAG, "LOCAL_BUILD3_AB_APPEND: date=$sessionDate bytes=${file.length()}")
            true
        } catch (e: Exception) {
            LogBuffer.add('W', TAG, "LOCAL_BUILD3_AB_APPEND_FAIL: date=$sessionDate error=${e.message}")
            false
        }
    }
}
