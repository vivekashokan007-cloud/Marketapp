package com.marketradar.app

import com.marketradar.app.util.LogBuffer
import com.marketradar.app.util.LogcatCaptureService
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.time.Instant
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

class Dec22ReviewFixesTest {
    @get:Rule val tmp = TemporaryFolder()

    private val ist = ZoneId.of("Asia/Kolkata")
    private fun istMs(year: Int, month: Int, day: Int, hour: Int, min: Int, sec: Int = 0): Long =
        ZonedDateTime.of(year, month, day, hour, min, sec, 0, ist).toInstant().toEpochMilli()

    @Before fun setUp() {
        LogBuffer.clear()
        LogcatCaptureService.resetForTest()
    }

    @After fun tearDown() {
        LogBuffer.clear()
        LogcatCaptureService.resetForTest()
    }

    @Test fun overnightPollGapDoesNotFireAtOpeningOrDuringPoll1Grace() {
        val prevDayClose = istMs(2026, 12, 21, 15, 45, 43)
        val openInFlight = istMs(2026, 12, 22, 9, 15, 43)
        assertNull(MarketWatchService.computeSessionPollGapMs(openInFlight, prevDayClose))

        val endOfGrace = istMs(2026, 12, 22, 9, 26, 59)
        assertNull(MarketWatchService.computeSessionPollGapMs(endOfGrace, prevDayClose))

        val overdueOpen = istMs(2026, 12, 22, 9, 28, 0)
        assertEquals(13 * 60_000L, MarketWatchService.computeSessionPollGapMs(overdueOpen, prevDayClose))

        // Before session open (midnight IST)
        val midnight = istMs(2026, 12, 22, 2, 0, 0)
        assertNull(MarketWatchService.computeSessionPollGapMs(midnight, prevDayClose))

        // Zero baseline
        assertNull(MarketWatchService.computeSessionPollGapMs(openInFlight, 0L))
    }

    @Test fun intraSessionPollGapWarnsOnGenuineOutage() {
        val lastOk = istMs(2026, 12, 22, 9, 30, 0)
        val normalNext = istMs(2026, 12, 22, 9, 35, 0)
        val gap13m = istMs(2026, 12, 22, 9, 43, 0)
        assertEquals(5 * 60_000L, MarketWatchService.computeSessionPollGapMs(normalNext, lastOk))
        assertEquals(13 * 60_000L, MarketWatchService.computeSessionPollGapMs(gap13m, lastOk))
    }

    @Test fun logcatCapturePreservesEventTimestampAndKeepsGenuineRepeatWithin6s() {
        val zone = ZoneId.systemDefault()
        val fmt = DateTimeFormatter.ofPattern("MM-dd HH:mm:ss.SSS")
        val now = System.currentTimeMillis()
        val e1 = now - 10_000L
        val e2 = e1 + 5_425L
        val line1 = "${Instant.ofEpochMilli(e1).atZone(zone).format(fmt)} D/MainActivity( 1234): BROADCAST_RECEIVED: POLL_TICK"
        val line2 = "${Instant.ofEpochMilli(e2).atZone(zone).format(fmt)} D/MainActivity( 1234): BROADCAST_RECEIVED: POLL_TICK"
        LogcatCaptureService.ingest(listOf(line1, line2), now)
        val rows = LogBuffer.snapshot("ALL").filter { it.message == "BROADCAST_RECEIVED: POLL_TICK" }
        assertEquals("both genuine ticks preserved", 2, rows.size)
        val stamps = rows.map { it.timestampMs }.sorted()
        assertEquals(e1, stamps[0])
        assertEquals(e2, stamps[1])

        // Replaying line1 must still be deduplicated
        LogcatCaptureService.ingest(listOf(line1), now + 2_000L)
        val afterReplay = LogBuffer.snapshot("ALL").filter { it.message == "BROADCAST_RECEIVED: POLL_TICK" }
        assertEquals(2, afterReplay.size)
    }

    private class RecordingNotifier : BnfDecisionCoordinator.Notifier {
        val sent = mutableListOf<String>()
        val replaced = mutableListOf<String>()
        val cancelled = mutableListOf<Pair<String, Int>>()
        private val marked = mutableSetOf<String>()
        override fun alreadySent(key: String) = key in marked
        override fun send(key: String, title: String, body: String, type: String): Boolean {
            marked.add(key); sent.add("$key|$type|$title|$body"); return true
        }
        override fun sendOrReplace(tag: String, id: Int, key: String, title: String, body: String, type: String): Boolean {
            marked.add(key); replaced.add("$tag:$id|$key|$type|$title|$body"); return true
        }
        override fun cancel(tag: String, id: Int): Boolean {
            cancelled.add(tag to id); return true
        }
    }

    @Test fun autoAdmitRefusalDoesNotFlashRecommendationAndLogsDiagnostics() {
        val dir = tmp.newFolder("coord_refuse")
        val notifier = RecordingNotifier()
        val logs = mutableListOf<String>()
        val did = "bnfd1_0e5c82fcbe403ccf5a73f400"
        val py = BnfDecisionCoordinator.PyBridge { _, fn, _ ->
            when (fn) {
                "bind_json" -> JSONObject().put("status", "BOUND").toString()
                "cycle_live_json" -> JSONObject()
                    .put("decision_id", did)
                    .put("events", JSONArray().put("decision:$did"))
                    .put("card", JSONObject()
                        .put("state", "ENTER")
                        .put("legs", JSONArray().put("LONG 2026-12-29 62300 CE @ 744.35"))
                        .put("legs_signature", "bnfls1_1234567890abcdef"))
                    .put("counts", JSONObject()
                        .put("elapsed_ms", 10650)
                        .put("wait_diagnostics", JSONObject()
                            .put("status", "COMPLETE")
                            .put("expected_candidates", 640)
                            .put("accounted_candidates", 640)
                            .put("eligible_candidates", 0)
                            .put("economic_partitions", JSONObject().put("EXPECTED_RETURN_NONPOSITIVE", 400))
                            .put("source_session_count_histogram", JSONObject().put("10", 640))))
                    .put("admission_refresh", JSONObject()
                        .put("owner", "owner_1")
                        .put("auto_decision_id", did)
                        .put("pending_ids", JSONArray()))
                    .toString()
                "auto_admit_register_live_json" -> JSONObject()
                    .put("request", JSONObject().put("status", "PENDING"))
                    .toString()
                "decision_keys_json" -> JSONArray().put("NSE_FO|1").toString()
                "margin_target_for_decision_json" -> "null"
                "admit_process_live_json" -> {
                    File(dir, "bnf_paper_card_v1.json").writeText(JSONObject().put("state", "ENTRY_REFUSED").toString())
                    JSONObject()
                        .put("request", JSONObject()
                            .put("status", "REFUSED")
                            .put("reason", "ADMISSION_ECONOMICS_REFUSED:LCB_NOT_POSITIVE")
                            .put("detail", JSONObject()
                                .put("recalculated_lcb_rupees", -42.5)
                                .put("extra_entry_cost_rupees", 150.0)
                                .put("fresh_entry_fee_rupees", 26.5)))
                        .put("events", JSONArray().put("admit_request:$did:REFUSED"))
                        .toString()
                }
                "pending_json" -> """{"rows":[],"corrupt":[]}"""
                "position_monitor_targets_json" -> JSONObject().put("owner", "owner_1").toString()
                else -> "{}"
            }
        }
        val coord = BnfDecisionCoordinator(
            filesDir = dir.absolutePath,
            py = py,
            clock = { 1000L },
            settings = { """{"auto_admit_paper_entries":true}""" },
            notifier = notifier,
            sender = { true },
            log = { logs.add(it) },
            targetedQuotes = { listOf("cap_fresh_1") },
            owner = object : BnfDecisionCoordinator.OwnerSource {
                override fun ownerId() = "owner_1"
                override fun onSwitched(from: String?, to: String) {}
            }
        )
        coord.onPreparedPoll(
            BnfDecisionCapture(BnfDecisionCaptureStatus.READY, 1000L, listOf("cap_0")),
            BnfPollSchedule.Window("2026-12-22|9", 0L, 60_000L, false)
        )

        assertTrue("must not flash new recommendation before auto-admit refusal",
            notifier.replaced.none { it.contains("BNF Paper: new recommendation") })
        assertEquals(1, notifier.replaced.size)
        val refusal = notifier.replaced[0]
        assertTrue(refusal, refusal.startsWith("bnf_rec:3901|admit_request:$did:REFUSED|warning|BNF Paper: recommendation refused|"))
        assertTrue(refusal, refusal.contains("bnfd1_0e5c82fc"))
        assertTrue(refusal, refusal.contains("ADMISSION_ECONOMICS_REFUSED:LCB_NOT_POSITIVE"))

        val admitLog = logs.firstOrNull { it.startsWith("BNF_ADMIT_PROCESSED") }
        assertNotNull("missing BNF_ADMIT_PROCESSED", admitLog)
        val admitLine = admitLog!!
        assertTrue(admitLine, admitLine.contains("reason=ADMISSION_ECONOMICS_REFUSED:LCB_NOT_POSITIVE"))
        assertTrue(admitLine, admitLine.contains("recalculated_lcb_rupees=-42.5"))
        assertTrue(admitLine, Regex("""extra_entry_cost_rupees=150(\.0)?(\s|$)""").containsMatchIn(admitLine))
        assertTrue(admitLine, admitLine.contains("fresh_entry_fee_rupees=26.5"))
        assertTrue(admitLine, admitLine.contains("capture_ids=[cap_fresh_1]"))

        val wdLog = logs.firstOrNull { it.startsWith("BNF_WAIT_DIAGNOSTICS") }
        assertNotNull("missing BNF_WAIT_DIAGNOSTICS", wdLog)
        val wdLine = wdLog!!
        assertTrue(wdLine, wdLine.contains("status=COMPLETE"))
        assertTrue(wdLine, wdLine.contains("EXPECTED_RETURN_NONPOSITIVE"))
    }

    @Test fun manualRecommendationReplacedCancelledOnWaitAndCancelledOnAdmission() {
        val dir = tmp.newFolder("coord_manual")
        val notifier = RecordingNotifier()
        var nextResp = ""
        val py = BnfDecisionCoordinator.PyBridge { _, fn, _ ->
            when (fn) {
                "cycle_live_json" -> nextResp
                "pending_json" -> """{"rows":[],"corrupt":[]}"""
                else -> "{}"
            }
        }
        val coord = BnfDecisionCoordinator(
            filesDir = dir.absolutePath, py = py, clock = { 1000L },
            settings = { """{"auto_admit_paper_entries":false}""" },
            notifier = notifier, sender = { true }
        )
        val rc = BnfDecisionCapture(BnfDecisionCaptureStatus.READY, 1000L, listOf("c1"))
        val w = BnfPollSchedule.Window("2026-12-22|9", 0L, 60_000L, false)

        nextResp = JSONObject().put("decision_id", "bnfd1_aaa").put("events", JSONArray().put("decision:bnfd1_aaa"))
            .put("card", JSONObject().put("state", "ENTER").put("legs", JSONArray().put("LONG CE"))).toString()
        coord.onPreparedPoll(rc, w)
        assertTrue(notifier.replaced.last().contains("Pending confirmation"))
        assertTrue(notifier.replaced.last().startsWith("bnf_rec:3901|decision:bnfd1_aaa|entry|BNF Paper: new recommendation|"))

        // Newer decision replaces slot
        nextResp = JSONObject().put("decision_id", "bnfd1_bbb").put("events", JSONArray().put("decision:bnfd1_bbb"))
            .put("card", JSONObject().put("state", "ENTER").put("legs", JSONArray().put("LONG PE"))).toString()
        coord.onPreparedPoll(rc, w)
        assertTrue(notifier.replaced.last().startsWith("bnf_rec:3901|decision:bnfd1_bbb|entry|BNF Paper: new recommendation|"))

        // WAIT cancels stale pending recommendation
        nextResp = JSONObject().put("decision_id", "bnfd1_wait").put("events", JSONArray())
            .put("card", JSONObject().put("state", "WAIT")).toString()
        coord.onPreparedPoll(rc, w)
        assertEquals(listOf("bnf_rec" to 3901), notifier.cancelled)

        // ADMISSION cancels active recommendation and posts position opened notice
        nextResp = JSONObject().put("decision_id", "bnfd1_ccc").put("events", JSONArray().put("decision:bnfd1_ccc"))
            .put("card", JSONObject().put("state", "ENTER").put("legs", JSONArray().put("LONG CE"))).toString()
        coord.onPreparedPoll(rc, w)
        nextResp = JSONObject().put("decision_id", "bnfd1_ccc").put("events", JSONArray().put("admission:bnfd1_ccc"))
            .put("card", JSONObject().put("state", "HOLD")).toString()
        coord.onPreparedPoll(rc, w)
        assertEquals(2, notifier.cancelled.size)
        assertEquals(1, notifier.sent.size)
        assertTrue(notifier.sent[0].contains("BNF Paper position opened"))
    }

    @Test fun terminalExpiredAndRejectedEventsReplaceRecSlot() {
        val dir = tmp.newFolder("coord_terminal")
        val notifier = RecordingNotifier()
        var nextResp = ""
        val py = BnfDecisionCoordinator.PyBridge { _, fn, _ ->
            when (fn) {
                "cycle_live_json" -> nextResp
                "pending_json" -> """{"rows":[],"corrupt":[]}"""
                else -> "{}"
            }
        }
        val coord = BnfDecisionCoordinator(
            filesDir = dir.absolutePath, py = py, clock = { 1000L },
            settings = { """{"auto_admit_paper_entries":false}""" },
            notifier = notifier, sender = { true }
        )
        val rc = BnfDecisionCapture(BnfDecisionCaptureStatus.READY, 1000L, listOf("c1"))
        val w = BnfPollSchedule.Window("2026-12-22|9", 0L, 60_000L, false)

        nextResp = JSONObject().put("decision_id", "bnfd1_exp")
            .put("events", JSONArray().put("admit_request:bnfd1_exp:EXPIRED_STALE"))
            .put("card", JSONObject().put("state", "WAIT")).toString()
        coord.onPreparedPoll(rc, w)
        assertTrue(notifier.replaced.last().contains("BNF Paper: recommendation expired"))

        nextResp = JSONObject().put("decision_id", "bnfd1_rej")
            .put("events", JSONArray().put("admit_request:bnfd1_rej:CANCELLED"))
            .put("card", JSONObject().put("state", "WAIT")).toString()
        coord.onPreparedPoll(rc, w)
        assertTrue(notifier.replaced.last().contains("BNF Paper: recommendation not executed"))
    }

    @Test fun generatedCandidateRowsEmitsSkipReasonFromByStageInsteadOfNull() {
        val factPack = JSONObject()
            .put("candidates", JSONArray())
            .put("generation_skip_reason", JSONObject.NULL)
            .put("poll_timestamp", "09:30")
        val snap = JSONObject().put("context_json", JSONObject()
            .put("snapshot_rejected_candidate_stats", JSONObject()
                .put("total", 511)
                .put("by_stage", JSONObject().put("ev_below_floor", 511))))
        val logged = mutableListOf<String>()
        val prev = GeneratedCandidateRows.logger
        try {
            GeneratedCandidateRows.logger = { _, msg -> logged.add(msg) }
            GeneratedCandidateRows.build(factPack, snap)
        } finally {
            GeneratedCandidateRows.logger = prev
        }
        assertEquals(1, logged.size)
        assertTrue(logged[0], logged[0].contains("skip_reason=ev_below_floor:511"))
        assertFalse(logged[0], logged[0].contains("skip=null"))
    }

    @Test fun timingTelemetryAndNotificationWiringContractsPresent() {
        val ma = File("src/main/java/com/marketradar/app/MainActivity.kt").readText()
        assertTrue(ma.contains("""LogBuffer.add('I', "MainActivity", "BROADCAST_RECEIVED:"""))
        assertTrue(ma.contains("""LogBuffer.add('I', "MainActivity", "EVALUATE_JS_CALLED:"""))
        assertTrue(ma.contains("BOOT_CARD_SYNC: phase=page_finished"))
        assertTrue(ma.contains("BOOT_CARD_SYNC: phase=resume_sync"))
        assertTrue(ma.contains("BnfDecisionDelivery.EXTRA_SIGNAL_SENT_MONO_MS"))

        val mws = File("src/main/java/com/marketradar/app/MarketWatchService.kt").readText()
        assertTrue(mws.contains("BnfDecisionDelivery.KIND_BNF_EARLY"))
        assertTrue(mws.contains("BnfDecisionDelivery.KIND_LEGACY_COMPLETE"))
        assertTrue(mws.contains("LogBuffer.add('I', TAG, \"BROADCAST_SENT:"))

        val nh = File("src/main/java/com/marketradar/app/NotificationHelper.kt").readText()
        assertTrue(nh.contains("const val BNF_REC_TAG = \"bnf_rec\""))
        assertTrue(nh.contains("const val BNF_REC_ID = 3901"))
        assertTrue(nh.contains("fun sendOrReplace("))
        assertTrue(nh.contains("fun cancel("))

        val wiring = File("src/main/java/com/marketradar/app/BnfPaperAndroidWiring.kt").readText()
        assertTrue(wiring.contains("BNF_NOTIFICATION_DELIVERY:"))
        assertTrue(wiring.contains("BNF_TARGETED_QUOTE_FETCH"))
    }
}
