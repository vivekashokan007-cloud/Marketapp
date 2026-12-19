package com.marketradar.app

import android.content.Context
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.attribute.BasicFileAttributes
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId

/** Local retry staging only. A receipt is cloud-verified only after source-table
 * readback and independently checking its server receipt clock and exact body. */
internal object EvaluationRunEvidence {
    const val URL = "marketradar://capture/evaluation-run"
    const val SCHEMA = "mr.evaluation_run_receipt.v1"
    private val ownerPattern = Regex("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    private val digestPattern = Regex("[0-9a-f]{64}")
    private val runPattern = Regex("erun_[0-9a-f]{32}")
    private const val MAX_TEXT = 2 * 1024 * 1024
    private const val MAX_RECEIPT_BYTES = MAX_TEXT * 3
    private const val MAX_TOTAL_FILES = 1024
    private const val MAX_TOTAL_BYTES = 256L * 1024 * 1024
    private val checkpointName = Regex("(${ownerPattern.pattern})_erun_[0-9a-f]{32}_[0-9a-f]{64}[.]json")
    private fun ownerOf(name: String) = checkpointName.matchEntire(name)?.groupValues?.get(1)
    private fun quarantineDir(queue: File) = File(queue.parentFile, "${queue.name}_quarantine_v1")

    // Quarantine is separate from intake, never uploaded or automatically erased.
    // A finite forensic budget still fails explicitly if exhausted. Moving an
    // existing nonregular entry preserves it without following links.
    private class Quarantine(private val queue: File) {
        private val dir = quarantineDir(queue)
        private var count = 0
        private var bytes = 0L
        init {
            if (Files.isSymbolicLink(dir.toPath()) || !(dir.isDirectory || dir.mkdirs()))
                throw Backpressure("QUARANTINE_UNAVAILABLE")
            Files.newDirectoryStream(dir.toPath()).use { entries ->
                for (p in entries) {
                    if (++count > MAX_TOTAL_FILES) throw Backpressure("QUARANTINE_FILE_LIMIT")
                    val attrs = Files.readAttributes(p, BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
                    if (attrs.size() > MAX_TOTAL_BYTES - bytes) throw Backpressure("QUARANTINE_BYTE_LIMIT")
                    bytes += attrs.size()
                }
            }
        }
        fun move(entry: File) {
            if (count >= MAX_TOTAL_FILES) throw Backpressure("QUARANTINE_FILE_LIMIT")
            val attrs = Files.readAttributes(entry.toPath(), BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
            if (attrs.size() > MAX_TOTAL_BYTES - bytes) throw Backpressure("QUARANTINE_BYTE_LIMIT")
            // Use an atomic same-filesystem rename, not copy/delete. Preserve
            // original bytes and type (including symlinks, without following).
            val target = File(dir, java.util.UUID.randomUUID().toString() + "_" + entry.name)
            Files.move(entry.toPath(), target.toPath(),java.nio.file.StandardCopyOption.ATOMIC_MOVE)
            count++
            bytes += attrs.size()
        }
    }

    /** Only deterministic content failures justify quarantine. IO, allocation,
     * permission and unexpected implementation failures remain retryable. */
    internal fun invalidReceipt(
        queue: File, file: File, owner: String,
        read: (File) -> String = ::readReceipt
    ): Boolean = try {
        verifiedReceipt(queue,file,owner,read)
        false
    } catch (_: org.json.JSONException) { true
    } catch (_: IllegalArgumentException) { true
    } catch (_: java.time.format.DateTimeParseException) { true
    } catch (_: BnfBoundedBody.TooLarge) { true
    }

    private fun verifiedReceipt(queue: File, file: File, owner: String,
                                read: (File) -> String = ::readReceipt): JSONObject {
        require(CloudDataPolicy.ownedFile(queue,file))
        // Unlike File.length(), NIO metadata reports read/access errors instead
        // of returning zero and turning a transient fault into "invalid bytes".
        val attrs = Files.readAttributes(file.toPath(),BasicFileAttributes::class.java,LinkOption.NOFOLLOW_LINKS)
        require(attrs.isRegularFile && attrs.size() in 1L..MAX_RECEIPT_BYTES.toLong())
        val doc = JSONObject(read(file))
        validate(doc, owner, doc.getLong("observed_ms"))
        require(file.name == "${owner}_${doc.getString("run_id")}_${doc.getString("run_sha256")}.json")
        return doc
    }

    /** Repair only impossible-to-transfer entries. Foreign checkpoints remain
     * available when their original owner returns. No temp bytes are deleted. */
    private fun repair(queue: File, owner: String) {
        require(!Files.isSymbolicLink(queue.toPath()))
        var scanned = 0
        val quarantine by lazy { Quarantine(queue) }
        Files.newDirectoryStream(queue.toPath()).use { entries ->
            for (entry in entries) {
                if (++scanned > MAX_TOTAL_FILES * 4) throw Backpressure("SCAN_LIMIT")
                val file = entry.toFile()
                val belonging = ownerOf(file.name)
                val regular = Files.isRegularFile(entry, LinkOption.NOFOLLOW_LINKS)
                if (!regular || belonging == null) quarantine.move(file)
                else if (belonging == owner && invalidReceipt(queue,file,owner))
                    quarantine.move(file)
            }
        }
    }
    // Retry staging is a cache with explicit backpressure. Never prune an
    // unacknowledged checkpoint to make room for a newer one.
    internal const val MAX_QUEUE_FILES = 256
    internal const val MAX_QUEUE_BYTES = 64L * 1024 * 1024
    internal class Backpressure(val reason: String) : IllegalStateException(
        "EVALUATION_EVIDENCE_BACKPRESSURE:$reason; pending checkpoints retained; upload and retry")

    private fun reserveCapacity(queue: File, owner: String, incomingBytes: Int) {
        require(queue.isDirectory || queue.mkdirs() || queue.isDirectory)
        if (Files.isSymbolicLink(queue.toPath())) throw Backpressure("UNSAFE_QUEUE")
        var count = 0
        var bytes = 0L
        var totalCount = 0
        var totalBytes = 0L
        Files.newDirectoryStream(queue.toPath()).use { entries ->
            for (entry in entries) {
                if (++totalCount >= MAX_TOTAL_FILES) throw Backpressure("TOTAL_FILE_LIMIT")
                val attrs = Files.readAttributes(entry, BasicFileAttributes::class.java, LinkOption.NOFOLLOW_LINKS)
                if (!attrs.isRegularFile || ownerOf(entry.fileName.toString()) == null)
                    throw Backpressure("UNSAFE_ENTRY")
                val length = attrs.size()
                if (length > MAX_TOTAL_BYTES - totalBytes) throw Backpressure("TOTAL_BYTE_LIMIT")
                totalBytes += length
                if (ownerOf(entry.fileName.toString()) == owner) {
                    if (++count >= MAX_QUEUE_FILES) throw Backpressure("FILE_LIMIT")
                    if (length > MAX_QUEUE_BYTES - bytes) throw Backpressure("BYTE_LIMIT")
                    bytes += length
                }
            }
        }
        if (incomingBytes.toLong() > MAX_QUEUE_BYTES - bytes) throw Backpressure("BYTE_LIMIT")
        if (incomingBytes.toLong() > MAX_TOTAL_BYTES - totalBytes) throw Backpressure("TOTAL_BYTE_LIMIT")
    }

    private fun readReceipt(file: File): String = file.inputStream().use {
        BnfBoundedBody.read(it, -1, MAX_RECEIPT_BYTES).toString(Charsets.UTF_8)
    }

    fun localOwner(c: Context): String? = CloudRecovery.owner(c).takeIf {
        ownerPattern.matches(it) && BnfCloudAuth.cachedOwnerId() == it
    }

    fun atomicWrite(file: File, text: String) {
        val parent = requireNotNull(file.parentFile)
        require(parent.isDirectory || parent.mkdirs() || parent.isDirectory)
        val tmp = File.createTempFile("evaluation_", ".tmp", parent)
        try {
            FileOutputStream(tmp).use {
                it.write(text.toByteArray(Charsets.UTF_8)); it.fd.sync()
            }
            require(tmp.renameTo(file))
        } finally { tmp.delete() }
    }

    private fun sha(text: String) = CloudVault.hash(text.toByteArray(Charsets.UTF_8))

    fun validate(doc: JSONObject, owner: String, observed: Long): LocalDate {
        require(ownerPattern.matches(owner) && doc.getString("owner_id") == owner)
        require(doc.getString("schema") == SCHEMA && doc.getString("event") == "evaluation_run_checkpoint")
        require(doc.getLong("observed_ms") == observed && observed > 0)
        val text = doc.getString("run_text")
        require(text.toByteArray(Charsets.UTF_8).size in 1..MAX_TEXT && sha(text) == doc.getString("run_sha256"))
        val run = JSONObject(text)
        val runId = run.getString("run_id")
        val manifestText = doc.getString("manifest_text")
        require(manifestText == EvaluationRunLedger.canonicalJson(run.getJSONObject("input_manifest")) &&
            sha(manifestText) == run.getString("input_manifest_hash"))
        require(runPattern.matches(runId) && runId == doc.getString("run_id") &&
            run.getString("evidence_owner_id") == owner)
        val day = LocalDate.parse(doc.getString("session_date"))
        require(day.toString() == doc.getString("session_date") && run.getString("session_date") == day.toString() &&
            day <= Instant.ofEpochMilli(observed).atZone(ZoneId.of("Asia/Kolkata")).toLocalDate())
        require(doc.has("previous_run_sha256") && (doc.isNull("previous_run_sha256") ||
            (digestPattern.matches(doc.getString("previous_run_sha256")) &&
                doc.getString("previous_run_sha256") != doc.getString("run_sha256"))))
        return day
    }

    /** Store the immutable checkpoint BEFORE replacing its predecessor mirror.
     * On write failure the caller must not claim that this stage was saved. */
    @Synchronized fun stage(queue: File, owner: String, run: JSONObject, previousText: String?, now: Long) {
        val text = run.toString()
        val previous = previousText?.let { runCatching { JSONObject(it) }.getOrNull() }
            ?.takeIf { it.optString("run_id") == run.optString("run_id") && it.optString("evidence_owner_id") == owner }
        val hash = sha(text)
        val priorHash = previous?.let { sha(requireNotNull(previousText)) }
        if (priorHash == hash) return
        val doc = JSONObject().put("schema", SCHEMA).put("event", "evaluation_run_checkpoint")
            .put("owner_id", owner).put("session_date", run.getString("session_date"))
            .put("run_id", run.getString("run_id")).put("observed_ms", now)
            .put("run_sha256", hash).put("previous_run_sha256", priorHash ?: JSONObject.NULL)
            .put("run_text", text)
            .put("manifest_text", EvaluationRunLedger.canonicalJson(run.getJSONObject("input_manifest")))
        validate(doc, owner, now)
        val file = File(queue, "${owner}_${run.getString("run_id")}_$hash.json")
        // Retry after a crash before mirror replacement: preserve the original checkpoint.
        if (file.exists()) {
            require(!Files.isSymbolicLink(queue.toPath()) && CloudDataPolicy.ownedFile(queue,file))
            val existing = JSONObject(readReceipt(file))
            validate(existing, owner, existing.getLong("observed_ms"))
            require(existing.getString("run_sha256") == hash &&
                existing.opt("previous_run_sha256") == doc.opt("previous_run_sha256"))
        } else {
            val receipt = doc.toString()
            val bytes = receipt.toByteArray(Charsets.UTF_8).size
            require(bytes <= MAX_RECEIPT_BYTES)
            try { reserveCapacity(queue, owner, bytes) }
            catch (e: Backpressure) {
                if (e.reason == "UNSAFE_QUEUE") throw e
                repair(queue,owner)
                reserveCapacity(queue,owner,bytes)
            }
            atomicWrite(file, receipt)
        }
    }

    private fun queue(c: Context) = File(c.noBackupFilesDir, "evaluation_evidence_pending_v1")

    fun stage(c: Context, run: JSONObject, previousText: String?) {
        val owner = run.optString("evidence_owner_id")
        // Never retroactively attribute legacy or another account's evidence.
        if (!ownerPattern.matches(owner)) return
        stage(queue(c), owner, run, previousText, System.currentTimeMillis())
    }

    @Synchronized fun enqueueRaw(queue: File, root: File, owner: String, limit: Int = 8,
                                 reader: (File) -> String = ::readReceipt): Int {
        if (!ownerPattern.matches(owner)) return 0
        var count = 0
        // Bound legacy backlog enumeration as well as newly staged intake.
        // A partial scan grants no acknowledgement for anything not examined.
        val candidates = runCatching {
            require(!Files.isSymbolicLink(queue.toPath()))
            val files = mutableListOf<File>()
            Files.newDirectoryStream(queue.toPath()).use { entries ->
                var scanned = 0
                for (entry in entries) {
                    if (++scanned > MAX_QUEUE_FILES * 16) break
                    val file = entry.toFile()
                    if (file.name.startsWith("${owner}_") && file.name.endsWith(".json") &&
                        Files.isRegularFile(entry, LinkOption.NOFOLLOW_LINKS)) files.add(file)
                }
            }
            files.sortedWith(compareBy<File> { it.lastModified() }.thenBy { it.name })
        }.getOrDefault(emptyList())
        // Remove the malformed-head starvation vector. A failed *valid*
        // capture is not corruption and remains queued for its owner.
        val quarantine by lazy { Quarantine(queue) }
        for (file in candidates.take(MAX_TOTAL_FILES * 4)) {
            if (count >= limit) break
            val invalid = try { invalidReceipt(queue,file,owner,reader) }
            catch (_: Exception) { continue } // retry storage/unknown failures in place
            if (invalid) {
                // On quarantine failure retain the entry and continue to valid work.
                runCatching { quarantine.move(file) }
                continue
            }
            val transferred = runCatching {
                require(CloudDataPolicy.ownedFile(queue,file) && file.length() in 1L..MAX_RECEIPT_BYTES.toLong())
                val text = reader(file)
                val doc = JSONObject(text)
                val now = doc.getLong("observed_ms")
                validate(doc, owner, now)
                require(file.name == "${owner}_${doc.getString("run_id")}_${doc.getString("run_sha256")}.json")
                BnfRawCapture.record(root, URL, now, now, 200, text.toByteArray(Charsets.UTF_8), evidenceOwnerId = owner)
            }.getOrDefault(false)
            if (transferred && file.delete()) count++
        }
        return count
    }

    fun enqueueRaw(c: Context): Int = localOwner(c)?.let { enqueueRaw(queue(c), c.filesDir, it) } ?: 0
}
