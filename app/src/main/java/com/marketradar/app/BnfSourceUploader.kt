package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.time.Instant
import java.time.ZoneId
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.zip.GZIPInputStream

/** Durable phone outbox -> authenticated, owner-scoped raw source table. */
object BnfSourceUploader {
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private val started = AtomicBoolean(false)
    private val ist = ZoneId.of("Asia/Kolkata")

    private const val BG_DRAIN_INTERVAL_MS = 5 * 60_000L
    @Volatile private var lastBgScheduledDrainMs = 0L
    @Volatile private var lastRetentionMs = 0L

    fun start(context: Context) {
        if (!started.compareAndSet(false, true)) return
        val app = context.applicationContext
        executor.scheduleWithFixedDelay({
            val now = System.currentTimeMillis()
            if (CloudRecovery.background() && now - lastBgScheduledDrainMs < BG_DRAIN_INTERVAL_MS) return@scheduleWithFixedDelay
            if (CloudRecovery.background()) lastBgScheduledDrainMs = now
            runCatching { drain(app) }.onFailure {
                LogBuffer.add('E', "BnfSourceUploader", "DIRECT_CAPTURE_DRAIN_FAIL: ${it.javaClass.simpleName}")
            }
        }, 5, 30, TimeUnit.SECONDS)
    }

    @Synchronized internal fun drain(c: Context) {
        val session = CloudSession(c)
        val status = c.getSharedPreferences("bnf_source_upload_status", Context.MODE_PRIVATE)
        if (!session.signedIn()) { status.edit().putString("state", "APP_SIGN_IN_REQUIRED").apply(); return }
        val dir = File(c.filesDir, BnfRawCapture.DIRECTORY)
        if (!dir.isDirectory) return
        val acknowledgements = File(c.noBackupFilesDir, "bnf_table_ack_v1").apply { mkdirs() }
        val ackSet = acknowledgements.list()?.toHashSet() ?: emptySet()
        val capturePattern = Regex("[0-9]+_[0-9a-fA-F-]{36}\\.json")
        val all = dir.listFiles { file -> file.isFile && capturePattern.matches(file.name) } ?: emptyArray()
        val pending = all.filter { it.name.removeSuffix(".json") !in ackSet }.sortedBy { it.name }
        var verified = 0
        pending.take(120).forEach { metadata ->
                val id = metadata.name.removeSuffix(".json")
                try {
                    uploadAndVerify(session, metadata, id)
                    val temp = File.createTempFile("ack_", ".tmp", acknowledgements)
                    try {
                        temp.writeText("verified")
                        require(temp.renameTo(File(acknowledgements, id))) { "CAPTURE_ACK_RENAME_FAILED" }
                        verified++
                    } finally { temp.delete() }
                } catch (e: Exception) {
                    val reason = e.message?.takeIf { it.matches(Regex("(?:SOURCE_)?CAPTURE_[A-Z0-9_]+")) } ?: e.javaClass.simpleName
                    LogBuffer.add('E', "BnfSourceUploader", "DIRECT_CAPTURE_PENDING id=$id reason=$reason")
                    // Keep the original file for the next pass. Continue other captures.
                }
            }
        // Low-frequency housekeeping (at most once a minute) never delays delivery of new captures.
        // Skip heavy full-directory scans/hashing while cached in background to stay under OS CPU limits.
        val now = System.currentTimeMillis()
        if (!CloudRecovery.background() && pending.size == verified && now - lastRetentionMs >= 60_000 && ColdHistory.maintenanceAllowed(c)) {
            lastRetentionMs = now
            runCatching {
                val owner = session.session().getJSONObject("user").getString("id")
                val receiptDir = File(c.noBackupFilesDir, "raw_retention_receipts_v1")
                val cacheBytes = dir.listFiles()?.filter { it.isFile }?.sumOf { it.length() } ?: 0L
                val resumeReceipts = receiptDir.listFiles()?.any { it.isFile && it.name.endsWith(".json") } == true
                // A satisfied cache budget must cause ZERO payload readback requests.
                if (cacheBytes > RawCaptureRetention.CAP || resumeReceipts) {
                    // One bounded owner-scoped GET, rather than three requests for each old capture.
                    val proofs = if (cacheBytes > RawCaptureRetention.CAP) retentionProofs(dir, acknowledgements, owner, now) else emptyList()
                    val proofsById = proofs.associateBy { it.getString("capture_id") }
                    val verifiedIds = if (proofs.isEmpty()) emptySet() else
                        SupabaseClient.verifyMarketSourceCapturePayloads(proofs, session.session().getString("access_token"))
                    val r = RawCaptureRetention.trim(dir, acknowledgements,
                        receiptDir, owner, { System.currentTimeMillis() },
                        allowed = { ColdHistory.maintenanceAllowed(c) },
                        verify = { meta, id ->
                            require(id in verifiedIds) { "CAPTURE_PAYLOAD_NOT_VERIFIED" }
                            verifyRetentionProof(meta, id, proofsById.getValue(id))
                        }, maxFiles = proofs.size.coerceAtLeast(1))
                    status.edit().putLong("retained_cache_bytes", r.remaining)
                        .putLong("evicted_files", status.getLong("evicted_files", 0L) + r.files)
                        .putLong("evicted_bytes", status.getLong("evicted_bytes", 0L) + r.freed).apply()
                    LogBuffer.add('I', "BnfSourceUploader", "RAW_CACHE_TRIM: ${r.diagnostic()}")
                }
            }.onFailure { LogBuffer.add('W', "BnfSourceUploader", "RAW_CACHE_RETAINED: ${it.javaClass.simpleName}") }
        }
        status.edit().putString("state", if (pending.size == verified) "TABLE_ROWS_VERIFIED" else "UPLOAD_PENDING")
            .putInt("pending", pending.size - verified).putInt("verified", all.size - pending.size + verified)
            .putLong("checked_at_ms", System.currentTimeMillis()).apply()
    }

    /** Build at most 40 small immutable proofs (2 MiB packed total); oversize rows stay local. */
    internal fun retentionProofs(dir: File, ack: File, owner: String, now: Long): List<JSONObject> {
        val out = arrayListOf<JSONObject>(); var packed = 0L
        val files = dir.listFiles { f -> f.isFile && f.name.matches(Regex("[0-9]+_[0-9a-fA-F-]{36}\\.json")) }
            ?.sortedBy { it.name } ?: return out
        for (metaFile in files.take(80)) {
            if (out.size >= 40) break
            val id = metaFile.name.removeSuffix(".json")
            // Same predicate the deletion uses, so proof selection and deletion cannot drift.
            if (!File(ack, id).isFile || !RawCaptureEligibility.decide(id, now).eligible) continue
            try {
                require(CloudDataPolicy.ownedFile(dir,metaFile))
                val metadataHash = EvaluationStore.sha256Plain(metaFile)
                val meta = JSONObject(metaFile.readText())
                val name = meta.optString("body_file").takeUnless { it.isBlank() || it == "null" }
                require(name == null || name == "$id.body.gz")
                val body = name?.let { File(dir,it) }
                require(body == null || (CloudDataPolicy.ownedFile(dir,body) && body.length() in 1..(4L*1024*1024)))
                val size = body?.length() ?: 0L
                if (packed + size > (if (out.isEmpty()) 4L else 2L) * 1024 * 1024) break
                val payload = body?.readBytes()
                val row = JSONObject().put("capture_id",id).put("owner_id",owner)
                    .put("original_sha256", if (payload == null) JSONObject.NULL else meta.getString("body_sha256"))
                    .put("stored_bytes", payload?.size ?: JSONObject.NULL)
                    .put("original_body", if (payload == null) JSONObject.NULL else ByteaHex.encode(payload))
                    .put("http_status",meta.getInt("http_status"))
                    .put("notes",JSONObject().put("url",meta.getString("url")))
                require(EvaluationStore.sha256Plain(metaFile) == metadataHash)
                row.put("local_metadata_sha256", metadataHash)
                    .put("local_packed_sha256", payload?.let { CloudVault.hash(it) } ?: "")
                packed += size
                out.add(row)
            } catch (_: Exception) { continue }
        }
        return out
    }

    /** The batch proves one immutable generation. Recheck it at the deletion transaction boundary. */
    internal fun verifyRetentionProof(metaFile: File, id: String, proof: JSONObject) {
        require(proof.getString("capture_id") == id)
        require(EvaluationStore.sha256Plain(metaFile) == proof.getString("local_metadata_sha256"))
        val meta = JSONObject(metaFile.readText())
        val name = meta.optString("body_file").takeUnless { it.isBlank() || it == "null" }
        require(name == null || name == "$id.body.gz")
        if (name != null) {
            val body = File(metaFile.parentFile, name)
            require(CloudDataPolicy.ownedFile(metaFile.parentFile!!, body))
            require(body.length() == proof.getLong("stored_bytes") &&
                EvaluationStore.sha256Plain(body) == proof.getString("local_packed_sha256"))
        } else require(proof.isNull("original_body") && proof.getString("local_packed_sha256").isEmpty())
    }

    private fun uploadAndVerify(session: CloudSession, metaFile: File, id: String) {
        val owner = session.session().getJSONObject("user").getString("id")
        require(SupabaseClient.saveMarketSourceCapture(captureRow(metaFile, id, owner),
            session.session().getString("access_token"))) {
            SupabaseClient.lastMarketSourceCaptureError ?: "CAPTURE_PENDING_READBACK"
        }
    }

    /**
     * Build the exact immutable insert row for one captured response.
     *
     * `original_body` carries the canonical PostgreSQL hex representation of the gzip bytes
     * (`\x1f8b...`). It is NOT escaped again here: `JSONObject.toString` already escapes the
     * single backslash for transport, and PostgREST parses it back to one backslash before the
     * bytea input function sees it. An extra backslash made the value arrive as `\\x...`, which
     * bytea reads in *escape* format as 0x5c followed by the literal ASCII `x` and hex text, so
     * `octet_length(original_body)` became `2*stored_bytes + 2` and
     * `mr_live_capture_compressed_limit` rejected the insert with SQLSTATE 23514.
     * `tools/storage_capture_bytea_boundary_test.sql` reproduces both forms against real
     * PostgreSQL; `CaptureByteaSerializationTest` pins the representation this row emits.
     */
    internal fun captureRow(metaFile: File, id: String, owner: String): JSONObject {
        val meta = JSONObject(metaFile.readText())
        require(meta.getString("schema") == BnfRawCapture.DIRECTORY) { "CAPTURE_SCHEMA_MISMATCH" }
        val url = meta.getString("url")
        require(BnfRawCapture.eligible(url)) { "CAPTURE_URL_INELIGIBLE" }
        val bodyFile = meta.optString("body_file", "").takeUnless { it == "null" || it.isBlank() }
        val compressed = bodyFile?.let { name ->
            require(name == "$id.body.gz") { "CAPTURE_BODY_FILE_MISMATCH" }
            val body = File(metaFile.parentFile, name)
            require(body.length() in 1L..4194304L) { "CAPTURE_GZIP_SIZE_LIMIT" }
            body.readBytes().also { require(it.size in 1..4194304) { "CAPTURE_GZIP_SIZE_LIMIT" } }
        }
        var document: JSONObject? = null
        if (compressed != null) {
            val expected = meta.getInt("body_bytes")
            require(expected in 0..(16 * 1024 * 1024)) { "CAPTURE_RAW_SIZE_LIMIT" }
            val raw = GZIPInputStream(compressed.inputStream()).use { gzip ->
                ByteArrayOutputStream().also { output ->
                    val buffer = ByteArray(8192)
                    while (true) {
                        val n = gzip.read(buffer)
                        if (n < 0) break
                        require(output.size() + n <= expected) { "CAPTURE_RAW_LENGTH_OVERFLOW" }
                        output.write(buffer, 0, n)
                    }
                }.toByteArray()
            }
            require(raw.size == expected) { "CAPTURE_RAW_LENGTH_MISMATCH" }
            require(CloudVault.hash(raw) == meta.getString("body_sha256")) { "CAPTURE_BODY_HASH_MISMATCH" }
            document = runCatching { JSONObject(String(raw, Charsets.UTF_8)) }.getOrNull()
        }
        val started = meta.getLong("request_started_ms")
        val received = meta.getLong("request_completed_ms")
        val status = meta.getInt("http_status")
        val source = BnfSourceUrl.parse(url)
        val params = source.params
        val notes = JSONObject().put("url", url).put("capture_schema", BnfRawCapture.DIRECTORY)
            .put("native_sha", BuildConfig.SOURCE_HEAD).put("app_version", BuildConfig.VERSION_NAME)
        for (name in listOf("schema", "source_url", "as_of_date", "status", "source_sha256", "master_decoded_sha256"))
            document?.opt(name)?.let { notes.put(name, it) }
        if (document?.has("data") == true && document?.isNull("data") == true)
            notes.put("missing_reason", "UPSTOX_DATA_NULL")
        return JSONObject().put("capture_id", id).put("owner_id", owner)
            .put("source", source.source).put("endpoint", source.endpoint)
            .put("request_params", params)
            .put("instrument_key", params.opt("instrument_key") ?: JSONObject.NULL)
            .put("contract_expiry", params.opt("expiry_date") ?: params.opt("expiry") ?: JSONObject.NULL)
            .put("session_date", Instant.ofEpochMilli(started).atZone(ist).toLocalDate().toString())
            .put("request_started_at", Instant.ofEpochMilli(started).toString())
            .put("response_received_at", Instant.ofEpochMilli(received).toString())
            .put("http_status", status)
            .put("result", when { status == 200 && compressed != null -> "RECEIVED"
                status == 0 -> "NETWORK_ERROR"
                status == 200 -> "INVALID_BODY"
                else -> "HTTP_ERROR" })
            .put("original_bytes", meta.optInt("body_bytes", 0))
            .put("original_sha256", if (compressed == null) JSONObject.NULL else meta.getString("body_sha256"))
            .put("original_body", if (compressed == null) JSONObject.NULL else ByteaHex.encode(compressed))
            .put("body_encoding", if (compressed == null) "identity" else "gzip")
            .put("stored_bytes", if (compressed == null) JSONObject.NULL else compressed.size)
            .put("notes", notes)
    }
}
