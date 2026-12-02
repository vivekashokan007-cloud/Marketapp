package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import java.io.File
import java.io.IOException
import java.time.LocalDate
import org.json.JSONObject

/** Android adapter. Uses the existing authenticated vault and existing checkpoint paths. */
object ColdHistory {
    private fun store(c: Context, owner: String = CloudRecovery.owner(c)) = ColdHistoryStore(c.filesDir, c.noBackupFilesDir, owner, budgets)
    /** Seams: the managed-family targets and the clock the eviction gates are judged against. */
    @Volatile internal var budgets: ColdHistoryStore.Budgets = ColdHistoryStore.Budgets()
    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    internal fun resetForTest() { budgets = ColdHistoryStore.Budgets(); wall = { System.currentTimeMillis() } }
    // Store instances share one mutex. Lock order: inventoryGuard -> mutex, NEVER reverse.
    private val mutex = Any()
    fun remoteOnly(c: Context): JSONObject = synchronized(mutex) {
        if (!File(c.noBackupFilesDir, ColdHistoryStore.INDEX).exists()) JSONObject() else store(c).remoteOnly()
    }
    fun ensureDate(c: Context, date: String) {
        for (family in EvaluationStore.MIGRATABLE_FAMILIES)
            ensureFile(c, "files/day_evaluation/${family}_$date.json.gz")
        ensureFile(c, "files/day_evaluation/teacher_research_$date.json")
    }
    fun ensureFile(c: Context, path: String) {
        if (!File(c.noBackupFilesDir, ColdHistoryStore.INDEX).exists()) return
        // Today's files normally have no cold reference. Never make a live poll wait for a full cloud pass.
        val referenced = try { synchronized(mutex) { store(c).hasReference(path) } }
            catch (e: Exception) { throw IOException("EVAL_STORAGE_HISTORY_UNAVAILABLE", e) }
        if (!referenced) return
        val guard = EvaluationStore.inventoryGuard.writeLock()
        guard.lock()
        try { synchronized(mutex) {
            val s = store(c)
            if (!s.hasReference(path)) return
            if (!CloudRecovery.signedIn(c)) throw IOException("EVAL_STORAGE_HISTORY_SIGN_IN_REQUIRED")
            try {
                val remote = CloudRecovery.remoteFactory(c)
                require(remote.uid() == CloudRecovery.owner(c)) { "EVAL_STORAGE_HISTORY_OWNER_MISMATCH" }
                s.hydrate(path, CloudVault(remote))
                LogBuffer.add('I', "ColdHistory", "COLD_HISTORY_FETCHED: path=$path")
            } catch (e: Exception) {
                throw IOException("EVAL_STORAGE_HISTORY_UNAVAILABLE", e)
            }
        } } catch (e: Exception) {
            if (e is IOException && e.message?.startsWith("EVAL_STORAGE_") == true) throw e
            throw IOException("EVAL_STORAGE_HISTORY_UNAVAILABLE", e)
        } finally { guard.unlock() }
    }
    /**
     * One bounded eviction slice from a successfully verified pass's entries. 1 Dec 2026: no longer
     * restricted to 21:00-07:00 on the charger; the caller ([DaytimeMaintenance]) spaces slices, caps the
     * verification download and passes [allowed], which yields to polls and position checks. Every
     * per-file gate in [ColdHistoryStore.trim] is unchanged.
     */
    /** b549: why the last [trim] call did nothing (bounded token), so a daytime slice reporting cold=none can be attributed. */
    @Volatile var lastSkip: String = ""; private set

    fun trim(c: Context, confirmed: JSONObject, passBytes: Long = ColdHistoryStore.PASS_BYTES,
             passMs: Long = ColdHistoryStore.PASS_BUDGET_MS, maxEvictions: Int = 16,
             allowed: () -> Boolean = { maintenanceAllowed(c) }): ColdHistoryStore.Result? {
        if (!allowed()) { lastSkip = "NOT_ALLOWED"; return null }
        if (!CloudRecovery.canMonitor()) { lastSkip = "NO_LEASE"; return null }
        val guard = EvaluationStore.inventoryGuard.writeLock()
        if (!guard.tryLock()) { lastSkip = "INVENTORY_GUARD_BUSY"; return null }
        lastSkip = ""
        try { return synchronized(mutex) {
            val remote = CloudRecovery.remoteFactory(c)
            require(remote.uid() == CloudRecovery.owner(c)) { "EVAL_STORAGE_HISTORY_OWNER_MISMATCH" }
            val result = store(c, remote.uid()).trim(confirmed, CloudVault(remote),
                java.time.Instant.ofEpochMilli(wall()).atZone(NightWindow.ZONE).toLocalDate(), wall,
                allowed = allowed,
                active = { MarketMLService.isEvaluationSessionActive(it) },
                passBytes = passBytes, passMs = passMs, maxEvictions = maxEvictions)
            c.getSharedPreferences("cold_history_status", Context.MODE_PRIVATE).edit()
                .putString("outcome", result.outcome).putLong("eval_bytes", result.evalBytes)
                .putLong("cache_bytes", result.cacheBytes).putLong("last_freed_bytes", result.bytesFreed)
                .putInt("protected_files", result.protectedFiles).putInt("errors", result.errors)
                .putLong("eval_aux_bytes", result.evalAuxBytes).putLong("cache_aux_bytes", result.cacheAuxBytes)
                .putLong("sampled_at_ms", result.sampledAtMs)
                .putLong("total_freed_bytes", c.getSharedPreferences("cold_history_status", Context.MODE_PRIVATE)
                    .getLong("total_freed_bytes", 0L) + result.bytesFreed)
                .putString("protections", result.protections.entries.sortedByDescending { it.value }
                    .joinToString(",") { "${it.key}:${it.value}" })
                .putLong("checked_at_ms", wall()).apply()
            LogBuffer.add('I', "ColdHistory", "COLD_HISTORY_TRIM: ${result.diagnostic()}")
            result
        } } catch (e: Exception) {
            lastSkip = "ERROR_${e.javaClass.simpleName}"
            LogBuffer.add('W', "ColdHistory", "COLD_HISTORY_RETAINED: reason=${e.javaClass.simpleName}")
            return null
        } finally { guard.unlock() }
    }
    /**
     * Whether bounded cleanup may run now. 1 Dec 2026: was "21:00-07:00 AND charging AND market closed";
     * now the daytime window (no restore, no thermal throttling, battery not low unless charging) and
     * no poll or position check running or imminent. Also used by raw-capture cleanup.
     */
    fun maintenanceAllowed(c: Context): Boolean = MaintenanceWindow.allowed(c) && !MaintenancePriority.shouldYield()

    fun diagnostics(c: Context): JSONObject {
        val p = c.getSharedPreferences("cold_history_status", Context.MODE_PRIVATE)
        return JSONObject().put("eval_cap", ColdHistoryStore.EVAL_CAP).put("cache_cap", ColdHistoryStore.CACHE_CAP)
            .put("outcome", p.getString("outcome", "NOT_RUN"))
            .put("checked_at_ms", p.getLong("checked_at_ms", 0)).put("eval_bytes", p.getLong("eval_bytes", -1))
            .put("cache_bytes", p.getLong("cache_bytes", -1)).put("last_freed_bytes", p.getLong("last_freed_bytes", 0))
            .put("protected_files", p.getInt("protected_files", 0)).put("errors", p.getInt("errors", 0))
            // Managed vs auxiliary families are reported separately; see ColdHistoryStore.Result.
            // `sampled_at_ms` is when the byte figures were taken, which is NOT when this
            // diagnostic was read: a cached walk must not be presented as a fresh measurement.
            .put("eval_aux_bytes", p.getLong("eval_aux_bytes", -1))
            .put("cache_aux_bytes", p.getLong("cache_aux_bytes", -1))
            .put("sampled_at_ms", p.getLong("sampled_at_ms", 0))
            .put("eligibility_contract", RawCaptureEligibility.VERSION)
            .put("protections", p.getString("protections", ""))
    }
}
