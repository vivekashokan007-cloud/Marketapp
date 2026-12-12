package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * The single guarded path for every LOCAL write of `open_trades` (and of the close decisions that protect it).
 *
 * History. Post-b549 R2 (Codex "bridge correction R2", blocking item 1): one short critical section ([lock]) covers, for every
 * writer, the whole of: read the current value, decide, commit, and bump the generation. Network activity never happens inside
 * it: a cloud answer is fetched first (with the generation captured BEFORE the request) and only the check-and-apply runs under
 * the lock. R3: a cloud answer is also filtered by the local CLOSE DECISION by trade id. R3-lite (this revision): see below.
 *
 * ## Commands, not snapshots (Codex R3-lite)
 * A whole-list write cannot tell an intentional removal from a stale or empty JS snapshot, so a passive startup/resume write of an
 * older copy could delete a late-recovered position and (worse) leave a "closed" marker behind. The PWA therefore uses explicit,
 * ID-scoped commands, each acknowledged with a typed [Ack]:
 *  - [upsert]  a NEW entry (or a refresh of one id). Refused for an id the local side has closed (removal marker, closed ledger,
 *              Rule B / manual terminal state): nothing is written.
 *  - [restore] an ALLOWED ROLLBACK of a removal (a manual close that was not recorded, a recovered acceptance). Refused when a
 *              DURABLE close exists (closed-trade ledger, pending ledger, Rule B EXIT_FILLED / MANUAL_CLOSED); it clears only a
 *              bare removal marker, because a marker alone is not a close that was recorded anywhere else.
 *  - [remove]  an INTENTIONAL close/removal. The only operation that creates a removal marker, in the SAME commit as the list that
 *              drops the trade; it creates the marker even when the row is absent (the cloud may still say OPEN).
 *  - [recordClosed] the close record (ledgers) and the removal in ONE commit.
 * The legacy whole-list [write] (`setOpenTrades`, kept for an older PWA) is now INSERT-ONLY: it adds ids that are not present and
 * not closed, never overwrites a present row (so a stale copy cannot revert the service's live marks), never removes anything and
 * never creates or clears a marker. Normal UI synchronization therefore cannot clear or create a close decision.
 *
 * ## Durable close
 * A close is durable when its commit returned true: [remove] (marker + list), or [recordClosed] (ledgers + marker + list) in one
 * `commit()`. A failed commit returns [Outcome.FAILED_PERSIST] and is reported, never claimed. Android applies an editor to the
 * in-memory map BEFORE the disk write and leaves it there if the write fails, so [commitEdits] reverts the memory to the previous
 * values after a failed commit (otherwise the failed edit would look committed to every later reader, and a later unrelated
 * successful write would persist it). After such a failure, a restart shows the position still open natively (never a silent,
 * unacknowledged close); the PWA keeps retrying and shows the failure.
 *
 * ## Rule B / manual arbitration ledger
 * It is READ ONLY here and never inside [lock]: [RuleBFillLedger.terminalClosedSnapshot] reads without taking the ledger's lock and
 * without side effects (an unreadable file is reported, not renamed), bounded by size, and consistency is a revision compare made
 * under the store lock (a counter read; no I/O). A change between the read and the lock is retried a few times and otherwise the
 * command returns [Outcome.CONTENDED] / [Cloud.UNKNOWN] and changes nothing. An unreadable ledger contributes no ids (unrelated
 * positions must still recover) and is reported in the ack detail.
 *
 * Checkpoint activation excludes preference commits through RestoreWriteGate.
 */
object OpenTradesStore {
    const val KEY = "open_trades"

    enum class Write { UNCHANGED, WRITTEN, FAILED }
    enum class Cloud { APPLIED, CLOUD_EMPTY, DISCARDED_LOCAL_WON, ALL_LOCALLY_CLOSED, UNKNOWN, FAILED_PERSIST }

    /** Result of an ID-scoped command. [ok] is true only when the requested end state holds and is committed. */
    enum class Outcome { APPLIED, UNCHANGED, REFUSED_CLOSED, REFUSED_DURABLE_CLOSE, REJECTED_INVALID, FAILED_PERSIST, CONTENDED }

    class Ack(val outcome: Outcome, val id: String?, val detail: String? = null, val rows: Int? = null) {
        val ok: Boolean get() = outcome == Outcome.APPLIED || outcome == Outcome.UNCHANGED
        fun toJson(): String = JSONObject().put("ok", ok).put("outcome", outcome.name).put("id", id ?: JSONObject.NULL)
            .put("detail", detail ?: JSONObject.NULL).put("rows", rows ?: JSONObject.NULL).toString()
    }

    const val TOMBSTONE_KEY = "open_trades_removed_v1"
    const val TOMBSTONE_TTL_MS = 48L * 3600 * 1000
    const val TOMBSTONE_MAX = 200
    const val MAX_ROW_CHARS = 256 * 1024
    const val MAX_ROWS = 200
    private const val RULE_B_ATTEMPTS = 3

    private val lock = Any()
    private val gen = java.util.concurrent.atomic.AtomicLong(0)

    @Volatile private var ruleBDir: File? = null
    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }

    /** Process start (MarketRadarApp): lets the guard read the Rule B / manual close arbitration ledger. */
    fun install(filesDir: File) { ruleBDir = EvExperiment.stateDir(filesDir) }

    /** Test seam: runs INSIDE the critical section, after the final check and before the cloud commit. */
    @Volatile internal var insideApplyHook: (() -> Unit)? = null

    /** Test seam: runs OUTSIDE the lock, after the Rule B snapshot was read and before the lock is taken. */
    @Volatile internal var afterRuleBReadHook: (() -> Unit)? = null

    fun generation(): Long = gen.get()

    internal fun isEmptyLocal(raw: String?): Boolean {
        if (raw.isNullOrBlank()) return true
        return try { JSONArray(raw).length() == 0 } catch (_: Exception) { true }   // unparseable = no usable local state, as before
    }

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "OpenTrades", msg) } catch (_: Throwable) {} }

    private fun rowId(row: JSONObject?): String = row?.opt("id")?.takeIf { it != JSONObject.NULL }?.toString()?.trim().orEmpty()

    private fun idsOf(raw: String?): Set<String> = try {
        val a = JSONArray(raw ?: "[]")
        (0 until a.length()).mapNotNull { rowId(a.optJSONObject(it)).takeIf { id -> id.isNotEmpty() } }.toSet()
    } catch (_: Exception) { emptySet() }

    private fun parseList(raw: String?): JSONArray = try { JSONArray(raw ?: "[]") } catch (_: Exception) { JSONArray() }

    private fun loadTombstones(prefs: SharedPreferences, now: Long): JSONObject {
        val t = try { JSONObject(prefs.getString(TOMBSTONE_KEY, "{}") ?: "{}") } catch (_: Exception) { JSONObject() }
        val dead = t.keys().asSequence().filter { now - t.optLong(it, 0L) > TOMBSTONE_TTL_MS }.toList()
        dead.forEach { t.remove(it) }
        return t
    }

    private fun boundTombstones(tomb: JSONObject) {
        if (tomb.length() > TOMBSTONE_MAX) {
            tomb.keys().asSequence().map { it to tomb.optLong(it, 0L) }.sortedBy { it.second }.take(tomb.length() - TOMBSTONE_MAX).toList().forEach { tomb.remove(it.first) }
        }
    }

    /**
     * ONE editor for [edits] (key to value, null = remove). Caller holds [lock]. Returns false if the commit failed: Android has
     * then already applied the edits to its in-memory map, so the previous values are put back (best effort; the memory is
     * restored even if this second disk write also fails, because memory is updated before the disk write), and nothing is
     * claimed as written.
     */
    internal fun onCheckpointActivation() { gen.incrementAndGet() }

    private fun commitEdits(prefs: SharedPreferences, source: String, edits: List<Pair<String, String?>>): Boolean {
        val previous = edits.map { (k, _) -> k to (if (prefs.contains(k)) prefs.getString(k, null) else null) }
        val ok = try {
            val ed = prefs.edit()
            edits.forEach { (k, v) -> if (v == null) ed.remove(k) else ed.putString(k, v) }
            ed.commit()
        } catch (_: Throwable) { false }
        if (ok) return true
        try {
            val back = prefs.edit()
            previous.forEach { (k, v) -> if (v == null) back.remove(k) else back.putString(k, v) }
            back.commit()
        } catch (_: Throwable) { /* memory is already restored by the editor application; nothing more can be done */ }
        log('E', "OPEN_TRADES_WRITE_FAILED: source=$source keys=${edits.joinToString(",") { it.first }} reverted=true")
        return false
    }

    private fun ledgerIds(prefs: SharedPreferences): Set<String> {
        val out = HashSet<String>()
        for (key in listOf(ClosedTradeLedger.CLOSED_TRADES_PREF, ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF)) out.addAll(idsOf(prefs.getString(key, "[]")))
        return out
    }

    /**
     * Runs [body] inside the critical section with a Rule B snapshot that is known to be current. The file read happens BEFORE
     * the lock is taken; inside it only the revision counter is compared. Null = the ledger kept changing (nothing was done).
     */
    private fun <T> guarded(body: (ruleB: Set<String>, ruleBReadable: Boolean) -> T): T? =
        RestoreWriteGate.write(null) { withCurrentLedger(body) }

    private fun <T> withCurrentLedger(body: (ruleB: Set<String>, ruleBReadable: Boolean) -> T): T? {
        val dir = ruleBDir
        repeat(RULE_B_ATTEMPTS) {
            val snap = if (dir == null) null else RuleBFillLedger.terminalClosedSnapshot(dir)
            afterRuleBReadHook?.invoke()
            synchronized(lock) {
                if (snap == null || snap.revision == RuleBFillLedger.revision()) return body(snap?.ids ?: emptySet(), snap?.readable ?: true)
            }
        }
        log('W', "OPEN_TRADES_RULE_B_LEDGER_BUSY: attempts=$RULE_B_ATTEMPTS")
        return null
    }

    /** Ids the LOCAL side has decided are closed (or removed) while the cloud may still say OPEN. Caller holds [lock]. */
    private fun closeDecisionIds(prefs: SharedPreferences, ruleB: Set<String>): Set<String> {
        val out = HashSet<String>()
        loadTombstones(prefs, wall()).keys().forEach { out.add(it) }
        out.addAll(ledgerIds(prefs))
        out.addAll(ruleB)
        return out
    }

    /** Test/diagnostic view of [closeDecisionIds] with a fresh Rule B read. */
    internal fun closeDecisionIds(prefs: SharedPreferences): Set<String> =
        guarded { ruleB, _ -> closeDecisionIds(prefs, ruleB) } ?: emptySet()

    // ---- ID-scoped commands -------------------------------------------------------------------------------------------

    /** A NEW entry or a refresh of one id. Refused for an id with ANY local close decision. */
    fun upsert(prefs: SharedPreferences, rowJson: String): Ack = enter(prefs, rowJson, restore = false)

    /** An ALLOWED ROLLBACK of a removal. Refused when a durable close exists; clears a bare removal marker. */
    fun restore(prefs: SharedPreferences, rowJson: String): Ack = enter(prefs, rowJson, restore = true)

    private fun enter(prefs: SharedPreferences, rowJson: String, restore: Boolean): Ack {
        if (rowJson.length > MAX_ROW_CHARS) return Ack(Outcome.REJECTED_INVALID, null, "ROW_TOO_LARGE")
        val row = try { JSONObject(rowJson) } catch (_: Exception) { return Ack(Outcome.REJECTED_INVALID, null, "ROW_NOT_JSON_OBJECT") }
        val id = rowId(row)
        if (id.isEmpty()) return Ack(Outcome.REJECTED_INVALID, null, "ROW_HAS_NO_ID")
        val source = if (restore) "restore" else "upsert"
        return guarded { ruleB, ruleBReadable ->
            val now = wall()
            val tomb = loadTombstones(prefs, now)
            val durable = ledgerIds(prefs) + ruleB
            val rbNote = if (ruleBReadable) null else "RULE_B_LEDGER_UNREADABLE"
            if (id in durable) return@guarded Ack(if (restore) Outcome.REFUSED_DURABLE_CLOSE else Outcome.REFUSED_CLOSED, id, listOfNotNull("DURABLE_CLOSE", rbNote).joinToString(";"))
            if (!restore && tomb.has(id)) return@guarded Ack(Outcome.REFUSED_CLOSED, id, listOfNotNull("REMOVAL_MARKER", rbNote).joinToString(";"))
            val cur = prefs.getString(KEY, "[]") ?: "[]"
            val list = parseList(cur)
            val next = JSONArray()
            var replaced = false
            for (i in 0 until list.length()) {
                val r = list.opt(i)
                if (r is JSONObject && rowId(r) == id) { if (!replaced) { next.put(row); replaced = true } } else next.put(r)
            }
            if (!replaced) next.put(row)
            if (next.length() > MAX_ROWS) return@guarded Ack(Outcome.REJECTED_INVALID, id, "TOO_MANY_ROWS")
            val nextRaw = next.toString()
            val markerCleared = restore && tomb.has(id)
            if (markerCleared) tomb.remove(id)
            if (nextRaw == cur && !markerCleared) return@guarded Ack(Outcome.UNCHANGED, id, rbNote, next.length())
            val edits = mutableListOf<Pair<String, String?>>(KEY to nextRaw)
            if (markerCleared) edits.add(TOMBSTONE_KEY to tomb.toString())
            if (!commitEdits(prefs, source, edits)) return@guarded Ack(Outcome.FAILED_PERSIST, id, rbNote)
            if (nextRaw != cur) gen.incrementAndGet()   // the generation tracks changes of the LIST (a marker alone is read at apply time)
            Ack(Outcome.APPLIED, id, listOfNotNull(if (markerCleared) "REMOVAL_MARKER_CLEARED" else null, rbNote).joinToString(";").ifEmpty { null }, next.length())
        } ?: Ack(Outcome.CONTENDED, id, "RULE_B_LEDGER_BUSY")
    }

    /** An INTENTIONAL close/removal of one id: the list and the removal marker in ONE commit (marker even if the row is absent). */
    fun remove(prefs: SharedPreferences, idRaw: String): Ack =
        RestoreWriteGate.write(Ack(Outcome.CONTENDED, null, "RESTORE_IN_PROGRESS")) { removeLocked(prefs, idRaw) }

    private fun removeLocked(prefs: SharedPreferences, idRaw: String): Ack {
        val id = idRaw.trim()
        if (id.isEmpty() || id.length > 128) return Ack(Outcome.REJECTED_INVALID, null, "ID_INVALID")
        synchronized(lock) {
            val now = wall()
            val tomb = loadTombstones(prefs, now)
            val cur = prefs.getString(KEY, "[]") ?: "[]"
            val list = parseList(cur)
            val next = JSONArray()
            var present = false
            for (i in 0 until list.length()) {
                val r = list.opt(i)
                if (r is JSONObject && rowId(r) == id) present = true else next.put(r)
            }
            if (!present && tomb.has(id)) return Ack(Outcome.UNCHANGED, id, "ALREADY_REMOVED", list.length())
            tomb.put(id, now)
            boundTombstones(tomb)
            val edits = mutableListOf<Pair<String, String?>>(TOMBSTONE_KEY to tomb.toString())
            if (present) edits.add(KEY to next.toString())
            if (!commitEdits(prefs, "remove", edits)) return Ack(Outcome.FAILED_PERSIST, id)
            if (present) gen.incrementAndGet()
            return Ack(Outcome.APPLIED, id, if (present) null else "ROW_ABSENT_MARKER_WRITTEN", next.length())
        }
    }

    /**
     * The close record (closed-trade ledger and its pending journal) AND the removal of the trade from the open list with its
     * marker, in ONE commit under the same lock: a close can neither be recorded without leaving the open list, nor leave the list
     * without being recorded. False = nothing was recorded (invalid payload or a failed commit; the latter reverted).
     */
    fun recordClosed(prefs: SharedPreferences, closedJson: String): Boolean =
        RestoreWriteGate.write(false) { recordClosedLocked(prefs, closedJson) }

    private fun recordClosedLocked(prefs: SharedPreferences, closedJson: String): Boolean = synchronized(lock) {
        val id = try { rowId(JSONObject(closedJson)) } catch (_: Exception) { "" }
        val rec = ClosedTradeLedger.record(
            prefs.getString(ClosedTradeLedger.CLOSED_TRADES_PREF, "[]"),
            prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]"),
            closedJson
        ) ?: return false
        val now = wall()
        val tomb = loadTombstones(prefs, now)
        val list = parseList(prefs.getString(KEY, "[]"))
        val next = JSONArray()
        var present = false
        for (i in 0 until list.length()) {
            val r = list.opt(i)
            if (r is JSONObject && rowId(r) == id) present = true else next.put(r)
        }
        tomb.put(id, now)
        boundTombstones(tomb)
        val edits = mutableListOf<Pair<String, String?>>(
            ClosedTradeLedger.CLOSED_TRADES_PREF to rec.closedTradesJson,
            ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF to rec.pendingTradesJson,
            TOMBSTONE_KEY to tomb.toString(),
        )
        if (present) edits.add(KEY to next.toString())
        if (!commitEdits(prefs, "record_closed", edits)) return false
        if (present) gen.incrementAndGet()
        true
    }

    /** `setClosedTrades` (the PWA's unacknowledged closed list) under the same lock as [recordClosed], so neither loses the other's update. */
    fun mergeClosedUnacknowledged(prefs: SharedPreferences, json: String): Boolean =
        RestoreWriteGate.write(false) { mergeClosedUnacknowledgedLocked(prefs, json) }

    private fun mergeClosedUnacknowledgedLocked(prefs: SharedPreferences, json: String): Boolean = synchronized(lock) {
        val reconciled = ClosedTradeLedger.mergeUnacknowledged(json, prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]")) ?: return false
        commitEdits(prefs, "set_closed_trades", listOf(
            ClosedTradeLedger.CLOSED_TRADES_PREF to reconciled.closedTradesJson,
            ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF to reconciled.pendingTradesJson,
        ))
    }

    @Volatile internal var beforeClosedReconcileApply: (() -> Unit)? = null

    /**
     * The cloud response and potentially expensive archive work stay outside the Paper writer lock.
     * Commit only if the closed journal still matches what was used to prepare the merge. A newly
     * saved close wins; re-prepare against its pending payload rather than overwriting it.
     */
    fun reconcileClosedRemote(prefs: SharedPreferences, remoteJson: String): Boolean =
        RestoreWriteGate.write(false) { reconcileClosedRemoteLocked(prefs, remoteJson) }

    private fun reconcileClosedRemoteLocked(prefs: SharedPreferences, remoteJson: String): Boolean {
        val closedKey = ClosedTradeLedger.CLOSED_TRADES_PREF
        val pendingKey = ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF
        repeat(3) {
            val (previousClosed, previousPending) = synchronized(lock) {
                prefs.getString(closedKey, null) to prefs.getString(pendingKey, null)
            }
            val reconciled = runCatching { ClosedTradeLedger.reconcileRemote(remoteJson, previousPending) }
                .getOrNull() ?: return false
            beforeClosedReconcileApply?.invoke()
            synchronized(lock) {
                if (previousClosed == prefs.getString(closedKey, null) && previousPending == prefs.getString(pendingKey, null)) {
                    return commitEdits(prefs, "reconcile_closed_remote", listOf(
                        closedKey to reconciled.closedTradesJson, pendingKey to reconciled.pendingTradesJson,
                    ))
                }
            }
        }
        return false
    }

    // ---- legacy whole-list write --------------------------------------------------------------------------------------

    /**
     * The legacy `setOpenTrades(json)` (an older PWA, or a PWA on the fallback path). INSERT-ONLY: ids that are not present and have
     * no local close decision are added; a present row is never overwritten (a stale copy cannot revert live marks); rows missing
     * from the incoming list are never removed; no removal marker is created or cleared. A removal needs [remove] / [recordClosed].
     */
    fun write(prefs: SharedPreferences, json: String): Write {
        val incoming = try { JSONArray(json) } catch (_: Exception) { log('W', "OPEN_TRADES_LEGACY_WRITE_INVALID: bytes=${json.length}"); return Write.UNCHANGED }
        return guarded { ruleB, _ ->
            val cur = prefs.getString(KEY, "[]") ?: "[]"
            val list = parseList(cur)
            val have = idsOf(cur)
            val offered = idsOf(json)
            val closed = closeDecisionIds(prefs, ruleB)
            var added = 0; var skippedClosed = 0
            for (i in 0 until incoming.length()) {
                val r = incoming.optJSONObject(i) ?: continue
                val id = rowId(r)
                if (id.isEmpty() || id in have) continue
                if (id in closed) { skippedClosed++; continue }
                if (list.length() >= MAX_ROWS) break
                list.put(r); added++
            }
            val ignoredRemovals = have.count { it !in offered }
            if (skippedClosed > 0 || ignoredRemovals > 0) log('I', "OPEN_TRADES_LEGACY_WRITE: added=$added skippedClosed=$skippedClosed ignoredRemovals=$ignoredRemovals")
            if (added == 0) return@guarded Write.UNCHANGED
            if (!commitEdits(prefs, "legacy_write", listOf(KEY to list.toString()))) return@guarded Write.FAILED
            gen.incrementAndGet()
            Write.WRITTEN
        } ?: Write.FAILED
    }

    /**
     * Read-modify-write on the CURRENT value. [transform] returns the new value, or null for "no change"; it runs inside the
     * lock, so keep it to CPU work (no network, no waiting). An exception from it propagates and nothing is written. It is for the
     * service's live marks: it neither creates nor clears a removal marker.
     */
    fun update(prefs: SharedPreferences, transform: (String) -> String?): Write =
        RestoreWriteGate.write(Write.FAILED) { updateLocked(prefs, transform) }

    private fun updateLocked(prefs: SharedPreferences, transform: (String) -> String?): Write = synchronized(lock) {
        val cur = prefs.getString(KEY, "[]") ?: "[]"
        val next = transform(cur) ?: return Write.UNCHANGED
        if (next == cur) return Write.UNCHANGED
        if (!commitEdits(prefs, "service", listOf(KEY to next))) return Write.FAILED
        gen.incrementAndGet()
        Write.WRITTEN
    }

    // ---- cloud bootstrap ----------------------------------------------------------------------------------------------

    /**
     * Apply an already-fetched cloud answer. [genAtRequest] must have been captured BEFORE the request was queued (enqueue time):
     * a local entry or exit between queuing and answering must discard it. Rows whose id the local side has decided is closed are
     * dropped even inside a mixed list; if nothing eligible remains the answer is [Cloud.ALL_LOCALLY_CLOSED]. An unstable Rule B
     * ledger read changes nothing ([Cloud.UNKNOWN], retried by the caller).
     */
    fun applyCloud(prefs: SharedPreferences, genAtRequest: Long, rows: JSONArray?): Cloud {
        if (rows == null) return Cloud.UNKNOWN
        if (rows.length() == 0) return Cloud.CLOUD_EMPTY
        if (gen.get() != genAtRequest) return Cloud.DISCARDED_LOCAL_WON   // the generation only grows: it can never match again
        return guarded { ruleB, _ -> applyCloudLocked(prefs, genAtRequest, rows, ruleB) } ?: Cloud.UNKNOWN
    }

    private fun applyCloudLocked(prefs: SharedPreferences, genAtRequest: Long, rows: JSONArray, ruleB: Set<String>): Cloud {
        if (gen.get() != genAtRequest || !isEmptyLocal(prefs.getString(KEY, "[]"))) return Cloud.DISCARDED_LOCAL_WON
        val excluded = closeDecisionIds(prefs, ruleB)
        val eligible = JSONArray()
        for (i in 0 until rows.length()) {
            val row = rows.optJSONObject(i)
            val id = rowId(row)
            if (id.isEmpty() || id !in excluded) eligible.put(rows.get(i))
        }
        if (eligible.length() == 0) {
            log('I', "OPEN_TRADES_CLOUD_ROWS_EXCLUDED: rows=${rows.length()} reason=local_close_decision")
            return Cloud.ALL_LOCALLY_CLOSED
        }
        if (eligible.length() < rows.length()) log('I', "OPEN_TRADES_CLOUD_ROWS_FILTERED: kept=${eligible.length()} excluded=${rows.length() - eligible.length()}")
        insideApplyHook?.invoke()
        if (!commitEdits(prefs, "cloud_bootstrap", listOf(KEY to eligible.toString()))) return Cloud.FAILED_PERSIST
        gen.incrementAndGet()
        return Cloud.APPLIED
    }

    /**
     * Fetch (outside the lock), then check-and-apply atomically. An exception or null is UNKNOWN. [genAtRequest] defaults to the
     * generation NOW (the service calls this synchronously); a queued caller passes the generation captured when it enqueued.
     */
    fun bootstrapFromCloud(prefs: SharedPreferences, genAtRequest: Long = gen.get(), fetch: () -> JSONArray?): Cloud {
        val rows = try { fetch() } catch (_: Throwable) { null }
        return applyCloud(prefs, genAtRequest, rows)
    }

    internal fun resetForTest() { gen.set(0); insideApplyHook = null; afterRuleBReadHook = null; beforeClosedReconcileApply = null; ruleBDir = null; wall = { System.currentTimeMillis() } }
}
