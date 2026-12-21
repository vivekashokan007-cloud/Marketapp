package com.marketradar.app

import java.io.InputStream
import java.security.MessageDigest

/**
 * Hash one file in [BLOCK]-sized reads, asking the caller before every block whether to go on
 * (Codex R1 finding R2: whole-file hash units could overrun byte/time budgets and priority).
 *
 * The longest uninterruptible unit is one block read: on the phone a 1 MiB read plus its digest, or a
 * single slow read the kernel does not return from. A stop between blocks returns the exact resumable
 * position when [resumable] is set (state from [ResumableSha256]); otherwise the partial work is
 * discarded and the caller retries in resumable mode. A read error is returned as [Outcome.Failed],
 * never as a digest.
 */
object BoundedHash {
    const val BLOCK = 1024 * 1024

    data class Resume(val offset: Long, val state: String)

    sealed class Outcome {
        abstract val bytesRead: Long
        data class Done(val sha256: String, override val bytesRead: Long) : Outcome()
        /** Stopped between blocks. [resume] is null when the partial digest could not be kept. */
        data class Stopped(val reason: String, val resume: Resume?, override val bytesRead: Long) : Outcome()
        data class Failed(val error: String, override val bytesRead: Long) : Outcome()
    }

    /**
     * [stop] is asked before each block with the number of bytes this call has read so far; it
     * returns a reason to stop, or null to continue. [from] resumes a previous [Outcome.Stopped].
     */
    fun hash(open: () -> InputStream, resumable: Boolean, from: Resume? = null,
             stop: (readSoFar: Long) -> String?): Outcome {
        val resumed = from?.let { ResumableSha256.importState(it.state)?.takeIf { s -> s.bytesProcessed == it.offset } }
        if (from != null && resumed == null) return Outcome.Failed("RESUME_STATE_INVALID", 0L)
        val sha: ResumableSha256? = resumed ?: if (resumable) ResumableSha256() else null
        val md: MessageDigest? = if (sha == null) MessageDigest.getInstance("SHA-256") else null
        var offset = from?.offset ?: 0L
        var read = 0L
        val buffer = ByteArray(BLOCK)
        try {
            java.io.PushbackInputStream(open(), 1).use { input ->
                var toSkip = offset
                while (toSkip > 0) {
                    val n = input.skip(toSkip)
                    if (n <= 0) { if (input.read() < 0) return Outcome.Failed("RESUME_BEYOND_EOF", read); toSkip -= 1 } else toSkip -= n
                }
                while (true) {
                    // At a block boundary, find out whether the file is already complete before asking to stop:
                    // a hash that ends exactly on a boundary is DONE, not stopped.
                    if (read > 0) { val probe = input.read(); if (probe < 0) break; input.unread(probe) }
                    stop(read)?.let { reason ->
                        return Outcome.Stopped(reason, sha?.let { Resume(offset, it.exportState()) }, read)
                    }
                    var n = 0
                    while (n < buffer.size) {
                        val c = input.read(buffer, n, buffer.size - n)
                        if (c < 0) break
                        n += c
                    }
                    if (n == 0) break
                    if (sha != null) sha.update(buffer, 0, n) else md!!.update(buffer, 0, n)
                    offset += n; read += n
                    if (n < buffer.size) break
                }
            }
        } catch (e: Exception) {
            return Outcome.Failed(e.javaClass.simpleName, read)
        }
        val hex = sha?.hex() ?: md!!.digest().joinToString("") { "%02x".format(it) }
        return Outcome.Done(hex, read)
    }
}
