package com.marketradar.app

import java.io.IOException
import okhttp3.Interceptor
import okhttp3.Response
import okhttp3.HttpUrl.Companion.toHttpUrl

/** Shared legacy writes use the same refreshable app account as Paper recovery. Public reads keep their existing access. */
class LegacyCloudWriteAuth(baseUrl: String, private val anonKey: String) : Interceptor {
    class Scope
    // Exact names only: no arbitrary privileged RPC dispatcher and no legacy fallback.
    private val guardedRpcs = setOf("capture_event_record", "ev_submit_decision", "ev_submit_outcome",
        "paper_decision_menu_collector_status", "paper_decision_menu_finalize", "paper_decision_menu_ingest_candidates",
        "paper_decision_menu_ingest_manifest", "pc2_ingest_compact_batch", "pc2_ingest_device_status")
    private val origin = baseUrl.toHttpUrl()
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val url = request.url
        if (url.scheme != origin.scheme || url.host != origin.host || url.port != origin.port) return chain.proceed(request)
        val legacyRpc = url.encodedPath.removePrefix("/rest/v1/rpc/")
            .takeIf { request.method == "POST" && url.encodedPath == "/rest/v1/rpc/$it" && it in guardedRpcs }
        // PaperMenuUploader uses an untagged transport. Guard these exact RPCs even
        // when its legacy Authorization header is not the publishable-key default.
        val outgoing = if (legacyRpc != null) request.newBuilder()
            .url(url.newBuilder().encodedPath("/rest/v1/rpc/mr_secure_$legacyRpc").build()).build() else request
        if (legacyRpc == null && (!url.encodedPath.startsWith("/rest/v1/") || (url.encodedPath.startsWith("/rest/v1/rpc/") && request.tag(Scope::class.java) == null) ||
            request.method !in setOf("POST", "PATCH", "PUT", "DELETE") ||
            (request.tag(Scope::class.java) == null && request.header("Authorization") != "Bearer $anonKey"))) return chain.proceed(request)
        return BnfCloudAuth.authorized(
            unavailable = { throw IOException("LEGACY_CLOUD_${it.reason}") },
            code = { response -> response.code.also { if (it == 401) response.close() } },
            call = { token ->
                if (AuthAccess.isDisallowedClientSecret(token)) throw IOException("LEGACY_CLOUD_SESSION_TOKEN_REFUSED")
                chain.proceed(outgoing.newBuilder().header("Authorization", "Bearer $token").build())
            }
        )
    }
}
