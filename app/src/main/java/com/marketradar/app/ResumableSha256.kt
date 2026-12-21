package com.marketradar.app

/**
 * SHA-256 (FIPS 180-4) whose state can be saved and restored, so a hash of a large file can stop at a
 * block boundary and continue in a later maintenance slice or a later process (Codex R1 finding R2).
 * The platform MessageDigest cannot export its state.
 *
 * Used only for work that must be resumable (the integrity audit and the acknowledged-outbox prune
 * when a file does not fit the remaining slice). It is slower than the platform digest, so it is not
 * used for ordinary checkpoint hashing. Output is byte-identical to MessageDigest("SHA-256").
 */
class ResumableSha256 private constructor(private val h: IntArray, private val buf: ByteArray,
                                          private var bufLen: Int, private var total: Long) {
    constructor() : this(INIT.copyOf(), ByteArray(64), 0, 0L)

    companion object {
        private fun ints(vararg hex: String) = IntArray(hex.size) { java.lang.Long.parseLong(hex[it], 16).toInt() }
        private val INIT = ints("6a09e667", "bb67ae85", "3c6ef372", "a54ff53a", "510e527f", "9b05688c", "1f83d9ab", "5be0cd19")
        private val K = ints(
            "428a2f98", "71374491", "b5c0fbcf", "e9b5dba5", "3956c25b", "59f111f1", "923f82a4", "ab1c5ed5",
            "d807aa98", "12835b01", "243185be", "550c7dc3", "72be5d74", "80deb1fe", "9bdc06a7", "c19bf174",
            "e49b69c1", "efbe4786", "0fc19dc6", "240ca1cc", "2de92c6f", "4a7484aa", "5cb0a9dc", "76f988da",
            "983e5152", "a831c66d", "b00327c8", "bf597fc7", "c6e00bf3", "d5a79147", "06ca6351", "14292967",
            "27b70a85", "2e1b2138", "4d2c6dfc", "53380d13", "650a7354", "766a0abb", "81c2c92e", "92722c85",
            "a2bfe8a1", "a81a664b", "c24b8b70", "c76c51a3", "d192e819", "d6990624", "f40e3585", "106aa070",
            "19a4c116", "1e376c08", "2748774c", "34b0bcb5", "391c0cb3", "4ed8aa4a", "5b9cca4f", "682e6ff3",
            "748f82ee", "78a5636f", "84c87814", "8cc70208", "90befffa", "a4506ceb", "bef9a3f7", "c67178f2")
        const val STATE_PREFIX = "sha256r1:"

        /** Restore a state produced by [exportState]; null if it is malformed. */
        fun importState(s: String): ResumableSha256? = runCatching {
            require(s.startsWith(STATE_PREFIX))
            val parts = s.removePrefix(STATE_PREFIX).split(':')
            require(parts.size == 3)
            val hs = parts[0]; require(hs.length == 64)
            val h = IntArray(8) { java.lang.Long.parseLong(hs.substring(it * 8, it * 8 + 8), 16).toInt() }
            val total = parts[1].toLong(); require(total >= 0)
            val tail = parts[2]; require(tail.length % 2 == 0 && tail.length / 2 == (total % 64).toInt())
            val buf = ByteArray(64)
            for (i in 0 until tail.length / 2) buf[i] = Integer.parseInt(tail.substring(i * 2, i * 2 + 2), 16).toByte()
            ResumableSha256(h, buf, tail.length / 2, total)
        }.getOrNull()
    }

    private val w = IntArray(64)

    val bytesProcessed: Long get() = total

    fun update(b: ByteArray, off: Int = 0, len: Int = b.size) {
        var o = off; var n = len
        total += n
        if (bufLen > 0) {
            val take = minOf(64 - bufLen, n)
            System.arraycopy(b, o, buf, bufLen, take); bufLen += take; o += take; n -= take
            if (bufLen == 64) { block(buf, 0); bufLen = 0 }
        }
        while (n >= 64) { block(b, o); o += 64; n -= 64 }
        if (n > 0) { System.arraycopy(b, o, buf, 0, n); bufLen = n }
    }

    private fun block(b: ByteArray, o: Int) {
        for (t in 0 until 16) {
            val i = o + t * 4
            w[t] = (b[i].toInt() and 0xff shl 24) or (b[i + 1].toInt() and 0xff shl 16) or
                (b[i + 2].toInt() and 0xff shl 8) or (b[i + 3].toInt() and 0xff)
        }
        for (t in 16 until 64) {
            val x = w[t - 15]; val y = w[t - 2]
            val s0 = Integer.rotateRight(x, 7) xor Integer.rotateRight(x, 18) xor (x ushr 3)
            val s1 = Integer.rotateRight(y, 17) xor Integer.rotateRight(y, 19) xor (y ushr 10)
            w[t] = w[t - 16] + s0 + w[t - 7] + s1
        }
        var a = h[0]; var bb = h[1]; var c = h[2]; var d = h[3]; var e = h[4]; var f = h[5]; var g = h[6]; var hh = h[7]
        for (t in 0 until 64) {
            val s1 = Integer.rotateRight(e, 6) xor Integer.rotateRight(e, 11) xor Integer.rotateRight(e, 25)
            val ch = (e and f) xor (e.inv() and g)
            val t1 = hh + s1 + ch + K[t] + w[t]
            val s0 = Integer.rotateRight(a, 2) xor Integer.rotateRight(a, 13) xor Integer.rotateRight(a, 22)
            val maj = (a and bb) xor (a and c) xor (bb and c)
            val t2 = s0 + maj
            hh = g; g = f; f = e; e = d + t1; d = c; c = bb; bb = a; a = t1 + t2
        }
        h[0] += a; h[1] += bb; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += hh
    }

    /** Hex digest. Does not disturb this instance (a copy is finalised). */
    fun hex(): String {
        val copy = ResumableSha256(h.copyOf(), buf.copyOf(), bufLen, total)
        val bits = total * 8
        val pad = ByteArray(if (bufLen < 56) 56 - bufLen else 120 - bufLen).also { it[0] = 0x80.toByte() }
        copy.update(pad)
        copy.update(ByteArray(8) { (bits ushr (56 - 8 * it)).toByte() })
        return copy.h.joinToString("") { "%08x".format(it) }
    }

    fun exportState(): String = STATE_PREFIX + h.joinToString("") { "%08x".format(it) } + ":" + total + ":" +
        (0 until bufLen).joinToString("") { "%02x".format(buf[it]) }
}
