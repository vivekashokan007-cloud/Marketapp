package com.marketradar.app

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.util.Base64

/** The BNF Paper authority signs in through the app-account CloudSession, not the legacy AuthAccess flag (live incident 8 Dec 2026). */
class BnfCloudAuthTest {
    private val ownerA = "11111111-1111-4111-8111-111111111111"
    private val ownerB = "22222222-2222-4222-8222-222222222222"

    private fun jwt(role: String = "authenticated", sub: String = ownerA): String {
        val e = Base64.getUrlEncoder().withoutPadding()
        return e.encodeToString("""{"alg":"HS256"}""".toByteArray()) + "." + e.encodeToString("""{"role":"$role","sub":"$sub"}""".toByteArray()) + ".sig"
    }

    private class Fake(var now: BnfCloudAuth.Token, var afterRejection: BnfCloudAuth.Token) : BnfCloudAuth.Provider {
        var refreshes = 0
        var rejectedTokens = mutableListOf<String>()
        override fun current() = now
        override fun cachedOwnerId(): String? = (now as? BnfCloudAuth.Token.Ok)?.ownerId
        override fun refreshAfterRejection(failedAccess: String): BnfCloudAuth.Token { refreshes++; rejectedTokens.add(failedAccess); now = afterRejection; return afterRejection }
    }

    @Before fun legacyFlagIsOff() { AuthAccess.setSessionEnabled(false); AuthAccess.clearUserAccessToken() }
    @After fun clean() { BnfCloudAuth.setProviderForTest(null); AuthAccess.setSessionEnabled(false); AuthAccess.clearUserAccessToken() }

    private fun ok(token: String, owner: String = ownerA) = BnfCloudAuth.Token.Ok(token, owner)

    // ---- the actual regression: legacy flag OFF + signed-in CloudSession must be an authenticated BNF session
    @Test fun signedInCloudSessionIsUsableWhileTheLegacyFlagIsOff() {
        assertFalse(AuthAccess.isSessionEnabled()); assertFalse(AuthAccess.hasUserJwt())
        BnfCloudAuth.setProviderForTest(Fake(ok("tok1"), ok("tok2")))
        assertEquals(ownerA, BnfCloudAuth.ownerId())
        var sent: String? = null
        val r = BnfCloudAuth.authorized({ "unavailable" }, { 200 }) { t -> sent = t; "sent" }
        assertEquals("sent", r); assertEquals("tok1", sent)
    }

    @Test fun noProviderOrNoSessionIsAPreciseUnavailableAndNothingIsSent() {
        BnfCloudAuth.setProviderForTest(null)
        assertNull(BnfCloudAuth.ownerId())
        var calls = 0
        var why: String? = null
        BnfCloudAuth.authorized({ u -> why = u.reason; 0 }, { 200 }) { calls++; 200 }
        assertEquals(0, calls); assertEquals(BnfCloudAuth.APP_SIGN_IN_REQUIRED, why)
        BnfCloudAuth.setProviderForTest(Fake(BnfCloudAuth.Token.Unavailable(BnfCloudAuth.SESSION_REFRESH_REJECTED, false), ok("x")))
        assertNull(BnfCloudAuth.ownerId())
    }

    // ---- 401 -> exactly one refresh, exactly one repeat
    @Test fun a401RefreshesOnceAndRepeatsTheCallWithTheNewToken() {
        val f = Fake(ok("old"), ok("new")); BnfCloudAuth.setProviderForTest(f)
        val seen = mutableListOf<String>()
        val code = BnfCloudAuth.authorized({ -9 }, { it }) { t -> seen.add(t); if (t == "old") 401 else 200 }
        assertEquals(200, code); assertEquals(listOf("old", "new"), seen); assertEquals(1, f.refreshes); assertEquals(listOf("old"), f.rejectedTokens)
    }

    @Test fun aSecond401IsReturnedAndNeverLoops() {
        val f = Fake(ok("old"), ok("new")); BnfCloudAuth.setProviderForTest(f)
        var calls = 0
        val code = BnfCloudAuth.authorized({ -9 }, { it }) { calls++; 401 }
        assertEquals(401, code); assertEquals(2, calls); assertEquals(1, f.refreshes)
    }

    @Test fun aRefreshTheServerRejectsSurfacesAsTheNamedReasonAndTheCallIsNotRepeated() {
        val f = Fake(ok("old"), BnfCloudAuth.Token.Unavailable(BnfCloudAuth.SESSION_REFRESH_REJECTED, false)); BnfCloudAuth.setProviderForTest(f)
        var calls = 0; var why: String? = null
        val code = BnfCloudAuth.authorized({ u -> why = u.reason; -9 }, { it }) { calls++; 401 }
        assertEquals(-9, code); assertEquals(1, calls); assertEquals(BnfCloudAuth.SESSION_REFRESH_REJECTED, why)
    }

    @Test fun onlyA401TriggersARefresh() {
        for (c in listOf(200, 400, 403, 409, 500)) {
            val f = Fake(ok("old"), ok("new")); BnfCloudAuth.setProviderForTest(f)
            var calls = 0
            assertEquals(c, BnfCloudAuth.authorized({ -9 }, { it }) { calls++; c })
            assertEquals("no refresh for $c", 0, f.refreshes); assertEquals(1, calls)
        }
    }

    // ---- account binding: a refresh must never silently change identity
    @Test fun aRefreshThatYieldsADifferentAccountIsRefusedAndNothingIsSentAsThatAccount() {
        val f = Fake(ok("oldA", ownerA), ok("tokB", ownerB)); BnfCloudAuth.setProviderForTest(f)
        val seen = mutableListOf<String>(); var why: String? = null
        BnfCloudAuth.authorized({ u -> why = u.reason; -9 }, { it }) { t -> seen.add(t); 401 }
        assertEquals(listOf("oldA"), seen); assertEquals("SESSION_OWNER_CHANGED", why)
    }

    @Test fun theCachedOwnerIdNeedsNoNetworkAndIsNullWithoutASession() {
        BnfCloudAuth.setProviderForTest(null)
        assertNull(BnfCloudAuth.cachedOwnerId())
        BnfCloudAuth.setProviderForTest(Fake(ok("t", ownerA), ok("t2", ownerA)))
        assertEquals(ownerA, BnfCloudAuth.cachedOwnerId())
        BnfCloudAuth.setProviderForTest(Fake(BnfCloudAuth.Token.Unavailable(BnfCloudAuth.APP_SIGN_IN_REQUIRED, false), ok("x")))
        assertNull(BnfCloudAuth.cachedOwnerId())
    }

    @Test fun ownerIdFollowsTheSignedInAccountSoAThenBIsASwitch() {
        val f = Fake(ok("a", ownerA), ok("a")); BnfCloudAuth.setProviderForTest(f)
        assertEquals(ownerA, BnfCloudAuth.ownerId())
        f.now = ok("b", ownerB)
        assertEquals(ownerB, BnfCloudAuth.ownerId())
    }

    // ---- credential hygiene
    @Test fun aServiceRoleOrSecretCredentialIsNeverAccepted() {
        for (bad in listOf(jwt("service_role"), jwt("supabase_admin"), "sb_secret_abc")) {
            val t = BnfCloudAuth.accept(JSONObject().put("access_token", bad).put("user", JSONObject().put("id", ownerA)))
            assertTrue(t is BnfCloudAuth.Token.Unavailable); assertEquals(BnfCloudAuth.SESSION_TOKEN_REFUSED, (t as BnfCloudAuth.Token.Unavailable).reason)
        }
        val good = BnfCloudAuth.accept(JSONObject().put("access_token", jwt()).put("user", JSONObject().put("id", ownerA)))
        assertTrue(good is BnfCloudAuth.Token.Ok)
    }

    @Test fun aMalformedSessionIsUnreadableNotACrash() {
        for (s in listOf(JSONObject(), JSONObject().put("access_token", "x"), JSONObject().put("access_token", "").put("user", JSONObject().put("id", ownerA)))) {
            assertTrue(BnfCloudAuth.accept(s) is BnfCloudAuth.Token.Unavailable)
        }
    }

    @Test fun failureClassificationNeverCarriesCredentialsAndSeparatesNetworkFromSignIn() {
        fun c(t: Throwable) = BnfCloudAuth.classify(t)
        assertTrue(c(java.net.UnknownHostException("auth.example secret-refresh-token")).transient)
        assertEquals(BnfCloudAuth.SESSION_NETWORK_UNAVAILABLE, c(java.io.IOException("x")).reason)
        assertEquals(BnfCloudAuth.APP_SIGN_IN_REQUIRED, c(IllegalArgumentException("APP_SIGN_IN_REQUIRED")).reason)
        for (m in listOf("APP_AUTH_HTTP_400", "APP_AUTH_HTTP_401", "APP_AUTH_HTTP_403", "SESSION_REFRESH_REQUIRED")) {
            val u = c(IllegalArgumentException(m)); assertEquals(BnfCloudAuth.SESSION_REFRESH_REJECTED, u.reason); assertFalse(u.transient)
        }
        for (m in listOf("APP_AUTH_HTTP_500", "APP_AUTH_HTTP_503", "APP_AUTH_HTTP_429")) assertTrue(c(IllegalArgumentException(m)).transient)
        val odd = c(IllegalStateException("eyJhbGciOi.refresh-token-material"))
        assertEquals(BnfCloudAuth.SESSION_UNREADABLE, odd.reason); assertFalse(odd.reason.contains("eyJ"))
    }

    // ---- legacy anonymous paths are not changed by any of this
    @Test fun theLegacyResolverStillDefaultsToAnonymousAndIgnoresTheCloudSession() {
        BnfCloudAuth.setProviderForTest(Fake(ok(jwt()), ok(jwt())))
        assertEquals("ANON", AuthAccess.resolveBearerToken("ANON"))
        assertEquals("anon", AuthAccess.bearerMode())
    }
}
