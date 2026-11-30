package com.marketradar.app

import okhttp3.*
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/** Observational feed only. Raw Protobuf and decoded fields share one durable batch. */
class BnfWebSocketCapture(private val root: File) {
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private val client = OkHttpClient.Builder().readTimeout(0, TimeUnit.MILLISECONDS).build()
    private val authClient = OkHttpClient.Builder().connectTimeout(15, TimeUnit.SECONDS).readTimeout(15, TimeUnit.SECONDS).build()
    private var desiredToken = ""
    private var desiredKeys = emptyList<String>()
    private var closed = false
    private var socket: WebSocket? = null
    private var generation = 0L
    private var connectedIdentity = ""
    private var frames = JSONArray()
    private var bytes = 0
    // Process identity plus per-frame generation/ordinal separate a reconnect from a restart,
    // so a sequence reset is not read as a capture gap.
    private val processUuid = UUID.randomUUID().toString()
    private var batchOrdinal = 0L
    private var frameOrdinal = 0L
    private var started = 0L
    private var lastAttempt = 0L
    init {
        event("PROCESS_START_POSSIBLE_PRIOR_GAP", emptyList())
        executor.scheduleWithFixedDelay({ synchronized(this) {
            runCatching {
                flush()
                if (!closed && socket == null && desiredToken.isNotBlank()) ensure(desiredToken, desiredKeys)
            }
        } }, 15, 15, TimeUnit.SECONDS)
    }

    @Synchronized fun ensure(token: String, keys: List<String>) {
        if (closed) return
        desiredToken = token; desiredKeys = keys
        if (bytes >= 1024 * 1024) { flush(); if (bytes >= 1024 * 1024) return }
        val selected = keys.distinct().take(32)
        if (selected.isEmpty()) return
        val identity = CloudVault.hash((token + selected.joinToString()).toByteArray())
        if (identity == connectedIdentity && socket != null) return
        val now = System.currentTimeMillis()
        if (now - lastAttempt < 30_000) return
        lastAttempt = now
        generation++; val ownGeneration = generation
        socket?.cancel(); socket = null; connectedIdentity = identity
        executor.execute {
            try {
                val req = Request.Builder().url("https://api.upstox.com/v3/feed/market-data-feed/authorize")
                    .header("Authorization", "Bearer $token").header("Accept", "application/json").build()
                val url = authClient.newCall(req).execute().use { r ->
                    require(r.isSuccessful)
                    JSONObject(r.body!!.string()).getJSONObject("data").getString("authorized_redirect_uri")
                }
                val uri = java.net.URI(url)
                require(uri.scheme == "wss" && uri.host.endsWith(".upstox.com"))
                synchronized(this) {
                    if (generation != ownGeneration) return@execute
                    socket = client.newWebSocket(Request.Builder().url(url).build(), object: WebSocketListener() {
                        override fun onOpen(ws: WebSocket, response: Response) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation != ownGeneration) { ws.cancel(); return }
                                val subscription = JSONObject().put("guid", UUID.randomUUID().toString()).put("method", "sub")
                                    .put("data", JSONObject().put("mode", "full").put("instrumentKeys", JSONArray(selected)))
                                if (!ws.send(subscription.toString().toByteArray().toByteString())) {
                                    event("SUBSCRIPTION_SEND_FAILED", selected, ownGeneration)
                                    socket = null; ws.cancel(); return
                                }
                                event("CONNECTED", selected, ownGeneration)
                            }
                        }
                        override fun onMessage(ws: WebSocket, payload: ByteString) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation != ownGeneration) return
                                val received = System.currentTimeMillis()
                                val raw = payload.toByteArray()
                                // v2 stores the original bytes and the decode status, not the
                                // derived JSON; BnfFeedBatch recomputes it from the same pinned
                                // descriptor when a reader needs it.
                                val row = BnfFeedDecoder.frame(raw, received, persistDecoded = false)
                                    .put("capture_generation", ownGeneration)
                                    .put("frame_ordinal", ++frameOrdinal)
                                if (started == 0L) started = received
                                frames.put(row); bytes += row.toString().length
                                if (bytes >= 256 * 1024) flush()
                                if (bytes >= 1024 * 1024) {
                                    event("STORAGE_FAILURE_CAPTURE_PAUSED", selected, ownGeneration)
                                    ws.cancel(); socket = null
                                }
                            }
                        }
                        override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation == ownGeneration) { socket = null; event("CONNECTION_FAILED", selected, ownGeneration); flush() }
                            }
                        }
                        override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation == ownGeneration) { socket = null; event("DISCONNECTED", selected, ownGeneration); flush() }
                            }
                        }
                    })
                }
            } catch (_: Exception) { synchronized(this) { if (generation == ownGeneration) { socket = null; event("AUTH_OR_CONNECT_FAILED", selected, ownGeneration); flush() } } }
        }
    }
    private fun event(state: String, keys: List<String>, gen: Long = generation) {
        if (started == 0L) started = System.currentTimeMillis()
        frames.put(JSONObject().put("receipt_ms", System.currentTimeMillis()).put("connection_state", state)
            .put("subscribed_keys", JSONArray(keys)).put("mode", "full")
            .put("capture_generation", gen).put("frame_ordinal", ++frameOrdinal))
    }
    private fun flush() {
        // Never clear a batch until its atomic outbox write succeeds.
        if (frames.length() == 0) return
        val memory = StageTelemetry.begin(StageTelemetry.WEBSOCKET_FLUSH, "frames=${frames.length()}")
        try { flushLocked() } finally { StageTelemetry.end(memory, "OK") }
    }
    private fun flushLocked() {
        val next = batchOrdinal + 1
        val body = JSONObject().put("schema", BnfFeedBatch.SCHEMA_V2)
            .put("capture_process_uuid", processUuid).put("batch_ordinal", next)
            .put("decoder", JSONObject().put("feed", BnfFeedBatch.FEED)
                .put("proto_descriptor_sha256", BnfFeedBatch.PROTO_DESCRIPTOR_SHA256)
                .put("decoded_persisted", false))
            .put("frames", frames).toString().toByteArray()
        if (BnfRawCapture.record(root, "marketradar://capture/websocket", started,
                System.currentTimeMillis(), 200, body)) {
            // The ordinal advances only on a committed batch, so a retried write reuses it and
            // a failed one leaves no gap.
            batchOrdinal = next
            frames = JSONArray(); bytes = 0; started = 0
        }
    }
    @Synchronized fun close() {
        closed = true; desiredToken = ""; desiredKeys = emptyList()
        generation++; socket?.cancel(); socket = null
        flush(); executor.shutdown()
    }
}
