package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray

/**
 * Post-b549 (Codex "bridge correction R2", blocking item 1): the single guarded path for every LOCAL write of `open_trades`.
 *
 * The earlier design checked "local state is still empty and no local write since the request" and then committed the cloud
 * answer as separate steps, and each local writer committed first and bumped a counter afterwards. A local entry committed in
 * the gap was overwritten by the late cloud list (reproduced by Codex with a paused thread), and the gap cannot be bounded: a
 * thread can be descheduled inside it.
 *
 * Now ONE short critical section ([lock]) covers, for every writer, the whole of: read the current value, decide, commit, and
 * bump the generation. Network activity never happens inside it: the cloud answer is fetched first (with the generation
 * captured BEFORE the request), and only the check-and-apply runs under the lock.
 *  - [write]: the PWA's whole-list write (setOpenTrades).
 *  - [update]: the service's read-modify-write of live marks; the transform runs on the CURRENT value inside the lock (CPU only),
 *    so a stale copied list can never overwrite a concurrent entry or exit.
 *  - [applyCloud] / [bootstrapFromCloud]: a cloud answer is applied only if no local write happened since the request AND local
 *    state is empty; an unknown answer (null) changes nothing.
 * A commit that fails does not bump the generation and is reported, never claimed as applied. (A whole-state cloud restore
 * replaces the preferences file in its own transaction outside this lock; it is not covered here.)
 */
object OpenTradesStore {
    const val KEY = "open_trades"

    enum class Write { UNCHANGED, WRITTEN, FAILED }
    enum class Cloud { APPLIED, CLOUD_EMPTY, DISCARDED_LOCAL_WON, UNKNOWN, FAILED_PERSIST }

    private val lock = Any()
    private val gen = java.util.concurrent.atomic.AtomicLong(0)

    /** Test seam: runs INSIDE the critical section, after the final check and before the cloud commit. */
    @Volatile internal var insideApplyHook: (() -> Unit)? = null

    fun generation(): Long = gen.get()

    internal fun isEmptyLocal(raw: String?): Boolean {
        if (raw.isNullOrBlank()) return true
        return try { JSONArray(raw).length() == 0 } catch (_: Exception) { true }   // unparseable = no usable local state, as before
    }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "OpenTrades", msg) } catch (_: Throwable) {} }

    /** The PWA's whole-list write. Atomic with the cloud check-and-apply. */
    fun write(prefs: SharedPreferences, json: String): Write = synchronized(lock) {
        val last = prefs.getString(KEY, "")
        if (json == last) return Write.UNCHANGED
        if (!prefs.edit().putString(KEY, json).commit()) {
            log('E', "OPEN_TRADES_WRITE_FAILED: source=pwa bytes=${json.length}")
            return Write.FAILED
        }
        gen.incrementAndGet()
        Write.WRITTEN
    }

    /**
     * Read-modify-write on the CURRENT value. [transform] returns the new value, or null for "no change"; it runs inside the
     * lock, so keep it to CPU work (no network, no waiting). An exception from it propagates and nothing is written.
     */
    fun update(prefs: SharedPreferences, transform: (String) -> String?): Write = synchronized(lock) {
        val cur = prefs.getString(KEY, "[]") ?: "[]"
        val next = transform(cur) ?: return Write.UNCHANGED
        if (next == cur) return Write.UNCHANGED
        if (!prefs.edit().putString(KEY, next).commit()) {
            log('E', "OPEN_TRADES_WRITE_FAILED: source=service bytes=${next.length}")
            return Write.FAILED
        }
        gen.incrementAndGet()
        Write.WRITTEN
    }

    /** Apply an already-fetched cloud answer. [genAtRequest] must have been captured BEFORE the request started. */
    fun applyCloud(prefs: SharedPreferences, genAtRequest: Long, rows: JSONArray?): Cloud = synchronized(lock) {
        if (rows == null) return Cloud.UNKNOWN
        if (rows.length() == 0) return Cloud.CLOUD_EMPTY
        if (gen.get() != genAtRequest || !isEmptyLocal(prefs.getString(KEY, "[]"))) return Cloud.DISCARDED_LOCAL_WON
        insideApplyHook?.invoke()
        if (!prefs.edit().putString(KEY, rows.toString()).commit()) {
            log('E', "OPEN_TRADES_WRITE_FAILED: source=cloud_bootstrap bytes=${rows.toString().length}")
            return Cloud.FAILED_PERSIST
        }
        gen.incrementAndGet()
        Cloud.APPLIED
    }

    /** Fetch (outside the lock, generation captured first), then check-and-apply atomically. An exception or null is UNKNOWN. */
    fun bootstrapFromCloud(prefs: SharedPreferences, fetch: () -> JSONArray?): Cloud {
        val g = gen.get()
        val rows = try { fetch() } catch (_: Throwable) { null }
        return applyCloud(prefs, g, rows)
    }

    internal fun resetForTest() { gen.set(0); insideApplyHook = null }
}
