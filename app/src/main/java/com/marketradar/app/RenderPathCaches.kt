package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Post-b549 (Codex "b549 bridge correction review R1", item 2): no network wait on the JavaScript bridge thread during the
 * normal render path.
 *
 * Why. The PWA's `renderAll()` -> `pullRenderSnapshot()` called `getPremiumHistory(7)` on EVERY render, a Supabase `select`
 * with OkHttp connect and read timeouts of 15 s each, on the bridge thread, to compute one debug-card count. And
 * `getOpenTrades()` fell through to a synchronous Supabase fetch whenever local open-trades state was empty and its 30 s
 * cache had expired, i.e. with no open positions, roughly every render. Neither is established as the cause of the observed
 * JS timeouts; both can hold JS for seconds when the network is slow or pending.
 *
 * Contract (both caches). The getter never touches the network: it returns local/cached data immediately. A background
 * worker refreshes through the EXISTING SupabaseClient path, single-flight and rate-limited. State is explicit
 * (UNKNOWN / PENDING / FRESH / STALE / FAILED): a failed or never-completed fetch is never reported as an authoritative
 * empty result. An empty result is "authoritative empty" only when the server answered with an empty array.
 */

/** 7-day premium history: a debug-card count, cached in memory. */
object PremiumHistoryCache {
    const val FRESH_MS = 6L * 60 * 60_000
    const val MIN_ATTEMPT_GAP_MS = 60_000L

    private class Entry(val rowsJson: String, val count: Int, val fetchedMs: Long, val days: Int)

    @Volatile private var entry: Entry? = null
    @Volatile private var lastError: String? = null
    @Volatile private var lastAttemptMs = Long.MIN_VALUE / 2
    @Volatile private var pending = false
    private val running = AtomicBoolean(false)

    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    /** Returns the rows, or null when the request failed (unknown). Default: the existing SupabaseClient path. */
    @Volatile internal var fetch: (Int) -> JSONArray? = { days ->
        val page = SupabaseClient.selectPage("premium_history", null, "date.desc", days * 5)
        if (page.status == "success") page.rows else null
    }
    private val executor by lazy { Executors.newSingleThreadExecutor { r -> Thread(r, "MR-PremiumHistory").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } } }
    @Volatile internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "RenderPath", msg) } catch (_: Throwable) {} }

    /** The bridge getter: cached rows (or "[]" while unknown, see [state]); never blocks on the network. */
    fun read(days: Int): String {
        val e = entry
        val now = wall()
        if (e == null || e.days != days || now - e.fetchedMs > FRESH_MS) requestRefresh(days, now)
        return if (e != null && e.days == days) e.rowsJson else "[]"
    }

    fun requestRefresh(days: Int, nowMs: Long = wall()): Boolean {
        if (nowMs >= lastAttemptMs && nowMs - lastAttemptMs < MIN_ATTEMPT_GAP_MS) return false
        if (!running.compareAndSet(false, true)) return false
        lastAttemptMs = nowMs; pending = true
        try { runner(Runnable { try { refreshNow(days) } finally { running.set(false) } }) }
        catch (t: Throwable) { running.set(false); pending = false; lastError = t.javaClass.simpleName }
        return true
    }

    /** Synchronous refresh (the worker, and tests). */
    fun refreshNow(days: Int): Boolean {
        val t0 = System.nanoTime()
        return try {
            val rows = fetch(days)
            if (rows == null) { lastError = "FETCH_FAILED"; false }
            else { entry = Entry(rows.toString(), rows.length(), wall(), days); lastError = null; true }
        } catch (t: Throwable) { lastError = t.javaClass.simpleName; false }
        .also { ok -> pending = false; if (!ok) log('W', "PREMIUM_HISTORY_REFRESH_FAILED: error=$lastError ms=${(System.nanoTime() - t0) / 1_000_000}") }
    }

    /**
     * UNKNOWN: never fetched (or fetch failing): the count is not known, NOT zero. FRESH / STALE: a server answer exists;
     * `count` 0 with state FRESH is an authoritative empty result.
     */
    fun state(): JSONObject {
        val e = entry; val now = wall()
        val st = when { e == null -> "UNKNOWN"; now - e.fetchedMs > FRESH_MS -> "STALE"; else -> "FRESH" }
        return JSONObject().put("schema", "premium_history_state_v1").put("state", st).put("refreshing", pending)
            .put("count", e?.count ?: JSONObject.NULL).put("fetched_ms", e?.fetchedMs ?: JSONObject.NULL)
            .put("age_ms", if (e != null) now - e.fetchedMs else JSONObject.NULL).put("error", lastError ?: JSONObject.NULL)
    }

    internal fun resetForTest() {
        entry = null; lastError = null; lastAttemptMs = Long.MIN_VALUE / 2; pending = false; running.set(false)
        wall = { System.currentTimeMillis() }
        fetch = { days -> val p = SupabaseClient.selectPage("premium_history", null, "date.desc", days * 5); if (p.status == "success") p.rows else null }
        runner = { executor.execute(it) }
    }
}

/**
 * Open trades. LOCAL state (SharedPreferences "open_trades", written by the PWA, the brain and the position service) is
 * authoritative whenever it is non-empty. Only when it is empty (a fresh install or cleared data) is the cloud consulted, as a
 * bootstrap, and now in the background:
 *  - [read] returns the local value immediately, whatever it is;
 *  - one worker fetches `trades_v2 status=OPEN` through the existing SupabaseClient path, single-flight, rate-limited;
 *  - the result is applied ONLY if no local writer touched "open_trades" since the fetch began AND the local state is still
 *    empty. A local entry, exit or live mark written while the fetch was pending always wins and the late cloud answer is
 *    discarded (never merged over it). Live P&L and control fields are produced locally by brain.py; Supabase holds only the
 *    entry snapshot, so it is a bootstrap for an empty local state and nothing more. There is a few-microsecond window between the
 *    final check and the commit that this does not close (the four writers share no lock);
 *  - [state] says LOCAL / PENDING / APPLIED / CLOUD_EMPTY (the server answered empty: authoritative) / FAILED (unknown).
 */
object OpenTradesBootstrap {
    const val KEY = "open_trades"
    const val EMPTY_RECHECK_MS = 5L * 60_000
    const val FAILED_RETRY_MS = 60_000L

    enum class Outcome { NONE, APPLIED, CLOUD_EMPTY, DISCARDED_LOCAL_WON, FAILED }

    @Volatile private var outcome = Outcome.NONE
    @Volatile private var lastError: String? = null
    @Volatile private var lastAttemptMs = Long.MIN_VALUE / 2
    @Volatile private var lastCompletedMs = 0L
    @Volatile private var pending = false
    private val running = AtomicBoolean(false)
    /** Bumped by every local writer of "open_trades" (the PWA's setOpenTrades and the service's two writers). */
    private val localWriteGen = java.util.concurrent.atomic.AtomicLong(0)

    /** A local entry, exit, live mark or bootstrap overwrite just happened: any cloud answer fetched before it must be discarded. */
    fun noteLocalWrite() { localWriteGen.incrementAndGet() }

    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    /** Returns the OPEN rows, or null when the request failed (unknown; an empty array means the server said none). */
    @Volatile internal var fetch: () -> JSONArray? = { SupabaseClient.getOpenTradesOrNull() }
    private val executor by lazy { Executors.newSingleThreadExecutor { r -> Thread(r, "MR-OpenTradesBootstrap").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } } }
    @Volatile internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "RenderPath", msg) } catch (_: Throwable) {} }

    internal fun isEmptyLocal(raw: String?): Boolean {
        if (raw.isNullOrBlank()) return true
        return try { JSONArray(raw).length() == 0 } catch (_: Exception) { true }   // unparseable counts as no usable local state, as before
    }

    /** The bridge getter. Local first, always immediate, never the network. */
    fun read(prefs: SharedPreferences): String {
        val local = prefs.getString(KEY, "[]") ?: "[]"
        if (!isEmptyLocal(local)) return local
        val now = wall()
        val due = when (outcome) {
            Outcome.NONE -> true
            Outcome.FAILED -> now - lastAttemptMs >= FAILED_RETRY_MS
            else -> now - lastCompletedMs >= EMPTY_RECHECK_MS      // a later empty local state is re-checked, not on every render
        }
        if (due) requestBootstrap(prefs, now)
        return local
    }

    fun requestBootstrap(prefs: SharedPreferences, nowMs: Long = wall()): Boolean {
        if (!running.compareAndSet(false, true)) return false
        lastAttemptMs = nowMs; pending = true
        val genAtRequest = localWriteGen.get()      // the "local state is empty" decision was made now; later local writes must win
        try { runner(Runnable { try { bootstrapNow(prefs, genAtRequest) } finally { running.set(false) } }) }
        catch (t: Throwable) { running.set(false); pending = false; lastError = t.javaClass.simpleName; outcome = Outcome.FAILED }
        return true
    }

    /** Synchronous bootstrap (the worker, and tests). Applies only into a state that is still empty. */
    fun bootstrapNow(prefs: SharedPreferences, genAtStart: Long = localWriteGen.get()): Outcome {
        val t0 = System.nanoTime()
        try {
            val rows = fetch()
            val done = wall()
            outcome = when {
                rows == null -> { lastError = "FETCH_FAILED"; Outcome.FAILED }
                rows.length() == 0 -> { lastError = null; Outcome.CLOUD_EMPTY }
                else -> {
                    lastError = null
                    // anything written locally while the fetch was pending (an entry, an exit, a live mark) wins: a changed
                    // write generation catches entry -> exit back to an empty list, which the value alone cannot show
                    if (localWriteGen.get() != genAtStart || !isEmptyLocal(prefs.getString(KEY, "[]"))) Outcome.DISCARDED_LOCAL_WON
                    else { prefs.edit().putString(KEY, rows.toString()).commit(); Outcome.APPLIED }
                }
            }
            lastCompletedMs = done
        } catch (t: Throwable) {
            lastError = t.javaClass.simpleName; outcome = Outcome.FAILED; lastCompletedMs = wall()
        } finally { pending = false }
        if (outcome != Outcome.CLOUD_EMPTY) log(if (outcome == Outcome.FAILED) 'W' else 'I',
            "OPEN_TRADES_BOOTSTRAP: outcome=$outcome error=${lastError ?: "none"} ms=${(System.nanoTime() - t0) / 1_000_000}")
        return outcome
    }

    /** LOCAL: authoritative local positions. Otherwise the cloud question: PENDING, APPLIED, CLOUD_EMPTY (authoritative), FAILED (unknown). */
    fun state(prefs: SharedPreferences): JSONObject {
        val local = prefs.getString(KEY, "[]")
        val localCount = if (isEmptyLocal(local)) 0 else try { JSONArray(local).length() } catch (_: Exception) { 0 }
        val st = when {
            localCount > 0 -> "LOCAL"
            pending || outcome == Outcome.NONE -> "PENDING"
            outcome == Outcome.APPLIED -> "APPLIED"
            outcome == Outcome.CLOUD_EMPTY -> "CLOUD_EMPTY"
            outcome == Outcome.DISCARDED_LOCAL_WON -> "LOCAL"
            else -> "FAILED"
        }
        return JSONObject().put("schema", "open_trades_state_v1").put("state", st).put("local_count", localCount)
            .put("outcome", outcome.name).put("error", lastError ?: JSONObject.NULL)
            .put("attempted_ms", if (lastAttemptMs > 0) lastAttemptMs else JSONObject.NULL)
            .put("completed_ms", if (lastCompletedMs > 0) lastCompletedMs else JSONObject.NULL)
    }

    internal fun resetForTest() {
        outcome = Outcome.NONE; lastError = null; lastAttemptMs = Long.MIN_VALUE / 2; lastCompletedMs = 0L; pending = false; running.set(false)
        localWriteGen.set(0)
        wall = { System.currentTimeMillis() }
        fetch = { SupabaseClient.getOpenTradesOrNull() }
        runner = { executor.execute(it) }
    }
}
