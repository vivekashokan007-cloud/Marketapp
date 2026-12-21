package com.marketradar.app

import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Durable verified baseline for the recovery checkpoint (1 Dec 2026, storage/CPU corrections).
 *
 * For every path of a VERIFIED checkpoint this records the stat signature observed immediately
 * before that path's content was hashed, and the hash. A later pass, in this process or after a
 * restart, re-hashes only paths whose signature differs; unchanged paths reuse the recorded hash.
 *
 * Before this file existed the same knowledge lived only in memory (RecoveryPassGate.Baseline), so
 * every new process started at NO_VERIFIED_BASELINE and SHA-256'd the whole portable inventory
 * twice. On the phone that was 5,445,056,894 bytes per FULL pass to upload zero bytes, and the
 * process was being restarted every 17-80 minutes.
 *
 * Trust model, stated rather than implied: a signature match (size + mtime ns + file key) is
 * accepted as "unchanged" exactly as the in-process gate already accepted it. All writers are
 * in-process, so nothing writes while the process is dead, and an interrupted write changes size or
 * mtime. The residual case, an in-place rewrite that keeps size, mtime and file key, is caught by
 * the resumable integrity audit ([RecoveryScrub]), which re-hashes the baseline in bounded slices
 * during ordinary use instead of one six-hour whole-inventory hash.
 *
 * Two-phase commit: the candidate baseline for a manifest is written as PENDING before the cloud
 * commit, and promoted only after head readback. A lost commit response therefore leaves a pending
 * baseline that the next pass promotes when the head proves the commit happened; a revision
 * conflict leaves one that never matches and is discarded. Acknowledging an earlier generation can
 * never mark a later write clean, because each entry carries the signature taken BEFORE its hash:
 * a file rewritten afterwards no longer matches and is re-hashed.
 *
 * Any doubt (corrupt file, other owner or device, unknown manifest) yields null, which costs one
 * full re-hash and never a wrong reuse.
 */
class RecoveryBaseline(private val dir: File) {
    companion object {
        const val FILE = "cloud_recovery_baseline_v2.json"
        const val PENDING = "cloud_recovery_baseline_v2.pending.json"
        const val SCHEMA = "mr.recovery_baseline.v2"
        /**
         * Racily-clean window (as in git's index): a file whose mtime is within this margin of, or after,
         * the moment its signature was taken can be rewritten with the same size inside the same mtime
         * tick, which the signature cannot see. Such an entry is re-hashed at the next walk instead of
         * reused. Covers a write whose FileObserver event was lost to process death before the journal
         * recorded it. Generous for coarse-mtime filesystems; ext4/f2fs keep nanoseconds.
         */
        const val RACY_MS = 2_000L
        /** File mtime (ms) from a signature `f:size:mtimeNs:key` or `x:f:...`; null if not a file signature. */
        fun mtimeMs(sig: String): Long? = sig.removePrefix("x:").split(':').takeIf { it.size >= 3 && it[0] == "f" }
            ?.get(2)?.toLongOrNull()?.let { it / 1_000_000 }
        const val MAX_BYTES = 32L * 1024 * 1024
        /** Signature prefix for a remote-only (cold history) entry; it has no local file. */
        const val REMOTE = "remote:"
    }

    /** [hashedAtMs]: filesystem-clock time just before [sig] was taken for the hash (0 = unknown, treated as racy). */
    data class Entry(val sig: String, val sha256: String, val size: Long, val hashedAtMs: Long = 0L) {
        /** True when the signature alone cannot prove the content unchanged (see [RACY_MS]). */
        fun racy(): Boolean {
            if (sig.startsWith(REMOTE)) return false
            val m = mtimeMs(sig) ?: return false
            return hashedAtMs <= 0L || m + RACY_MS > hashedAtMs
        }
    }
    data class Snapshot(val owner: String, val device: String, val manifestSha256: String,
                        val entries: Map<String, Entry>) {
        fun signatures(): Map<String, String> = entries.mapValues { it.value.sig }
    }

    private val current = File(dir, FILE)
    private val pending = File(dir, PENDING)

    fun load(owner: String, device: String): Snapshot? = read(current, owner, device)
    fun loadPending(owner: String, device: String): Snapshot? = read(pending, owner, device)

    /**
     * The baseline valid for [headManifest]: the current one when it matches; otherwise a pending
     * one that matches (promoted on the spot, because the head proves its commit landed); otherwise
     * null, and stale files are removed so they can never be reused against another head.
     */
    fun resolve(owner: String, device: String, headManifest: String): Snapshot? {
        if (!CloudVault.validHash(headManifest)) return null
        load(owner, device)?.let { if (it.manifestSha256 == headManifest) return it }
        val p = loadPending(owner, device)
        if (p != null && p.manifestSha256 == headManifest) {
            promote()
            return p
        }
        // Neither matches the head: another device committed, or the files belong to an older head.
        clear()
        return null
    }

    fun writePending(s: Snapshot) = write(pending, s)
    fun writeCurrent(s: Snapshot) { write(current, s); pending.delete() }

    /** Pending becomes current. Called after head readback proves the commit. */
    fun promote(): Boolean {
        if (!pending.isFile) return false
        Files.move(pending.toPath(), current.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        EvaluationStore.fsyncDir(dir)
        return true
    }

    fun clear() { current.delete(); pending.delete() }

    private fun canonical(s: Snapshot): String = buildString {
        append(s.owner).append('\n').append(s.device).append('\n').append(s.manifestSha256).append('\n')
        for (path in s.entries.keys.sorted()) {
            val e = s.entries.getValue(path)
            append(path).append('\t').append(e.sig).append('\t').append(e.sha256).append('\t').append(e.size)
                .append('\t').append(e.hashedAtMs).append('\n')
        }
    }

    private fun write(file: File, s: Snapshot) {
        require(s.owner.isNotBlank() && s.device.isNotBlank() && CloudVault.validHash(s.manifestSha256)) { "BASELINE_IDENTITY_REQUIRED" }
        val entries = JSONObject()
        for ((path, e) in s.entries) {
            require(CloudVault.validHash(e.sha256)) { "BASELINE_BAD_HASH" }
            entries.put(path, JSONObject().put("sig", e.sig).put("sha256", e.sha256).put("size", e.size).put("t", e.hashedAtMs))
        }
        val doc = JSONObject().put("schema", SCHEMA).put("owner", s.owner).put("device", s.device)
            .put("manifest_sha256", s.manifestSha256).put("entries", entries)
            .put("content_sha256", CloudVault.hash(canonical(s).toByteArray(Charsets.UTF_8)))
        val bytes = doc.toString().toByteArray(Charsets.UTF_8)
        require(bytes.size <= MAX_BYTES) { "BASELINE_LIMIT" }
        dir.mkdirs()
        val tmp = File(dir, file.name + ".tmp")
        FileOutputStream(tmp).use { it.write(bytes); it.fd.sync() }
        Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        EvaluationStore.fsyncDir(dir)
    }

    private fun read(file: File, owner: String, device: String): Snapshot? = runCatching {
        if (!file.isFile || file.length() > MAX_BYTES) return null
        val doc = JSONObject(file.readText(Charsets.UTF_8))
        if (doc.optString("schema") != SCHEMA) return null
        if (doc.optString("owner") != owner || doc.optString("device") != device) return null
        val manifest = doc.optString("manifest_sha256")
        if (!CloudVault.validHash(manifest)) return null
        val raw = doc.getJSONObject("entries")
        val entries = HashMap<String, Entry>(raw.length() * 2)
        raw.keys().forEach { path ->
            val e = raw.getJSONObject(path)
            val sha = e.getString("sha256")
            if (!CloudVault.validPath(path) || !CloudVault.validHash(sha)) return null
            entries[path] = Entry(e.getString("sig"), sha, e.getLong("size"), e.optLong("t", 0L))
        }
        val s = Snapshot(owner, device, manifest, entries)
        if (doc.optString("content_sha256") != CloudVault.hash(canonical(s).toByteArray(Charsets.UTF_8))) return null
        s
    }.getOrNull()
}
