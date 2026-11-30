package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import java.io.File
import java.io.IOException
import java.time.LocalDate
import org.json.JSONObject

/** Android adapter. Uses the existing authenticated vault and existing checkpoint paths. */
object ColdHistory {
    private fun store(c: Context, owner: String = CloudRecovery.owner(c)) = ColdHistoryStore(c.filesDir, c.noBackupFilesDir, owner)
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
    /** Only a successfully verified pass supplies these entries. No cleanup during market hours. */
    fun trim(c: Context, confirmed: JSONObject) {
        if (!maintenanceAllowed(c) || !CloudRecovery.canMonitor()) return
        val guard = EvaluationStore.inventoryGuard.writeLock()
        if (!guard.tryLock()) return
        try { synchronized(mutex) {
            val remote = CloudRecovery.remoteFactory(c)
            require(remote.uid() == CloudRecovery.owner(c)) { "EVAL_STORAGE_HISTORY_OWNER_MISMATCH" }
            val result = store(c, remote.uid()).trim(confirmed, CloudVault(remote),
                LocalDate.now(NightWindow.ZONE), { System.currentTimeMillis() },
                allowed = { NightWindow.isOpen(System.currentTimeMillis()) &&
                    EvaluationNightScheduler.safetyReason(c) == null && charging(c) },
                active = { MarketMLService.isEvaluationSessionActive(it) })
            c.getSharedPreferences("cold_history_status", Context.MODE_PRIVATE).edit()
                .putString("outcome", result.outcome).putLong("eval_bytes", result.evalBytes)
                .putLong("cache_bytes", result.cacheBytes).putLong("last_freed_bytes", result.bytesFreed)
                .putInt("protected_files", result.protectedFiles).putInt("errors", result.errors)
                .putLong("eval_aux_bytes", result.evalAuxBytes).putLong("cache_aux_bytes", result.cacheAuxBytes)
                .putLong("sampled_at_ms", result.sampledAtMs)
                .putString("protections", result.protections.entries.sortedByDescending { it.value }
                    .joinToString(",") { "${it.key}:${it.value}" })
                .putLong("checked_at_ms", System.currentTimeMillis()).apply()
            LogBuffer.add('I', "ColdHistory", "COLD_HISTORY_TRIM: ${result.diagnostic()}")
        } } catch (e: Exception) {
            LogBuffer.add('W', "ColdHistory", "COLD_HISTORY_RETAINED: reason=${e.javaClass.simpleName}")
        } finally { guard.unlock() }
    }
    fun maintenanceAllowed(c: Context): Boolean = NightWindow.isOpen(System.currentTimeMillis()) &&
        EvaluationNightScheduler.safetyReason(c) == null && charging(c)

    private fun charging(c: Context): Boolean {
        val b = c.registerReceiver(null, android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED)) ?: return false
        val plugged = b.getIntExtra(android.os.BatteryManager.EXTRA_PLUGGED, 0) != 0
        val level = b.getIntExtra(android.os.BatteryManager.EXTRA_LEVEL, 0)
        val scale = b.getIntExtra(android.os.BatteryManager.EXTRA_SCALE, 100)
        return plugged && scale > 0 && level.toLong() * 100 / scale >= 20
    }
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
