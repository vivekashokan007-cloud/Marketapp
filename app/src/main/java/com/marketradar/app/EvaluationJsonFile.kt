package com.marketradar.app

import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.BufferedReader
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.InputStream
import java.io.InputStreamReader
import java.nio.charset.StandardCharsets
import java.security.DigestInputStream
import java.security.MessageDigest
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream

/**
 * Resolve and stream evaluation JSON arrays that may live as plain `.json` or
 * lossless `.json.gz`. Writers for the active IST session always write the
 * plain `.json` path; a later migration may replace a *closed* file with the
 * gzip sibling. Readers prefer a present `.json.gz` and decompress on the fly.
 */
object EvaluationJsonFile {
    const val GZ_SUFFIX = ".gz"

    fun isGzip(file: File): Boolean = file.name.endsWith(GZ_SUFFIX)

    fun gzipSibling(file: File): File =
        if (isGzip(file)) file else File(file.parentFile, file.name + GZ_SUFFIX)

    fun plainSibling(file: File): File =
        if (isGzip(file)) File(file.parentFile, file.name.removeSuffix(GZ_SUFFIX)) else file

    /** Prefer a present `.json.gz`; otherwise the plain file (which may not exist). */
    fun resolve(logicalPlain: File): File {
        val plain = plainSibling(logicalPlain)
        val gz = gzipSibling(plain)
        return if (gz.isFile) gz else plain
    }

    fun openInput(logical: File): InputStream {
        val resolved = resolve(logical)
        val raw = FileInputStream(resolved)
        return if (isGzip(resolved)) GZIPInputStream(BufferedInputStream(raw, 64 * 1024))
        else BufferedInputStream(raw, 64 * 1024)
    }

    /** Null when neither the gzip sibling nor the plain file is a non-empty file. */
    fun openReader(logical: File): BufferedReader? {
        val resolved = resolve(logical)
        if (!resolved.isFile || resolved.length() <= 0L) return null
        return BufferedReader(InputStreamReader(openInput(logical), StandardCharsets.UTF_8), 64 * 1024)
    }

    fun sha256Uncompressed(logical: File): String {
        val digest = MessageDigest.getInstance("SHA-256")
        openInput(logical).use { input ->
            DigestInputStream(input, digest).use { dis ->
                val buf = ByteArray(64 * 1024)
                while (dis.read(buf) >= 0) { /* drain */ }
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    fun compressPlainTo(srcPlain: File, destGz: File) {
        require(!isGzip(srcPlain)) { "SOURCE_NOT_PLAIN" }
        FileInputStream(srcPlain).use { input ->
            GZIPOutputStream(BufferedOutputStream(FileOutputStream(destGz), 64 * 1024)).use { out ->
                input.copyTo(out, 64 * 1024)
            }
        }
    }
}
