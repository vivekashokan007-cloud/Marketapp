package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.util.concurrent.locks.ReentrantLock

/**
 * Bounded storage cleanup during ordinary daytime use (1 Dec 2026).
 *
 * Before this, both evaluation compression and cold-history eviction ran only between 21:00 and 07:00
 * IST with the phone on a charger, so a phone that is not left charging overnight never converged:
 * on 30 Nov the managed evaluation families stood at 1.35 GB against a 256 MiB target and the
 * full-snapshot cache at 1.28 GB against 128 MiB, and the b546 night pass freed 67,500 bytes.
 *
 * After each recovery pass this runs at most one slice, spaced by [MaintenanceWindow.intervalMs]:
 *  1. evaluation compression: up to [MIGRATION_STEPS] bounded Migrator steps (each <= 8 s), local CPU only;
 *  2. cold-history eviction: one [ColdHistoryStore.trim] slice whose verification download is capped
 *     per slice and, on a metered network without a charger, per IST day.
 * Both stop as soon as a poll or position check starts or is imminent, and neither starts without
 * [MaintenancePriority.START_ALLOWANCE_MS] of headroom. Every safety gate inside the store and the
 * migrator (age, recent modification, active session, date pins, owner, verified checkpoint entry,
 * remote digest proof before delete, durable reference before delete) is unchanged.
 *
 * The night WorkManager route is unchanged and still runs when the phone IS charging overnight; the two
 * never run compression at the same time ([migrationLock]).
 */
object DaytimeMaintenance {
    const val VERSION = "daytime_maintenance_v1_bounded_slices"
    const val PREFS = "daytime_maintenance_v1"
    const val MIGRATION_STEPS = 4
    /** Daytime eviction slice: fewer deletions and less time than the night defaults. */
    const val COLD_SLICE_MS = 15_000L
    const val COLD_SLICE_EVICTIONS = 24

    /** Held by whichever route is compressing evaluation files: this one (tryLock) or the night worker. */
    val migrationLock = ReentrantLock()

    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    @Volatile internal var elapsed: () -> Long = { android.os.SystemClock.elapsedRealtime() }
    /** Seams: the real store/migrator calls, replaceable in a JVM test. */
    @Volatile internal var migrate: (Context, () -> String?) -> EvaluationStore.Report = { c, pause ->
        EvaluationStore.Migrator.runOnce(EvaluationStorageMigrator.dir(c), EvaluationStorageMigrator.journalDir(c),
            NightWindow.todayIst(wall()), { MarketMLService.isEvaluationSessionActive(it) },
            clock = elapsed, wallClockMs = wall, log = EvaluationStorageMigrator.log, pause = pause)
    }
    @Volatile internal var evict: (Context, JSONObject, Long, () -> Boolean) -> ColdHistory.Attempt = { c, confirmed, bytes, allowed ->
        ColdHistory.trimAttempt(c, confirmed, passBytes = bytes, passMs = COLD_SLICE_MS, maxEvictions = COLD_SLICE_EVICTIONS, allowed = allowed)
    }
    @Volatile internal var leaseValid: () -> Boolean = { CloudRecovery.canMonitor() }
    /** Seam for tests that exercise the recovery pass in isolation. Always true in production. */
    @Volatile internal var enabled = true

    data class Slice(val ran: Boolean, val blockedBy: String?, val migrationSteps: Int = 0, val migrationOutcome: String = "",
                     val migrated: Int = 0, val compressedIn: Long = 0L, val verifyBudget: Long = 0L,
                     val cold: ColdHistoryStore.Result? = null, val coldSkip: String = "") {
        fun diagnostic(): String = if (!ran) "DAYTIME_MAINTENANCE: skipped=${blockedBy}" else
            "DAYTIME_MAINTENANCE: version=$VERSION migration_steps=$migrationSteps migration=$migrationOutcome " +
                "migrated=$migrated compressed_in=$compressedIn verify_budget=$verifyBudget " +
                "cold=" + (cold?.diagnostic() ?: ("none" + if (coldSkip.isNotBlank()) ":$coldSkip" else ""))
    }

    private fun prefs(c: Context) = c.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** Remaining cold-history verification bytes for this slice. */
    internal fun verifyBudget(c: Context, k: MaintenanceWindow.Conditions, now: Long): Long {
        if (!MaintenanceWindow.meteredOnBattery(k)) return MaintenanceWindow.SLICE_VERIFY_BYTES
        val p = prefs(c)
        val today = NightWindow.todayIst(now)
        val used = if (p.getString("metered_day", "") == today) p.getLong("metered_verified_bytes", 0L) else 0L
        return (MaintenanceWindow.METERED_VERIFY_BYTES_PER_DAY - used).coerceIn(0L, MaintenanceWindow.SLICE_VERIFY_BYTES)
    }

    private fun accountMetered(c: Context, k: MaintenanceWindow.Conditions, now: Long, bytes: Long) {
        if (!MaintenanceWindow.meteredOnBattery(k) || bytes <= 0L) return
        val p = prefs(c)
        val today = NightWindow.todayIst(now)
        val used = if (p.getString("metered_day", "") == today) p.getLong("metered_verified_bytes", 0L) else 0L
        p.edit().putString("metered_day", today).putLong("metered_verified_bytes", used + bytes).apply()
    }

    /** One bounded slice after a recovery pass. [confirmed] is the verified checkpoint's entries, or null. */
    fun afterPass(c: Context, confirmed: JSONObject?): Slice {
        if (!enabled) return Slice(false, "DISABLED")
        if (CloudRecovery.background()) return Slice(false, "CACHED_PROCESS")
        val k = MaintenanceWindow.conditions(c)
        MaintenanceWindow.blockedReason(k)?.let { return Slice(false, it) }
        if (!leaseValid()) return Slice(false, "NO_VERIFIED_LEASE")
        if (!MaintenancePriority.startAllowed()) return Slice(false, "PRIORITY_WINDOW")
        val now = wall()
        val p = prefs(c)
        val last = p.getLong("last_slice_wall", 0L)
        if (last in 1..now && now - last < MaintenanceWindow.intervalMs(k)) return Slice(false, "INTERVAL")
        p.edit().putLong("last_slice_wall", now).apply()
        val allowed: () -> Boolean = { !CloudRecovery.background() && !MaintenancePriority.shouldYield() && MaintenanceWindow.allowed(c) }
        val pause: () -> String? = { when { CloudRecovery.background() -> "CACHED_PROCESS"; MaintenancePriority.shouldYield() -> "PRIORITY"; !MaintenanceWindow.allowed(c) -> "WINDOW"; else -> null } }

        var steps = 0; var outcome = "SKIPPED_NIGHT_ROUTE_RUNNING"; var migrated = 0; var compressedIn = 0L
        if (migrationLock.tryLock()) try {
            outcome = "NOT_STARTED"
            while (steps < MIGRATION_STEPS && allowed()) {
                val r = runCatching { migrate(c, pause) }.getOrElse { EvaluationStore.Report("ERROR") }
                steps++; outcome = r.outcome; migrated += r.migrated; compressedIn += r.bytesCompressedIn
                if (r.outcome != "PROGRESS" && r.outcome != "BUDGET") break
            }
        } finally { migrationLock.unlock() }

        var cold: ColdHistoryStore.Result? = null
        val budget = verifyBudget(c, k, now)
        var coldSkip = ""
        if (confirmed == null) coldSkip = "NO_CONFIRMED_MANIFEST"
        else if (budget <= 0L) coldSkip = "NO_VERIFY_BUDGET"
        else if (!allowed()) coldSkip = "YIELD"
        else {
            val r = runCatching { evict(c, confirmed, budget, allowed) }
            cold = r.getOrNull()?.result
            if (cold == null) coldSkip = r.exceptionOrNull()?.let { "ERROR_${it.javaClass.simpleName}" }
                ?: r.getOrNull()?.skip?.ifBlank { "TRIM_NULL" } ?: "TRIM_NULL"
            accountMetered(c, k, now, cold?.bytesVerified ?: 0L)
        }
        val slice = Slice(true, null, steps, outcome, migrated, compressedIn, budget, cold, coldSkip)
        runCatching { LogBuffer.add('I', "DaytimeMaintenance", slice.diagnostic()) }
        return slice
    }

    internal fun resetForTest() {
        wall = { System.currentTimeMillis() }; elapsed = { android.os.SystemClock.elapsedRealtime() }
        migrate = { c, pause ->
            EvaluationStore.Migrator.runOnce(EvaluationStorageMigrator.dir(c), EvaluationStorageMigrator.journalDir(c),
                NightWindow.todayIst(wall()), { MarketMLService.isEvaluationSessionActive(it) },
                clock = elapsed, wallClockMs = wall, log = EvaluationStorageMigrator.log, pause = pause)
        }
        evict = { c, confirmed, bytes, allowed ->
            ColdHistory.trimAttempt(c, confirmed, passBytes = bytes, passMs = COLD_SLICE_MS, maxEvictions = COLD_SLICE_EVICTIONS, allowed = allowed)
        }
        leaseValid = { CloudRecovery.canMonitor() }
        enabled = true
    }
}
