package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.OutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.LocalDate
import java.time.temporal.ChronoUnit
import org.json.JSONObject

/** Remote-only history is a representation of the SAME checkpoint paths, never a second backend.
 * Index is fsynced before eviction; a crash can leave an extra local copy, never an unindexed loss.
 * Caller holds inventoryGuard exclusively for mutations, and date pins protect consumers.
 * A cache budget never authorizes dropping pending, active, recent, changed or unreadable data.
 */
class ColdHistoryStore(private val files: File, private val privateRoot: File, private val owner: String,
                       private val budgets: Budgets = Budgets()) {
    companion object {
        const val INDEX = "cloud_cold_history_v1.json"
        const val SCHEMA = "mr.cold_history.v1"
        const val EVAL_CAP = 256L * 1024 * 1024
        const val CACHE_CAP = 128L * 1024 * 1024
        const val MAX_FILE = 128L * 1024 * 1024
        const val PASS_BYTES = 128L * 1024 * 1024
        const val MAX_INDEX_BYTES = 4L * 1024 * 1024
        const val MAX_PROTECTION_REASONS = 12
        /** Checked work budget for one pass. */
        const val PASS_BUDGET_MS = 20_000L
        /**
         * Owner-scoped SCHEDULING metadata only (R2-2): where the next pass starts.
         * It is never evidence that any byte was verified, and carries no hashes or sizes.
         */
        const val CURSOR = "cloud_cold_history_cursor_v1.json"
        const val CURSOR_SCHEMA = "mr.cold_history.cursor.v1"
        /**
         * b553: verification that spans slices. Owner-private, scheduling-grade progress for ONE file: how many of
         * its checkpoint chunks have been proven (content address + expansion size, [CloudVault.fetchChunk]) and
         * found byte-identical to the local file. Bound to the owner, the path, the confirmed entry (sha256, size,
         * chunk list) and the local file's size and mtime; any difference discards it. It never authorizes a
         * delete on its own: the delete boundary still re-hashes the local file against the entry and writes the
         * durable reference first.
         */
        const val VERIFY_PROGRESS = "cloud_cold_history_verify_v1.json"
        /**
         * b553 R3: v2 records carry a seal over every field (accidental corruption, a truncated or hand-edited
         * record, or a v1 record from the f36a832 build is discarded and verification restarts at chunk 0), and an
         * impossible count is rejected, never clamped. A v1 record could claim the whole file was proven.
         */
        const val VERIFY_SCHEMA = "mr.cold_history.verify.v2"
        /** Test/rollback seam: false restores the b553 whole-file-per-slice verification. */
        @Volatile @JvmStatic var spanningVerification = true
        /** Test seam (b553 R3): the full-file local hash used by eviction (pre-check and delete boundary). */
        @Volatile @JvmStatic internal var hashLocal: (File) -> String = { EvaluationStore.sha256Plain(it) }
        /** Family age gate in days (evaluation 7, full snapshots 3). */
        fun ageGateDays(path: String): Int = if (path.startsWith("files/evaluation_local_cache/")) 3 else 7
        private val EVAL = Regex("^files/day_evaluation/(snapshots|outcomes|chain_filtered_v3)_(\\d{4}-\\d{2}-\\d{2})\\.json\\.gz$")
        private val CACHE = Regex("^files/evaluation_local_cache/brain_snapshots_(\\d{4}-\\d{2}-\\d{2})\\.jsonl$")
        private val REPORT = Regex("^files/day_evaluation/teacher_research_(\\d{4}-\\d{2}-\\d{2})\\.json$")
        private val METRICS = Regex("^files/evaluation_metrics_ledger/(\\d{4}-\\d{2}-\\d{2})\\.json$")
        fun date(path: String): String? = EVAL.matchEntire(path)?.groupValues?.get(2)
            ?: CACHE.matchEntire(path)?.groupValues?.get(1)
            ?: METRICS.matchEntire(path)?.groupValues?.get(1)
            ?: REPORT.matchEntire(path)?.groupValues?.get(1)
        fun managed(path: String): Boolean = date(path) != null
    }
    data class Budgets(val evaluation: Long = EVAL_CAP, val cache: Long = CACHE_CAP) {
        init { require(evaluation >= 0 && cache >= 0) }
    }
    private val indexFile = File(privateRoot, INDEX)
    private val cursorFile = File(privateRoot, CURSOR)

    /**
     * The path the previous pass stopped on because it ran out of work budget, so this pass can
     * start AFTER it. Ignored when it belongs to another owner, is malformed, or names a path
     * this build does not manage: the pass then simply starts at the beginning.
     *
     * A naked `continue` would not fix the starvation, because the deadline is pass-global: once
     * a remote read has spent the budget, the next iteration exits at the top anyway and the next
     * pass restarts at the same first file. Rotating the starting point is what makes a later
     * affordable candidate reachable.
     */
    private fun readCursor(): String? = runCatching {
        if (!cursorFile.isFile || cursorFile.length() > 64 * 1024) return null
        val doc = JSONObject(cursorFile.readText())
        if (doc.optString("schema") != CURSOR_SCHEMA) return null
        if (doc.optString("owner") != owner) return null          // never inherited across accounts
        doc.optString("after").takeIf { it.isNotBlank() && managed(it) }
    }.getOrNull()

    private fun writeCursor(after: String?) {
        runCatching {
            if (after == null) { cursorFile.delete(); return }
            privateRoot.mkdirs()
            val tmp = File(privateRoot, "$CURSOR.tmp")
            FileOutputStream(tmp).use {
                it.write(JSONObject().put("schema", CURSOR_SCHEMA).put("owner", owner)
                    .put("after", after).toString().toByteArray(Charsets.UTF_8))
                it.fd.sync()
            }
            Files.move(tmp.toPath(), cursorFile.toPath(),
                StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
    }

    /** Round-robin: the same ordering, rotated to begin just after [after]. */
    internal fun <T> rotate(ordered: List<T>, after: String?, key: (T) -> String): List<T> {
        if (after == null || ordered.isEmpty()) return ordered
        val at = ordered.indexOfFirst { key(it) == after }
        if (at < 0) return ordered
        return ordered.subList(at + 1, ordered.size) + ordered.subList(0, at + 1)
    }
    private val progressFile = File(privateRoot, VERIFY_PROGRESS)
    internal data class Progress(val path: String, val sha256: String, val size: Long, val chunksHash: String,
                                 val localSize: Long, val localMtime: Long, val verifiedChunks: Int)
    private fun chunksHash(entry: JSONObject): String = CloudVault.hash(entry.getJSONArray("chunks").toString().toByteArray(Charsets.UTF_8))
    private fun progressSeal(p: Progress): String = CloudVault.hash(
        listOf(VERIFY_SCHEMA, owner, p.path, p.sha256, p.size, p.chunksHash, p.localSize, p.localMtime, p.verifiedChunks)
            .joinToString("\n").toByteArray(Charsets.UTF_8))
    /** b553 R3: true when a progress record existed but was discarded as corrupt (diagnostic only). */
    private var progressRejected = false
    internal fun readProgress(): Progress? {
        if (!progressFile.isFile) return null
        val p = runCatching {
            if (progressFile.length() > 64 * 1024) return@runCatching null
            val d = JSONObject(progressFile.readText())
            if (d.optString("schema") != VERIFY_SCHEMA || d.optString("owner") != owner) return@runCatching null
            val path = d.getString("path"); if (!managed(path)) return@runCatching null
            Progress(path, d.getString("sha256"), d.getLong("size"), d.getString("chunks_hash"),
                d.getLong("local_size"), d.getLong("local_mtime"), d.getInt("verified_chunks"))
                .takeIf { it.verifiedChunks >= 0 && d.optString("seal") == progressSeal(it) }
        }.getOrNull()
        if (p == null) progressRejected = true
        return p
    }
    private fun writeProgress(p: Progress?) {
        runCatching {
            if (p == null) { progressFile.delete(); return }
            privateRoot.mkdirs()
            val tmp = File(privateRoot, "$VERIFY_PROGRESS.tmp")
            FileOutputStream(tmp).use {
                it.write(JSONObject().put("schema", VERIFY_SCHEMA).put("owner", owner).put("path", p.path)
                    .put("sha256", p.sha256).put("size", p.size).put("chunks_hash", p.chunksHash)
                    .put("local_size", p.localSize).put("local_mtime", p.localMtime)
                    .put("verified_chunks", p.verifiedChunks).put("seal", progressSeal(p)).toString().toByteArray(Charsets.UTF_8))
                it.fd.sync()
            }
            Files.move(tmp.toPath(), progressFile.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
    }
    /** Chunks already proven for exactly this file and entry, or 0 (a stale record is discarded). */
    private fun provenChunks(p: Progress?, path: String, entry: JSONObject, file: File): Int {
        if (p == null || p.path != path) return 0
        val same = p.sha256 == entry.getString("sha256") && p.size == entry.getLong("size") &&
            p.chunksHash == chunksHash(entry) && p.localSize == file.length() && p.localMtime == file.lastModified()
        if (!same) return -1
        // b553 R3: an impossible count (more chunks than the entry has) is a corrupt record, not "everything proven".
        return if (p.verifiedChunks in 0..entry.getJSONArray("chunks").length()) p.verifiedChunks else { progressRejected = true; -1 }
    }
    private fun load(): JSONObject {
        require(owner.isNotBlank()) { "EVAL_STORAGE_OWNER_REQUIRED" }
        if (!indexFile.exists()) return JSONObject().put("schema", SCHEMA).put("owner", owner).put("entries", JSONObject())
        require(indexFile.length() <= MAX_INDEX_BYTES) { "EVAL_STORAGE_INDEX_LIMIT" }
        val doc = JSONObject(indexFile.readText())
        require(doc.getString("schema") == SCHEMA && doc.getString("owner") == owner) { "EVAL_STORAGE_INDEX_OWNER_MISMATCH" }
        val entries = doc.getJSONObject("entries")
        entries.keys().forEach { require(managed(it) && CloudVault.validHash(entries.getJSONObject(it).getString("sha256"))) { "EVAL_STORAGE_INDEX_INVALID" } }
        require(doc.getString("index_sha256") == indexHash(entries)) { "EVAL_STORAGE_INDEX_CORRUPT" }
        return doc
    }
    private fun indexHash(entries: JSONObject): String {
        val value = buildString {
            append(owner).append('\n')
            for (path in entries.keys().asSequence().toList().sorted()) {
                val entry = entries.getJSONObject(path)
                append(path).append(':').append(entry.getString("sha256")).append(':').append(entry.getLong("size")).append('\n')
                val chunks = entry.getJSONArray("chunks")
                for (i in 0 until chunks.length()) {
                    val c = chunks.getJSONObject(i)
                    require(CloudVault.validHash(c.getString("hash")) && c.getInt("size") in 1..CloudVault.CHUNK)
                    append(c.getString("hash")).append(':').append(c.getInt("size")).append('\n')
                }
            }
        }
        return CloudVault.hash(value.toByteArray(Charsets.UTF_8))
    }
    private fun save(doc: JSONObject) {
        doc.put("index_sha256", indexHash(doc.getJSONObject("entries")))
        val bytes = doc.toString().toByteArray(Charsets.UTF_8)
        require(bytes.size <= MAX_INDEX_BYTES) { "EVAL_STORAGE_INDEX_LIMIT" }
        privateRoot.mkdirs()
        val tmp = File(privateRoot, "$INDEX.tmp")
        FileOutputStream(tmp).use { it.write(bytes); it.fd.sync() }
        Files.move(tmp.toPath(), indexFile.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        EvaluationStore.fsyncDir(privateRoot)
    }
    private fun local(path: String): File {
        require(managed(path)) { "EVAL_STORAGE_PATH_REFUSED" }
        return File(files, path.removePrefix("files/")).also {
            require(CloudDataPolicy.ownedFile(files, it)) { "EVAL_STORAGE_SYMLINK_REFUSED" }
        }
    }
    /** Missing gzip cannot override a newer plain generation. */
    private fun superseded(path: String): Boolean = path.endsWith(".gz") && File(local(path).path.removeSuffix(".gz")).exists()

    @Synchronized fun remoteOnly(): JSONObject {
        val entries = load().getJSONObject("entries")
        val out = JSONObject()
        entries.keys().forEach { path -> if (!local(path).exists() && !superseded(path)) out.put(path, entries.getJSONObject(path)) }
        return out
    }
    @Synchronized fun hasReference(path: String): Boolean = managed(path) && load().getJSONObject("entries").has(path)

    /** Failure is explicit; callers must not turn unavailable historical evidence into empty input. */
    @Synchronized fun hydrate(path: String, vault: CloudVault): Boolean {
        if (!managed(path)) return false
        val doc = load(); val entries = doc.getJSONObject("entries")
        val entry = entries.optJSONObject(path) ?: return false
        val target = local(path)
        if (superseded(path)) { entries.remove(path); save(doc); return false }
        if (!target.exists()) {
            val size = entry.getLong("size")
            require(size in 0..MAX_FILE && files.usableSpace > size + 8L * 1024 * 1024) { "EVAL_STORAGE_HYDRATE_HEADROOM" }
            target.parentFile!!.mkdirs()
            val tmp = File(target.parentFile, "${target.name}.cold.tmp")
            try {
                vault.restore(entry, FileOutputStream(tmp))
                require(tmp.length() == size && EvaluationStore.sha256Plain(tmp) == entry.getString("sha256")) { "EVAL_STORAGE_HYDRATE_VERIFY" }
                FileOutputStream(tmp, true).use { it.fd.sync() }
                Files.move(tmp.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE)
                EvaluationStore.fsyncDir(target.parentFile!!)
            } finally { tmp.delete() }
        }
        // Drop remote-only metadata BEFORE a writer is allowed to replace the hydrated generation.
        entries.remove(path); save(doc)
        return true
    }
    /**
     * Family-split accounting. `evalBytes`/`cacheBytes` are the bytes of the families this cold
     * path can actually evict; `evalAuxBytes`/`cacheAuxBytes` are the other files that share the
     * same directories and are still counted and reported, just not weighed against a target they
     * cannot satisfy.
     *
     * Before this split the cache counter summed the WHOLE `evaluation_local_cache` directory
     * while only full `brain_snapshots_DATE.jsonl` files were evictable, so auxiliary growth could
     * both trigger eviction of unrelated files and make the outcome permanently
     * PENDING_OR_PROTECTED even with no evictable bytes left. Auxiliary bytes keep their own
     * reported figure and their existing 45-day lifecycle; none of them is deleted here.
     */
    data class Result(val evictedFiles: Int, val bytesFreed: Long, val evalBytes: Long, val cacheBytes: Long,
                      val protectedFiles: Int, val errors: Int, val outcome: String,
                      val evalAuxBytes: Long = 0L, val cacheAuxBytes: Long = 0L,
                      val sampledAtMs: Long = 0L, val protections: Map<String, Int> = emptyMap(),
                      /** Set when this pass ran out of work budget inside one candidate's
                       *  verification; the next pass starts after it. Scheduling only. */
                      val timedOutOnPath: String? = null,
                      /** Corruption / auth / network, as opposed to simply being unaffordable. */
                      val systemicFailure: Boolean = false,
                      /** Bytes downloaded and digest-checked to prove remote copies (metered accounting). */
                      val bytesVerified: Long = 0L,
                      /** Size of the candidate whose verification did not fit the work budget (0 if none): lets the phone log
                       *  say whether the file is too large for one slice rather than merely slow. Measurement only. */
                      val timedOutSizeBytes: Long = 0L,
                      /** b553: the eligibility walk visited every candidate (no time/priority/eviction-cap stop, no error). */
                      val walkComplete: Boolean = false,
                      /** b553: a COMPLETE walk proved that no otherwise-eligible file can progress within the allowance. */
                      val nothingFits: Boolean = false,
                      /** b553: smallest allowance that would let some otherwise-eligible file progress (0 if none). */
                      val minRequiredBytes: Long = 0L,
                      /** b553: earliest wall time a time-gated (48 h) file becomes eligible, Long.MAX_VALUE if none. */
                      val nextEligibleAtMs: Long = Long.MAX_VALUE,
                      /** b553: chunks proven this call for a file whose verification continues in a later slice. */
                      val partialChunks: Int = 0,
                      val partialPath: String? = null, val verifyProgressRejected: Boolean = false) {
        fun diagnostic(): String =
            "outcome=$outcome evicted=$evictedFiles freed=$bytesFreed " +
                "evalManaged=$evalBytes/$EVAL_CAP evalAux=$evalAuxBytes " +
                "cacheManaged=$cacheBytes/$CACHE_CAP cacheAux=$cacheAuxBytes " +
                "sampledAtMs=$sampledAtMs protected=$protectedFiles errors=$errors " +
                "timedOutOn=${timedOutOnPath ?: "none"} timedOutSize=$timedOutSizeBytes systemicFailure=$systemicFailure verified=$bytesVerified " +
                "walk=${if (walkComplete) "COMPLETE" else "PARTIAL"} fit=${if (nothingFits) "NONE:min_required=$minRequiredBytes" else "SOME"} " +
                "spanning=${partialPath?.let { "$it:+$partialChunks" } ?: "none"} " +
                (if (verifyProgressRejected) "verify_progress=REJECTED " else "") + "kept=" +
                (protections.entries.sortedByDescending { it.value }
                    .joinToString(",") { "${it.key}:${it.value}" }.ifEmpty { "none" })
    }

    /**
     * One bounded eviction slice. [passBytes] caps the remote verification download, [passMs] the work
     * time and [maxEvictions] the deletions; callers running in the daytime pass smaller values than
     * the defaults. [allowed] is re-checked between and inside candidates (window, safety, priority).
     */
    @Synchronized fun trim(confirmed: JSONObject, vault: CloudVault, today: LocalDate, now: () -> Long,
                           allowed: () -> Boolean, active: (String) -> Boolean,
                           beforeDelete: (File) -> Unit = {}, afterReference: (File) -> Unit = {},
                           passBytes: Long = PASS_BYTES, passMs: Long = PASS_BUDGET_MS, maxEvictions: Int = 16): Result {
        return trim(JsonCheckpointEntries(confirmed), vault, today, now, allowed, active,
            beforeDelete, afterReference, passBytes, passMs, maxEvictions)
    }

    @Synchronized internal fun trim(confirmed: CheckpointEntries, vault: CloudVault, today: LocalDate, now: () -> Long,
                                    allowed: () -> Boolean, active: (String) -> Boolean,
                                    beforeDelete: (File) -> Unit = {}, afterReference: (File) -> Unit = {},
                                    passBytes: Long = PASS_BYTES, passMs: Long = PASS_BUDGET_MS, maxEvictions: Int = 16): Result {
        val doc = load(); val index = doc.getJSONObject("entries")
        val candidates = listOf("day_evaluation", "evaluation_local_cache", "evaluation_metrics_ledger").flatMap { dir ->
            File(files, dir).listFiles()?.filter { it.isFile } ?: emptyList()
        }
        // Split each directory into the family this path can evict (a managed path) and the rest.
        fun split(dir: String): Pair<Long, Long> {
            var managedBytes = 0L; var auxBytes = 0L
            File(files, dir).listFiles()?.filter { it.isFile }?.forEach { f ->
                val p = "files/" + f.relativeTo(files).invariantSeparatorsPath
                if (managed(p)) managedBytes += f.length() else auxBytes += f.length()
            }
            return managedBytes to auxBytes
        }
        val sampledAtMs = now()
        val evalDay = split("day_evaluation"); val evalLedger = split("evaluation_metrics_ledger")
        val cacheSplit = split("evaluation_local_cache")
        var evalBytes = evalDay.first + evalLedger.first
        val evalAuxBytes = evalDay.second + evalLedger.second
        var cacheBytes = cacheSplit.first
        val cacheAuxBytes = cacheSplit.second
        var freed = 0L; var evicted = 0; var protected = 0; var errors = 0; var examined = 0L
        val protections = LinkedHashMap<String, Int>()
        fun kept(reason: String) {
            protected++
            if (protections.containsKey(reason) || protections.size < MAX_PROTECTION_REASONS)
                protections[reason] = (protections[reason] ?: 0) + 1
        }
        val started = now()
        // Oldest first, then rotated past whatever the previous pass timed out on, so one slow
        // or unreadable candidate cannot hold the front of the queue for ever (R2-2).
        val ordered = candidates
            .sortedBy { date("files/" + it.relativeTo(files).invariantSeparatorsPath) ?: "9999" }
        val startAfter = readCursor()
        var timedOutOn: String? = null
        var timedOutSize = 0L
        var sawSystemicFailure = false
        // b553: a file whose verification is in progress resumes first, so spanning progress is never stranded
        // behind the rotation; every other file keeps the R2-2 order.
        progressRejected = false
        var progress = if (spanningVerification) readProgress() else null
        if (progress == null && spanningVerification && progressFile.isFile) writeProgress(null)  // b553 R3: drop a rejected record
        val rotated = rotate(ordered, startAfter) { "files/" + it.relativeTo(files).invariantSeparatorsPath }
        val queue = progress?.let { p -> rotated.partition { "files/" + it.relativeTo(files).invariantSeparatorsPath == p.path }
            .let { (first, rest) -> if (first.isEmpty()) { writeProgress(null); progress = null; rotated } else first + rest } } ?: rotated
        var stoppedEarly = false
        var budgetBlocked = 0; var minRequired = Long.MAX_VALUE; var transientBlocked = false
        var nextEligibleAt = Long.MAX_VALUE
        var partialChunks = 0; var partialPath: String? = null
        for (file in queue) {
            if (!allowed() || now() - started >= passMs || examined >= passBytes || evicted >= maxEvictions) { stoppedEarly = true; break }
            val path = "files/" + file.relativeTo(files).invariantSeparatorsPath
            val d = date(path) ?: continue
            val eval = !path.startsWith("files/evaluation_local_cache/")
            if ((if (eval) evalBytes <= budgets.evaluation else cacheBytes <= budgets.cache)) continue
            val age = runCatching { ChronoUnit.DAYS.between(LocalDate.parse(d), today) }.getOrDefault(-1)
            val size = file.length()
            val entry = confirmed.entry(path)
            // b553: the allowance is checked LAST so "does not fit" is only ever said of an otherwise-eligible file.
            // With spanning verification the unit of progress is one checkpoint chunk of the file already in
            // progress (or of the first file that does not fit whole when none is); any other file must fit whole.
            val proven = if (spanningVerification && entry != null) provenChunks(progress, path, entry, file) else 0
            val canSpan = spanningVerification && entry != null && (progress == null || progress!!.path == path)
            val need: Long = if (entry == null) size else if (canSpan) {
                val chunks = entry.getJSONArray("chunks"); val k = maxOf(proven, 0)
                if (k < chunks.length()) chunks.getJSONObject(k).getInt("size").toLong() else 0L
            } else size
            // Gates unchanged: evaluation at least 7 days old, full snapshots at least 3, both
            // unchanged for at least 48 hours, no active session and no read/write pin.
            val reason = when {
                age < (if (eval) 7 else 3) -> "AGE_GATE"
                now() - file.lastModified() < 48L * 60 * 60 * 1000 -> {
                    nextEligibleAt = minOf(nextEligibleAt, file.lastModified() + 48L * 60 * 60 * 1000); "RECENTLY_MODIFIED" }
                active(d) -> { transientBlocked = true; "SESSION_ACTIVE" }
                EvaluationStore.pins(d) > 0 -> { transientBlocked = true; "DATE_PINNED" }
                size > MAX_FILE -> "ABOVE_PER_FILE_LIMIT"
                entry == null -> "NO_CONFIRMED_CHECKPOINT_ENTRY"
                superseded(path) -> "SUPERSEDED_BY_NEWER_GENERATION"
                examined + need > passBytes -> { budgetBlocked++; minRequired = minOf(minRequired, need); "PASS_BUDGET_EXHAUSTED" }
                else -> null
            }
            if (reason != null) {
                // A stale or no-longer-eligible in-progress record must not block other files from spanning.
                if (progress?.path == path && reason != "PASS_BUDGET_EXHAUSTED" && reason != "SESSION_ACTIVE" && reason != "DATE_PINNED") {
                    writeProgress(null); progress = null }
                kept(reason); continue
            }
            try {
                require(CloudDataPolicy.ownedFile(files, file)) { "EVAL_STORAGE_SYMLINK_REFUSED" }
                val mtime0 = file.lastModified()
                // b553 R3: a COMPLETE proof bound to this exact entry and local size/mtime skips the pre-check hash; the
                // delete boundary below re-hashes the file under the idle-date lock anyway, so finalization costs one
                // full-file hash instead of two and fits a slice that the pair would overrun.
                val completeProof = canSpan && proven >= 0 && proven == entry!!.getJSONArray("chunks").length()
                if (size != entry!!.getLong("size") || (!completeProof && hashLocal(file) != entry.getString("sha256"))) {
                    if (progress?.path == path) { writeProgress(null); progress = null }
                    kept("LOCAL_BYTES_DIFFER_FROM_CHECKPOINT"); continue
                }
                if (spanningVerification) {
                    val chunks = entry.getJSONArray("chunks")
                    var declared = 0L
                    for (i in 0 until chunks.length()) declared += chunks.getJSONObject(i).getInt("size")
                    require(declared == size) { "FILE_SIZE_MISMATCH" }
                    if (proven < 0) { writeProgress(null); progress = null }
                    var k = if (canSpan) maxOf(proven, 0) else 0
                    val startK = k
                    var interrupted: String? = null
                    java.io.RandomAccessFile(file, "r").use { raf ->
                        while (k < chunks.length()) {
                            val chunk = chunks.getJSONObject(k)
                            val n = chunk.getInt("size")
                            if (examined + n > passBytes) { interrupted = "BUDGET"; break }
                            if (!allowed()) { interrupted = "WINDOW"; break }
                            if (now() - started >= passMs) { interrupted = "TIME"; break }
                            val raw = vault.fetchChunk(chunk)
                            val localBytes = ByteArray(n)
                            raf.seek(k.toLong() * CloudVault.CHUNK); raf.readFully(localBytes)
                            // The remote chunk is the entry's own content-addressed object; if it differs from a
                            // local file whose sha256 equals the entry, the checkpoint itself is inconsistent.
                            require(raw.contentEquals(localBytes)) { "FILE_CORRUPT" }
                            examined += n; k++
                        }
                    }
                    // A chunk that finished after the deadline still counts as proven, but the delete waits for the
                    // next slice (which re-hashes the local file at the boundary), so a slice never overruns into a delete.
                    if (interrupted == null && now() - started >= passMs) interrupted = "TIME"
                    if (k < chunks.length() || interrupted == "TIME") {
                        // Identity is re-read now, so progress recorded against a file that changed during the slice
                        // is never persisted as proof for its new bytes.
                        if ((progress == null || progress!!.path == path) && file.length() == size && file.lastModified() == mtime0) {
                            progress = Progress(path, entry.getString("sha256"), size, chunksHash(entry), size, mtime0, k)
                            writeProgress(progress)
                        }
                        partialChunks = k - startK; partialPath = path
                        when (interrupted) {
                            "TIME" -> { kept("OVER_WORK_BUDGET"); timedOutOn = path; timedOutSize = size; stoppedEarly = true; break }
                            "WINDOW" -> { kept("WINDOW_OR_SAFETY_CLOSED"); stoppedEarly = true; break }
                            else -> { kept("VERIFICATION_IN_PROGRESS"); continue }   // allowance spent; smaller files may still fit
                        }
                    }
                } else {
                    // Restore to a digest-only sink: checks EVERY chunk and final file against the confirmed entry.
                    vault.restore(entry, object : OutputStream() {
                        override fun write(b: Int) { require(allowed() && now() - started < passMs) { "EVAL_STORAGE_PAUSED" } }
                        override fun write(b: ByteArray, off: Int, len: Int) { require(allowed() && now() - started < passMs) { "EVAL_STORAGE_PAUSED" } }
                    })
                    examined += size
                }
                beforeDelete(file)
                var mutated = false
                val removed = EvaluationStore.withIdleDate(d) {
                    if (!allowed() || active(d)) false
                    else if (file.length() != size || hashLocal(file) != entry.getString("sha256")) { mutated = true; false }
                    else {
                        index.put(path, JSONObject(entry.toString())); save(doc) // durable reference BEFORE delete
                        afterReference(file)
                        if (!allowed() || now() - started >= passMs) false else file.delete()
                    }
                } ?: false
                if (!removed) {
                    // b553 R3: a transient deferral (date pinned, window/priority closed, deadline crossed inside the
                    // final hash, delete refused) keeps the COMPLETED proof for this identical entry and local file,
                    // so the next eligible slice finalizes without downloading again. Any mutation invalidates it.
                    val identical = spanningVerification && !mutated && file.isFile && file.length() == size &&
                        file.lastModified() == mtime0 && (progress == null || progress!!.path == path)
                    if (identical) {
                        progress = Progress(path, entry.getString("sha256"), size, chunksHash(entry), size, mtime0,
                            entry.getJSONArray("chunks").length())
                        writeProgress(progress)
                        kept("DELETE_DEFERRED_PROOF_KEPT")
                    } else {
                        if (progress?.path == path) { writeProgress(null); progress = null }
                        kept("CHANGED_OR_UNSAFE_AT_DELETE_BOUNDARY")
                    }
                    continue
                }
                if (progress?.path == path) { writeProgress(null); progress = null }
                EvaluationStore.fsyncDir(file.parentFile!!)
                evicted++; freed += size
                if (eval) evalBytes -= size else cacheBytes -= size
            } catch (_: Exception) {
                // Keep local bytes on ALL uncertainty. What differs is only the reported reason
                // and whether the next pass starts somewhere else.
                errors++; stoppedEarly = true
                when {
                    // The work budget ran out inside this candidate's verification. It is not
                    // corrupt, not missing and not an auth failure: it is simply unaffordable in
                    // one pass. Start the next pass after it so later candidates are reachable.
                    now() - started >= passMs -> { kept("OVER_WORK_BUDGET"); timedOutOn = path; timedOutSize = size }
                    // The night window closed or a safety condition changed mid-verification.
                    // Nothing about this candidate is implicated, so the order is NOT rotated.
                    !allowed() -> kept("WINDOW_OR_SAFETY_CLOSED")
                    // Corruption, a missing chunk, or an auth/network failure. Do not rotate and
                    // do not keep scanning: that would hammer the backend while unauthenticated.
                    else -> { kept("VERIFICATION_FAILED"); sawSystemicFailure = true; if (progress?.path == path) { writeProgress(null); progress = null } }
                }
                break
            }
        }
        // Scheduling metadata only. Cleared whenever a pass finishes without timing out, so the
        // rotation cannot drift once the backlog is affordable again.
        writeCursor(timedOutOn)
        val walkComplete = !stoppedEarly && errors == 0
        val nothingFits = walkComplete && evicted == 0 && examined == 0L && budgetBlocked > 0 && !transientBlocked
        return Result(evicted, freed, evalBytes, cacheBytes, protected, errors,
            if (evalBytes <= budgets.evaluation && cacheBytes <= budgets.cache) "WITHIN_BUDGET" else "PENDING_OR_PROTECTED",
            evalAuxBytes, cacheAuxBytes, sampledAtMs, protections,
            timedOutOnPath = timedOutOn, systemicFailure = sawSystemicFailure, bytesVerified = examined,
            timedOutSizeBytes = timedOutSize, walkComplete = walkComplete, nothingFits = nothingFits,
            minRequiredBytes = if (minRequired == Long.MAX_VALUE) 0L else minRequired,
            nextEligibleAtMs = nextEligibleAt, partialChunks = partialChunks, partialPath = partialPath,
            verifyProgressRejected = progressRejected)
    }
}
