package com.marketradar.app

import android.app.Application
import com.upstox.marketdatafeederv3udapi.rpc.proto.MarketDataFeedV3 as V3
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BnfPositionSocketIntegrationTest {
    @get:Rule val tmp = TemporaryFolder()

    private class Connection(private val req: Request, val listener: WebSocketListener) : WebSocket {
        val messages = mutableListOf<JSONObject>()
        override fun request() = req
        override fun queueSize() = 0L
        override fun send(bytes: ByteString): Boolean { messages.add(JSONObject(bytes.utf8())); return true }
        override fun send(text: String) = error("Upstox subscription must use a binary message")
        override fun close(code: Int, reason: String?) = true
        override fun cancel() {}
        fun open() {
            listener.onOpen(this, Response.Builder().request(req).protocol(Protocol.HTTP_1_1)
                .code(101).message("Switching Protocols").build())
        }
        fun keys(index: Int): List<String> {
            val keys = messages[index].getJSONObject("data").getJSONArray("instrumentKeys")
            return (0 until keys.length()).map { keys.getString(it) }
        }
    }
    private class Transport : BnfStreamTransport {
        val connections = LinkedBlockingQueue<Connection>()
        override fun authorize(token: String) = "wss://fixture.upstox.com/feed"
        override fun connect(request: Request, listener: WebSocketListener) =
            Connection(request, listener).also { connections.add(it) }
        fun next() = requireNotNull(connections.poll(10, TimeUnit.SECONDS))
    }
    private fun frame(key: String, type: V3.Type, ts: Long): ByteString {
        val market = V3.MarketFullFeed.newBuilder().setMarketLevel(V3.MarketLevel.newBuilder()
            .addBidAskQuote(V3.Quote.newBuilder().setBidP(115.0).setAskP(116.0).setBidQ(60).setAskQ(60)))
        return V3.FeedResponse.newBuilder().setType(type).setCurrentTs(ts).putFeeds(key,
            V3.Feed.newBuilder().setFullFeed(V3.FullFeed.newBuilder().setMarketFF(market)).build())
            .build().toByteArray().toByteString()
    }

    @Test fun heldContractSurvivesResearchRotationAndStaleSocketCannotWakeReconnectedMonitor() {
        val held = "NSE_FO|1"
        val gate = BnfPositionStreamGate()
        val plan = BnfPositionStreamGate.Plan("paper", 30, listOf(BnfPositionStreamGate.Leg(held, "LONG", 100.0)),
            20.0, -300.0, 300.0, 20.0, 0.1, 0.1)
        gate.updateTargets(BnfPositionStreamGate.Targets("owner", listOf(held), listOf(plan)))
        val transport = Transport()
        val hints = mutableListOf<BnfPositionStreamGate.Hint>()
        val capture = BnfWebSocketCapture(tmp.root, gate, transport) { hints.add(it) }
        try {
            capture.setPositionKeys("fixture-token", listOf(held))
            val first = transport.next()
            first.open()
            assertEquals("sub", first.messages.single().getString("method"))
            assertEquals("full", first.messages.single().getJSONObject("data").getString("mode"))
            assertEquals(listOf(held), first.keys(0))
            capture.ensure("fixture-token", listOf("NSE_FO|2"))
            capture.ensure("fixture-token", listOf("NSE_FO|3"))
            assertEquals(listOf("NSE_FO|2"), first.keys(1))
            assertEquals(listOf("NSE_FO|3"), first.keys(2))
            assertEquals("unsub", first.messages[3].getString("method"))
            assertEquals(listOf("NSE_FO|2"), first.keys(3))
            val now = System.currentTimeMillis()
            first.listener.onMessage(first, frame(held, V3.Type.initial_feed, now))
            first.listener.onMessage(first, frame(held, V3.Type.live_feed, now-60_000))
            first.listener.onMessage(first, frame("NSE_FO|3", V3.Type.live_feed, now))
            assertTrue(hints.isEmpty())
            capture.setMarketActive(false)
            capture.setPositionKeys("second-fixture-token", listOf(held))
            assertTrue(transport.connections.isEmpty())
            capture.setMarketActive(true)
            val second = transport.next()
            second.open()
            assertEquals(listOf(held, "NSE_FO|3"), second.keys(0))
            val current = frame(held, V3.Type.live_feed, System.currentTimeMillis())
            first.listener.onMessage(first, current)
            assertTrue(hints.isEmpty())
            second.listener.onMessage(second, current)
            val hint = hints.single()
            assertEquals("TARGET_HINT", hint.reason)
            assertEquals(held, hint.book.single().key)
            assertEquals(CloudVault.hash(current.toByteArray()), hint.book.single().rawSha)
        } finally { capture.close() }
    }
}
