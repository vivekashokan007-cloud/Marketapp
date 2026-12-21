package com.marketradar.app

import java.io.ByteArrayOutputStream
import java.io.File
import java.io.RandomAccessFile

/** Read the tail in blocks, not one seek/read syscall per byte. Decode only complete UTF-8 lines. */
object RecentLines {
    fun read(file: File, limit: Int, maxBytes: Long): List<String> {
        if (!file.isFile || file.length() == 0L || limit <= 0) return emptyList()
        val lines = ArrayList<String>()
        val reversed = ByteArrayOutputStream()
        var collected = 0L
        fun emit() {
            if (reversed.size() == 0) return
            val raw = reversed.toByteArray(); raw.reverse()
            val line = raw.toString(Charsets.UTF_8)
            lines.add(line); collected += raw.size + 1L
            reversed.reset()
        }
        RandomAccessFile(file, "r").use { raf ->
            val buffer = ByteArray(8192)
            var end = raf.length()
            while (end > 0 && lines.size < limit && (lines.isEmpty() || collected < maxBytes)) {
                val start = maxOf(0L, end - buffer.size)
                val n = (end - start).toInt()
                raf.seek(start); raf.readFully(buffer, 0, n)
                for (i in n - 1 downTo 0) {
                    if (buffer[i] == '\n'.code.toByte()) emit() else reversed.write(buffer[i].toInt())
                    if (lines.size >= limit || (lines.isNotEmpty() && collected >= maxBytes)) return lines
                }
                end = start
            }
            if (lines.size < limit && (lines.isEmpty() || collected < maxBytes)) emit()
        }
        return lines
    }
}
