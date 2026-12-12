package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Durable record of paths an observer reported as written (1 Dec 2026; R3 hardening after Codex R1).
 *
 * The FileObserver event names the exact file. Each newly observed path is appended here and fsynced
 * before [record] returns true; the next pass re-hashes every journaled path whatever its stat
 * signature says, also after process death, and only then consumes the entries it processed.
 * Appends that land while a pass runs are kept for the next one.
 *
 * Coalescing is scoped to one generation (Codex R2-A). [present] holds the paths appended since the
 * last [snapshot]; a repeat within that generation is not appended again, so there is at most one
 * append+fsync per distinct path per generation. But a [snapshot] starts a new generation: a path
 * written again AFTER a snapshot is appended again, even though it already appears in the snapshotted
 * prefix, because [consume] of that snapshot will drop the prefix and the later write must survive it.
 * Bounded size: past [MAX_BYTES] a single overflow marker is written and the next pass re-hashes
 * everything once (a long defer streak that keeps re-appending the same paths lands here, which is safe).
 *
 * Failure is never silent. [record] returns false when the path could not be made durable; the caller
 * must then stop trusting the durable baseline (see CloudRecovery.journalFailed). [snapshot] treats a
 * missing header, a torn final line or an unreadable file as OVERFLOW (re-hash everything), never as
 * "nothing changed". A missing file is the normal empty state: it is only ever removed by [consume]
 * after a successful pass, or by [clear].
 *
 * A scheduling hint only: never evidence that anything was verified.
 */
class ChangeJournal(private val file: File) {
    companion object {
        const val FILE = "cloud_change_journal_v2.log"
        const val HEADER = "#mr.change_journal.v2"
        const val MAX_BYTES = 1L * 1024 * 1024
        const val OVERFLOW = "!OVERFLOW"
        /** Test seam: make appends fail (storage full / unavailable). */
        @Volatile internal var testFailWrites: Boolean = false
    }

    data class Snapshot(val paths: Set<String>, val overflow: Boolean, val length: Long) {
        val isEmpty: Boolean get() = paths.isEmpty() && !overflow
    }

    /** Paths appended since the last [snapshot] (the current generation), or null until first loaded. */
    private var present: MutableSet<String>? = null
    private var overflowWritten = false

    private fun loadPresent(): MutableSet<String> = present ?: snapshotLocked().let { s ->
        HashSet(s.paths).also { present = it; overflowWritten = s.overflow }
    }

    private fun append(line: String) {
        if (testFailWrites) throw java.io.IOException("TEST_JOURNAL_WRITE_FAILURE")
        file.parentFile?.mkdirs()
        val fresh = !file.isFile || file.length() == 0L
        FileOutputStream(file, true).use { out ->
            if (fresh) out.write("$HEADER\n".toByteArray(Charsets.UTF_8))
            out.write("$line\n".toByteArray(Charsets.UTF_8))
            out.fd.sync()
        }
        if (fresh) EvaluationStore.fsyncDir(file.parentFile!!)
    }

    /** Durably record [path]. False when it could not be recorded: the caller must not reuse hashes on trust. */
    @Synchronized fun record(path: String): Boolean {
        if (!CloudVault.validPath(path) || path.contains('\n')) return true // not a recoverable path
        return try {
            val set = loadPresent()
            if (overflowWritten || path in set) return true
            if (file.isFile && file.length() >= MAX_BYTES) { append(OVERFLOW); overflowWritten = true; return true }
            append(path)
            set += path
            true
        } catch (_: Exception) {
            present = null // the file's real contents are now uncertain; reload next time
            false
        }
    }

    /** Inspect pending work without starting a new coalescing generation. */
    @Synchronized fun hasPending(): Boolean = !snapshotLocked().isEmpty

    @Synchronized fun snapshot(): Snapshot {
        val s = snapshotLocked()
        // A new generation starts here. Records after this snapshot must be durably distinguishable from
        // the snapshotted prefix that consume(s) will drop, so clear BOTH the path set and the overflow
        // flag (Codex R2-A and R2B-A). An overflow marker in the snapshotted prefix vouches only for that
        // prefix; a write arriving after it must still leave something beyond the boundary. With the flag
        // cleared, the next record appends its path, or — if the file is still at the size bound — a fresh
        // overflow marker beyond the boundary, which survives consume of the old snapshot.
        present = HashSet()
        overflowWritten = false
        return s
    }

    private fun snapshotLocked(): Snapshot {
        if (!file.exists()) return Snapshot(emptySet(), false, 0L)
        val bytes = runCatching { file.readBytes() }.getOrElse { return Snapshot(emptySet(), true, 0L) }
        if (bytes.isEmpty()) return Snapshot(emptySet(), false, 0L) // created, nothing appended: no write was acknowledged
        val text = String(bytes, Charsets.UTF_8)
        // A torn final line means an append was cut short: the path it named is unknown.
        val torn = !text.endsWith("\n")
        val end = text.lastIndexOf('\n') + 1
        val lines = text.substring(0, end).split('\n').filter { it.isNotEmpty() }
        val headerOk = lines.firstOrNull() == HEADER
        val body = if (headerOk) lines.drop(1) else lines
        val invalid = body.any { it != OVERFLOW && !CloudVault.validPath(it) }
        return Snapshot(body.filter { it != OVERFLOW && CloudVault.validPath(it) }.toSet(),
            torn || !headerOk || invalid || body.contains(OVERFLOW), bytes.size.toLong())
    }

    /** Drop what [s] covered, keeping anything appended after it was taken. A failure keeps everything. */
    @Synchronized fun consume(s: Snapshot) {
        if (!file.isFile || s.length <= 0L) return
        runCatching {
            val all = file.readBytes()
            if (all.size.toLong() < s.length) { present = null; return } // not the file we snapshotted: keep it
            val tail = all.copyOfRange(s.length.toInt(), all.size)
            if (tail.isEmpty()) {
                file.delete(); present = HashSet(); overflowWritten = false; return
            }
            val tmp = File(file.parentFile, file.name + ".tmp")
            FileOutputStream(tmp).use { it.write("$HEADER\n".toByteArray(Charsets.UTF_8)); it.write(tail); it.fd.sync() }
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            EvaluationStore.fsyncDir(file.parentFile!!)
            present = null // reload the mirror from what is left
        }.onFailure { present = null }
    }

    @Synchronized fun clear() { file.delete(); present = HashSet(); overflowWritten = false }
}
