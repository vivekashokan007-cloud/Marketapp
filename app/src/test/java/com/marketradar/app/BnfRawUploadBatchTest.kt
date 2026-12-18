package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Protocol
import okhttp3.Response
import okhttp3.ResponseBody.Companion.toResponseBody
import okio.Buffer

class BnfRawUploadBatchTest {
    private fun row(i: Int, owner: String = "owner-a", size: Int = 2): JSONObject =
        JSONObject().put("capture_id", "${i}_11111111-2222-3333-4444-555555555555").put("owner_id",owner)
            .put("original_sha256","a".repeat(64)).put("stored_bytes",size)
            .put("original_body",ByteaHex.encode(byteArrayOf(1,2))).put("http_status",200)
            .put("source","upstox").put("endpoint","/v2/option/chain")
            .put("session_date","2026-12-18").put("instrument_key","NSE_INDEX|Nifty Bank")
            .put("contract_expiry","2026-12-29").put("request_started_at","2026-12-18T04:00:00Z")
            .put("response_received_at","2026-12-18T04:00:01.123Z")
            .put("result","RECEIVED").put("body_encoding","gzip").put("original_bytes",10)
            .put("request_params",JSONObject().put("a","b").put("c",1))
            .put("notes",JSONObject().put("url","https://example.invalid/"))

    @Test fun boundedBatchAndFairBacklog() {
        val rows=(1..20).map { row(it) }
        assertEquals(20,JSONArray(BnfRawUploadBatch.encode(rows)).length())
        assertTrue(BnfRawUploadBatch.fits(0,0,4L*1024*1024))
        assertFalse(BnfRawUploadBatch.fits(1,2L*1024*1024,1))
        assertFalse(BnfRawUploadBatch.fits(20,0,0))
        assertThrows(IllegalArgumentException::class.java) { BnfRawUploadBatch.encode(rows+row(21)) }
        assertThrows(IllegalArgumentException::class.java) { BnfRawUploadBatch.encode(listOf(row(1),row(2,"other"))) }
        assertThrows(IllegalArgumentException::class.java) { BnfRawUploadBatch.encode(listOf(row(1),row(1))) }
        val ids=(1..7284).map { "%05d".format(it) }
        val ordered=BnfRawUploadBatch.ordered(ids,"00020")
        assertEquals(ids[20],ordered.first()); assertEquals(ids[19],ordered.last())
        assertEquals(ids.toSet(),ordered.toSet())
        assertEquals(ids,BnfRawUploadBatch.ordered(ids,ids.last()))
    }

    @Test fun onlyExactBytesOwnerClockAndRequestAreAcknowledged() {
        val rows=(1..5).map { row(it) }
        val reply=JSONArray(rows.map { JSONObject(it.toString()) })
        reply.getJSONObject(0).put("request_started_at","2026-12-18T04:00:00+00:00")
        reply.getJSONObject(1).put("owner_id","other")
        reply.getJSONObject(2).put("original_body",ByteaHex.encode(byteArrayOf(2,1)))
        reply.getJSONObject(3).put("response_received_at","2026-12-18T04:00:02Z")
        reply.getJSONObject(4).put("request_params",JSONObject().put("a","wrong").put("c",1))
        assertEquals(setOf(rows[0].getString("capture_id")),BnfRawUploadBatch.verified(rows,reply,true))
        assertEquals(emptySet<String>(), BnfRawUploadBatch.verified(rows,JSONArray(),true))
        assertThrows(IllegalArgumentException::class.java) { BnfRawUploadBatch.verified(rows,JSONArray(listOf(rows[0],rows[0])),true) }
        assertThrows(IllegalStateException::class.java) { BnfRawUploadBatch.verified(rows,JSONArray(listOf(row(99))),true) }
    }

    @Test fun bodylessErrorRequiresExplicitNullAndExactStatus() {
        val error=row(1).put("original_body",JSONObject.NULL).put("original_sha256",JSONObject.NULL)
            .put("stored_bytes",JSONObject.NULL).put("http_status",0).put("result","NETWORK_ERROR")
        val response=JSONObject(error.toString())
        assertEquals(setOf(error.getString("capture_id")),BnfRawUploadBatch.verified(listOf(error),JSONArray(listOf(response)),true))
        response.remove("original_body")
        assertTrue(BnfRawUploadBatch.verified(listOf(error),JSONArray(listOf(response)),true).isEmpty())
    }
    @Test fun realTransportBatchesOnePostAndOneReadbackWithoutTrustingHttpSuccess() {
        val expected=(1..20).map { row(it) }
        val methods=mutableListOf<String>()
        val returned=JSONArray(expected.take(19))
        val client=OkHttpClient.Builder().addInterceptor { chain ->
            val req=chain.request()
            methods.add(req.method)
            assertEquals("Bearer owner-session",req.header("Authorization"))
            if (req.method=="POST") {
                assertEquals("capture_id",req.url.queryParameter("on_conflict"))
                assertEquals("return=minimal,resolution=ignore-duplicates",req.header("Prefer"))
                val buf=Buffer(); req.body!!.writeTo(buf)
                val sent=JSONArray(buf.readUtf8())
                assertEquals(20,sent.length())
                assertEquals(expected[0].getString("original_body"),sent.getJSONObject(0).getString("original_body"))
            } else {
                assertTrue(req.url.queryParameter("select")!!.contains("original_body"))
                assertTrue(req.url.queryParameter("capture_id")!!.startsWith("in.("))
            }
            val data=if (req.method=="POST") "" else returned.toString()
            Response.Builder().request(req).protocol(Protocol.HTTP_1_1)
                .message("fixture").code(if (req.method=="POST") 201 else 200).body(data.toResponseBody()).build()
        }.build()
        val transport=BnfRawUploadTransport(client) { path ->
            Request.Builder().url("https://fixture.invalid/rest/v1/$path").header("Authorization","Bearer owner-session")
        }
        assertEquals(expected.take(19).map { it.getString("capture_id") }.toSet(),transport.save(expected).verified)
        assertEquals(listOf("POST","GET"),methods)
    }

    @Test fun rejectionAndReadbackFailureNeverAckOrAmplifyRequests() {
        for (code in listOf(400,401,409,413,422,429,503)) {
            var calls=0
            val c=OkHttpClient.Builder().addInterceptor { ch ->
                calls++
                Response.Builder().request(ch.request()).protocol(Protocol.HTTP_1_1).message("fixture")
                    .code(code).body("".toResponseBody()).build()
            }.build()
            val result=BnfRawUploadTransport(c) { path -> Request.Builder().url("https://fixture.invalid/$path") }
                .save(listOf(row(1),row(2)))
            assertTrue(result.verified.isEmpty())
            assertEquals(code in setOf(400,409,413,422),result.rejected)
            assertEquals("CAPTURE_HTTP_$code",result.reason)
            assertEquals(1,calls)
        }
        var calls=0
        val c=OkHttpClient.Builder().addInterceptor { ch ->
            calls++
            Response.Builder().request(ch.request()).protocol(Protocol.HTTP_1_1).message("fixture")
                .code(if(ch.request().method=="POST") 201 else 503).body("".toResponseBody()).build()
        }.build()
        val result=BnfRawUploadTransport(c) { path -> Request.Builder().url("https://fixture.invalid/$path") }
            .save(listOf(row(1),row(2)))
        assertTrue(result.verified.isEmpty()); assertFalse(result.rejected); assertEquals(2,calls)
        assertEquals("CAPTURE_READBACK_HTTP_503",result.reason)
    }

    @Test fun realTransportPreservesTimeoutSslAndIoDiagnosticsWithoutLeakingExceptionMessages() {
        val cases = listOf(
            java.net.SocketTimeoutException("private fixture") to "CAPTURE_NETWORK_TIMEOUT",
            java.io.InterruptedIOException("private fixture") to "CAPTURE_NETWORK_TIMEOUT",
            javax.net.ssl.SSLException("private fixture") to "CAPTURE_SSL_ERROR",
            java.io.IOException("private fixture") to "CAPTURE_IO_ERROR"
        )
        for (method in listOf("POST", "GET")) for ((exception, reason) in cases) {
            var calls = 0
            val c = OkHttpClient.Builder().addInterceptor { ch ->
                calls++
                if (ch.request().method == method) throw exception
                Response.Builder().request(ch.request()).protocol(Protocol.HTTP_1_1).message("fixture")
                    .code(201).body("".toResponseBody()).build()
            }.build()
            val result = BnfRawUploadTransport(c) { path -> Request.Builder().url("https://fixture.invalid/$path") }
                .save(listOf(row(1)))
            assertTrue(result.verified.isEmpty())
            assertFalse(result.rejected)
            assertEquals(reason, result.reason)
            assertEquals(if (method == "POST") 1 else 2, calls)
        }
    }

    @Test fun missingAndMismatchedReadbacksHaveDistinctDiagnostics() {
        for ((body, reason) in listOf(
            "[]" to "CAPTURE_READBACK_MISSING",
            JSONArray(listOf(row(1, "other"))).toString() to "CAPTURE_READBACK_MISMATCH"
        )) {
            val c = OkHttpClient.Builder().addInterceptor { ch ->
                val post = ch.request().method == "POST"
                Response.Builder().request(ch.request()).protocol(Protocol.HTTP_1_1).message("fixture")
                    .code(if (post) 201 else 200).body((if (post) "" else body).toResponseBody()).build()
            }.build()
            val result = BnfRawUploadTransport(c) { path -> Request.Builder().url("https://fixture.invalid/$path") }
                .save(listOf(row(1)))
            assertTrue(result.verified.isEmpty())
            assertFalse(result.rejected)
            assertEquals(reason, result.reason)
        }
    }
}
