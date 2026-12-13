package com.marketradar.app

import java.io.IOException
import okhttp3.Interceptor
import okhttp3.Response
import okhttp3.HttpUrl.Companion.toHttpUrl

/** Shared legacy writes use the same refreshable app account as Paper recovery. Public reads keep their existing access. */
class LegacyCloudWriteAuth(baseUrl: String, private val anonKey: String) : Interceptor {
    class Scope
    private val origin = baseUrl.toHttpUrl()
    override fun intercept(chain: Interceptor.Chain): Response {
        val request = chain.request()
        val url = request.url
        if (url.scheme != origin.scheme || url.host != origin.host || url.port != origin.port ||
            !url.encodedPath.startsWith("/rest/v1/") || (url.encodedPath.startsWith("/rest/v1/rpc/") && request.tag(Scope::class.java) == null) ||
            request.method !in setOf("POST", "PATCH", "PUT", "DELETE") ||
            (request.tag(Scope::class.java) == null && request.header("Authorization") != "Bearer $anonKey")) return chain.proceed(request)
        return BnfCloudAuth.authorized(
            unavailable = { throw IOException("LEGACY_CLOUD_${it.reason}") },
            code = { response -> response.code.also { if (it == 401) response.close() } },
            call = { token ->
                if (AuthAccess.isDisallowedClientSecret(token)) throw IOException("LEGACY_CLOUD_SESSION_TOKEN_REFUSED")
                chain.proceed(request.newBuilder().header("Authorization", "Bearer $token").build())
            }
        )
    }
}
