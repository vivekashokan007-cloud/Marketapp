package com.marketradar.app

import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Resumable integrity audit of the durable baseline (replaces the six-hour whole-inventory scrub).
 *
 * The old scrub was a full re-hash of every portable file (2.7 GB on the phone) once the in-memory
 * baseline was six hours old. In a process restarted every 17-80 minutes it never completed as
 * designed, and when it did run it was one monolithic job. This audit re-hashes the baseline in
 * bounded slices, round-robin by path, from a durable cursor:
 *  - each slice stops at [SLICE_BYTES], [SLICE_MS] or a priority yield, whichever comes first;
 *  - the cursor survives restart, so an audit interrupted by process death resumes where it was;
 *  - slices are spaced [SLICE_INTERVAL_MS] apart and run whether or not writes keep arriving, so
 *    continuous writes cannot starve it, and it cannot starve them (it only ever takes a slice);
 *  - nothing about it depends on the night or on charging.
 *
 * A file whose signature still matches the baseline but whose bytes no longer hash to it is the
 * silent in-place rewrite the stat signature cannot see. The audit reports it, the caller drops
 * that path from the baseline, and the next pass re-hashes and uploads it. The audit itself never
 * uploads, commits, prunes or deletes.
 *
 * Owner-scoped scheduling metadata only: the cursor names where to resume, never what was verified.
 */
class RecoveryScrub(private val dir: File, private val owner: String) {
    companion object {
        const val FILE = "cloud_recovery_scrub_v1.json"
        const val SCHEMA = "mr.recovery_scrub.v1"
        const val SLICE_BYTES = 64L * 1024 * 1024
        const val MIN_SLICE_BYTES = 4L * 1024 * 1024
        const val SLICE_MS = 5_000L
        const val SLICE_INTERVAL_MS = 5 * 60_000L
        /** The integrity guarantee the old whole-inventory scrub gave: every byte re-proved within six hours. */
        const val TARGET_CYCLE_MS = 6 * 60 * 60_000L

        /** Slice size that completes a cycle within [TARGET_CYCLE_MS] of slices, clamped to [MIN_SLICE_BYTES]..[SLICE_BYTES].
         *  Phone (2.72 GB): ~38 MB per slice, roughly 0.1 s of SHA-256 every five minutes. */
        fun sliceBytesFor(totalBytes: Long): Long {
            val slices = TARGET_CYCLE_MS / SLICE_INTERVAL_MS
            return ((totalBytes + slices - 1) / slices).coerceIn(MIN_SLICE_BYTES, SLICE_BYTES)
        }
    }

    data class Cursor(val after: String?, val cycleStartedWallMs: Long, val cycleBytes: Long,
                      val cyclesCompleted: Long, val lastCycleMs: Long, val mismatches: Long)

    data class SliceResult(val filesVerified: Int, val bytesVerified: Long, val mismatched: List<String>,
                           val skippedChanged: Int, val cycleCompleted: Boolean, val stoppedBy: String,
                           val cursor: Cursor)

    private val file = File(dir, FILE)

    fun cursor(): Cursor = runCatching {
        if (!file.isFile || file.length() > 64 * 1024) return@runCatching null
        val d = JSONObject(file.readText())
        if (d.optString("schema") != SCHEMA || d.optString("owner") != owner) return@runCatching null
        Cursor(d.optString("after").takeIf { it.isNotBlank() && CloudVault.validPath(it) },
            d.optLong("cycle_started_wall_ms"), d.optLong("cycle_bytes"), d.optLong("cycles_completed"),
            d.optLong("last_cycle_ms"), d.optLong("mismatches"))
    }.getOrNull() ?: Cursor(null, 0L, 0L, 0L, 0L, 0L)

    private fun save(c: Cursor) {
        runCatching {
            dir.mkdirs()
            val tmp = File(dir, "$FILE.tmp")
            FileOutputStream(tmp).use {
                it.write(JSONObject().put("schema", SCHEMA).put("owner", owner).put("after", c.after ?: "")
                    .put("cycle_started_wall_ms", c.cycleStartedWallMs).put("cycle_bytes", c.cycleBytes)
                    .put("cycles_completed", c.cyclesCompleted).put("last_cycle_ms", c.lastCycleMs)
                    .put("mismatches", c.mismatches).toString().toByteArray(Charsets.UTF_8))
                it.fd.sync()
            }
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
    }

    /**
     * Audit one bounded slice of [baseline]. [currentSig] returns the path's signature now (null if
     * the path is gone); [hash] returns its SHA-256 now; [checkpoint] is the priority gate and
     * returns false when the slice must stop. Entries for remote-only history are skipped: their
     * bytes are not local and their integrity is the vault's chunk/readback contract.
     */
    fun slice(baseline: Map<String, RecoveryBaseline.Entry>, nowWall: () -> Long, nowMono: () -> Long,
              currentSig: (String) -> String?, hash: (String) -> String, checkpoint: () -> Boolean,
              sliceBytes: Long = SLICE_BYTES, sliceMs: Long = SLICE_MS): SliceResult {
        val prior = cursor()
        val ordered = baseline.keys.filter { !baseline.getValue(it).sig.startsWith(RecoveryBaseline.REMOTE) }.sorted()
        val startIndex = prior.after?.let { a -> ordered.indexOfFirst { it > a }.let { if (it < 0) ordered.size else it } } ?: 0
        val cycleStart = if (prior.after == null || prior.cycleStartedWallMs <= 0L) nowWall() else prior.cycleStartedWallMs
        val started = nowMono()
        var bytes = 0L; var files = 0; var skipped = 0
        val mismatched = ArrayList<String>()
        var last: String? = prior.after
        var stoppedBy = "CYCLE_END"
        var i = startIndex
        while (i < ordered.size) {
            if (bytes >= sliceBytes) { stoppedBy = "SLICE_BYTES"; break }
            if (nowMono() - started >= sliceMs) { stoppedBy = "SLICE_TIME"; break }
            if (!checkpoint()) { stoppedBy = "PRIORITY_YIELD"; break }
            val path = ordered[i]
            val entry = baseline.getValue(path)
            val sig = runCatching { currentSig(path) }.getOrNull()
            if (sig == null || sig != entry.sig) {
                // Changed or gone since the baseline: an ordinary pending change, not an audit finding.
                skipped++
            } else {
                val actual = runCatching { hash(path) }.getOrNull()
                if (actual != null && actual != entry.sha256 && currentSig(path) == entry.sig) mismatched += path
                bytes += entry.size; files++
            }
            last = path
            i++
        }
        val completed = i >= ordered.size && stoppedBy == "CYCLE_END"
        val next = if (completed)
            Cursor(null, 0L, 0L, prior.cyclesCompleted + 1, nowWall() - cycleStart, prior.mismatches + mismatched.size)
        else Cursor(last, cycleStart, (if (prior.after == null) 0L else prior.cycleBytes) + bytes,
            prior.cyclesCompleted, prior.lastCycleMs, prior.mismatches + mismatched.size)
        save(next)
        return SliceResult(files, bytes, mismatched, skipped, completed, stoppedBy, next)
    }

    fun clear() { file.delete() }
}
