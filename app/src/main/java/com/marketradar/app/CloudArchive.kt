package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest
import org.json.JSONArray
import org.json.JSONObject

/** Save-before-trim outbox. Never substitutes a successful local copy for remote acknowledgement. */
object CloudArchive {
    const val DIRECTORY = "cloud_history_outbox_v1"
    const val ACK_SCHEMA = "mr.archive_ack.v1"
    private const val ACK_FILE = "cloud_archive_ack_v1.json"
    private const val MAX_ACK_HASHES = 50_000
    @Volatile private var root: File? = null
    @Volatile private var ackRoot: File? = null
    private val ackLock = Any()
    /** Destructive eviction of anything other than already-acknowledged outbox files stays off
     * until measured eligibility and a reviewed build approval. [pruneAcknowledged] is the only
     * local deletion, and only for files whose bytes already match a confirmed checkpoint entry. */
    @Volatile var cleanupEnabled: Boolean = false
    fun install(filesDir: File?, noBackupDir: File? = null) {
        root = filesDir?.canonicalFile
        ackRoot = noBackupDir?.canonicalFile
        if (filesDir == null) synchronized(ackLock) { ackMemo = null; cleanupEnabled = false }
    }
    fun bindAckRoot(noBackupDir: File) { ackRoot = noBackupDir.canonicalFile }
    fun preserveJson(name: String, value: Any): Boolean {
        val base = root ?: return true
        return try {
            require(name.matches(Regex("[a-z0-9_]+")))
            val bytes = CloudDataPolicy.clean(value).toString().toByteArray()
            val hash = CloudVault.hash(bytes)
            if (isAcknowledged(hash)) return true
            val relative = "preference_history/$name.json"
            val id = CloudVault.hash(relative.toByteArray()).take(16) + "_" + hash
            val dir = File(base, DIRECTORY).apply { mkdirs() }
            require(dir.usableSpace > bytes.size + 4L * 1024 * 1024)
            val payload = File(dir, "$id.bin")
            if (!payload.exists()) {
                val tmp = File.createTempFile("archive_", ".tmp", dir)
                FileOutputStream(tmp).use { it.write(bytes); it.fd.sync() }; require(tmp.renameTo(payload))
            }
            val metadata = File(dir, "$id.json")
            if (!metadata.exists()) {
                val tmp = File.createTempFile("archive_", ".tmp", dir)
                FileOutputStream(tmp).use { it.write(JSONObject().put("source_path",relative).put("sha256",hash)
                    .put("bytes",bytes.size).toString().toByteArray()); it.fd.sync() }; require(tmp.renameTo(metadata))
            }
            true
        } catch (_: Exception) { false }
    }
    /** Test seams for concurrent-rewrite cases. Cleared by [resetForTest]. */
    @Volatile internal var testAfterEarlyHash: ((File) -> Unit)? = null
    @Volatile internal var testDuringCopy: ((File) -> Unit)? = null
    @Volatile internal var testDuringPrune: (() -> Unit)? = null
    fun preserveBeforeDiscard(file: File): Boolean = preserveFile(file, reviewAudit = false)
    /** Only the owner-checked review audit maintenance route calls this. No hash-only
     * global acknowledgement substitutes for the exact path of an owner-bound audit. */
    internal fun preserveReviewAudit(file: File): Boolean = preserveFile(file, reviewAudit = true)
    private fun preserveFile(file: File, reviewAudit: Boolean): Boolean {
        val base = root ?: return !reviewAudit // Review audit cannot claim staging without a bound app root.
        var tmp: File? = null
        return try {
            val source = file.canonicalFile
            if (!source.exists()) return true
            require(source.path.startsWith(base.path + File.separator))
            val relative = source.relativeTo(base).invariantSeparatorsPath
            require(if (reviewAudit) BnfCandidateAuditArchive.validRelative(relative)
                else CloudDataPolicy.portablePath(relative))
            if (relative.startsWith("$DIRECTORY/")) return false
            val earlyHash = sha256(source)
            testAfterEarlyHash?.invoke(source)
            if (!reviewAudit && isAcknowledged(earlyHash)) {
                // Early ack is only success if the source is still exactly those bytes.
                if (sha256(source) == earlyHash) return true
                return false
            }
            val dir = File(base, DIRECTORY).apply { mkdirs() }
            require(dir.usableSpace > source.length() + 4L * 1024 * 1024) { "PENDING_ARCHIVE_DISK_FULL" }
            tmp = File.createTempFile("archive_", ".tmp", dir)
            val digest = MessageDigest.getInstance("SHA-256")
            var copied = 0L
            var hooked = false
            FileOutputStream(tmp).use { out ->
                source.inputStream().use { input ->
                    val b = ByteArray(32768)
                    while (true) {
                        val n = input.read(b)
                        if (n < 0) break
                        out.write(b, 0, n)
                        digest.update(b, 0, n)
                        copied += n
                        if (!hooked) { hooked = true; testDuringCopy?.invoke(source) }
                    }
                    out.fd.sync()
                }
            }
            val copiedHash = digest.digest().joinToString("") { "%02x".format(it) }
            // Stability contract: hash-before, copied digest, and hash-after must agree.
            // Size/mtime is never treated as proof. If a writer changed the source, fail and keep it.
            if (earlyHash != copiedHash || sha256(source) != copiedHash) {
                tmp!!.delete(); tmp = null
                return false
            }
            val name = CloudVault.hash(relative.toByteArray()).take(16) + "_" + copiedHash
            val payload = File(dir, "$name.bin")
            if (payload.exists()) {
                if (sha256(payload) != copiedHash || payload.length() != copied) {
                    tmp!!.delete(); tmp = null
                    return false
                }
                tmp!!.delete(); tmp = null
            } else {
                require(tmp!!.renameTo(payload)); tmp = null
            }
            val metadata = File(dir, "$name.json")
            if (!metadata.exists()) {
                val m = File(dir, "$name.json.tmp")
                FileOutputStream(m).use { it.write(JSONObject().put("source_path",relative).put("sha256",copiedHash)
                    .put("bytes",copied).toString().toByteArray()); it.fd.sync() }
                require(m.renameTo(metadata))
            } else {
                val meta = JSONObject(metadata.readText())
                if (meta.optString("sha256") != copiedHash || meta.optLong("bytes") != copied) return false
            }
            true
        } catch (_: Exception) {
            tmp?.delete()
            false // caller must retain the original on failure
        }
    }
    /** Bounds for one acknowledged-cleanup call. It runs at the start of EVERY recovery pass (to resume
     *  an interrupted prune), so it must stay cheap: leftovers are taken by the next pass. */
    const val PRUNE_MAX_FILES = 64
    const val PRUNE_MAX_BYTES = 32L * 1024 * 1024
    /** [inspected]: candidates whose bytes were read this call, deleted or not (each counts toward [PRUNE_MAX_FILES]). */
    data class PruneResult(val deleted: Int, val bytesHashed: Long, val stoppedBy: String, val inspected: Int = 0,
                           val resumedPartial: Boolean = false)
    const val PRUNE_STATE = "cloud_archive_prune_v1.json"

    private data class PruneState(val after: String?, val partialName: String?, val partialSig: String?, val resume: BoundedHash.Resume?)
    private fun pruneStateFile(): File? = ackRoot?.let { File(it, PRUNE_STATE) }
    private fun readPruneState(): PruneState = runCatching {
        val f = pruneStateFile() ?: return@runCatching null
        if (!f.isFile || f.length() > 64 * 1024) return@runCatching null
        val d = JSONObject(f.readText())
        val p = d.optJSONObject("partial")
        PruneState(d.optString("after").takeIf { it.isNotBlank() }, p?.optString("name")?.takeIf { it.isNotBlank() },
            p?.optString("sig"), p?.takeIf { it.has("offset") }?.let { BoundedHash.Resume(it.getLong("offset"), it.getString("state")) })
    }.getOrNull() ?: PruneState(null, null, null, null)
    private fun writePruneState(s: PruneState) {
        val f = pruneStateFile() ?: return
        runCatching {
            val d = JSONObject().put("after", s.after ?: "")
            if (s.partialName != null) d.put("partial", JSONObject().put("name", s.partialName).put("sig", s.partialSig ?: "").also { o ->
                s.resume?.let { r -> o.put("offset", r.offset).put("state", r.state) } })
            val tmp = File(f.parentFile, f.name + ".tmp")
            FileOutputStream(tmp).use { it.write(d.toString().toByteArray()); it.fd.sync() }
            require(tmp.renameTo(f))
        }
    }
    private fun pruneKey(f: File) = "%020d:%s".format(f.lastModified(), f.name)

    /**
     * Historical checkpoint index retains the immutable cloud references after this local eviction.
     * Deletes only an outbox file whose bytes hash to its confirmed checkpoint entry.
     *
     * Bounded (Codex R1 finding R2): every candidate whose bytes are read counts toward [maxFiles], deleted
     * or not; bytes are read in 1 MiB blocks with [checkpoint] (the priority gate) and the byte budget
     * checked before every block, so a single file larger than [maxBytes] cannot overrun it. Such a file
     * is hashed with a resumable digest whose position is kept in [PRUNE_STATE] and continued by the
     * next call, also after a restart. Candidates are taken oldest first, rotating from a durable cursor,
     * so a file that never matches cannot starve the ones after it. [heartbeat] runs between blocks
     * (lease renewal, rate-limited by the caller).
     *
     * Deletion proof is unchanged in substance: the file's signature (size, mtime ns, file key) must be
     * the one recorded when its hash started, at every resume and immediately before deletion, and the
     * completed digest must equal the confirmed checkpoint entry. Outbox files are written once by an
     * atomic rename and never modified in place.
     */
    fun pruneAcknowledged(filesDir: File, entries: JSONObject, maxFiles: Int = PRUNE_MAX_FILES,
                          maxBytes: Long = PRUNE_MAX_BYTES, checkpoint: () -> Boolean = { true },
                          heartbeat: () -> Unit = {}): PruneResult {
        return pruneAcknowledged(filesDir, JsonCheckpointEntries(entries), maxFiles, maxBytes, checkpoint, heartbeat)
    }

    internal fun pruneAcknowledged(filesDir: File, entries: CheckpointEntries, maxFiles: Int = PRUNE_MAX_FILES,
                                   maxBytes: Long = PRUNE_MAX_BYTES, checkpoint: () -> Boolean = { true },
                                   heartbeat: () -> Unit = {}): PruneResult {
        testDuringPrune?.invoke()
        val dir = File(filesDir, DIRECTORY)
        var deleted = 0; var hashed = 0L; var inspected = 0; var stoppedBy = "DONE"
        val state = readPruneState()
        val candidates = (dir.listFiles()?.filter { it.isFile && !it.name.endsWith(".tmp") &&
            entries.contains("files/$DIRECTORY/${it.name}") } ?: emptyList())
            .sortedBy { pruneKey(it) }
        // A hash in progress first, then oldest first starting after the cursor, wrapping around.
        val partialFile = state.partialName?.let { n -> candidates.firstOrNull { it.name == n } }
        val start = state.after?.let { a -> candidates.indexOfFirst { pruneKey(it) > a }.let { if (it < 0) 0 else it } } ?: 0
        val order = (listOfNotNull(partialFile) + candidates.drop(start) + candidates.take(start)).distinct()
        var nextState = PruneState(state.after, null, null, null)
        var resumedPartial = false
        for (file in order) {
            if (inspected >= maxFiles) { stoppedBy = "MAX_FILES"; break }
            if (hashed >= maxBytes) { stoppedBy = "MAX_BYTES"; break }
            if (!checkpoint()) { stoppedBy = "PRIORITY_YIELD"; break }
            val entry = entries.entry("files/$DIRECTORY/${file.name}") ?: continue
            val sig = runCatching { RecoveryPassGate.fileSignature(file) }.getOrNull() ?: continue
            val key = pruneKey(file) // before any deletion: a deleted file has no mtime
            val continuing = file == partialFile && state.partialSig == sig
            val resumeFrom = if (continuing) state.resume else null
            if (resumeFrom != null) resumedPartial = true
            val resumable = continuing || hashed + file.length() > maxBytes
            inspected++
            val base = hashed
            val out = BoundedHash.hash({ file.inputStream() }, resumable, resumeFrom) { readHere ->
                if (readHere > 0) heartbeat()
                when {
                    !checkpoint() -> "PRIORITY_YIELD"
                    base + readHere == 0L -> null              // the first block of a call always runs (progress)
                    base + readHere >= maxBytes -> "MAX_BYTES"
                    else -> null
                }
            }
            hashed += out.bytesRead
            when (out) {
                is BoundedHash.Outcome.Stopped -> {
                    // Keep the position; a stop with no resumable state (platform digest) marks the file to be
                    // continued in resumable mode, so repeated interruptions cannot starve it.
                    if (out.bytesRead + (resumeFrom?.offset ?: 0L) > 0L)
                        nextState = PruneState(state.after, file.name, sig, out.resume)
                    stoppedBy = out.reason; break
                }
                is BoundedHash.Outcome.Failed -> { nextState = nextState.copy(after = key); continue }
                is BoundedHash.Outcome.Done -> {
                    val now = runCatching { RecoveryPassGate.fileSignature(file) }.getOrNull()
                    if (now == sig && out.sha256 == entry.optString("sha256")) {
                        recordAcknowledged(out.sha256)
                        if (file.delete()) deleted++
                    }
                    nextState = nextState.copy(after = key)
                }
            }
        }
        if (stoppedBy == "DONE") nextState = PruneState(null, null, null, null) // a full round: start over next time
        writePruneState(nextState)
        // Local outbox entries can be acknowledged without walking an unbounded archive.
        recordAcknowledgedEntries(candidates.asSequence().mapNotNull {
            entries.entry("files/$DIRECTORY/${it.name}")?.optString("sha256")
        })
        return PruneResult(deleted, hashed, stoppedBy, inspected, resumedPartial)
    }
    /** Paths in [oldEntries] under the archive directory that are no longer live locally.
     * The current head should keep these so a later FULL pass cannot drop recoverability
     * or publish an A/B manifest that only differs by the prune. */
    fun retainedRemoteEntries(oldEntries: JSONObject, liveEntries: JSONObject): JSONObject {
        val out = JSONObject()
        oldEntries.keys().forEach { path ->
            if (path.startsWith("files/$DIRECTORY/") && !liveEntries.has(path)) {
                val entry = oldEntries.optJSONObject(path) ?: return@forEach
                if (CloudVault.validHash(entry.optString("sha256"))) out.put(path, entry)
            }
        }
        return out
    }
    fun isAcknowledged(sha256: String): Boolean {
        if (!CloudVault.validHash(sha256)) return false
        return synchronized(ackLock) { ackHashes().contains(sha256) }
    }
    fun recordAcknowledged(sha256: String) {
        if (!CloudVault.validHash(sha256)) return
        synchronized(ackLock) {
            val set = ackHashes()
            if (!set.add(sha256)) return
            persistAck(set)
        }
    }
    private fun recordAcknowledgedEntries(hashes: Sequence<String>) {
        synchronized(ackLock) {
            val set = ackHashes()
            var changed = false
            hashes.forEach { hash ->
                if (CloudVault.validHash(hash) && set.add(hash)) {
                    changed = true
                    if (set.size > MAX_ACK_HASHES) set.remove(set.first())
                }
            }
            if (changed) persistAck(set)
        }
    }
    private fun ackFile(): File? = ackRoot?.let { File(it, ACK_FILE) }
    private var ackMemo: MutableSet<String>? = null
    private fun ackHashes(): MutableSet<String> {
        ackMemo?.let { return it }
        val file = ackFile()
        val set = linkedSetOf<String>()
        if (file != null && file.isFile) runCatching {
            val o = JSONObject(file.readText())
            if (o.optString("schema") == ACK_SCHEMA) {
                val arr = o.optJSONArray("sha256") ?: JSONArray()
                for (i in 0 until arr.length()) {
                    val h = arr.optString(i)
                    if (CloudVault.validHash(h)) set.add(h)
                }
            }
        }
        ackMemo = set
        return set
    }
    private fun persistAck(set: MutableSet<String>) {
        val file = ackFile() ?: return
        while (set.size > MAX_ACK_HASHES) set.remove(set.first())
        val arr = JSONArray()
        set.forEach { arr.put(it) }
        val tmp = File(file.parentFile.apply { mkdirs() }, "$ACK_FILE.tmp")
        FileOutputStream(tmp).use { it.write(JSONObject().put("schema", ACK_SCHEMA).put("count", set.size)
            .put("sha256", arr).toString().toByteArray()); it.fd.sync() }
        if (file.exists()) file.delete()
        require(tmp.renameTo(file))
    }
    internal fun resetForTest() {
        synchronized(ackLock) { ackMemo = null; ackRoot = null; cleanupEnabled = false }
        testAfterEarlyHash = null; testDuringCopy = null; testDuringPrune = null
    }
    private fun sha256(file: File): String = MessageDigest.getInstance("SHA-256").also { md ->
        file.inputStream().use { input ->
            val b = ByteArray(32768)
            while (true) { val n = input.read(b); if (n < 0) break; md.update(b, 0, n) }
        }
    }.digest().joinToString("") { "%02x".format(it) }
}
