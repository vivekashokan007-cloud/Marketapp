package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.io.RandomAccessFile
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * Durable record of paths an observer reported as written (1 Dec 2026).
 *
 * The FileObserver event names the exact file, but the recovery pass used to keep only a process-local
 * counter, so (a) an observed write that kept size and mtime was indistinguishable from no write once the
 * walk compared stat signatures, and (b) every observed-but-unprocessed write was forgotten when the process
 * died. Each observed path is now appended here; the next pass re-hashes every journaled path whatever its
 * signature says, and only then consumes the entries it processed. Appends that land while a pass runs are
 * kept for the next one.
 *
 * Bounded: past [MAX_BYTES] a single overflow marker is written and the next pass re-hashes every path once.
 * Not fsynced per event: a crash can lose the newest lines, which leaves exactly the pre-journal behaviour
 * (stat signatures, then the resumable integrity audit) for those writes, never less.
 * A scheduling hint only: never evidence that anything was verified.
 */
class ChangeJournal(private val file: File) {
    companion object {
        const val FILE = "cloud_change_journal_v1.log"
        const val MAX_BYTES = 1L * 1024 * 1024
        const val OVERFLOW = "!OVERFLOW"
    }

    data class Snapshot(val paths: Set<String>, val overflow: Boolean, val length: Long) {
        val isEmpty: Boolean get() = paths.isEmpty() && !overflow
    }

    @Synchronized fun record(path: String) {
        if (!CloudVault.validPath(path) || path.contains('\n')) return
        runCatching {
            file.parentFile?.mkdirs()
            val len = if (file.isFile) file.length() else 0L
            if (len >= MAX_BYTES) {
                if (!lastLineIsOverflow()) FileOutputStream(file, true).use { it.write("$OVERFLOW\n".toByteArray()) }
                return
            }
            FileOutputStream(file, true).use { it.write("$path\n".toByteArray(Charsets.UTF_8)) }
        }
    }

    private fun lastLineIsOverflow(): Boolean = runCatching {
        RandomAccessFile(file, "r").use { raf ->
            val n = OVERFLOW.length + 1L
            if (raf.length() < n) return false
            raf.seek(raf.length() - n)
            val b = ByteArray(n.toInt()); raf.readFully(b)
            String(b, Charsets.UTF_8) == "$OVERFLOW\n"
        }
    }.getOrDefault(false)

    @Synchronized fun snapshot(): Snapshot {
        if (!file.isFile) return Snapshot(emptySet(), false, 0L)
        val bytes = runCatching { file.readBytes() }.getOrElse { return Snapshot(emptySet(), true, 0L) }
        // Only complete lines: a torn final line from a crash is ignored (and later consumed).
        val text = String(bytes, Charsets.UTF_8)
        val end = text.lastIndexOf('\n') + 1
        val lines = text.substring(0, end).split('\n').filter { it.isNotEmpty() }
        return Snapshot(lines.filter { it != OVERFLOW && CloudVault.validPath(it) }.toSet(),
            lines.contains(OVERFLOW), end.toLong())
    }

    /** Drop what [s] covered, keeping anything appended after it was taken. */
    @Synchronized fun consume(s: Snapshot) {
        if (!file.isFile || s.length <= 0L) return
        runCatching {
            val all = file.readBytes()
            val tail = if (s.length >= all.size) ByteArray(0) else all.copyOfRange(s.length.toInt(), all.size)
            if (tail.isEmpty()) { file.delete(); return }
            val tmp = File(file.parentFile, file.name + ".tmp")
            FileOutputStream(tmp).use { it.write(tail); it.fd.sync() }
            Files.move(tmp.toPath(), file.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        }
    }

    @Synchronized fun clear() { file.delete() }
}
