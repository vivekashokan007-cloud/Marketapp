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

    private const val PREF_FUNDS = "bnf_paper_funds_json"
    private const val PREF_ARTIFACT_TRY = "bnf_paper_artifact_try_ms"
    private const val FUNDS_REFRESH_MS = 5 * 60_000L
    private const val ARTIFACT_RETRY_MS = 15 * 60_000L

    private fun http(prefs: SharedPreferences) = BnfBrokerInputs.Http { method, url, body ->
        val token = prefs.getString("auth_token", "") ?: ""
        if (token.isBlank()) throw IllegalStateException("NO_BROKER_TOKEN")
        val r = ManagedReadAdapters.HttpTransport { token }.call(method, url, body)
        r.code to r.body
    }

    /** Owner settings + the LIVE inputs the app can read itself: existing Paper exposure (open_trades) and the last
     *  fetched available funds. Nothing is defaulted: an unreadable source is simply absent, and Python names it. */
    internal fun liveSettings(prefs: SharedPreferences, nowMs: Long): String {
        val s = try { JSONObject(prefs.getString(PREF_SETTINGS, "{}") ?: "{}") } catch (t: Throwable) { JSONObject() }
        BnfBrokerInputs.openPaperRisk(prefs.getString("open_trades", null))?.let {
            s.put("external_open_risk_rupees", it)
            s.put("external_open_risk_source", "APP_OPEN_TRADES_MANUAL_PAPER_SUM_ABS_MAX_LOSS")
        }
        prefs.getString(PREF_FUNDS, null)?.let { runCatching { s.put("funds", JSONObject(it)) } }
        return s.toString()
    }

    private fun refreshFunds(prefs: SharedPreferences, nowMs: Long) {
        val last = runCatching { JSONObject(prefs.getString(PREF_FUNDS, "{}") ?: "{}").optLong("as_of_ms", 0L) }.getOrDefault(0L)
        if (nowMs - last < FUNDS_REFRESH_MS) return
        runCatching { BnfBrokerInputs.fetchFunds(http(prefs), nowMs) }.getOrNull()
            ?.let { prefs.edit().putString(PREF_FUNDS, it.toString()).apply() }
    }

    /** Pulls today's dated artifact bundle from app_config key bnf_artifacts_<session> (published by the owner from
     *  tools/bnf_artifact_producer.py). Retried at most every 15 minutes; Python re-verifies everything it installs. */
    private fun artifactSource(prefs: SharedPreferences) = BnfDecisionCoordinator.ArtifactSource { session ->
        val now = System.currentTimeMillis()
        if (now - prefs.getLong(PREF_ARTIFACT_TRY, 0L) < ARTIFACT_RETRY_MS) null
        else {
            prefs.edit().putLong(PREF_ARTIFACT_TRY, now).apply()
            SupabaseClient.getAppConfigString("bnf_artifacts_$session")
        }
    }

    fun coordinator(context: Context, prefs: SharedPreferences, pyKey: String = BnfDecisionCoordinator.PY_KEY): BnfDecisionCoordinator {
        val app = context.applicationContext
        // Construction does NO network and no Python: it can be called on the WebView bridge thread.
        return BnfDecisionCoordinator(
            filesDir = app.filesDir.absolutePath,
            py = BnfDecisionCoordinator.PyBridge { module, fn, args ->
                // PyTimeout returns null on timeout; the coordinator turns that into a contained failure.
                PyTimeout.callWithTimeout(pyKey, BnfDecisionCoordinator.PY_TIMEOUT_MS) {
                    Python.getInstance().getModule(module).callAttr(fn, *args).toString()
                }
            },
            clock = BnfDecisionCoordinator.Clock { System.currentTimeMillis() },
            settings = BnfDecisionCoordinator.SettingsSource { liveSettings(prefs, System.currentTimeMillis()) },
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
            margin = BnfDecisionCoordinator.MarginProvider { target, now ->
                BnfBrokerInputs.fetchMargin(target, http(prefs), now)
            },
            artifacts = artifactSource(prefs),
            quotes = BnfDecisionCoordinator.QuoteRefresher { keys -> refreshQuotes(app, prefs, keys) },
            funds = BnfDecisionCoordinator.FundsProvider { now -> refreshFunds(prefs, now) },
        )
    }

    /** Fresh exact-contract V3 quotes, stored as an ordinary on-device capture so the Python authority reads them exactly as
     *  it reads poll captures (validated, hash-checked, causal). One bounded request; false on any failure (never a guess). */
    internal fun refreshQuotes(context: Context, prefs: SharedPreferences, keys: List<String>): Boolean = try {
        val q = BnfBrokerInputs.fetchQuotes(keys, http(prefs)) { System.currentTimeMillis() }
        q != null && BnfRawCapture.record(context.filesDir, q.url, q.startedMs, q.completedMs, 200, q.body.toByteArray(Charsets.UTF_8))
    } catch (t: Throwable) { false }

    // ---- background work: one worker thread, daemon, serialised. The WebView bridge thread only registers durable state and
    // returns; every broker request and every long Python call runs here.
    private val worker: java.util.concurrent.ExecutorService = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "bnf-paper-worker").apply { isDaemon = true }
    }

    fun runInBackground(task: () -> Unit) {
        worker.execute { try { task() } catch (t: Throwable) { LogBuffer.add('W', TAG, "BNF_WORKER_FAILED ${t.javaClass.simpleName}") } }
    }

    /** One outbox row -> one idempotent upsert keyed (owner_id, decision_id, kind). owner_id is set by the database from
     *  the session JWT (never sent). Without a signed-in user session the request would be anonymous, which the
     *  owner-scoped policy rejects, so we do not even send it: the row stays queued until the user is signed in. */
    internal fun upsertRow(row: JSONObject): Boolean {
        if (!AuthAccess.isSessionEnabled() || !AuthAccess.hasUserJwt()) throw IllegalStateException("NO_USER_SESSION")
        val body = JSONObject()
            .put("decision_id", row.getString("decision_id"))
            .put("kind", row.getString("kind"))
            .put("payload", row.getJSONObject("body"))
            .put("client_enqueued_ms", row.optLong("enqueued_ms"))
        val code = SupabaseClient.upsertStatus(TABLE, body, "owner_id,decision_id,kind")
        return when {
            code in 200..299 -> true
            // An expired or revoked session is NOT an outage: the row stays durable and the card names the reason, so the
            // owner can sign in again; nothing is dropped and nothing is retried against an anonymous identity.
            code == 401 || code == 403 -> throw IllegalStateException("AUTH_EXPIRED_HTTP_$code")
            code == -1 -> throw IllegalStateException("NETWORK_UNAVAILABLE")
            else -> throw IllegalStateException("HTTP_$code")
        }
    }
}
