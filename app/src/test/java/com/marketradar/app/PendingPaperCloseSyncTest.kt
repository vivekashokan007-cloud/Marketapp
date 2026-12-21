package com.marketradar.app

import android.app.Application
import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class PendingPaperCloseSyncTest {
    @Test fun replaysOriginalDecimalEvidenceAndRetainsItUntilRemoteReconciliation() {
        val prefs = RuntimeEnvironment.getApplication().getSharedPreferences("close_replay", Context.MODE_PRIVATE)
        val patch = JSONObject().put("status", "CLOSED").put("trough_pnl", -469.4999999999976)
            .put("exit_date", "2026-12-03T08:14:21Z").put("close_trace_json", JSONObject().put("source", "manual_close"))
        val row = JSONObject().put("id", 326).put("paper", true).put("pending_supabase_patch", patch)
        val original = JSONArray().put(row).toString()
        prefs.edit().clear().putString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, original).commit()
        var attempts = 0
        repeat(2) {
            PendingPaperCloseSync.drain(prefs) { sent, filter ->
                assertEquals(patch.toString(), sent.toString())
                assertEquals("id=eq.326&status=eq.OPEN&paper=eq.true", filter)
                attempts++
                it != 0
            }
            assertEquals(original, prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, null))
        }
        assertEquals(2, attempts)
        prefs.edit().clear().commit()
    }

    @Test fun localOnlyAndRealRowsDoNotStarveAnEligiblePaperClose() {
        val prefs = RuntimeEnvironment.getApplication().getSharedPreferences("close_replay_skip", Context.MODE_PRIVATE)
        val rows = JSONArray()
        repeat(8) { rows.put(JSONObject().put("id", it + 1).put("paper", true)) }
        val patch = JSONObject().put("status", "CLOSED").put("close_trace_json", JSONObject())
        rows.put(JSONObject().put("id", 100).put("paper", false).put("pending_supabase_patch", patch))
        rows.put(JSONObject().put("id", 101).put("paper", true).put("pending_supabase_patch", patch))
        prefs.edit().clear().putString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, rows.toString()).commit()
        var attempts = 0
        PendingPaperCloseSync.drain(prefs) { _, filter ->
            attempts++
            assertTrue(filter.startsWith("id=eq.101&"))
            false
        }
        assertEquals(1, attempts)
        prefs.edit().clear().commit()
    }
    @Test fun repeatedFailuresDoNotStarveLaterPendingCloses() {
        val prefs = RuntimeEnvironment.getApplication().getSharedPreferences("close_replay_fair", Context.MODE_PRIVATE)
        val rows = JSONArray()
        repeat(10) {
            rows.put(JSONObject().put("id", it + 1000).put("paper", true)
                .put("pending_supabase_patch", JSONObject().put("status", "CLOSED")
                    .put("close_trace_json", JSONObject())))
        }
        prefs.edit().clear().putString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, rows.toString()).commit()
        val attempted = mutableListOf<String>()
        repeat(2) {
            PendingPaperCloseSync.drain(prefs) { _, filter -> attempted.add(filter); false }
        }
        assertEquals(10, attempted.size)
        assertEquals(10, attempted.toSet().size)
        prefs.edit().clear().commit()
    }

}
