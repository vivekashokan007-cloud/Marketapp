package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

/** To be compiled and executed on review CI. Live API calls replaced by exact receipt seams. */
class BnfPostScanAdmissionTest {
    private val notifier = object : BnfDecisionCoordinator.Notifier {
        override fun alreadySent(key: String) = false
        override fun send(key: String, title: String, body: String, type: String) = true
    }

    @Test fun autoAdmissionUsesOnlyExactReceiptAcquiredAfterPricing() {
        var now = 1000L
        val calls = mutableListOf<String>()
        val did = "bnfd1_" + "a".repeat(24)
        val c = BnfDecisionCoordinator("/unused", BnfDecisionCoordinator.PyBridge { _, fn, args ->
            calls.add(fn)
            when (fn) {
                "cycle_live_json" -> {
                    // Model scan consumed 2 seconds; pre-scan quote must not fill.
                    now = 3000L
                    """{"decision_id":"$did","events":[],"card":{"action":"ENTER","state":"ENTER","legs_signature":"sig"},"admission_refresh":{"owner":"owner-a","pending_ids":[],"auto_decision_id":"$did"}}"""
                }
                "auto_admit_register_live_json" -> {
                    assertEquals(did,args[2]); assertEquals("\"owner-a\"",args[4]); assertEquals(3000L,args[5])
                    """{"request":{"status":"PENDING"}}"""
                }
                "decision_keys_json" -> """["NSE_FO|1"]"""
                "margin_target_for_decision_json" -> "null"
                "admit_process_live_json" -> {
                    assertEquals(did,args[2]);assertEquals(4000L,args[3])
                    assertEquals("""["post-scan-receipt"]""",args[4]);assertEquals("\"owner-a\"",args[5])
                    """{"request":{"status":"ADMITTED"},"events":[]}"""
                }
                "pending_json" -> """{"rows":[],"corrupt":[]}"""
                else -> error("Unexpected bridge: $fn")
            }
        }, { now }, { """{"auto_admit_paper_entries":true}""" }, notifier, { true },
            targetedQuotes = BnfDecisionCoordinator.TargetedQuoteRefresher { keys ->
                assertEquals(listOf("NSE_FO|1"),keys)
                calls.add("post_scan_exact_quotes");now=4000L
                listOf("post-scan-receipt")
            })
        assertTrue(c.onPreparedPoll(BnfDecisionCapture(BnfDecisionCaptureStatus.READY,1000L,
            listOf("pre-scan-receipt"))).ok)
        assertTrue(calls.indexOf("post_scan_exact_quotes") > calls.indexOf("cycle_live_json"))
        assertTrue(calls.indexOf("admit_process_live_json") > calls.indexOf("post_scan_exact_quotes"))
        assertFalse(calls.contains("admit_process_json"))
    }
}
