package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicBoolean

/** Replays the original saved close evidence. The existing remote reconciliation acknowledges it. */
object PendingPaperCloseSync {
    private val running = AtomicBoolean(false)
    private var nextIndex = 0

    fun drain(prefs: SharedPreferences, send: (JSONObject, String) -> Boolean = { patch, filter ->
        SupabaseClient.update("trades_v2", patch, filter)
    }) {
        if (!running.compareAndSet(false, true)) return
        try {
            val rows = JSONArray(prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]") ?: "[]")
            var attempted = 0
            val start = nextIndex
            for (offset in 0 until rows.length()) {
                if (attempted >= 5) break
                val index = (start + offset) % rows.length()
                nextIndex = (index + 1) % rows.length()
                val record = rows.optJSONObject(index) ?: continue
                val patch = record.optJSONObject("pending_supabase_patch") ?: continue
                val id = record.optString("id")
                if (!id.matches(Regex("[0-9]+")) || !record.optBoolean("paper") ||
                    patch.optString("status") != "CLOSED" || !patch.has("close_trace_json")) continue
                // A competing completed close must never be overwritten. A failed attempt retains the journal.
                attempted++
                val sent = send(patch, "id=eq.$id&status=eq.OPEN&paper=eq.true")
                LogBuffer.add(if (sent) 'I' else 'W', "PaperCloseSync",
                    "PAPER_CLOSE_REPLAY: id=$id sent=$sent acknowledgement=REMOTE_RECONCILIATION")
            }
        } catch (error: Exception) {
            LogBuffer.add('W', "PaperCloseSync", "PAPER_CLOSE_REPLAY_FAILED: error=${error.javaClass.simpleName}")
        } finally {
            running.set(false)
        }
    }
}
