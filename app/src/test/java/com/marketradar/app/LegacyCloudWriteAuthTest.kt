package com.marketradar.app

import java.io.IOException
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okhttp3.RequestBody.Companion.toRequestBody
import org.junit.After
import org.junit.Assert.*
import org.junit.Test

class LegacyCloudWriteAuthTest {
    class Provider(var token: BnfCloudAuth.Token, var replacement: BnfCloudAuth.Token = token) : BnfCloudAuth.Provider {
        var refreshes = 0
        override fun current() = token
        override fun cachedOwnerId() = (token as? BnfCloudAuth.Token.Ok)?.ownerId
        override fun refreshAfterRejection(failedAccess: String): BnfCloudAuth.Token { refreshes++; token = replacement; return token }
    }
    @After fun reset() { BnfCloudAuth.setProviderForTest(null) }
    private fun request(method: String = "POST", path: String = "trades_v2", host: String = "https://example.test") =
        Request.Builder().url("$host/rest/v1/$path").header("apikey", "public-key").header("Authorization", "Bearer public-key")
            .method(method, if (method == "GET") null else "{}".toRequestBody()).build()
    private fun run(request: Request, codes: List<Int> = listOf(201)): List<Request> {
        val seen = mutableListOf<Request>()
        val client = OkHttpClient.Builder().addInterceptor(LegacyCloudWriteAuth("https://example.test", "public-key"))
            .addInterceptor { chain ->
                seen.add(chain.request())
                Response.Builder().request(chain.request()).protocol(Protocol.HTTP_1_1)
                    .code(codes[minOf(seen.size - 1, codes.lastIndex)]).message("fixture").body("{}".toResponseBody()).build()
            }.build()
        client.newCall(request).execute().close()
        return seen
    }
    @Test fun signedInWritesUseTheAppAccountWithLegacyFlagOff() {
        AuthAccess.setSessionEnabled(false)
        BnfCloudAuth.setProviderForTest(Provider(BnfCloudAuth.Token.Ok("user-token", "owner-a")))
        val sent = run(request()).single()
        assertEquals("Bearer user-token", sent.header("Authorization"))
        assertEquals("public-key", sent.header("apikey"))
    }
    @Test fun one401RefreshRepeatsSameBodyAndRetainsOwner() {
        val provider = Provider(BnfCloudAuth.Token.Ok("old", "owner-a"), BnfCloudAuth.Token.Ok("new", "owner-a"))
        BnfCloudAuth.setProviderForTest(provider)
        val seen = run(request(), listOf(401, 201))
        assertEquals(listOf("Bearer old", "Bearer new"), seen.map { it.header("Authorization") })
        assertEquals(1, provider.refreshes)
        assertSame(seen[0].body, seen[1].body)
    }
    @Test fun noSessionOrOwnerSwitchNeverDowngradesToAnonymous() {
        BnfCloudAuth.setProviderForTest(Provider(BnfCloudAuth.Token.Unavailable("APP_SIGN_IN_REQUIRED", false)))
        assertThrows(IOException::class.java) { run(request()) }
        BnfCloudAuth.setProviderForTest(Provider(BnfCloudAuth.Token.Ok("old", "owner-a"), BnfCloudAuth.Token.Ok("other", "owner-b")))
        assertThrows(IOException::class.java) { run(request(), listOf(401, 201)) }
    }
    @Test fun readsAndDifferentOriginsKeepExistingAuthorization() {
        assertEquals("Bearer public-key", run(request("GET")).single().header("Authorization"))
        assertEquals("Bearer public-key", run(request(host="https://other.test")).single().header("Authorization"))
    }
    @Test fun exactNineRpcRoutesKeepBodyAndNeverFallBack() {
        val names = listOf("capture_event_record", "ev_submit_decision", "ev_submit_outcome", "paper_decision_menu_collector_status",
            "paper_decision_menu_finalize", "paper_decision_menu_ingest_candidates", "paper_decision_menu_ingest_manifest",
            "pc2_ingest_compact_batch", "pc2_ingest_device_status")
        BnfCloudAuth.setProviderForTest(Provider(BnfCloudAuth.Token.Ok("user-token", "owner-a")))
        for (name in names) {
            val original = request(path="rpc/$name").newBuilder().header("Authorization","Bearer old-legacy-token").build()
            val sent = run(original, listOf(404)).single()
            assertEquals("/rest/v1/rpc/mr_secure_$name", sent.url.encodedPath)
            assertSame(original.body,sent.body)
            assertEquals("Bearer user-token",sent.header("Authorization"))
        }
        val untouched = run(request(path="rpc/unrelated_rpc")).single()
        assertEquals("/rest/v1/rpc/unrelated_rpc",untouched.url.encodedPath)
        assertEquals("Bearer public-key",untouched.header("Authorization"))
    }
    @Test fun secureRpcRefreshesOnceAndOfflineNeverUsesLegacyRoute() {
        val provider=Provider(BnfCloudAuth.Token.Ok("old","owner-a"),BnfCloudAuth.Token.Ok("new","owner-a"))
        BnfCloudAuth.setProviderForTest(provider)
        val sent=run(request(path="rpc/paper_decision_menu_finalize"),listOf(401,200))
        assertEquals(listOf("Bearer old","Bearer new"),sent.map { it.header("Authorization") })
        assertTrue(sent.all { it.url.encodedPath=="/rest/v1/rpc/mr_secure_paper_decision_menu_finalize" })
        assertSame(sent[0].body,sent[1].body)
        BnfCloudAuth.setProviderForTest(Provider(BnfCloudAuth.Token.Unavailable("APP_SIGN_IN_REQUIRED",false)))
        assertThrows(IOException::class.java){ run(request(path="rpc/capture_event_record")) }
    }

}
