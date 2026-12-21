package com.marketradar.app

import java.net.URLDecoder
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class BnfSynchronizedShadowCollectorTest {
    private val owner = "12345678-1111-2222-3333-123456789abc"
    private val day = "2026-12-29"
    private val next = "2027-01-25"
    private val before = 123456789L
    private fun plan(expiry: String = day, keys: List<String> = listOf("NSE_FO|9000","NSE_FO|1000","NSE_FO|1001")) =
        JSONObject().put("status","REQUEST_PLAN_ONLY").put("expiry",expiry).put("origin_cutoff_ms",before)
            .put("instrument_keys",JSONArray(keys))
    private fun prepared(plans: JSONObject = JSONObject().put(day,plan())) =
        JSONObject().put("schema","mr.bnf.synchronized_shadow.review.v2").put("authority","NONE_RESEARCH_ONLY")
            .put("owner_id",owner).put("status","READY").put("cutoff_ms",before).put("plans",plans)

    @Test fun candidateAndOwnerOptInRequired() {
        assertFalse(BnfSynchronizedShadowCollector.enabled(false,owner,owner))
        assertFalse(BnfSynchronizedShadowCollector.enabled(true,owner,null))
        assertFalse(BnfSynchronizedShadowCollector.enabled(true,owner,"other"))
        assertTrue(BnfSynchronizedShadowCollector.enabled(true,owner,owner))
    }
    @Test fun actualExactBatchIsPassedAsOriginalBytesSeparatelyFromReceipt() {
        val raw = """{"status":"success","data":{}}""".toByteArray()
        val completed = BnfSynchronizedShadowCollector.run(prepared(),owner,{before+100},{true},
            { url ->
                assertEquals("https://api.upstox.com/v3/market-quote/quotes?instrument_key=NSE_FO|9000,NSE_FO|1000,NSE_FO|1001",
                    URLDecoder.decode(url,"UTF-8"))
                BnfSynchronizedShadowCollector.Reply(200,raw)
            },{ expiry, env ->
                assertEquals(day,expiry)
                assertEquals("HTTP_RESPONSE",env.getString("status"))
                assertEquals(CloudVault.hash(raw),env.getString("sha256"))
                assertArrayEquals(raw,java.util.Base64.getDecoder().decode(env.getString("body_b64")))
                assertEquals(before+100,env.getLong("receipt_ms"))
                true
            })
        assertEquals(listOf(day),completed)
    }
    @Test fun refusalAndNextExpiryNeverSubstitute() {
        val plans = JSONObject().put(day,plan()).put(next,JSONObject().put("status","REFUSED"))
        var fetches=0
        val statuses=mutableListOf<String>()
        val completed=BnfSynchronizedShadowCollector.run(prepared(plans),owner,{before+100},{true},
            {fetches++; BnfSynchronizedShadowCollector.Reply(200,byteArrayOf(1))},
            {_,env -> statuses.add(env.getString("status")); true})
        assertEquals(1,fetches); assertEquals(listOf(day,next),completed)
        assertEquals(listOf("HTTP_RESPONSE","PLAN_REFUSED"),statuses)
    }
    @Test fun invalidOrDuplicateKeysNeverFetch() {
        for(keys in listOf(listOf("NSE_FO|3","NSE_FO|3"),listOf("NSE_INDEX|Nifty Bank"),(1..64).map{"NSE_FO|$it"})) {
            val done=BnfSynchronizedShadowCollector.run(prepared(JSONObject().put(day,plan(keys=keys))),owner,
                {before+100},{true},{fail("invalid key request"); error("unexpected")},{_,_->fail("unexpected observe");false})
            assertTrue(done.isEmpty())
        }
    }
    @Test fun ownerChangeAfterRequestAndStalePlanDoNotObserve() {
        var allowed=true
        val done=BnfSynchronizedShadowCollector.run(prepared(),owner,{before+100},{allowed},
            {allowed=false; BnfSynchronizedShadowCollector.Reply(200,byteArrayOf(1))},
            {_,_->fail("owner changed");false})
        assertTrue(done.isEmpty())
        assertTrue(BnfSynchronizedShadowCollector.run(prepared(),owner,{before+31000},{true},
            {fail("stale plan requested");error("unexpected")},{_,_->false}).isEmpty())
    }
    @Test fun rateLimitOrAuthErrorIsRecordedAndStopsFurtherExpiryRequests() {
        for (code in listOf(401,403,429)) {
            val plans=JSONObject().put(day,plan()).put(next,plan(next))
            var fetches=0
            val completed=BnfSynchronizedShadowCollector.run(prepared(plans),owner,{before+100},{true},
                {fetches++; BnfSynchronizedShadowCollector.Reply(code,null)},
                {expiry,env ->
                    assertEquals(day,expiry)
                    assertEquals("BROKER_HTTP_ERROR",env.getString("status"))
                    assertEquals(code,env.getInt("http_status")); true
                })
            assertEquals(1,fetches); assertEquals(listOf(day),completed)
        }
    }
    @Test fun evidenceFailureStopsFurtherRequests() {
        val plans=JSONObject().put(day,plan()).put(next,plan(next))
        var fetches=0
        val done=BnfSynchronizedShadowCollector.run(prepared(plans),owner,{before+100},{true},
            {fetches++;BnfSynchronizedShadowCollector.Reply(200,byteArrayOf(1))},{_,_->false})
        assertEquals(1,fetches);assertTrue(done.isEmpty())
    }
}
