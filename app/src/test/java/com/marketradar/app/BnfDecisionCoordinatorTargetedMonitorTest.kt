package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/** JVM seams for real Android ordering. Run in Android CI before APK approval. */
class BnfDecisionCoordinatorTargetedMonitorTest {
    private val notifier = object : BnfDecisionCoordinator.Notifier {
        override fun alreadySent(key: String) = false
        override fun send(key: String, title: String, body: String, type: String) = true
    }

    @Test fun emptyPositionMenuDoesNotFetchBrokerQuotes() {
        var calls = 0
        val c = BnfDecisionCoordinator("/unused",
            BnfDecisionCoordinator.PyBridge { _, fn, _ ->
                assertEquals("position_monitor_targets_json", fn)
                """{"held":0,"keys":[],"owner":null}"""
            }, { 1000L }, { "{}" }, notifier, { true },
            targetedQuotes = BnfDecisionCoordinator.TargetedQuoteRefresher { calls++; emptyList() })
        assertEquals("NO_POSITION", c.onPositionMonitor())
        assertEquals(0, calls)
    }

    @Test fun exactReceiptAndActualPostRequestClockReachMonitor() {
        var wall = 1000L
        val order = mutableListOf<String>()
        val c = BnfDecisionCoordinator("/unused",
            BnfDecisionCoordinator.PyBridge { _, fn, args ->
                order.add(fn)
                when (fn) {
                    "position_monitor_targets_json" -> """{"held":1,"keys":["NSE_FO|1"],"owner":"owner-a"}"""
                    "position_monitor_live_json" -> {
                        assertEquals(1600L, args[2])
                        assertEquals("""["raw-capture-1"]""", args[3])
                        assertEquals("\"owner-a\"", args[4])
                        """{"status":"MONITORED","events":[]}"""
                    }
                    else -> error("Unexpected slow/full-cycle bridge: $fn")
                }
            }, { wall }, { "{}" }, notifier, { true },
            targetedQuotes = BnfDecisionCoordinator.TargetedQuoteRefresher { keys ->
                assertEquals(listOf("NSE_FO|1"), keys)
                order.add("exact_quote")
                wall = 1600L
                listOf("raw-capture-1")
            })
        assertEquals("MONITORED", c.onPositionMonitor())
        assertEquals(listOf("position_monitor_targets_json","exact_quote","position_monitor_live_json"), order)
    }

    @Test fun staleHintCannotActButPeriodicFallbackStillRefreshes() {
        var refreshes = 0
        var liveMonitors = 0
        val c = BnfDecisionCoordinator("/unused",
            BnfDecisionCoordinator.PyBridge { _, fn, args ->
                when(fn) {
                    "position_monitor_targets_json" -> """{"held":1,"keys":["NSE_FO|1"],"owner":"owner-b","plan_ids":["plan-b"]}"""
                    "position_monitor_live_json" -> {
                        liveMonitors++
                        assertEquals("""["fresh-id"]""",args[3])
                        """{"status":"MONITORED","events":[]}"""
                    }
                    else -> error("Unexpected bridge: $fn")
                }
            }, { 1000L }, { "{}" }, notifier, { true },
            targetedQuotes = BnfDecisionCoordinator.TargetedQuoteRefresher {
                refreshes++; listOf("fresh-id")
            })
        val hint = BnfPositionStreamGate.Hint("hint", "owner-a", "plan-a",
            "STOP_HINT", -500.0, 900L, 1L, emptyList())
        assertEquals("STALE_STREAM_HINT", c.onPositionMonitor(hint))
        assertEquals(0, refreshes)
        assertEquals("MONITORED", c.onPositionMonitor(hint, periodic = true))
        assertEquals(1, refreshes)
        assertEquals(1, liveMonitors)
        val current = hint.copy(owner="owner-b", planId="plan-b")
        assertEquals("MONITORED", c.onPositionMonitor(current))
        assertEquals(2, refreshes)
        assertEquals(2, liveMonitors)
    }
}
