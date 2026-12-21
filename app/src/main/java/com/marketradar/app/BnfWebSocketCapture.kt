package com.marketradar.app

import okhttp3.*
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONArray
import org.json.JSONObject
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3
import java.io.File
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

internal interface BnfStreamTransport {
    fun authorize(token: String): String
    fun connect(request: Request, listener: WebSocketListener): WebSocket
}

private class UpstoxStreamTransport : BnfStreamTransport {
    private val client = OkHttpClient.Builder().readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(30, TimeUnit.SECONDS).build()
    private val authClient = OkHttpClient.Builder().connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(15, TimeUnit.SECONDS).build()

    override fun authorize(token: String): String {
        val req = Request.Builder().url("https://api.upstox.com/v3/feed/market-data-feed/authorize")
            .header("Authorization", "Bearer $token").header("Accept", "application/json").build()
        return authClient.newCall(req).execute().use { r ->
            require(r.isSuccessful)
            JSONObject(r.body!!.string()).getJSONObject("data").getString("authorized_redirect_uri")
        }
    }

    override fun connect(request: Request, listener: WebSocketListener) = client.newWebSocket(request, listener)
}

/**
 * One V3 socket for existing research AND exact held Paper contracts.
 * Streaming data only wakes protection; all fills still require REST/Python confirmation.
 */
class BnfWebSocketCapture internal constructor(
    private val root: File,
    private val positionGate: BnfPositionStreamGate,
    private val transport: BnfStreamTransport,
    private val onHint: (BnfPositionStreamGate.Hint) -> Unit
) {
    internal constructor(root: File, positionGate: BnfPositionStreamGate = BnfPositionStreamGate(),
                         onHint: (BnfPositionStreamGate.Hint) -> Unit = {}) :
        this(root, positionGate, UpstoxStreamTransport(), onHint)

    private val executor = Executors.newSingleThreadScheduledExecutor()
    private var desiredToken = ""
    private var researchKeys = emptyList<String>()
    private var positionKeys = emptyList<String>()
    private var closed = false
    private var marketActive = true
    private var socket: WebSocket? = null
    private var connecting = false
    private var opened = false
    private var generation = 0L
    private var subscribedKeys = emptySet<String>()
    private var frames = JSONArray()
    private var bytes = 0
    private val processUuid = UUID.randomUUID().toString()
    private var batchOrdinal = 0L
    private var frameOrdinal = 0L
    private var started = 0L
    private var lastAttemptElapsed = -30_000L
    private var coalescedPositionFrames = 0L
    private var coalescedFirstMs = 0L
    private var coalescedLastMs = 0L

    init {
        event("PROCESS_START_POSSIBLE_PRIOR_GAP", emptyList())
        executor.scheduleWithFixedDelay({ synchronized(this) {
            runCatching {
                flush()
                reconcile()
            }
        } }, 15, 15, TimeUnit.SECONDS)
    }

    /** Research subscription remains independently managed by the five-minute collector. */
    @Synchronized fun ensure(token: String, keys: List<String>) {
        if (closed) return
        val changed = keys.distinct().take(32)
        if (researchKeys != changed) summarizeCoalesced()
        researchKeys = changed
        tokenLocked(token)
        reconcile()
    }

    /** No second connection. The held subset is retained across research refreshes.
     * The research cap is unchanged; up to 32 additional exact legs get explicit priority.
     * Any excess continues to receive the existing all-held-leg REST fallback. */
    @Synchronized internal fun setPositionKeys(token: String, keys: List<String>) {
        if (closed) return
        val changed = keys.distinct().filter { it.startsWith("NSE_FO|") }.take(BnfPositionStreamGate.MAX_KEYS)
        if (positionKeys != changed) summarizeCoalesced()
        positionKeys = changed
        tokenLocked(token)
        reconcile()
    }

    /** The foreground service owns the market/lease window. Do not reconnect just because
     * the scheduled retry fired after close or lease loss. */
    @Synchronized internal fun setMarketActive(active: Boolean) {
        if (closed || active == marketActive) return
        marketActive = active
        if (!active) {
            if (socket != null || connecting) disconnectLocked("MONITORING_WINDOW_CLOSED")
            flush()
        } else reconcile()
    }

    private fun tokenLocked(token: String) {
        if (desiredToken == token) return
        if (desiredToken.isNotBlank() || socket != null || connecting) disconnectLocked("TOKEN_CHANGED")
        desiredToken = token
        // New authorization is allowed immediately; retry same token is bounded.
        lastAttemptElapsed = elapsedMs() - 30_000L
    }

    private fun elapsedMs() = TimeUnit.NANOSECONDS.toMillis(System.nanoTime())
    private fun desired() = (positionKeys + researchKeys).distinct()

    private fun send(ws: WebSocket, method: String, keys: Collection<String>): Boolean {
        if (keys.isEmpty()) return true
        val data = JSONObject().put("instrumentKeys", JSONArray(keys.toList()))
        if (method == "sub") data.put("mode", "full")
        val message = JSONObject().put("guid", UUID.randomUUID().toString()).put("method", method).put("data", data)
        return ws.send(message.toString().toByteArray().toByteString())
    }

    private fun reconcile() {
        if (closed || !marketActive) return
        val selected = desired()
        if (desiredToken.isBlank() || selected.isEmpty()) {
            if (socket != null || connecting) disconnectLocked("NO_ACTIVE_SUBSCRIPTION")
            return
        }
        if (bytes >= 1024 * 1024) {
            flush()
            if (bytes >= 1024 * 1024) return
        }
        if (opened && socket != null) {
            val ws = socket ?: return
            val want = selected.toSet()
            val added = want - subscribedKeys
            val removed = subscribedKeys - want
            if (added.isEmpty() && removed.isEmpty()) return
            // Requests are queued on the SAME socket. An old generation is never reused.
            // Subscribe first so a position is not lost during research rotation.
            if (!send(ws, "sub", added) || !send(ws, "unsub", removed)) {
                disconnectLocked("SUBSCRIPTION_SEND_FAILED")
                return
            }
            subscribedKeys = want
            event("SUBSCRIPTION_UPDATE_REQUESTED", selected)
            return
        }
        if (connecting || socket != null) return
        val now = elapsedMs()
        if (now - lastAttemptElapsed < 30_000L) return
        lastAttemptElapsed = now
        val ownGeneration = ++generation
        val token = desiredToken
        connecting = true
        positionGate.resetConnection(ownGeneration)
        executor.execute {
            try {
                val url = transport.authorize(token)
                val uri = java.net.URI(url)
                require(uri.scheme == "wss" && uri.host?.endsWith(".upstox.com") == true)
                synchronized(this) {
                    if (closed || generation != ownGeneration) return@execute
                    socket = transport.connect(Request.Builder().url(url).build(), object: WebSocketListener() {
                        override fun onOpen(ws: WebSocket, response: Response) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (closed || generation != ownGeneration) { ws.cancel(); return }
                                val current = desired()
                                if (current.isEmpty() || !send(ws, "sub", current)) {
                                    disconnectLocked("SUBSCRIPTION_SEND_FAILED"); return
                                }
                                connecting = false; opened = true; subscribedKeys = current.toSet()
                                event("CONNECTED", current, ownGeneration)
                            }
                        }
                        override fun onMessage(ws: WebSocket, payload: ByteString) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (closed || generation != ownGeneration || !opened) return
                                receive(payload.toByteArray(), System.currentTimeMillis(), ownGeneration)
                            }
                        }
                        override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation == ownGeneration) { disconnectLocked("CONNECTION_FAILED"); flush() }
                            }
                        }
                        override fun onClosing(ws: WebSocket, code: Int, reason: String) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation == ownGeneration) { disconnectLocked("DISCONNECTED"); flush() }
                            }
                        }
                        override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                            synchronized(this@BnfWebSocketCapture) {
                                if (generation == ownGeneration) { disconnectLocked("DISCONNECTED"); flush() }
                            }
                        }
                    })
                }
            } catch (_: Exception) {
                synchronized(this) { if (generation == ownGeneration) { disconnectLocked("AUTH_OR_CONNECT_FAILED"); flush() } }
            }
        }
    }

    private fun disconnectLocked(reason: String) {
        summarizeCoalesced()
        event(reason, subscribedKeys.toList())
        generation++
        positionGate.resetConnection(generation)
        val old = socket
        socket = null; opened = false; connecting = false; subscribedKeys = emptySet()
        old?.cancel()
    }

    /** Called after the generation check. Never does a Python or broker confirmation call. */
    private fun receive(raw: ByteArray, received: Long, gen: Long) {
        val decoded = runCatching { require(raw.isNotEmpty()); MarketDataFeedV3.FeedResponse.parseFrom(raw) }.getOrNull()
        val feeds = decoded?.feedsMap
        val held = positionKeys.toSet()
        val research = researchKeys.toSet()
        val positionsPresent = feeds?.keys?.any { it in held } == true
        var hints = emptyList<BnfPositionStreamGate.Hint>()
        // Provider currentTs is a feed clock, NOT an independently attested exchange quote timestamp.
        // Native hints use provider+receipt freshness; canonical REST separately validates the execution clock.
        if (decoded != null && positionsPresent && decoded.type == MarketDataFeedV3.Type.live_feed) {
            val hash = CloudVault.hash(raw)
            val rows = feeds!!.entries.filter { it.key in held }.map { (key, feed) ->
                val market = if (feed.hasFullFeed() && feed.fullFeed.hasMarketFF()) feed.fullFeed.marketFF else null
                val book = market?.marketLevel?.bidAskQuoteList?.firstOrNull()
                // Missing book invalidates that leg's cached quote instead of silently leaving it executable.
                BnfPositionStreamGate.Quote(key, book?.bidP ?: Double.NaN, book?.askP ?: Double.NaN,
                    book?.bidQ ?: 0L, book?.askQ ?: 0L, decoded.currentTs, received, gen, hash)
            }
            hints = positionGate.acceptFrame(gen, received, rows)
        }
        // A new position-only frame is deliberately coalesced unless it is a trigger.
        // Never suppress the old research raw evidence (including mixed frames) or decode failures.
        val positionOnly = decoded != null && feeds != null && feeds.isNotEmpty() &&
            feeds.keys.all { it in held && it !in research }
        if (positionOnly && hints.isEmpty()) {
            if (coalescedPositionFrames == 0L) coalescedFirstMs = received
            coalescedLastMs = received; coalescedPositionFrames++
            return
        }
        if (started == 0L) started = received
        val row = BnfFeedDecoder.frame(raw, received, persistDecoded = false, parsed = decoded)
            .put("capture_generation", gen).put("frame_ordinal", ++frameOrdinal)
        if (hints.isNotEmpty()) {
            row.put("position_hints", JSONArray(hints.map { it.evidence() }))
        }
        frames.put(row); bytes += row.toString().length
        // Store the trigger in the bounded evidence buffer before signaling; disk flush
        // is not on the critical wake path. A process death can still lose this buffer.
        hints.forEach { runCatching { onHint(it) } }
        if (bytes >= 256 * 1024) flush()
        if (bytes >= 1024 * 1024) {
            disconnectLocked("STORAGE_FAILURE_CAPTURE_PAUSED")
        }
    }

    private fun event(state: String, keys: List<String>, gen: Long = generation) {
        if (started == 0L) started = System.currentTimeMillis()
        val row = JSONObject().put("receipt_ms", System.currentTimeMillis()).put("connection_state", state)
            .put("subscribed_keys", JSONArray(keys)).put("mode", "full")
            .put("capture_generation", gen).put("frame_ordinal", ++frameOrdinal)
        if (state == "CONNECTED" || state == "SUBSCRIPTION_UPDATE_REQUESTED")
            row.put("subscription_status", "REQUEST_SENT_NOT_PROVIDER_ACKNOWLEDGED")
        frames.put(row); bytes += row.toString().length
    }
    private fun summarizeCoalesced() {
        if (coalescedPositionFrames == 0L) return
        if (started == 0L) started = coalescedFirstMs
        val row = JSONObject().put("receipt_ms", coalescedLastMs)
            .put("connection_state", "POSITION_ONLY_FRAMES_COALESCED")
            .put("coalesced_count", coalescedPositionFrames).put("first_receipt_ms", coalescedFirstMs)
            .put("last_receipt_ms", coalescedLastMs).put("mode", "full")
            .put("subscribed_keys", JSONArray(subscribedKeys.toList()))
            .put("capture_generation", generation).put("frame_ordinal", ++frameOrdinal)
        frames.put(row); bytes += row.toString().length
        coalescedPositionFrames = 0; coalescedFirstMs = 0; coalescedLastMs = 0
    }
    private fun flush() {
        summarizeCoalesced()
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
            batchOrdinal = next
            frames = JSONArray(); bytes = 0; started = 0
        }
    }
    @Synchronized fun close() {
        if (closed) return
        closed = true; desiredToken = ""; researchKeys = emptyList(); positionKeys = emptyList()
        disconnectLocked("SERVICE_CLOSED")
        flush(); executor.shutdown()
    }
}
