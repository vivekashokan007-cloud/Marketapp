package com.marketradar.app

import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.util.UUID
import java.util.zip.GZIPOutputStream

/** Immutable Upstox retry files. SupabaseClient delivers them directly to the source table. */
object BnfRawCapture {
    const val DIRECTORY = "bnf_raw_capture_v1"

    // This one narrow historical route is permitted, not arbitrary history
    // or endpoints belonging to an account. Exact requested dates are retained.
    internal fun datedHistoricalDay(url: String): String? {
        val match = Regex("""https://api\.upstox\.com/v3/historical-candle/NSE_INDEX%7CNifty%20Bank/days/1/(\d{4}-\d{2}-\d{2})/(\d{4}-\d{2}-\d{2})""").matchEntire(url)
            ?: return null
        val day = match.groupValues[1]
        if (day != match.groupValues[2]) return null
        return try { java.time.LocalDate.parse(day).toString() } catch (_: Exception) { null }
    }

    fun eligible(url: String): Boolean = datedHistoricalDay(url) != null || url in setOf("marketradar://capture/coverage", "marketradar://capture/slot-ledger", EvaluationRunEvidence.URL, "marketradar://capture/websocket", "marketradar://capture/instrument-master", "marketradar://capture/reference") || url.startsWith("https://api.upstox.com/") &&
        (url.contains("/option/chain?") && (url.contains("Nifty%20Bank", true) ||
         url.contains("Nifty+Bank", true) || url.contains("Nifty Bank", true)) ||
         url.contains("/option/contract?") && url.contains("Nifty", true) ||
         url.contains("/market-quote/quotes?") ||
         url.contains("/market/max-pain?") || url.contains("/market/fii?") ||
         url.contains("/market/dii?") || url.contains("/market/oi?") ||
         url.contains("/market/change-oi?") || url.contains("/market/pcr?") ||
         url.contains("/market-quote/option-greek?") ||
         url.contains("/market/status/") || url.contains("/market/timings/"))

    /** Returns false on any storage failure; the caller must surface the capture gap. */
    fun record(root: File, url: String, startedMs: Long, completedMs: Long,
               status: Int, body: ByteArray?, error: String? = null, evidenceOwnerId: String? = null): Boolean =
        recordWithId(root, url, startedMs, completedMs, status, body, error, evidenceOwnerId) != null

    internal fun recordWithId(root: File, url: String, startedMs: Long, completedMs: Long,
                              status: Int, body: ByteArray?, error: String? = null, evidenceOwnerId: String? = null): String? = try {
        require(eligible(url))
        require(url != EvaluationRunEvidence.URL || !evidenceOwnerId.isNullOrBlank())
        val dir = File(root, DIRECTORY).apply { require(isDirectory || mkdirs() || isDirectory) }
        val id = "${startedMs}_${UUID.randomUUID()}"
        val hash = body?.let { CloudVault.hash(it) }
        val payload = body?.let {
            require(dir.usableSpace > it.size.toLong() * 2 + 4L * 1024 * 1024)
            val temp = File.createTempFile("capture_", ".tmp", dir)
            try {
                FileOutputStream(temp).use { file ->
                    // Closing GZIPOutputStream also closes the underlying file descriptor.
                    // Finish the compressed member before syncing the still-open descriptor.
                    val gzip = GZIPOutputStream(file)
                    try {
                        gzip.write(it); gzip.finish(); gzip.flush()
                        file.fd.sync()
                    } finally { gzip.close() }
                }
                val target = File(dir, "$id.body.gz")
                require(temp.renameTo(target))
                target
            } finally { temp.delete() }
        }
        val metadata = JSONObject()
            .put("schema", "bnf_raw_capture_v1")
            .put("url", url)
            .put("request_started_ms", startedMs)
            .put("request_completed_ms", completedMs)
            .put("http_status", status)
            .put("body_bytes", body?.size ?: 0)
            .put("body_sha256", hash ?: JSONObject.NULL)
            .put("body_file", payload?.name ?: JSONObject.NULL)
            .put("error", error ?: JSONObject.NULL)
        if (evidenceOwnerId != null) metadata.put("evidence_owner_id", evidenceOwnerId)
        val tmp = File.createTempFile("capture_", ".tmp", dir)
        try {
            FileOutputStream(tmp).use { file ->
                file.write(metadata.toString().toByteArray(Charsets.UTF_8))
                file.fd.sync()
            }
            require(tmp.renameTo(File(dir, "$id.json")))
        } finally { tmp.delete() }
        id
    } catch (_: Exception) { null }
}
