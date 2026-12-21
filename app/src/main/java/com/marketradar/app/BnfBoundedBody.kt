package com.marketradar.app

import java.io.ByteArrayOutputStream
import java.io.InputStream

/** Limit the DECOMPRESSED response, even for missing/false Content-Length.
 * Oversize is a bodyless failed receipt, never a truncated success. */
internal object BnfBoundedBody {
    const val MAX_BYTES = 8 * 1024 * 1024
    class TooLarge : java.io.IOException("BROKER_RESPONSE_TOO_LARGE")
    fun read(input: InputStream, declaredLength: Long, cap: Int = MAX_BYTES): ByteArray {
        require(cap in 1..MAX_BYTES)
        if (declaredLength > cap) throw TooLarge()
        val out = ByteArrayOutputStream(minOf(cap,8192))
        val chunk = ByteArray(8192)
        var count = 0
        while (true) {
            val n = input.read(chunk,0,minOf(chunk.size,cap-count+1))
            if (n < 0) break
            if (n == 0) throw java.io.IOException("BROKER_RESPONSE_ZERO_READ")
            if (n > cap-count) throw TooLarge()
            out.write(chunk,0,n)
            count += n
        }
        return out.toByteArray()
    }
}
