package com.marketradar.app

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream

/** One bounded immutable array POST followed by actual owner/payload readback.
 * The caller supplies the authenticated request factory and bounded HTTP client. */
internal class BnfRawUploadTransport(private val client: OkHttpClient,
                                      private val request: (String) -> Request.Builder) {
    data class Result(val verified: Set<String>, val rejected: Boolean = false)

    fun save(rows: List<JSONObject>): Result = try {
        val payload = BnfRawUploadBatch.encode(rows)
        val insert = request("mr_market_source_captures?on_conflict=capture_id")
            .header("Prefer", "return=minimal,resolution=ignore-duplicates")
            .post(payload.toRequestBody("application/json".toMediaTypeOrNull())).build()
        val code = client.newCall(insert).execute().use { it.code }
        if (code in 200..299) Result(verify(rows, full = true))
        // Only deterministic request rejection may isolate rows next pass.
        else Result(emptySet(), code in setOf(400,409,413,422))
    } catch (_: Exception) { Result(emptySet()) }

    fun verify(expected: List<JSONObject>, full: Boolean = false): Set<String> = try {
        require(expected.size in 1..40)
        val byId = expected.associateBy { it.getString("capture_id") }
        require(byId.size == expected.size && byId.keys.all { it.matches(Regex("[0-9]+_[0-9a-fA-F-]{36}")) })
        val ids = byId.keys.joinToString(",")
        val fields = "capture_id,owner_id,original_sha256,stored_bytes,original_body,http_status,notes" +
            if (full) ",source,endpoint,request_params,instrument_key,contract_expiry,session_date,request_started_at,response_received_at,result,body_encoding,original_bytes" else ""
        val get = request("mr_market_source_captures?select=$fields&capture_id=in.($ids)&limit=40").get().build()
        client.newCall(get).execute().use { response ->
            require(response.isSuccessful)
            val body = requireNotNull(response.body)
            require(body.contentLength() <= 10L * 1024 * 1024)
            val bytes = ByteArrayOutputStream()
            body.byteStream().use { input ->
                val buffer = ByteArray(8192)
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    require(bytes.size() + n <= 10 * 1024 * 1024)
                    bytes.write(buffer, 0, n)
                }
            }
            BnfRawUploadBatch.verified(expected, JSONArray(bytes.toString("UTF-8")), full)
        }
    } catch (_: Exception) { emptySet() }
}
