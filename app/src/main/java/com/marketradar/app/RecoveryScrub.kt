package com.marketradar.app

import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.InputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Resumable integrity audit of the durable baseline (replaces the six-hour whole-inventory scrub).
 *
 * The old scrub re-hashed every portable file (2.7 GB on the phone) once the in-memory baseline was
 * six hours old. This audit re-hashes the baseline in bounded slices, round-robin by path, from a
 * durable cursor:
 *  - each slice stops at its byte budget, its time budget or a priority yield, checked between 1 MiB
 *    blocks ([BoundedHash]); a file larger than what is left is hashed with a resumable digest and
 *    continued in the next slice, also after a restart, so no file is starved;
 *  - slices are spaced [SLICE_INTERVAL_MS] apart whatever else is happening;
 *  - nothing about it depends on the night or on charging.
 *
 * Outcomes (Codex R1, 1 Dec 2026):
 *  - VERIFIED: the bytes hash to the baseline and the signature held throughout. Only these count
 *    toward [SliceResult.bytesVerified] and cycle completion.
 *  - MISMATCH: signature unchanged but different bytes (the silent rewrite a stat cannot see).
 *  - READ ERROR: the read failed. Never counted as verified. Recorded durably with its attempt count,
 *    retried in later slices (the least recently tried first), and resolved only by a later successful
 *    verification or by the path disappearing.
 *  - CHANGED: the signature moved since the baseline: a pending change for the checkpoint, not a finding.
 * A cycle is CLEAN only when a whole sweep finished with no unresolved read error. [Cursor.auditAgeMs]
 * is measured from the start of the last clean cycle: every byte in the baseline was verified at or
 * after that time. There is no wall-clock guarantee; the age is reported, not promised.
 *
 * The audit itself never uploads, commits, prunes or deletes. Owner-scoped scheduling metadata only.
 */
class RecoveryScrub(private val dir: File, private val owner: String) {
    companion object {
        const val FILE = "cloud_recovery_scrub_v2.json"
        const val SCHEMA = "mr.recovery_scrub.v2"
        const val SLICE_BYTES = 64L * 1024 * 1024
        const val MIN_SLICE_BYTES = 4L * 1024 * 1024
        const val SLICE_MS = 5_000L
        const val SLICE_INTERVAL_MS = 5 * 60_000L
        /** Sizing target only: a cycle's worth of slices in six hours of uptime. Not a guarantee. */
        const val TARGET_CYCLE_MS = 6 * 60 * 60_000L
        const val MAX_ERRORS = 256
        const val MAX_ERROR_RETRIES_PER_SLICE = 4
        private const val MAX_CURSOR_BYTES = 256 * 1024

        /** Slice size that would complete a cycle within [TARGET_CYCLE_MS] of uninterrupted slices,
         *  clamped to [MIN_SLICE_BYTES]..[SLICE_BYTES]. Phone (2.72 GB): about 38 MB per slice. */
        fun sliceBytesFor(totalBytes: Long): Long {
            val slices = TARGET_CYCLE_MS / SLICE_INTERVAL_MS
            return ((totalBytes + slices - 1) / slices).coerceIn(MIN_SLICE_BYTES, SLICE_BYTES)
        }
    }

    data class ReadError(val sig: String, val attempts: Int, val firstWallMs: Long, val lastWallMs: Long, val error: String)
    /** A hash stopped between blocks; [resume] null means "restart this path in resumable mode". */
    data class Partial(val path: String, val sig: String, val resume: BoundedHash.Resume?)

    data class Cursor(val after: String?, val sweepStartedWallMs: Long, val sweepBytesVerified: Long,
                      val sweepHadErrors: Boolean, val sweepHadMismatch: Boolean, val cyclesCompleted: Long,
                      val lastCleanCycleStartWallMs: Long, val lastCleanCycleEndWallMs: Long, val mismatches: Long,
                      val errors: Map<String, ReadError>, val errorsOverflowed: Boolean, val partial: Partial?) {
        /** Every baseline byte was verified at or after (now - age); null before the first clean cycle. */
        fun auditAgeMs(nowWall: Long): Long? = lastCleanCycleStartWallMs.takeIf { it > 0 }?.let { (nowWall - it).coerceAtLeast(0) }
        companion object { val EMPTY = Cursor(null, 0L, 0L, false, false, 0L, 0L, 0L, 0L, emptyMap(), false, null) }
    }

    data class SliceResult(val filesVerified: Int, val bytesVerified: Long, val bytesRead: Long,
                           val mismatched: List<String>, val readErrors: List<String>, val resolvedErrors: List<String>,
                           val skippedChanged: Int, val sweepCompleted: Boolean, val cycleCompleted: Boolean,
                           val stoppedBy: String, val cursor: Cursor) {
        val unresolvedErrors: Int get() = cursor.errors.size
    }

    private val file = File(dir, FILE)

    fun cursor(): Cursor = runCatching {
        if (!file.isFile || file.length() > MAX_CURSOR_BYTES) return@runCatching null
        val d = JSONObject(file.readText())
        if (d.optString("schema") != SCHEMA || d.optString("owner") != owner) return@runCatching null
        val errors = LinkedHashMap<String, ReadError>()
        d.optJSONObject("errors")?.let { e -> e.keys().forEach { p ->
            val o = e.getJSONObject(p)
            if (CloudVault.validPath(p)) errors[p] = ReadError(o.optString("sig"), o.optInt("attempts"),
                o.optLong("first_wall_ms"), o.optLong("last_wall_ms"), o.optString("error"))
        } }
        val partial = d.optJSONObject("partial")?.let { p ->
            val path = p.optString("path")
            if (!CloudVault.validPath(path)) null
            else Partial(path, p.optString("sig"), if (p.has("offset")) BoundedHash.Resume(p.getLong("offset"), p.getString("state")) else null)
        }
        Cursor(d.optString("after").takeIf { it.isNotBlank() && CloudVault.validPath(it) },
            d.optLong("sweep_started_wall_ms"), d.optLong("sweep_bytes_verified"), d.optBoolean("sweep_had_errors"),
            d.optBoolean("sweep_had_mismatch"),
            d.optLong("cycles_completed"), d.optLong("last_clean_cycle_start_wall_ms"),
            d.optLong("last_clean_cycle_end_wall_ms"), d.optLong("mismatches"), errors,
            d.optBoolean("errors_overflowed"), partial)
    }.getOrNull() ?: Cursor.EMPTY

    private fun save(c: Cursor) {
        runCatching {
            dir.mkdirs()
            val errors = JSONObject()
            c.errors.forEach { (p, e) -> errors.put(p, JSONObject().put("sig", e.sig).put("attempts", e.attempts)
                .put("first_wall_ms", e.firstWallMs).put("last_wall_ms", e.lastWallMs).put("error", e.error)) }
            val d = JSONObject().put("schema", SCHEMA).put("owner", owner).put("after", c.after ?: "")
                .put("sweep_started_wall_ms", c.sweepStartedWallMs).put("sweep_bytes_verified", c.sweepBytesVerified)
                .put("sweep_had_errors", c.sweepHadErrors).put("sweep_had_mismatch", c.sweepHadMismatch)
                .put("cycles_completed", c.cyclesCompleted)
                .put("last_clean_cycle_start_wall_ms", c.lastCleanCycleStartWallMs)
                .put("last_clean_cycle_end_wall_ms", c.lastCleanCycleEndWallMs).put("mismatches", c.mismatches)
                .put("errors", errors).put("errors_overflowed", c.errorsOverflowed)
            c.partial?.let { p -> d.put("partial", JSONObject().put("path", p.path).put("sig", p.sig).also { o ->
                p.resume?.let { r -> o.put("offset", r.offset).put("state", r.state) } }) }
            val tmp = File(dir, "$FILE.tmp")
            FileOutputStream(tmp).use { it.write(d.toString().toByteArray(Charsets.UTF_8)); it.fd.sync() }
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
    }

    /**
     * Audit one bounded slice of [baseline]. [currentSig] returns the path's signature now (null if
     * gone); [open] opens its current bytes; [checkpoint] is the priority gate and returns false when
     * the slice must stop. Remote-only history entries are skipped: their bytes are not local and
     * their integrity is the vault's chunk/readback contract.
     */
    fun slice(baseline: Map<String, RecoveryBaseline.Entry>, nowWall: () -> Long, nowMono: () -> Long,
              currentSig: (String) -> String?, open: (String) -> InputStream, checkpoint: () -> Boolean,
              sliceBytes: Long = SLICE_BYTES, sliceMs: Long = SLICE_MS): SliceResult {
        val prior = cursor()
        val local = baseline.filterValues { !it.sig.startsWith(RecoveryBaseline.REMOTE) }
        val ordered = local.keys.sorted()
        val started = nowMono()
        var bytesRead = 0L; var bytesVerified = 0L; var files = 0; var skipped = 0
        val mismatched = ArrayList<String>(); val readErrors = ArrayList<String>(); val resolved = ArrayList<String>()
        val errors = LinkedHashMap(prior.errors)
        var overflowed = prior.errorsOverflowed
        var sweepHadErrors = prior.sweepHadErrors
        var sweepHadMismatch = prior.sweepHadMismatch
        var partial: Partial? = null
        var stoppedBy: String? = null

        // The limits, asked before every block. The first block of a slice always runs (progress).
        fun limit(sliceReadSoFar: Long): String? = when {
            !checkpoint() -> "PRIORITY_YIELD"
            sliceReadSoFar == 0L -> null
            sliceReadSoFar >= sliceBytes -> "SLICE_BYTES"
            nowMono() - started >= sliceMs -> "SLICE_TIME"
            else -> null
        }

        fun recordError(path: String, sig: String, error: String) {
            val now = nowWall()
            val old = errors[path]
            if (old == null && errors.size >= MAX_ERRORS) { overflowed = true } else
                errors[path] = ReadError(sig, (old?.attempts ?: 0) + 1, old?.firstWallMs ?: now, now, error)
            readErrors += path; sweepHadErrors = true
        }

        /** Audit [path]; false when the slice must stop (partial state kept). */
        fun audit(path: String, resumeFrom: Partial?): Boolean {
            val entry = local.getValue(path)
            val sig = runCatching { currentSig(path) }.getOrNull()
            if (sig == null || sig != entry.sig) {
                skipped++                                          // a pending change, not a finding
                if (sig == null && errors.remove(path) != null) resolved += path
                return true
            }
            val fits = bytesRead + entry.size <= sliceBytes
            val resumable = resumeFrom != null || !fits
            val base = bytesRead
            val out = BoundedHash.hash({ open(path) }, resumable, resumeFrom?.resume) { readHere -> limit(base + readHere) }
            bytesRead += out.bytesRead
            when (out) {
                is BoundedHash.Outcome.Stopped -> {
                    // Stopped before reading anything of a fresh file: nothing to resume; the cursor stays before it.
                    partial = if (out.bytesRead == 0L && resumeFrom == null) null else Partial(path, sig, out.resume)
                    if (out.bytesRead == 0L && resumeFrom != null) partial = resumeFrom
                    stoppedBy = out.reason; return false
                }
                is BoundedHash.Outcome.Failed -> {
                    if (out.error == "RESUME_STATE_INVALID" || out.error == "RESUME_BEYOND_EOF") {
                        partial = Partial(path, sig, null); return true // restart this path from zero next time
                    }
                    recordError(path, sig, out.error)
                }
                is BoundedHash.Outcome.Done -> {
                    val after = runCatching { currentSig(path) }.getOrNull()
                    when {
                        after != entry.sig -> skipped++                // changed while hashed: pending, not a finding
                        out.sha256 != entry.sha256 -> { mismatched += path; sweepHadMismatch = true }
                        else -> {
                            files++; bytesVerified += entry.size
                            if (errors.remove(path) != null) resolved += path
                        }
                    }
                }
            }
            return true
        }

        // 1. A hash stopped between blocks continues first, from its saved position.
        prior.partial?.let { p ->
            val entry = local[p.path]
            if (entry != null && entry.sig == p.sig) {
                if (!audit(p.path, p)) return finish(prior, errors, overflowed, sweepHadErrors, sweepHadMismatch, partial, stoppedBy!!,
                    files, bytesVerified, bytesRead, mismatched, readErrors, resolved, skipped, nowWall, prior.after, false)
            }
        }
        // 2. Unresolved read errors, least recently tried first, a few per slice.
        val retry = errors.entries.sortedBy { it.value.lastWallMs }.take(MAX_ERROR_RETRIES_PER_SLICE).map { it.key }
        for (path in retry) {
            if (path == prior.partial?.path) continue
            if (path !in local) {
                // Dropped from the baseline (the checkpoint must re-hash it) or gone. Gone resolves it.
                if (runCatching { currentSig(path) }.getOrNull() == null && errors.remove(path) != null) resolved += path
                continue
            }
            if (!audit(path, null)) return finish(prior, errors, overflowed, sweepHadErrors, sweepHadMismatch, partial, stoppedBy!!,
                files, bytesVerified, bytesRead, mismatched, readErrors, resolved, skipped, nowWall, prior.after, false)
        }
        // 3. The round-robin sweep from the durable cursor.
        var last: String? = prior.after
        var i = prior.after?.let { a -> ordered.indexOfFirst { it > a }.let { if (it < 0) ordered.size else it } } ?: 0
        while (i < ordered.size) {
            val path = ordered[i]
            if (path == prior.partial?.path && partial == null && local[path]?.sig == prior.partial!!.sig) {
                last = path; i++; continue // already finished in step 1 this slice
            }
            if (!audit(path, null)) break
            last = path; i++
        }
        return finish(prior, errors, overflowed, sweepHadErrors, sweepHadMismatch, partial, stoppedBy ?: "SWEEP_END", files, bytesVerified,
            bytesRead, mismatched, readErrors, resolved, skipped, nowWall, last, i >= ordered.size && stoppedBy == null)
    }

    private fun finish(prior: Cursor, errors: Map<String, ReadError>, overflowed: Boolean, sweepHadErrors: Boolean,
                       sweepHadMismatch: Boolean, partial: Partial?, stoppedBy: String, files: Int, bytesVerified: Long, bytesRead: Long,
                       mismatched: List<String>, readErrors: List<String>, resolved: List<String>, skipped: Int,
                       nowWall: () -> Long, last: String?, sweepDone: Boolean): SliceResult {
        val now = nowWall()
        val sweepStart = if (prior.after == null && prior.sweepStartedWallMs <= 0L) now else prior.sweepStartedWallMs.takeIf { it > 0 } ?: now
        val next = if (sweepDone) {
            // Clean only when a whole sweep verified every byte: no read error AND no hash mismatch left
            // a baseline file unverified in this sweep (Codex R2-B).
            val clean = errors.isEmpty() && !overflowed && !sweepHadErrors && !sweepHadMismatch
            Cursor(null, 0L, 0L, false, false, // a fresh sweep starts with no errors and no mismatch yet
                prior.cyclesCompleted + if (clean) 1 else 0,
                if (clean) sweepStart else prior.lastCleanCycleStartWallMs,
                if (clean) now else prior.lastCleanCycleEndWallMs,
                prior.mismatches + mismatched.size, errors,
                false, // a new sweep starts; errors that remain are retried and re-found by it
                null)
        } else Cursor(last, sweepStart, prior.sweepBytesVerified + bytesVerified, sweepHadErrors, sweepHadMismatch, prior.cyclesCompleted,
            prior.lastCleanCycleStartWallMs, prior.lastCleanCycleEndWallMs, prior.mismatches + mismatched.size,
            errors, overflowed, partial)
        val clean = sweepDone && next.cyclesCompleted > prior.cyclesCompleted
        save(next)
        return SliceResult(files, bytesVerified, bytesRead, mismatched, readErrors, resolved, skipped,
            sweepDone, clean, stoppedBy, next)
    }

    fun clear() { file.delete() }
}
