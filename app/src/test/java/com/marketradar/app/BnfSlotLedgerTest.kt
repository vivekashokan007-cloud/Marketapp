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
}
