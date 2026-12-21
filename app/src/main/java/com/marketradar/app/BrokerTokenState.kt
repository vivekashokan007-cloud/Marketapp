package com.marketradar.app

import android.content.SharedPreferences
import org.json.JSONObject
import java.security.MessageDigest
import java.util.Base64

/** Durable broker rejection is separate from app-account auth. Never let a
 * stale WebView reintroduce a known invalid credential after process restart.
 * Only a broker success can mark a token verified; a pasted token is pending.
 * Opaque read-only tokens may have different expiry rules, so do not invent
 * their issue date from a local paste; explicit JWT expiry can only refuse.
 */
internal object BrokerTokenState {
    const val TOKEN = "auth_token"
    private const val REJECTED = "auth_token_rejected_hashes"
    private const val VERIFIED = "auth_token_verified_hash"
    private const val VERIFIED_MS = "auth_token_verified_ms"

    private fun hash(token: String) = MessageDigest.getInstance("SHA-256")
        .digest(token.toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }

    private fun expired(token: String, nowMs: Long): Boolean = runCatching {
        val parts = token.split('.')
        if (parts.size != 3) false else {
            val exp = JSONObject(String(Base64.getUrlDecoder().decode(parts[1]), Charsets.UTF_8)).optLong("exp", 0L)
            exp > 0 && nowMs / 1000 >= exp
        }
    }.getOrDefault(false)

    private fun rejected(prefs: SharedPreferences) = prefs.getStringSet(REJECTED, emptySet()).orEmpty()

    fun shouldWake(previous: String, supplied: String, monitorLive: Boolean): Boolean =
        previous != supplied.trim() || !monitorLive

    @Synchronized fun set(prefs: SharedPreferences, supplied: String, nowMs: Long): Boolean {
        val token = supplied.trim()
        if (token.isEmpty() || expired(token, nowMs) || hash(token) in rejected(prefs)) return false
        val old = prefs.getString(TOKEN, "").orEmpty()
        if (old == token) return true
        val editor = prefs.edit().putString(TOKEN, token)
        if (old != token) editor.remove(VERIFIED).remove(VERIFIED_MS)
        return editor.commit()
    }

    @Synchronized fun usable(prefs: SharedPreferences, nowMs: Long): String {
        val token = prefs.getString(TOKEN, "").orEmpty().trim()
        return token.takeUnless { it.isBlank() || expired(it, nowMs) || hash(it) in rejected(prefs) }.orEmpty()
    }

    @Synchronized fun reject(prefs: SharedPreferences, attempted: String): Boolean {
        val token = attempted.trim()
        if (token.isBlank() || prefs.getString(TOKEN, "").orEmpty().trim() != token) return false
        val rejects = (rejected(prefs).sorted().takeLast(15) + hash(token)).toSet()
        return prefs.edit().putStringSet(REJECTED, rejects).remove(TOKEN)
            .remove(VERIFIED).remove(VERIFIED_MS).commit()
    }

    @Synchronized fun verified(prefs: SharedPreferences, used: String, nowMs: Long) {
        if (used.isBlank() || usable(prefs, nowMs) != used.trim()) return
        val h = hash(used.trim())
        val last = prefs.getLong(VERIFIED_MS, 0L)
        if (prefs.getString(VERIFIED, "") == h && nowMs - last in 0L until 60_000L) return
        prefs.edit().putString(VERIFIED, h).putLong(VERIFIED_MS,nowMs).apply()
    }

    @Synchronized fun verifiedAt(prefs: SharedPreferences, nowMs: Long): Long? {
        val token = usable(prefs, nowMs)
        val ms = prefs.getLong(VERIFIED_MS, 0L)
        return ms.takeIf { token.isNotBlank() && hash(token) == prefs.getString(VERIFIED, "") && it in 1L..nowMs }
    }
}
