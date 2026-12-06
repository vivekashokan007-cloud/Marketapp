package com.marketradar.app

import android.content.Context
import android.content.SharedPreferences
import com.chaquo.python.Python
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject

/**
 * Android adapters for [BnfDecisionCoordinator]. This file is the ONLY place the coordinator touches Android,
 * Chaquopy, notifications and Supabase. It is intentionally tiny.
 *
 * VERIFICATION STATUS: the coordinator + Python are JVM/pytest-tested. THIS FILE (and its call sites in
 * MarketWatchService / NativeBridge) has NOT been compiled or run -- the Gradle/Chaquopy toolchain cannot be
 * fetched in the authoring sandbox. The signed-release workflow is the first compile gate.
 */
object BnfPaperAndroidWiring {
    private const val TAG = "BnfPaperWiring"
    const val PREF_SETTINGS = "bnf_paper_settings_json"
    const val TABLE = "bnf_paper_events"

    fun coordinator(context: Context, prefs: SharedPreferences): BnfDecisionCoordinator {
        val app = context.applicationContext
        return BnfDecisionCoordinator(
            filesDir = app.filesDir.absolutePath,
            py = BnfDecisionCoordinator.PyBridge { module, fn, args ->
                // PyTimeout returns null on timeout; the coordinator turns that into a contained failure.
                PyTimeout.callWithTimeout(BnfDecisionCoordinator.PY_KEY, BnfDecisionCoordinator.PY_TIMEOUT_MS) {
                    Python.getInstance().getModule(module).callAttr(fn, *args).toString()
                }
            },
            clock = BnfDecisionCoordinator.Clock { System.currentTimeMillis() },
            settings = BnfDecisionCoordinator.SettingsSource { prefs.getString(PREF_SETTINGS, "{}") ?: "{}" },
            notifier = object : BnfDecisionCoordinator.Notifier {
                private fun k(key: String) = "bnf_paper_notified_$key"
                override fun alreadySent(key: String) = prefs.getBoolean(k(key), false)
                override fun send(key: String, title: String, body: String, type: String): Boolean {
                    val d = NotificationHelper.send(app, title, body, type, "trade")
                    // Mark once-only ONLY when the OS actually posted it (same rule as the other notices).
                    if (d.postedToOs) prefs.edit().putBoolean(k(key), true).apply()
                    return d.postedToOs
                }
            },
            sender = BnfDecisionCoordinator.RowSender { row -> upsertRow(row) },
            log = { LogBuffer.add('I', TAG, it) },
        )
    }

    /** One outbox row -> one idempotent upsert keyed (decision_id, kind). Returns true only on confirmed success. */
    internal fun upsertRow(row: JSONObject): Boolean {
        val body = JSONObject()
            .put("decision_id", row.getString("decision_id"))
            .put("kind", row.getString("kind"))
            .put("payload", row.getJSONObject("body"))
            .put("client_enqueued_ms", row.optLong("enqueued_ms"))
        return SupabaseClient.upsert(TABLE, body, "decision_id,kind")
    }
}
