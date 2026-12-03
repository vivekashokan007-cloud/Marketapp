package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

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
 *
 * Codex R3 (a stale OPEN row after a manual Paper close). Emptiness plus an unchanged generation is not enough: when the LAST
 * position is closed the local list is empty, and Supabase can still return that trade as OPEN while its CLOSED update is
 * pending or failed. A cloud answer is therefore also filtered by the local CLOSE DECISION, visible to the same guard by trade id:
 *  - a REMOVAL tombstone, written in the SAME commit as the list that removed the trade (so it exists before any render can
 *    request a bootstrap, and survives a restart; it is cleared when the id is written back; 48 h, bounded);
 *  - the durable closed-trade ledger (`closed_trades` and `pending_closed_trades`, the latter kept until the server shows the
 *    close, so a pending or failed remote close keeps the id excluded);
 *  - the Rule B / manual arbitration ledger: EXIT_FILLED and MANUAL_CLOSED (the existing arbitration is only read, never changed;
 *    UNRESOLVED means the position is still open and is not excluded).
 * Excluded ids are dropped from the answer even inside a mixed list; the remaining genuine rows still recover.
 */
object OpenTradesStore {
    const val KEY = "open_trades"

    enum class Write { UNCHANGED, WRITTEN, FAILED }
    enum class Cloud { APPLIED, CLOUD_EMPTY, DISCARDED_LOCAL_WON, ALL_LOCALLY_CLOSED, UNKNOWN, FAILED_PERSIST }

    const val TOMBSTONE_KEY = "open_trades_removed_v1"
    const val TOMBSTONE_TTL_MS = 48L * 3600 * 1000
    const val TOMBSTONE_MAX = 200

    private val lock = Any()
    private val gen = java.util.concurrent.atomic.AtomicLong(0)

    @Volatile private var ruleBDir: File? = null
    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }

    /** Process start (MarketRadarApp): lets the guard read the Rule B / manual close arbitration ledger. */
    fun install(filesDir: File) { ruleBDir = EvExperiment.stateDir(filesDir) }

    /** Test seam: runs INSIDE the critical section, after the final check and before the cloud commit. */
    @Volatile internal var insideApplyHook: (() -> Unit)? = null

    fun generation(): Long = gen.get()

    internal fun isEmptyLocal(raw: String?): Boolean {
        if (raw.isNullOrBlank()) return true
        return try { JSONArray(raw).length() == 0 } catch (_: Exception) { true }   // unparseable = no usable local state, as before
    }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "OpenTrades", msg) } catch (_: Throwable) {} }

    private fun idsOf(raw: String?): Set<String> = try {
        val a = JSONArray(raw ?: "[]")
        (0 until a.length()).mapNotNull { a.optJSONObject(it)?.optString("id")?.trim()?.takeIf { id -> id.isNotEmpty() } }.toSet()
    } catch (_: Exception) { emptySet() }

    private fun loadTombstones(prefs: SharedPreferences, now: Long): JSONObject {
        val t = try { JSONObject(prefs.getString(TOMBSTONE_KEY, "{}") ?: "{}") } catch (_: Exception) { JSONObject() }
        val dead = t.keys().asSequence().filter { now - t.optLong(it, 0L) > TOMBSTONE_TTL_MS }.toList()
        dead.forEach { t.remove(it) }
        return t
    }

    /**
     * One commit of the list AND its removal tombstones (ids that were in [last] and are not in [next]; ids written back are
     * cleared). Caller holds [lock]. Returns false if the commit failed (nothing changed).
     */
    private fun commitList(prefs: SharedPreferences, last: String?, next: String): Boolean {
        val now = wall()
        val tomb = loadTombstones(prefs, now)
        val prev = idsOf(last); val nxt = idsOf(next)
        (prev - nxt).forEach { tomb.put(it, now) }
        nxt.forEach { tomb.remove(it) }
        if (tomb.length() > TOMBSTONE_MAX) {
            tomb.keys().asSequence().map { it to tomb.optLong(it, 0L) }.sortedBy { it.second }.take(tomb.length() - TOMBSTONE_MAX).toList().forEach { tomb.remove(it.first) }
        }
        return prefs.edit().putString(KEY, next).putString(TOMBSTONE_KEY, tomb.toString()).commit()
    }

    /** Ids the LOCAL side has decided are closed (or removed) while the cloud may still say OPEN. Caller holds [lock]. */
    internal fun closeDecisionIds(prefs: SharedPreferences): Set<String> {
        val out = HashSet<String>()
        val now = wall()
        loadTombstones(prefs, now).keys().forEach { out.add(it) }
        for (key in listOf(ClosedTradeLedger.CLOSED_TRADES_PREF, ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF)) out.addAll(idsOf(prefs.getString(key, "[]")))
        ruleBDir?.let { dir ->
            try {
                val trades = RuleBFillLedger.load(dir).optJSONObject("trades")
                trades?.keys()?.forEach { id -> if (trades.optJSONObject(id)?.optString("state") in setOf("EXIT_FILLED", "MANUAL_CLOSED")) out.add(id) }
            } catch (_: Throwable) { /* an unreadable ledger must not block recovery of unrelated positions */ }
        }
        return out
    }

    /** The PWA's whole-list write. Atomic with the cloud check-and-apply. */
    fun write(prefs: SharedPreferences, json: String): Write = synchronized(lock) {
        val last = prefs.getString(KEY, "")
        if (json == last) return Write.UNCHANGED
        if (!commitList(prefs, last, json)) {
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
        if (!commitList(prefs, cur, next)) {
            log('E', "OPEN_TRADES_WRITE_FAILED: source=service bytes=${next.length}")
            return Write.FAILED
        }
        gen.incrementAndGet()
        Write.WRITTEN
    }

    /**
     * Apply an already-fetched cloud answer. [genAtRequest] must have been captured BEFORE the request was queued (enqueue time):
     * a local entry or exit between queuing and answering must discard it. Rows whose id the local side has decided is closed are
     * dropped even inside a mixed list; if nothing eligible remains the answer is [Cloud.ALL_LOCALLY_CLOSED].
     */
    fun applyCloud(prefs: SharedPreferences, genAtRequest: Long, rows: JSONArray?): Cloud = synchronized(lock) {
        if (rows == null) return Cloud.UNKNOWN
        if (rows.length() == 0) return Cloud.CLOUD_EMPTY
        if (gen.get() != genAtRequest || !isEmptyLocal(prefs.getString(KEY, "[]"))) return Cloud.DISCARDED_LOCAL_WON
        val excluded = closeDecisionIds(prefs)
        val eligible = JSONArray()
        for (i in 0 until rows.length()) {
            val row = rows.optJSONObject(i)
            val id = row?.optString("id")?.trim().orEmpty()
            if (id.isEmpty() || id !in excluded) eligible.put(rows.get(i))
        }
        if (eligible.length() == 0) {
            log('I', "OPEN_TRADES_CLOUD_ROWS_EXCLUDED: rows=${rows.length()} reason=local_close_decision")
            return Cloud.ALL_LOCALLY_CLOSED
        }
        if (eligible.length() < rows.length()) log('I', "OPEN_TRADES_CLOUD_ROWS_FILTERED: kept=${eligible.length()} excluded=${rows.length() - eligible.length()}")
        insideApplyHook?.invoke()
        if (!prefs.edit().putString(KEY, eligible.toString()).commit()) {
            log('E', "OPEN_TRADES_WRITE_FAILED: source=cloud_bootstrap bytes=${eligible.toString().length}")
            return Cloud.FAILED_PERSIST
        }
        gen.incrementAndGet()
        Cloud.APPLIED
    }

    /**
     * Fetch (outside the lock), then check-and-apply atomically. An exception or null is UNKNOWN. [genAtRequest] defaults to the
     * generation NOW (the service calls this synchronously); a queued caller passes the generation captured when it enqueued.
     */
    fun bootstrapFromCloud(prefs: SharedPreferences, genAtRequest: Long = gen.get(), fetch: () -> JSONArray?): Cloud {
        val rows = try { fetch() } catch (_: Throwable) { null }
        return applyCloud(prefs, genAtRequest, rows)
    }

    internal fun resetForTest() { gen.set(0); insideApplyHook = null; ruleBDir = null; wall = { System.currentTimeMillis() } }
}
