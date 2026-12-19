package com.marketradar.app

import android.app.Application
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.nio.file.Files
import java.io.File
import java.util.zip.GZIPInputStream

// Isolate filesystem/preferences from production Application startup workers.
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28, 35], application = Application::class)
class BnfSlotLedgerTest {
    @Test fun missedAndInterruptedSlotsAreNotReconstructedAsSuccess() {
        val root = Files.createTempDirectory("slots").toFile()
        try {
            val day = "2026-12-18"
            assertTrue(BnfSlotLedger.record(root, "$day|1", "started", 1000L))
            assertTrue(BnfSlotLedger.record(root, "$day|2", "deferred", 2000L))
            assertTrue(BnfSlotLedger.record(root, "$day|2", "started", 2400L))
            assertTrue(BnfSlotLedger.record(root, "$day|2", "capture", 2500L, JSONObject().put("status","READY")))
            assertTrue(BnfSlotLedger.record(root, "$day|2", "decision", 2600L, JSONObject().put("state","WAIT")))
            assertTrue(BnfSlotLedger.record(root, "$day|4", "deferred", 4000L))
            assertTrue(BnfSlotLedger.record(root, "$day|2", "finished", 2700L, JSONObject().put("outcome","COMPLETE")))
            assertTrue(BnfSlotLedger.record(root, "$day|4", "deferred", 4100L))
            val captures = File(root,BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.name.endsWith(".json") }
            assertEquals(5,captures.size)
            val bodies = captures.map { f ->
                val m=JSONObject(f.readText())
                assertEquals("marketradar://capture/slot-ledger",m.getString("url"))
                val raw=GZIPInputStream(File(f.parentFile,m.getString("body_file")).inputStream()).use { it.readBytes() }
                assertEquals(m.getString("body_sha256"),CloudVault.hash(raw))
                JSONObject(String(raw,Charsets.UTF_8))
            }
            val finished=bodies.single { it.getString("event")=="finished" }
            assertEquals(2700L,finished.getLong("observed_ms"))
            assertEquals("READY",finished.getJSONObject("row").getJSONObject("capture").getString("status"))
            assertEquals("WAIT",finished.getJSONObject("row").getJSONObject("decision").getString("state"))
            assertFalse(bodies.any { it.getJSONObject("row").getInt("ordinal")==3 })
            val report = BnfSlotLedger.report(root, day, 4)
            assertEquals(79, report.getInt("expected_slots"))
            val rows = report.getJSONArray("rows")
            assertEquals("STARTED_UNCONFIRMED", rows.getJSONObject(0).getString("coverage_status"))
            assertEquals("WAIT", rows.getJSONObject(1).getString("coverage_status"))
            assertEquals(2400L, rows.getJSONObject(1).getJSONObject("started").getLong("first_ms"))
            assertEquals("NO_ATTEMPT_OBSERVED", rows.getJSONObject(2).getString("coverage_status"))
            assertEquals("DEFERRED_NO_START", rows.getJSONObject(3).getString("coverage_status"))
            assertEquals("NOT_YET_DUE", rows.getJSONObject(4).getString("coverage_status"))
        } finally { root.deleteRecursively() }
    }
    @Test fun damagedReservationRemainsIntactWhileCaptureResumesWithAdmissionHeld() {
        for (bytes in listOf("not JSON".toByteArray(),ByteArray(33*1024) { 'x'.code.toByte() })) {
            val root=Files.createTempDirectory("slots-recovery").toFile()
            try {
                val slot="2026-12-18|1"
                val original=File(File(root,BnfSlotReservation.DIRECTORY).apply { mkdirs() },"2026-12-18.json")
                original.writeBytes(bytes)
                val w=BnfPollSchedule.windowForKey(slot)
                assertNull(BnfSlotLedger.progress(root,slot))
                assertFalse(BnfSlotReservation.recoverForCapture(root,slot,w.startMs-1))
                assertTrue(BnfSlotReservation.recoverForCapture(root,slot,w.startMs+1))
                assertTrue(BnfSlotReservation.admissionHeld(root,slot))
                assertTrue(BnfSlotLedger.record(root,slot,"started",w.startMs+2))
                assertEquals(1,BnfSlotLedger.progress(root,slot)!!.attempts)
                assertTrue(BnfSlotReservation.recoverForCapture(root,slot,w.startMs+3))
                assertEquals(1,BnfSlotLedger.progress(root,slot)!!.attempts)
                assertArrayEquals(bytes,original.readBytes())
                val report=BnfSlotLedger.report(root,"2026-12-18",2)
                assertTrue(report.getBoolean("evidence_degraded"))
                assertEquals("EVIDENCE_DEGRADED",report.getJSONArray("rows").getJSONObject(1).getString("coverage_status"))
                val close=BnfPollSchedule.windowForKey("2026-12-18|79").endMs
                assertTrue(BnfSlotLedger.finalizeSession(root,"2026-12-18",close))
                val finals=File(root,BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.name.endsWith(".json") }.map {
                    val m=JSONObject(it.readText())
                    JSONObject(GZIPInputStream(File(it.parentFile,m.getString("body_file")).inputStream()).use { b -> b.readBytes().toString(Charsets.UTF_8) })
                }.filter { it.optString("event")=="session_final_report" }
                assertEquals(1,finals.size)
                assertEquals("RECOVERY_EXACT_TEXT_V2",finals.single().getString("ledger_hash_scheme"))
                assertTrue(finals.single().getBoolean("evidence_degraded"))
                assertTrue(BnfSlotLedger.finalizeSession(root,"2026-12-18",close+1))
                // A damaged recovery generation never opens another generation.
                File(original.parentFile,"2026-12-18.recovered.json").writeText("damaged")
                assertFalse(BnfSlotReservation.recoverForCapture(root,slot,w.startMs+4))
                assertTrue(BnfSlotReservation.admissionHeld(root,slot))
                assertFalse(BnfSlotLedger.finalizeSession(root,"2026-12-18",close+2))
                val faults=File(root,BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.name.endsWith(".json") }.map {
                    val m=JSONObject(it.readText())
                    JSONObject(GZIPInputStream(File(it.parentFile,m.getString("body_file")).inputStream()).use { b -> b.readBytes().toString(Charsets.UTF_8) })
                }.filter { it.optString("reason")=="RECOVERY_JOURNAL_UNREADABLE" }
                assertEquals(1,faults.size)
                assertEquals("EVIDENCE_DEGRADED",faults.single().getString("evidence_status"))
            } finally { root.deleteRecursively() }
        }
    }
}
