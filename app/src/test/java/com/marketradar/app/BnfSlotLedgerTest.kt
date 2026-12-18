package com.marketradar.app

import android.app.Application
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.nio.file.Files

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
