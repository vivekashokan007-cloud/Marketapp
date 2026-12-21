package com.marketradar.app

import org.json.JSONObject

/**
 * Authentication for the BNF Paper authority's owner-scoped Supabase traffic (events, settings, account, admission, restore).
 *
 * WHY THIS EXISTS (live incident, 8 Dec 2026): the BNF wiring used to gate on the legacy [AuthAccess] user-JWT flag, which is OFF by default
 * and is not how this app signs in. The app's real account is [CloudSession] (encrypted, refreshable; the same session CloudRecovery and the raw
 * uploader use). With the legacy flag off, every restore page returned `no_session`, the restore gate stayed closed, and every recommendation
 * was refused with REMOTE_RESTORE_NOT_COMPLETED even though the owner was signed in.
 *
 * SCOPE: only the BNF tables/RPCs go through this. The session token is sent only to those calls; legacy anonymous Supabase callers are untouched
 * (they still resolve their bearer through [AuthAccess]). A service-role/secret credential is refused here as everywhere else, and no token or
 * refresh token is ever logged or placed in an exception message.
 */
object BnfCloudAuth {
    /** A usable account session, or the precise reason there is none. [reason] is a stable code, never credential material. */
    sealed class Token {
        data class Ok(val access: String, val ownerId: String) : Token()
        data class Unavailable(val reason: String, val transient: Boolean) : Token()
    }

    const val APP_SIGN_IN_REQUIRED = "APP_SIGN_IN_REQUIRED"
    const val SESSION_REFRESH_REJECTED = "SESSION_REFRESH_REJECTED"
    const val SESSION_NETWORK_UNAVAILABLE = "SESSION_NETWORK_UNAVAILABLE"
    const val SESSION_TOKEN_REFUSED = "SESSION_TOKEN_REFUSED"
    const val SESSION_UNREADABLE = "SESSION_UNREADABLE"

    /** The account source. Production = [CloudSessionProvider]; tests substitute a fake (no Android, no network). */
    interface Provider {
        /** The current session, refreshing it first when it is about to expire. Never throws. */
        fun current(): Token
        /** The stored account id with NO network and NO refresh; null when there is no readable session. Safe on the bridge thread. */
        fun cachedOwnerId(): String?
        /** The server rejected [failedAccess] (HTTP 401). If another component already replaced it, return that; else refresh once. Never throws. */
        fun refreshAfterRejection(failedAccess: String): Token
    }

    @Volatile internal var provider: Provider? = null

    /** Installs the production provider once (see BnfCloudSessionProvider.kt). */
    fun install(context: android.content.Context) {
        if (provider == null) synchronized(this) { if (provider == null) provider = BnfCloudSessionProvider(context.applicationContext) }
    }

    /** Test seam: replaces the provider (null restores the production one on the next [install]). */
    internal fun setProviderForTest(p: Provider?) { provider = p }

    fun current(): Token = provider?.current() ?: Token.Unavailable(APP_SIGN_IN_REQUIRED, transient = false)

    /** The stored account id without any network (see [Provider.cachedOwnerId]). Null when no provider/session. */
    fun cachedOwnerId(): String? = try { provider?.cachedOwnerId() } catch (_: Throwable) { null }

    /** The signed-in account id, or null when there is no usable session. Used ONLY to keep one account's local BNF cache apart from another's. */
    fun ownerId(): String? = (current() as? Token.Ok)?.ownerId

    /** Maps a failure from CloudSession (whose messages are stable codes, not credentials) to a precise state. */
    internal fun classify(t: Throwable): Token.Unavailable = when {
        t is java.io.IOException -> Token.Unavailable(SESSION_NETWORK_UNAVAILABLE, transient = true)
        t.message == "APP_SIGN_IN_REQUIRED" -> Token.Unavailable(APP_SIGN_IN_REQUIRED, transient = false)
        // the auth server answered and said no: 400/401/403 on a refresh means the refresh token is no longer valid -> the owner must sign in again
        t.message?.matches(Regex("APP_AUTH_HTTP_(400|401|403)")) == true || t.message == "SESSION_REFRESH_REQUIRED" ->
            Token.Unavailable(SESSION_REFRESH_REJECTED, transient = false)
        t.message?.startsWith("APP_AUTH_HTTP_5") == true || t.message == "APP_AUTH_HTTP_429" -> Token.Unavailable(SESSION_NETWORK_UNAVAILABLE, transient = true)
        else -> Token.Unavailable(SESSION_UNREADABLE, transient = false)
    }

    internal fun accept(session: JSONObject): Token = try {
        val access = session.getString("access_token")
        val owner = session.getJSONObject("user").getString("id")
        if (access.isBlank() || owner.isBlank()) Token.Unavailable(SESSION_UNREADABLE, false)
        else if (AuthAccess.isDisallowedClientSecret(access)) Token.Unavailable(SESSION_TOKEN_REFUSED, false)
        else Token.Ok(access, owner)
    } catch (_: Throwable) { Token.Unavailable(SESSION_UNREADABLE, false) }

    /**
     * Runs [call] with the account token; on an HTTP 401 refreshes ONCE (bounded) and repeats it. Safe because every BNF write is idempotent
     * (upsert keyed on (owner, decision, kind), bnf_admit keyed on its operation id) and a 401 is a refusal before any processing.
     * [unavailable] converts a missing/failed session into the caller's own result type; [code] reads the HTTP status of a result.
     */
    fun <T> authorized(unavailable: (Token.Unavailable) -> T, code: (T) -> Int?, call: (String) -> T): T {
        val first = when (val t = current()) { is Token.Ok -> t; is Token.Unavailable -> return unavailable(t) }
        val r = call(first.access)
        if (code(r) != 401) return r
        val second = when (val t = provider?.refreshAfterRejection(first.access) ?: Token.Unavailable(APP_SIGN_IN_REQUIRED, false)) {
            is Token.Ok -> t
            is Token.Unavailable -> return unavailable(t)
        }
        // A refresh that yields a different ACCOUNT would mean the owner changed mid-call: refuse rather than send under another identity.
        if (second.ownerId != first.ownerId) return unavailable(Token.Unavailable("SESSION_OWNER_CHANGED", false))
        return call(second.access)
    }
}
