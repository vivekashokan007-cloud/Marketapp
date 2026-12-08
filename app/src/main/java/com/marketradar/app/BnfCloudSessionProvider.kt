package com.marketradar.app

import android.content.Context
import org.json.JSONObject

/** Production provider over the encrypted app-account session. Caches the decrypted token until 2 minutes before it expires
 *  (a per-row upload must not decrypt the keystore file and re-parse it each time); the cache is dropped on any rejection. */
internal class BnfCloudSessionProvider(context: Context) : BnfCloudAuth.Provider {
    private val session = CloudSession(context)
    private var cached: BnfCloudAuth.Token.Ok? = null
    private var cachedExpiresAt = 0L
    private fun remember(s: JSONObject): BnfCloudAuth.Token {
        val t = BnfCloudAuth.accept(s)
        if (t is BnfCloudAuth.Token.Ok) { cached = t; cachedExpiresAt = s.optLong("expires_at", 0L) } else cached = null
        return t
    }
    override fun cachedOwnerId(): String? = session.cachedOwnerId()

    @Synchronized override fun current(): BnfCloudAuth.Token = try {
        val c = cached
        if (c != null && cachedExpiresAt > System.currentTimeMillis() / 1000 + 120) c
        else if (!session.signedIn()) { cached = null; BnfCloudAuth.Token.Unavailable(BnfCloudAuth.APP_SIGN_IN_REQUIRED, false) }
        else remember(session.session())
    } catch (t: Throwable) { cached = null; BnfCloudAuth.classify(t) }

    @Synchronized override fun refreshAfterRejection(failedAccess: String): BnfCloudAuth.Token = try {
        cached = null
        val now = session.session()   // may itself refresh when near expiry
        val access = now.optString("access_token")
        // Another component (CloudRecovery, the raw uploader) may already have replaced the rejected token: use it, do not rotate again.
        if (access.isNotBlank() && access != failedAccess) remember(now)
        else { session.refreshAccessToken(); remember(session.session()) }
    } catch (t: Throwable) { cached = null; BnfCloudAuth.classify(t) }
}

