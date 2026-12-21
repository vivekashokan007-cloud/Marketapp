package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Shared key-based non-blocking cache for remaining non-ML JS bridge getters that query Supabase
 * (`getClosedTrades`, `getConfig`, `getAllConfig`). `b551`'s `MLDisplayCache` continues to own ML getters.
 */
object BridgeAsyncCache {
    private class Entry(val json: String, val fetchedMs: Long)

    private val entries = ConcurrentHashMap<String, Entry>()
    private val lastAttemptMs = ConcurrentHashMap<String, Long>()
    private val inFlight = ConcurrentHashMap<String, AtomicBoolean>()

    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    private val executor = ThreadPoolExecutor(2, 2, 0L, TimeUnit.MILLISECONDS,
        ArrayBlockingQueue<Runnable>(16),
        { task -> Thread(task, "MR-BridgeAsyncCache").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } },
        ThreadPoolExecutor.AbortPolicy())
    @Volatile internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    private fun log(level: Char, msg: String) {
        try { LogBuffer.add(level, "RenderPath", msg) } catch (_: Throwable) {}
    }

    fun read(
        key: String,
        defaultJson: String,
        freshMs: Long = 60_000L,
        minAttemptGapMs: Long = 15_000L,
        fetcher: () -> String?
    ): String {
        if (!entries.containsKey(key) && inFlight.size >= 64) return defaultJson
        val e = entries[key]
        val now = wall()
        if (e == null || (now - e.fetchedMs) > freshMs) {
            requestRefresh(key, minAttemptGapMs, now, fetcher)
        }
        return e?.json ?: defaultJson
    }

    fun requestRefresh(
        key: String,
        minAttemptGapMs: Long = 15_000L,
        nowMs: Long = wall(),
        fetcher: () -> String?
    ): Boolean {
        val flag = inFlight.computeIfAbsent(key) { AtomicBoolean(false) }
        val prevAttempt = lastAttemptMs[key] ?: (Long.MIN_VALUE / 2)
        if (nowMs >= prevAttempt && (nowMs - prevAttempt) < minAttemptGapMs) return false
        if (!flag.compareAndSet(false, true)) return false
        lastAttemptMs[key] = nowMs
        try {
            runner(Runnable {
                try {
                    refreshNow(key, fetcher)
                } finally {
                    flag.set(false)
                }
            })
        } catch (t: Throwable) {
            flag.set(false)
            log('W', "BRIDGE_CACHE_SCHEDULE_FAILED: key=$key err=${t.javaClass.simpleName}")
            return false
        }
        return true
    }

    fun refreshNow(key: String, fetcher: () -> String?): Boolean {
        val t0 = System.nanoTime()
        return try {
            val payload = fetcher()
            if (payload == null) {
                log('W', "BRIDGE_CACHE_REFRESH_NULL: key=$key ms=${(System.nanoTime() - t0) / 1_000_000}")
                false
            } else {
                entries[key] = Entry(payload, wall())
                true
            }
        } catch (t: Throwable) {
            log('W', "BRIDGE_CACHE_REFRESH_FAILED: key=$key err=${t.javaClass.simpleName} ms=${(System.nanoTime() - t0) / 1_000_000}")
            false
        }
    }

    fun invalidate(key: String) {
        entries.remove(key)
        lastAttemptMs.remove(key)
    }

    fun invalidatePrefix(prefix: String) {
        entries.keys.filter { it.startsWith(prefix) }.forEach { entries.remove(it) }
        lastAttemptMs.keys.filter { it.startsWith(prefix) }.forEach { lastAttemptMs.remove(it) }
    }

    internal fun resetForTest() {
        entries.clear()
        lastAttemptMs.clear()
        inFlight.clear()
        wall = { System.currentTimeMillis() }
        runner = { executor.execute(it) }
    }
}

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
     * The state read the PWA's render actually makes (it no longer reads the rows). Reading it starts an asynchronous,
     * rate-limited refresh when nothing is known yet or the data is stale, so the debug count cannot stay UNKNOWN forever.
     */
    fun stateForConsumer(days: Int = 7): JSONObject {
        val e = entry; val now = wall()
        if (e == null || e.days != days || now - e.fetchedMs > FRESH_MS) requestRefresh(days, now)
        return state()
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
 * Open trades. LOCAL state (SharedPreferences "open_trades", written by the PWA, the brain and the position service through
 * [OpenTradesStore]) is authoritative whenever it is non-empty. Only when it is empty (a fresh install or cleared data) is the
 * cloud consulted, as a bootstrap, and in the background:
 *  - [read] returns the local value immediately, whatever it is;
 *  - one worker fetches `trades_v2 status=OPEN` through the existing SupabaseClient path, single-flight, rate-limited, with the
 *    store's write generation captured BEFORE the request;
 *  - the answer is applied by [OpenTradesStore.applyCloud], one critical section shared with every local writer: only if no
 *    local write happened since the request AND local state is empty. A local entry, exit or live mark written while the fetch
 *    was pending always wins (never merged over). Live P&L and control fields are produced locally by brain.py; Supabase holds
 *    only the entry snapshot, so it is a bootstrap for an empty local state and nothing more;
 *  - [state] says LOCAL / PENDING / APPLIED / CLOUD_EMPTY (the server answered empty: authoritative) / FAILED (unknown or the
 *    commit failed).
 */
object OpenTradesBootstrap {
    const val KEY = OpenTradesStore.KEY
    const val EMPTY_RECHECK_MS = 5L * 60_000
    const val FAILED_RETRY_MS = 60_000L

    enum class Outcome { NONE, APPLIED, CLOUD_EMPTY, CLOUD_ONLY_LOCALLY_CLOSED, DISCARDED_LOCAL_WON, FAILED }

    @Volatile private var outcome = Outcome.NONE
    @Volatile private var lastError: String? = null
    @Volatile private var lastAttemptMs = Long.MIN_VALUE / 2
    @Volatile private var lastCompletedMs = 0L
    @Volatile private var pending = false
    private val running = AtomicBoolean(false)

    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    /** Returns the OPEN rows, or null when the request failed (unknown; an empty array means the server said none). */
    @Volatile internal var fetch: () -> JSONArray? = { SupabaseClient.getOpenTradesOrNull() }
    private val executor by lazy { Executors.newSingleThreadExecutor { r -> Thread(r, "MR-OpenTradesBootstrap").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } } }
    @Volatile internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "RenderPath", msg) } catch (_: Throwable) {} }

    /** The bridge getter. Local first, always immediate, never the network. */
    fun read(prefs: SharedPreferences): String {
        val local = prefs.getString(KEY, "[]") ?: "[]"
        if (!OpenTradesStore.isEmptyLocal(local)) return local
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
        // Codex R3: the generation is captured at ENQUEUE time, not when the worker runs: a local entry or exit between queuing
        // and answering (which can leave the list empty again) must discard the answer.
        val genAtEnqueue = OpenTradesStore.generation()
        try { runner(Runnable { try { bootstrapNow(prefs, genAtEnqueue) } finally { running.set(false) } }) }
        catch (t: Throwable) { running.set(false); pending = false; lastError = t.javaClass.simpleName; outcome = Outcome.FAILED }
        return true
    }

    /** Synchronous bootstrap (the worker, and tests): fetch outside any lock, then the store's atomic check-and-apply. */
    fun bootstrapNow(prefs: SharedPreferences, genAtRequest: Long = OpenTradesStore.generation()): Outcome {
        val t0 = System.nanoTime()
        try {
            val r = OpenTradesStore.bootstrapFromCloud(prefs, genAtRequest) { fetch() }
            lastError = when (r) { OpenTradesStore.Cloud.UNKNOWN -> "FETCH_FAILED"; OpenTradesStore.Cloud.FAILED_PERSIST -> "PERSIST_FAILED"; else -> null }
            outcome = when (r) {
                OpenTradesStore.Cloud.APPLIED -> Outcome.APPLIED
                OpenTradesStore.Cloud.CLOUD_EMPTY -> Outcome.CLOUD_EMPTY
                OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED -> Outcome.CLOUD_ONLY_LOCALLY_CLOSED
                OpenTradesStore.Cloud.DISCARDED_LOCAL_WON -> Outcome.DISCARDED_LOCAL_WON
                OpenTradesStore.Cloud.UNKNOWN, OpenTradesStore.Cloud.FAILED_PERSIST -> Outcome.FAILED
            }
        } catch (t: Throwable) {
            lastError = t.javaClass.simpleName; outcome = Outcome.FAILED
        } finally { lastCompletedMs = wall(); pending = false }
        if (outcome != Outcome.CLOUD_EMPTY && outcome != Outcome.CLOUD_ONLY_LOCALLY_CLOSED) log(if (outcome == Outcome.FAILED) 'W' else 'I',
            "OPEN_TRADES_BOOTSTRAP: outcome=$outcome error=${lastError ?: "none"} ms=${(System.nanoTime() - t0) / 1_000_000}")
        return outcome
    }

    /** LOCAL: authoritative local positions. Otherwise the cloud question: PENDING, APPLIED, CLOUD_EMPTY (authoritative), FAILED (unknown). */
    fun state(prefs: SharedPreferences): JSONObject {
        val local = prefs.getString(KEY, "[]")
        val localCount = if (OpenTradesStore.isEmptyLocal(local)) 0 else try { JSONArray(local).length() } catch (_: Exception) { 0 }
        val st = when {
            localCount > 0 -> "LOCAL"
            pending || outcome == Outcome.NONE -> "PENDING"
            outcome == Outcome.APPLIED -> "APPLIED"
            outcome == Outcome.CLOUD_EMPTY || outcome == Outcome.CLOUD_ONLY_LOCALLY_CLOSED -> "CLOUD_EMPTY"   // nothing eligible remains: authoritative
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
        OpenTradesStore.resetForTest()
        wall = { System.currentTimeMillis() }
        fetch = { SupabaseClient.getOpenTradesOrNull() }
        runner = { executor.execute(it) }
    }
}
