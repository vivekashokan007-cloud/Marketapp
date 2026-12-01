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
 * Bounded cost: a path already in the file is not appended again (the in-memory [present] set mirrors
 * the file), so there is at most one append+fsync per distinct path between two consumed passes.
 * Bounded size: past [MAX_BYTES] a single overflow marker is written and the next pass re-hashes
 * everything once.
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

    /** Paths currently in the file (mirror), or null until first loaded. */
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

    @Synchronized fun snapshot(): Snapshot = snapshotLocked()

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
