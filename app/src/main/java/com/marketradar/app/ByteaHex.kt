package com.marketradar.app

/** Compare payload bytes represented by PostgreSQL hex strings, across JSON escape layers. */
object ByteaHex {
    fun encode(bytes: ByteArray): String {
        val digits = "0123456789abcdef"
        val out = CharArray(bytes.size * 2 + 2)
        out[0] = '\\'; out[1] = 'x'
        for (i in bytes.indices) {
            val n = bytes[i].toInt() and 255
            out[i * 2 + 2] = digits[n ushr 4]; out[i * 2 + 3] = digits[n and 15]
        }
        return out.concatToString()
    }

    private fun hex(value: String): String? {
        val slashes = value.takeWhile { it == '\\' }.length
        if (slashes !in 1..2 || value.getOrNull(slashes) != 'x') return null
        val h = value.substring(slashes + 1)
        if (h.length % 2 != 0 || h.any { it !in '0'..'9' && it !in 'a'..'f' && it !in 'A'..'F' }) return null
        return h
    }
    fun sameBytes(a: String, b: String): Boolean {
        val first = hex(a) ?: return false
        val second = hex(b) ?: return false
        return first.equals(second, ignoreCase = true)
    }
}
