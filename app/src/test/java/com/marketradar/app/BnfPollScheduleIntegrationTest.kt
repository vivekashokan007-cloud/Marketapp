package com.marketradar.app

import android.app.Application
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File
import java.nio.file.Files

/** Same clock, permit, atomic attempt ledger and forecast classifier as service.
 * Virtual delays and mock pricing receipts are not real broker or Android OS wakeup proof. */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28, 35], application = Application::class)
class BnfPollScheduleIntegrationTest {
    private val day = "2026-12-18"
    private val expiries = listOf("2026-12-29","2027-01-25","2027-02-23","2027-03-30","2027-06-29","2027-09-28")
    private fun window(slot: Int) = BnfPollSchedule.windowForKey("$day|$slot")
    private fun start(root: File, w: BnfPollSchedule.Window, now: Long) {
        assertTrue(BnfPollSchedule.permit(w, now, BnfSlotLedger.progress(root,w.key)!!, false).ready)
        assertTrue(BnfSlotLedger.record(root,w.key,"started",now))
    }
    private fun receipt(origin: Long, completion: Long, generated: Boolean): JSONObject {
        val by = JSONObject()
        if (generated) expiries.forEach { by.put(it, JSONObject().put("60m", 4).put("sessions_1", 4)) }
        return JSONObject().put("evidence_status","RECORDED").put("forecast_evidence",JSONObject()
            .put("origin_ms",origin).put("completed_ms",completion).put("projected",if (generated) 48 else 0)
            .put("by_expiry_horizon",by).put("status",if (generated) "GENERATED" else "REFUSED")
            .put("reason",if (generated) "" else "ENTRY_AFTER_DERIVATIVES_CLOSE"))
    }
    private fun finish(root: File, w: BnfPollSchedule.Window, origin: Long, completion: Long, generated: Boolean = true): JSONObject {
        val fields=BnfSlotLedger.forecastFields(w,receipt(origin,completion,generated),null,completion+1)
        assertTrue(BnfSlotLedger.record(root,w.key,"forecast",completion+1,fields))
        assertTrue(BnfSlotLedger.record(root,w.key,"finished",completion+2))
        return fields
    }

    @Test fun fullDayVirtualAlarmLoopWithSixExpiryReceiptsAndProcessRestarts() {
        val root=Files.createTempDirectory("bnf-full-grid").toFile()
        try {
            for (i in 1..79) {
                val w=window(i)
                val now=w.startMs+5_000
                assertEquals(w,BnfPollSchedule.window(now,true))
                start(root,w,now)
                // Competing alarm and loop callbacks don't consume another attempt.
                assertEquals("OVERLAP",BnfPollSchedule.permit(w,now+10,BnfSlotLedger.progress(root,w.key)!!,true).reason)
                if (i % 7 == 0 && i < 79) {
                    // Process death: no finish, persisted start survives, no in-memory busy.
                    assertEquals("COOLDOWN",BnfPollSchedule.permit(w,now+1_000,BnfSlotLedger.progress(root,w.key)!!,false).reason)
                    start(root,w,now+11_000)
                }
                val f=finish(root,w,now+25_000,now+35_000, i != 79)
                assertEquals(if(i==79) "CLOSE_SNAPSHOT" else "GENERATED", f.getString("status"))
                assertTrue(BnfSlotLedger.progress(root,w.key)!!.terminal)
                assertFalse(BnfPollSchedule.permit(w,now+40_000,BnfSlotLedger.progress(root,w.key)!!,false).ready)
            }
            assertFalse(BnfSlotLedger.finalizeSession(root,day,window(79).endMs-1))
            assertTrue(BnfSlotLedger.finalizeSession(root,day,window(79).endMs+1))
            assertTrue(BnfSlotLedger.finalizeSession(root,day,window(79).endMs+2))
            val summary=File(root,BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.name.endsWith(".json") }
                .map { JSONObject(it.readText()) }.filter { m ->
                    m.optString("url")=="marketradar://capture/slot-ledger" &&
                        java.util.zip.GZIPInputStream(File(root,BnfRawCapture.DIRECTORY+"/"+m.getString("body_file")).inputStream())
                            .use { JSONObject(String(it.readBytes(),Charsets.UTF_8)).optString("event")=="session_final_report" }
                }
            assertEquals(1,summary.size)
            val rows=BnfSlotLedger.report(root,day,79).getJSONArray("rows")
            assertEquals(79,rows.length())
            for(i in 0 until 79) {
                val row=rows.getJSONObject(i)
                assertEquals(if(i==78) "CLOSE_SNAPSHOT" else "GENERATED",row.getString("forecast_status"))
                assertEquals(if(i==78) 0 else 48,row.getJSONObject("forecast").getInt("projected"))
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun overrunCannotBackdateAndCurrentSlotRecoversWithBoundedRetries() {
        val root=Files.createTempDirectory("bnf-overrun").toFile()
        try {
            val first=window(1); val second=window(2)
            start(root,first,first.startMs+5_000)
            val busyAt=second.startMs+5_000
            assertEquals("OVERLAP",BnfPollSchedule.permit(second,busyAt,BnfSlotLedger.progress(root,second.key)!!,true).reason)
            assertTrue(BnfSlotLedger.record(root,second.key,"deferred",busyAt))
            val late=finish(root,first,first.startMs+30_000,second.startMs+30_000)
            assertEquals("GENERATED_LATE",late.getString("status"))
            start(root,second,second.startMs+31_000)
            val fake=receipt(first.startMs+30_000,second.startMs+32_000,true)
            val wrong=BnfSlotLedger.forecastFields(second,fake,null,second.startMs+33_000)
            assertEquals("ORIGIN_OUTSIDE_SLOT",wrong.getString("status"))
            assertFalse(wrong.getBoolean("terminal"))
            assertTrue(BnfSlotLedger.record(root,second.key,"forecast",second.startMs+33_000,wrong))
            assertTrue(BnfSlotLedger.record(root,second.key,"finished",second.startMs+34_000))
            start(root,second,second.startMs+45_000)
            // Capture timeout produces a named failure rather than successful WAIT.
            val failed=BnfSlotLedger.forecastFields(second,null,"CAPTURE_TIMEOUT",second.startMs+46_000)
            assertTrue(BnfSlotLedger.record(root,second.key,"forecast",second.startMs+46_000,failed))
            assertTrue(BnfSlotLedger.record(root,second.key,"finished",second.startMs+47_000))
            start(root,second,second.startMs+58_000)
            finish(root,second,second.startMs+69_000,second.startMs+90_000)
            assertTrue(BnfSlotLedger.progress(root,second.key)!!.terminal)
            val third=window(3)
            start(root,third,third.startMs+5_000)
            // Network/process outage lasts over two slots: no fabricated coverage.
            val sixth=window(6)
            assertNull(BnfPollSchedule.window(sixth.endMs+1,false))
            assertTrue(BnfPollSchedule.permit(sixth,sixth.startMs+102_000,BnfSlotLedger.progress(root,sixth.key)!!,false).ready)
            start(root,sixth,sixth.startMs+102_000)
            finish(root,sixth,sixth.startMs+120_000,sixth.startMs+140_000)
            val rows=BnfSlotLedger.report(root,day,6).getJSONArray("rows")
            assertEquals("NO_FORECAST_RECEIPT",rows.getJSONObject(2).getString("forecast_status"))
            assertEquals("NO_ATTEMPT_OBSERVED",rows.getJSONObject(3).getString("coverage_status"))
            assertEquals("NO_ATTEMPT_OBSERVED",rows.getJSONObject(4).getString("coverage_status"))
            assertEquals("GENERATED",rows.getJSONObject(5).getString("forecast_status"))
        } finally { root.deleteRecursively() }
    }

    @Test fun endOfDayReportIsRevisedWhenBlockedPollFinallyReturns() {
        val root=Files.createTempDirectory("bnf-close-revision").toFile()
        try {
            val w=window(78)
            start(root,w,w.startMs+5_000)
            val close=window(79).endMs
            assertTrue(BnfSlotLedger.finalizeSession(root,day,close+1))
            val first=File(root,BnfSlotLedger.DIRECTORY+"/$day.complete").readText()
            assertEquals("NO_FORECAST_RECEIPT",BnfSlotLedger.report(root,day,79).getJSONArray("rows").getJSONObject(77).getString("forecast_status"))
            finish(root,w,w.startMs+30_000,close+2_000)
            assertTrue(BnfSlotLedger.finalizeSession(root,day,close+2_100))
            val revised=File(root,BnfSlotLedger.DIRECTORY+"/$day.complete").readText()
            assertNotEquals(first,revised)
            assertTrue(BnfSlotLedger.finalizeSession(root,day,close+2_200))
            assertEquals(revised,File(root,BnfSlotLedger.DIRECTORY+"/$day.complete").readText())
            val report=BnfSlotLedger.report(root,day,79).getJSONArray("rows")
            assertEquals("GENERATED_LATE",report.getJSONObject(77).getString("forecast_status"))
        } finally { root.deleteRecursively() }
    }

    @Test fun nextDayReconciliationRetainsOriginalSessionAndActualCaptureClock() {
        val root=Files.createTempDirectory("bnf-next-day-index").toFile()
        try {
            val w=window(78); val close=window(79).endMs
            start(root,w,w.startMs+5_000)
            assertTrue(BnfSlotLedger.finalizeSession(root,day,close+1))
            val nextDay=close+24*60*60*1000L
            finish(root,w,w.startMs+30_000,nextDay)
            assertTrue(BnfSlotLedger.finalizeSession(root,day,nextDay+10))
            val dir=File(root,BnfRawCapture.DIRECTORY)
            val reports=dir.listFiles()!!.filter { it.name.endsWith(".json") }.map { file ->
                val meta=JSONObject(file.readText())
                val body=java.util.zip.GZIPInputStream(File(dir,meta.getString("body_file")).inputStream())
                    .use { JSONObject(String(it.readBytes(),Charsets.UTF_8)) }
                file to body
            }.filter { (_,body) -> body.optString("event")=="session_final_report" }
                .sortedBy { (_,body) -> body.getLong("observed_ms") }
            assertEquals(2,reports.size)
            assertEquals(reports[0].second.getString("ledger_sha256"),reports[1].second.getString("supersedes_ledger_sha256"))
            val rows=reports.map { (file,body) ->
                val uploaded=BnfSourceUploader.captureRow(file,file.name.removeSuffix(".json"),"owner-fixture")
                assertEquals(day,uploaded.getString("session_date"))
                assertEquals(java.time.Instant.ofEpochMilli(body.getLong("observed_ms")).toString(),uploaded.getString("response_received_at"))
                assertEquals("VERIFIED_LOCAL_REPORT_SHAPE",uploaded.getJSONObject("notes").getString("slot_report_identity"))
                uploaded
            }
            assertEquals(2,BnfRawUploadBatch.verified(rows,org.json.JSONArray(rows),true).size)
            val wrong=JSONObject(rows[1].toString()).put("session_date","2026-12-19")
            assertTrue(BnfRawUploadBatch.verified(listOf(rows[1]),org.json.JSONArray(listOf(wrong)),true).isEmpty())
            val damaged=JSONObject(reports[1].second.toString()).put("due_slots",78)
            val badId=BnfRawCapture.recordWithId(root,"marketradar://capture/slot-ledger",nextDay+10,nextDay+10,200,damaged.toString().toByteArray())!!
            val bad=BnfSourceUploader.captureRow(File(dir,"$badId.json"),badId,"owner-fixture")
            assertEquals("2026-12-19",bad.getString("session_date"))
            assertEquals("INVALID_REPORT_IDENTITY",bad.getJSONObject("notes").getString("slot_report_identity"))
        } finally { root.deleteRecursively() }
    }

    @Test fun noNewAttemptAfterDeadlineAttemptLimitOrUnverifiedCard() {
        val w=window(4)
        val p=BnfPollSchedule.Progress(3,w.startMs+20_000,w.startMs+30_000,false)
        assertEquals("ATTEMPT_LIMIT",BnfPollSchedule.permit(w,w.startMs+100_000,p,false).reason)
        assertEquals("OUTSIDE_SLOT",BnfPollSchedule.permit(w,w.endMs,p,false).reason)
        assertEquals("INSUFFICIENT_HEADROOM",BnfPollSchedule.permit(w,w.endMs-30_000,p.copy(attempts=1),false).reason)
        val empty=BnfSlotLedger.forecastFields(w,JSONObject().put("card",JSONObject().put("state","WAIT")),null,w.startMs+1000)
        assertEquals("NO_FORECAST_RECEIPT",empty.getString("status"))
        assertFalse(empty.getBoolean("terminal"))
    }
}
