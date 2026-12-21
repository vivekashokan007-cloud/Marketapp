package com.marketradar.app

import android.os.SystemClock
import org.json.JSONObject
import org.json.JSONTokener
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

/** Published display snapshots. Blocking loaders run outside the cache monitor. */
object MLDisplayCache {
    private const val FRESH_MS = 90_000L
    private const val RETRY_MS = 30_000L
    private class Entry(val scope: String) {
        var data: Any? = null
        var fetchedMs = 0L
        var attemptedMs = Long.MIN_VALUE / 2
        var pending = false
        var error: String? = null
        var revision = 0
        var publishedState = ""
        var snapshot = ""
        var metadata = ""
    }
    private val entries = mutableMapOf<String, Entry>()
    private val executor = ThreadPoolExecutor(1, 1, 0L, TimeUnit.MILLISECONDS,
        ArrayBlockingQueue<Runnable>(12),
        { task -> Thread(task, "MR-MLDisplay").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } },
        ThreadPoolExecutor.AbortPolicy())
    internal var clock: () -> Long = { SystemClock.elapsedRealtime() }
    internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    @Synchronized
    fun read(key: String, scope: String, includeData: Boolean = true, load: () -> String): String {
        val now = clock()
        val entry = entries[key]?.takeIf { it.scope == scope }
            ?: Entry(scope).also { entries[key] = it }
        val stale = entry.data == null || now - entry.fetchedMs >= FRESH_MS
        if (stale && now - entry.attemptedMs >= RETRY_MS && !entry.pending) {
            entry.pending = true
            entry.attemptedMs = now
            publish(entry)
            try {
                runner(Runnable {
                    try {
                        val data = JSONTokener(load()).nextValue()
                        require(data is JSONObject || data is org.json.JSONArray) { "INVALID_DISPLAY_DATA" }
                        if (data is JSONObject) {
                            check(!data.has("error") && data.opt("ok") != false) { "DISPLAY_DATA_UNAVAILABLE" }
                        }
                        synchronized(this) {
                            entry.data = data
                            entry.fetchedMs = clock()
                            entry.error = null
                        }
                    } catch (error: Exception) {
                        synchronized(this) { entry.error = error.javaClass.simpleName }
                    } finally {
                        synchronized(this) {
                            entry.pending = false
                            publish(entry)
                        }
                    }
                })
            } catch (error: Exception) {
                entry.pending = false
                entry.error = error.javaClass.simpleName
                publish(entry)
            }
        }
        if (entry.snapshot.isEmpty() || entry.publishedState != state(entry)) publish(entry)
        return if (includeData) entry.snapshot else entry.metadata
    }

    private fun state(entry: Entry): String = when {
        entry.data == null && entry.error != null -> "FAILED"
        entry.data == null -> "UNKNOWN"
        entry.error != null || clock() - entry.fetchedMs >= FRESH_MS -> "STALE"
        else -> "FRESH"
    }

    private fun publish(entry: Entry) {
        entry.revision++
        entry.publishedState = state(entry)
        val envelope = JSONObject().put("schema", "ml_display_v1").put("scope", entry.scope)
            .put("state", entry.publishedState).put("refreshing", entry.pending)
            .put("revision", entry.revision).put("error", entry.error ?: JSONObject.NULL)
        entry.metadata = envelope.toString()
        entry.snapshot = envelope.put("data", entry.data ?: JSONObject.NULL).toString()
    }

    @Synchronized internal fun resetForTest() { entries.clear() }
}
