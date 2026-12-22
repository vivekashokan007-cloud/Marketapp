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
 * AUTH: every owner-scoped Supabase call here (events, settings, account, admission, restore, lookup) uses the app-account [CloudSession]
 * through [BnfCloudAuth] -- NOT the legacy [AuthAccess] flag, which is off by default and was the cause of the 8 Dec 2026 `no_session` restore
 * failure. A 401 refreshes the session once and repeats the (idempotent) call; no token is logged.
 *
 * VERIFICATION STATUS: the coordinator + Python are JVM/pytest-tested. THIS FILE (and its call sites in
 * MarketWatchService / NativeBridge) has NOT been compiled or run -- the Gradle/Chaquopy toolchain cannot be
 * fetched in the authoring sandbox. The signed-release workflow is the first compile gate.
 */
object BnfPaperAndroidWiring {
    private const val TAG = "BnfPaperWiring"
    const val PREF_SETTINGS = "bnf_paper_settings_json"
    const val TABLE = "bnf_paper_events"
    const val SETTINGS_TABLE = "bnf_paper_settings"

    private const val PREF_FUNDS = "bnf_paper_funds_json"
    private const val PREF_ARTIFACT_TRY = "bnf_paper_artifact_try_ms"
    private const val PREF_ARTIFACT_TRY_SESSION = "bnf_paper_artifact_try_session"
    private val artifactRetryLock = Any()
    private const val FUNDS_REFRESH_MS = 5 * 60_000L
    private const val ARTIFACT_RETRY_MS = 15 * 60_000L

    private fun http(prefs: SharedPreferences) = BnfBrokerInputs.Http { method, url, body ->
        val token = BrokerTokenState.usable(prefs, System.currentTimeMillis())
        if (token.isBlank()) throw IllegalStateException("NO_BROKER_TOKEN")
        val r = ManagedReadAdapters.HttpTransport { token }.call(method, url, body)
        r.code to r.body
    }

    /** Owner settings + the LIVE inputs the app can read itself: existing Paper exposure (open_trades) and the last
     *  fetched available funds. Nothing is defaulted: an unreadable source is simply absent, and Python names it. */
    internal fun liveSettings(prefs: SharedPreferences, nowMs: Long): String {
        val s = BnfPaperSettings.stripRemoved(try { JSONObject(prefs.getString(PREF_SETTINGS, "{}") ?: "{}") } catch (t: Throwable) { JSONObject() })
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
        val due = synchronized(artifactRetryLock) {
            val last = prefs.getLong(PREF_ARTIFACT_TRY, 0L)
            val sameSession = prefs.getString(PREF_ARTIFACT_TRY_SESSION, null) == session
            if (sameSession && (now - last) in 0L until ARTIFACT_RETRY_MS) false
            else {
                prefs.edit().putString(PREF_ARTIFACT_TRY_SESSION, session)
                    .putLong(PREF_ARTIFACT_TRY, now).apply()
                true
            }
        }
        if (due) SupabaseClient.getAppConfigString("bnf_artifacts_$session") else null
    }

    /** One optional research refresh per five-minute analysis interval. */
    private fun projectionSource(prefs: SharedPreferences) = BnfDecisionCoordinator.ArtifactSource { session ->
        val now = System.currentTimeMillis()
        val due = synchronized(artifactRetryLock) {
            val previous = prefs.getLong("bnf_projection_try_ms", 0L)
            val sameSession = prefs.getString("bnf_projection_try_session", null) == session
            if (sameSession && now - previous in 0L until 300_000L) false
            else {
                prefs.edit().putLong("bnf_projection_try_ms", now)
                    .putString("bnf_projection_try_session", session).apply()
                true
            }
        }
        if (due) SupabaseClient.getAppConfigString("bnf_research_projection_$session") else null
    }

    fun coordinator(context: Context, prefs: SharedPreferences, pyKey: String = BnfDecisionCoordinator.PY_KEY): BnfDecisionCoordinator {
        val app = context.applicationContext
        BnfCloudAuth.install(app)
        // Construction does NO network and no Python: it can be called on the WebView bridge thread.
        return BnfDecisionCoordinator(
            filesDir = app.filesDir.absolutePath,
            py = BnfDecisionCoordinator.PyBridge { module, fn, args ->
                // PyTimeout returns null on timeout; the coordinator turns that into a contained failure.
                PyTimeout.callWithTimeout(pyKey, BnfDecisionCoordinator.PY_TIMEOUT_MS) {
                    // The Python task can outlive its caller's timeout.
                    RestoreWriteGate.write(app, null) {
                        val work = { Python.getInstance().getModule(module).callAttr(fn, *args).toString() }
                        if (module == BnfDecisionCoordinator.OWNER_MODULE)
                            BnfOwnerWorkGate.bind(app.filesDir, args[1].toString(), work)
                        else BnfOwnerWorkGate.run(app.filesDir, false, work)
                    } ?: error("RESTORE_IN_PROGRESS")
                }
            },
            clock = BnfDecisionCoordinator.Clock { System.currentTimeMillis() },
            settings = BnfDecisionCoordinator.SettingsSource { liveSettings(prefs, System.currentTimeMillis()) },
            notifier = object : BnfDecisionCoordinator.Notifier {
                private fun k(key: String) = "bnf_paper_notified_$key"
                override fun alreadySent(key: String) = prefs.getBoolean(k(key), false)
                override fun send(key: String, title: String, body: String, type: String): Boolean {
                    val d = NotificationHelper.send(app, title, body, type, "trade")
                    LogBuffer.add('I', TAG, "BNF_NOTIFICATION_DELIVERY: key=$key outcome=${d.outcome} posted=${d.postedToOs} detail=${d.detail}")
                    // Mark once-only ONLY when the OS actually posted it (same rule as the other notices).
                    if (d.postedToOs) prefs.edit().putBoolean(k(key), true).apply()
                    return d.postedToOs
                }
                override fun sendOrReplace(tag: String, id: Int, key: String, title: String, body: String, type: String): Boolean {
                    val d = NotificationHelper.sendOrReplace(app, tag, id, title, body, type, "trade")
                    LogBuffer.add('I', TAG, "BNF_NOTIFICATION_DELIVERY: key=$key outcome=${d.outcome} posted=${d.postedToOs} detail=${d.detail}")
                    if (d.postedToOs) prefs.edit().putBoolean(k(key), true).apply()
                    return d.postedToOs
                }
                override fun cancel(tag: String, id: Int): Boolean {
                    val ok = NotificationHelper.cancel(app, tag, id)
                    LogBuffer.add('I', TAG, "BNF_NOTIFICATION_DELIVERY: key=cancel:$tag:$id outcome=${if (ok) "CANCELLED" else "CANCEL_SKIPPED"} posted=false detail=")
                    return ok
                }
            },
            sender = BnfDecisionCoordinator.RowSender { row -> upsertRow(row) },
            log = { LogBuffer.add('I', TAG, it) },
            margin = BnfDecisionCoordinator.MarginProvider { target, now ->
                BnfBrokerInputs.fetchMargin(target, http(prefs), now) { System.currentTimeMillis() }
            },
            artifacts = artifactSource(prefs),
            projections = projectionSource(prefs),
            quotes = BnfDecisionCoordinator.QuoteRefresher { keys -> refreshQuotes(app, prefs, keys) },
            targetedQuotes = BnfDecisionCoordinator.TargetedQuoteRefresher { keys -> refreshPositionQuoteIds(app, prefs, keys) },
            funds = BnfDecisionCoordinator.FundsProvider { now -> refreshFunds(prefs, now) },
            events = BnfDecisionCoordinator.EventSource { offset, limit -> remotePage(offset, limit) },
            keysetEvents = object : BnfDecisionCoordinator.KeysetEventSource {
                override fun count() = remoteCount()
                override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int) = remoteKeysetPage(after, limit)
            },
            settingsSync = BnfDecisionCoordinator.SettingsSync { now -> reconcileSettings(prefs, now) },
            admissions = BnfDecisionCoordinator.AdmissionSender { row -> admitRow(row) },
            storedEvents = BnfDecisionCoordinator.StoredEventSource { id, kind -> storedEvent(id, kind) },
            lookup = BnfDecisionCoordinator.AdmissionLookup { op, did, row -> lookupAdmission(op, did, row) },
            owner = object : BnfDecisionCoordinator.OwnerSource {
                override fun ownerId(): String? = BnfCloudAuth.ownerId()
                override fun onSwitched(from: String?, to: String) = switchOwnerSettings(prefs, from, to)
            },
        )
    }

    /** Fresh exact-contract V3 quotes, stored as an ordinary on-device capture so the Python authority reads them exactly as
     *  it reads poll captures (validated, hash-checked, causal). One bounded request; false on any failure (never a guess). */
    internal fun refreshQuotes(context: Context, prefs: SharedPreferences, keys: List<String>): Boolean = try {
        val q = BnfBrokerInputs.fetchQuotes(keys, http(prefs)) { System.currentTimeMillis() }
        q != null && BnfRawCapture.record(context.filesDir, q.url, q.startedMs, q.completedMs, 200, q.body.toByteArray(Charsets.UTF_8))
    } catch (t: Throwable) { false }

    /** Return immutable receipts, not simply a success flag. No previous capture can substitute. */
    internal fun refreshPositionQuoteIds(context: Context, prefs: SharedPreferences, keys: List<String>): List<String> =
        keys.distinct().chunked(BnfBrokerInputs.MAX_QUOTE_KEYS).mapNotNull { batch ->
            val startedFallback = System.currentTimeMillis()
            try {
                val q = BnfBrokerInputs.fetchQuotes(batch, http(prefs)) { System.currentTimeMillis() }
                if (q == null) {
                    LogBuffer.add('I', TAG, "BNF_TARGETED_QUOTE_FETCH keys_count=${batch.size} capture_ids=[] started_ms=$startedFallback completed_ms=${System.currentTimeMillis()} status=NULL_RESPONSE")
                    null
                } else {
                    val id = BnfRawCapture.recordWithId(context.filesDir, q.url, q.startedMs, q.completedMs,
                        200, q.body.toByteArray(Charsets.UTF_8))
                    val idsStr = if (id != null) "[$id]" else "[]"
                    LogBuffer.add('I', TAG, "BNF_TARGETED_QUOTE_FETCH keys_count=${batch.size} capture_ids=$idsStr started_ms=${q.startedMs} completed_ms=${q.completedMs} status=${if (id != null) "RECORDED" else "RECORD_FAILED"}")
                    id
                }
            } catch (t: Throwable) {
                LogBuffer.add('I', TAG, "BNF_TARGETED_QUOTE_FETCH keys_count=${batch.size} capture_ids=[] started_ms=$startedFallback completed_ms=${System.currentTimeMillis()} status=ERROR_${t.javaClass.simpleName}")
                null
            }
        }

    // ---- background work: one worker thread, daemon, serialised. The WebView bridge thread only registers durable state and
    // returns; every broker request and every long Python call runs here.
    private val worker: java.util.concurrent.ExecutorService = java.util.concurrent.Executors.newSingleThreadExecutor { r ->
        Thread(r, "bnf-paper-worker").apply { isDaemon = true }
    }

    fun runInBackground(task: () -> Unit) {
        worker.execute { try { task() } catch (t: Throwable) { LogBuffer.add('W', TAG, "BNF_WORKER_FAILED ${t.javaClass.simpleName}") } }
    }

    private sealed class RemoteSettings {
        object Unreadable : RemoteSettings()
        object Absent : RemoteSettings()
        data class Present(val payload: JSONObject, val updatedMs: Long) : RemoteSettings()
    }

    // ---- account-session helpers (one place that turns "no usable session" into each caller's own result type)
    internal fun authedPage(call: (String) -> SupabaseClient.PageResult): SupabaseClient.PageResult =
        // No usable session is reported as the HTTP class it stands for (401 = sign-in problem, -1 = could not reach the auth server) with the precise
        // reason in `error`, so every caller maps it exactly as it maps a server answer: a sign-in problem is never mistaken for an outage.
        BnfCloudAuth.authorized({ u -> SupabaseClient.PageResult(status = "http_error", httpCode = if (u.transient) -1 else 401, error = u.reason) }, { it.httpCode }, call)

    /** The precise cause of an auth failure: the session reason when there was no usable session, else the HTTP status. */
    internal fun authDetail(page: SupabaseClient.PageResult): String =
        page.error?.takeIf { it.startsWith("SESSION_") || it.startsWith("APP_") } ?: "HTTP_${page.httpCode}"

    /** Stable status the coordinator already understands: sign-in problems never retry within a cycle, a network problem does. */
    internal fun pageStatusFor(u: BnfCloudAuth.Token.Unavailable): String = when {
        u.transient -> "network"
        u.reason == BnfCloudAuth.APP_SIGN_IN_REQUIRED -> "no_session"
        u.reason == BnfCloudAuth.SESSION_UNREADABLE -> "error"
        else -> "auth_expired"
    }

    private fun readRemoteSettings(): RemoteSettings {
        val page = authedPage { token -> SupabaseClient.selectRawPage(SETTINGS_TABLE, filter = "select=payload,updated_ms", limit = 1, bearer = token) }
        if (page.status != "success") { LogBuffer.add('I', TAG, "BNF_SETTINGS_SYNC_SKIPPED ${page.error ?: "HTTP_${page.httpCode}"}"); return RemoteSettings.Unreadable }
        return try {
            val arr = org.json.JSONArray(page.body?.takeIf { it.isNotBlank() } ?: "[]")
            if (arr.length() == 0) RemoteSettings.Absent
            else arr.getJSONObject(0).let { RemoteSettings.Present(it.getJSONObject("payload"), it.getLong("updated_ms")) }
        } catch (t: Throwable) { RemoteSettings.Unreadable }
    }

    /** Owner settings + Paper account <-> `bnf_paper_settings` (owner-scoped, latest wins, the database refuses an older save). Requires a
     *  signed-in user session (an anonymous read is EMPTY under RLS and must never look like "nothing remote"); an unreadable remote
     *  neither pushes nor adopts. Nothing here ever blocks or delays a poll for long: it is called from the poll prelude and from
     *  the save/reset hooks. */
    internal fun reconcileSettings(prefs: SharedPreferences, nowMs: Long) {
        val tok = BnfCloudAuth.current() as? BnfCloudAuth.Token.Ok ?: return      // no account session: nothing is pushed or adopted (a local record is never lost)
        // The stored settings must belong to THIS account before anything is read from or pushed to its remote record (never one account's limits
        // under another's session). First binding adopts the installed phone's record unchanged.
        BnfSettingsOwner.bind(prefs, tok.ownerId)
        if (!BnfSettingsOwner.mayPush(prefs, tok.ownerId)) { LogBuffer.add('W', TAG, "BNF_SETTINGS_SYNC_SKIPPED OWNER_MISMATCH"); return }
        val remote = readRemoteSettings()
        if (remote is RemoteSettings.Unreadable) return
        val local = prefs.getString(PREF_SETTINGS, null)
        val decision = when (remote) {
            is RemoteSettings.Present -> BnfPaperSettings.reconcile(local, remote.payload, remote.updatedMs, nowMs)
            else -> BnfPaperSettings.reconcile(local, null, 0L, nowMs)
        }
        when (decision) {
            is BnfPaperSettings.Reconcile.NoOp -> Unit
            is BnfPaperSettings.Reconcile.Adopt -> {
                prefs.edit().putString(PREF_SETTINGS, decision.json).commit()
                LogBuffer.add('I', TAG, "BNF_SETTINGS_ADOPTED_FROM_REMOTE")
            }
            is BnfPaperSettings.Reconcile.Push -> {
                val raw = "{\"payload\":" + decision.payload.toString() + ",\"updated_ms\":" + decision.updatedMs + "}"
                val code = BnfCloudAuth.authorized({ 0 }, { it }) { token -> SupabaseClient.upsertRawJsonStatus(SETTINGS_TABLE, raw, "owner_id", bearer = token) }
                // 4xx on an older stamp (BNF_SETTINGS_STALE) just means the remote is newer: the next reconcile adopts it.
                LogBuffer.add('I', TAG, "BNF_SETTINGS_PUSH http=$code")
                // a local record that pre-dated stamping keeps the stamp it was pushed under, so the next reconcile is a no-op
                if (code in 200..299 && BnfPaperSettings.updatedMs(local) == 0L) {
                    runCatching { prefs.edit().putString(PREF_SETTINGS, JSONObject(local ?: "{}").put(BnfPaperSettings.UPDATED_KEY, decision.updatedMs).toString()).commit() }
                }
            }
        }
        syncAccount(prefs)
    }

    /** One page of the signed-in owner's own events. Without a user session the request would be anonymous, and under the owner-scoped
     *  policy an anonymous read returns an EMPTY list (not an error): that must never be mistaken for "the owner holds nothing", so it
     *  is refused here as no_session. Rows are ordered (decision_id, kind) so offset paging is stable. */
    internal fun remotePage(offset: Int, limit: Int): BnfDecisionCoordinator.EventPage {
        val gone = BnfCloudAuth.current().let { it as? BnfCloudAuth.Token.Unavailable }
        if (gone != null) return BnfDecisionCoordinator.EventPage(pageStatusFor(gone), detail = gone.reason)
        val page = authedPage { token -> SupabaseClient.selectRawPage(TABLE, filter = "select=decision_id,kind,payload", order = "decision_id.asc,kind.asc",
            limit = limit, offset = offset, bearer = token) }
        return when {
            page.status == "success" -> {
                val raw = page.body?.takeIf { it.isNotBlank() } ?: "[]"
                // org.json is used ONLY to count rows for paging; the raw text goes to Python untouched.
                val n = try { org.json.JSONArray(raw).length() } catch (t: Throwable) { return BnfDecisionCoordinator.EventPage("error", detail = "UNPARSEABLE_PAGE") }
                BnfDecisionCoordinator.EventPage("ok", raw, n)
            }
            page.httpCode == 401 || page.httpCode == 403 -> BnfDecisionCoordinator.EventPage("auth_expired", detail = authDetail(page))
            page.httpCode == null || page.httpCode == -1 -> BnfDecisionCoordinator.EventPage("network")
            else -> BnfDecisionCoordinator.EventPage("error", detail = "HTTP_${page.httpCode}")
        }
    }

    private val SAFE_ID = Regex("^[A-Za-z0-9_\\-]{1,128}$")

    /** The server's exact count of this owner's events (one statement), used to VERIFY a restore scan (see BnfDecisionCoordinator.KeysetEventSource). */
    internal fun remoteCount(): BnfDecisionCoordinator.RemoteCount {
        (BnfCloudAuth.current() as? BnfCloudAuth.Token.Unavailable)?.let { return BnfDecisionCoordinator.RemoteCount(pageStatusFor(it), detail = it.reason) }
        val r = BnfCloudAuth.authorized({ u -> SupabaseClient.CountResult("http_error", httpCode = if (u.transient) -1 else 401, error = u.reason) }, { it.httpCode }) { token ->
            SupabaseClient.countOwnerRows(TABLE, "decision_id", bearer = token) }
        return when {
            r.status == "success" && r.count != null -> BnfDecisionCoordinator.RemoteCount("ok", r.count)
            r.httpCode == 401 || r.httpCode == 403 -> BnfDecisionCoordinator.RemoteCount("auth_expired", detail = r.error?.takeIf { it.startsWith("SESSION_") || it.startsWith("APP_") } ?: "HTTP_${r.httpCode}")
            r.httpCode == null || r.httpCode == -1 -> BnfDecisionCoordinator.RemoteCount("network")
            else -> BnfDecisionCoordinator.RemoteCount("error", detail = r.error ?: "HTTP_${r.httpCode}")
        }
    }

    /** One KEYSET page of the owner's events: strictly after [after] in (decision_id, kind) order. Offsets are never used, so a row cannot be
     *  shifted across a page boundary by another device's write; completeness is proven by the count check, not assumed from the paging. */
    internal fun remoteKeysetPage(after: BnfDecisionCoordinator.EventKey?, limit: Int): BnfDecisionCoordinator.KeysetPage {
        (BnfCloudAuth.current() as? BnfCloudAuth.Token.Unavailable)?.let { return BnfDecisionCoordinator.KeysetPage(pageStatusFor(it), detail = it.reason) }
        if (after != null && !(SAFE_ID.matches(after.decisionId) && SAFE_ID.matches(after.kind))) return BnfDecisionCoordinator.KeysetPage("error", detail = "UNSAFE_KEY")
        val filter = StringBuilder("select=decision_id,kind,payload")
        if (after != null) filter.append("&or=(decision_id.gt.").append(after.decisionId)
            .append(",and(decision_id.eq.").append(after.decisionId).append(",kind.gt.").append(after.kind).append("))")
        val page = authedPage { token -> SupabaseClient.selectRawPage(TABLE, filter = filter.toString(), order = "decision_id.asc,kind.asc", limit = limit, bearer = token) }
        return when {
            page.status == "success" -> {
                val raw = page.body?.takeIf { it.isNotBlank() } ?: "[]"
                // org.json is used ONLY to count rows and read the last row's two key strings; the raw text goes to Python untouched.
                try {
                    val arr = org.json.JSONArray(raw)
                    val last = if (arr.length() == 0) null else arr.getJSONObject(arr.length() - 1).let { BnfDecisionCoordinator.EventKey(it.getString("decision_id"), it.getString("kind")) }
                    BnfDecisionCoordinator.KeysetPage("ok", raw, arr.length(), last)
                } catch (t: Throwable) { BnfDecisionCoordinator.KeysetPage("error", detail = "UNPARSEABLE_PAGE") }
            }
            page.httpCode == 401 || page.httpCode == 403 -> BnfDecisionCoordinator.KeysetPage("auth_expired", detail = authDetail(page))
            page.httpCode == null || page.httpCode == -1 -> BnfDecisionCoordinator.KeysetPage("network")
            else -> BnfDecisionCoordinator.KeysetPage("error", detail = "HTTP_${page.httpCode}")
        }
    }

    /** Per-account owner settings: the outgoing account's record is kept under its own key and the incoming account's (or blank, which the next
     *  reconcile fills from that account's remote record) is put in place, so one account's limits/Paper account never apply to another. */
    internal fun switchOwnerSettings(prefs: SharedPreferences, from: String?, to: String) {
        // Idempotent: a Save/Reset/sync that already bound the settings to `to` (BnfSettingsOwner) must not be archived a second time under `from`
        // (that would overwrite the outgoing account's archive with the incoming account's record).
        val r = BnfSettingsOwner.bind(prefs, to, hint = from)
        LogBuffer.add('I', TAG, "BNF_SETTINGS_OWNER_SWITCHED result=${r.javaClass.simpleName}")
    }

    /** The shared Paper account the SERVER uses to enforce capital and exposure atomically across devices (bnf_set_account, monotonic
     *  updated_ms: an older device cannot overwrite a newer save). Best effort; an admission waits (PAPER_ACCOUNT_NOT_SET is retried). */
    internal fun syncAccount(prefs: SharedPreferences) {
        if (BnfCloudAuth.current() !is BnfCloudAuth.Token.Ok) return
        try {
            val s = JSONObject(prefs.getString(PREF_SETTINGS, null) ?: return)
            val acct = s.optJSONObject("paper_account") ?: return
            if (acct.isNull("balance_rupees") || acct.isNull("as_of_ms")) return
            val b = s.optJSONObject("budgets")
            val raw = JSONObject().put("p_balance", acct.getDouble("balance_rupees")).put("p_as_of_ms", acct.getLong("as_of_ms"))
                .put("p_max_worst_case", if (b != null && !b.isNull("portfolio_max_loss_rupees")) b.getDouble("portfolio_max_loss_rupees") else JSONObject.NULL)
                .put("p_updated_ms", maxOf(1L, BnfPaperSettings.updatedMs(prefs.getString(PREF_SETTINGS, null)))).toString()
            val r = authedPage { token -> SupabaseClient.rpcRawJson("bnf_set_account", raw, bearer = token) }
            LogBuffer.add('I', TAG, "BNF_ACCOUNT_SYNC http=${r.httpCode}")
        } catch (t: Throwable) { LogBuffer.add('W', TAG, "BNF_ACCOUNT_SYNC_FAILED ${t.javaClass.simpleName}") }
    }

    /** One admission outbox row -> the server's atomic bnf_admit_reconciled(). The sealed event text is embedded VERBATIM (never re-parsed); only its
     *  admission_id is read, to serve as the idempotent operation id. */
    internal fun admitRow(row: JSONObject): BnfDecisionCoordinator.AdmissionResponse {
        val gone = BnfCloudAuth.current().let { it as? BnfCloudAuth.Token.Unavailable }
        if (gone != null) return BnfDecisionCoordinator.AdmissionResponse(if (gone.transient) "network" else "auth_expired", detail = gone.reason)
        val bodyJson = row.getString("body_json")
        val op = try { JSONObject(bodyJson).getJSONObject("admission").getString("admission_id") } catch (t: Throwable) {
            return BnfDecisionCoordinator.AdmissionResponse("error", detail = "ADMISSION_ID_MISSING")
        }
        val raw = "{\"p_decision_id\":" + JSONObject.quote(row.getString("decision_id")) + ",\"p_operation_id\":" + JSONObject.quote(op) + ",\"p_event\":" + bodyJson + "}"
        val r = authedPage { token -> SupabaseClient.rpcRawJson("bnf_admit_reconciled", raw, bearer = token) }
        return when {
            r.status == "success" -> BnfDecisionCoordinator.AdmissionResponse("ok", r.body)
            r.httpCode == 401 || r.httpCode == 403 -> BnfDecisionCoordinator.AdmissionResponse("auth_expired", detail = authDetail(r))
            r.httpCode == null || r.httpCode == -1 -> BnfDecisionCoordinator.AdmissionResponse("network")
            else -> BnfDecisionCoordinator.AdmissionResponse("error", detail = "HTTP_${r.httpCode}")
        }
    }

    /** One outbox row -> one idempotent upsert keyed (owner_id, decision_id, kind). owner_id is set by the database from
     *  the session JWT (never sent). Without a signed-in user session the request would be anonymous, which the
     *  owner-scoped policy rejects, so we do not even send it: the row stays queued until the user is signed in. */
    internal fun upsertRow(row: JSONObject): Boolean {
        (BnfCloudAuth.current() as? BnfCloudAuth.Token.Unavailable)?.let { throw IllegalStateException(if (it.transient) "NETWORK_UNAVAILABLE" else "NO_USER_SESSION:" + it.reason) }
        // The payload is the outbox's EXACT canonical text (body_json), embedded verbatim: never re-parsed, so the sealed hashes survive.
        val raw = "{\"decision_id\":" + JSONObject.quote(row.getString("decision_id")) + ",\"kind\":" + JSONObject.quote(row.getString("kind")) +
            ",\"payload\":" + row.getString("body_json") + ",\"client_enqueued_ms\":" + row.optLong("enqueued_ms") + "}"
        val (code, errBody) = BnfCloudAuth.authorized<Pair<Int, String?>>({ u -> (if (u.transient) -1 else 401) to null }, { it.first }) { token ->
            SupabaseClient.upsertRawJsonResult(TABLE, raw, "owner_id,decision_id,kind", bearer = token) }
        return when {
            code in 200..299 -> true
            // An expired or revoked session is NOT an outage: the row stays durable and the card names the reason, so the
            // owner can sign in again; nothing is dropped and nothing is retried against an anonymous identity.
            code == 401 || code == 403 -> throw IllegalStateException("AUTH_EXPIRED_HTTP_$code")
            code == -1 -> throw IllegalStateException("NETWORK_UNAVAILABLE")
            // the database's own message (e.g. BNF_EVENT_PAYLOAD_IMMUTABLE) travels with the status so it is recorded as the ACTUAL cause
            else -> throw IllegalStateException("HTTP_$code" + (errBody?.let { ":" + it.replace('\n', ' ') } ?: ""))
        }
    }

    /** Did the server commit this admission operation? (reservation by operation id; read-only, owner-scoped by RLS). */
    internal fun lookupAdmission(operationId: String, decisionId: String, row: JSONObject): BnfDecisionCoordinator.LookupResult {
        (BnfCloudAuth.current() as? BnfCloudAuth.Token.Unavailable)?.let { return BnfDecisionCoordinator.LookupResult(if (it.transient) "network" else "no_session") }
        val bodyJson = row.optString("body_json")
        if (bodyJson.isBlank()) return BnfDecisionCoordinator.LookupResult("error")
        val request = "{\"p_decision_id\":" + JSONObject.quote(decisionId) + ",\"p_operation_id\":" + JSONObject.quote(operationId) + ",\"p_event\":" + bodyJson + "}"
        val page = authedPage { token -> SupabaseClient.rpcRawJson("bnf_reconcile_admission", request, bearer = token) }
        return when {
            page.status == "success" -> try {
                val result = JSONObject(page.body?.takeIf { it.isNotBlank() } ?: throw IllegalStateException("EMPTY_RESPONSE"))
                when {
                    result.optString("decision_id") != decisionId || result.optString("operation_id") != operationId -> BnfDecisionCoordinator.LookupResult("error")
                    result.optString("status") == "ABSENT_EXPIRED" -> BnfDecisionCoordinator.LookupResult("ok", false)
                    result.optString("status") == "RESERVED_IDENTICAL" -> BnfDecisionCoordinator.LookupResult("ok", true)
                    // Keep the original response bytes: JSONObject reserialization can turn
                    // 64300.0 into 64300 and invalidate the Python-sealed close hash.
                    result.optString("status") == "RELEASED_IDENTICAL" && result.optJSONObject("close") != null -> BnfDecisionCoordinator.LookupResult("released", closePayload = page.body)
                    else -> BnfDecisionCoordinator.LookupResult("error")
                }
            } catch (_: Throwable) { BnfDecisionCoordinator.LookupResult("error") }
            page.httpCode == null || page.httpCode == -1 -> BnfDecisionCoordinator.LookupResult("network")
            else -> BnfDecisionCoordinator.LookupResult("error")
        }
    }

    /** The owner's stored event page for (decision, kind): raw text, never re-parsed here. */
    internal fun storedEvent(decisionId: String, kind: String): String? {
        if (BnfCloudAuth.current() !is BnfCloudAuth.Token.Ok) return null
        val page = authedPage { token -> SupabaseClient.selectRawPage(TABLE, filter = "select=payload&decision_id=eq.$decisionId&kind=eq.$kind", limit = 1, bearer = token) }
        return if (page.status == "success") page.body?.takeIf { it.isNotBlank() } else null
    }
}
