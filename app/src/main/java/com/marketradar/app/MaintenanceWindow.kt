package com.marketradar.app

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.Build
import android.os.PowerManager
import java.io.File

/**
 * When bounded cleanup may run (1 Dec 2026). Replaces "21:00-07:00 IST AND on the charger AND market
 * closed", which made storage convergence depend on the phone being left charging overnight.
 *
 * Cleanup now progresses during ordinary use. It is blocked only by conditions that make it unsafe or
 * unkind to the device: a cloud restore in progress, thermal throttling, or a low battery while not
 * charging. Market hours are no longer a block; polls and position checks keep priority through
 * [MaintenancePriority], which every slice checks between units of work.
 *
 * Network cost is bounded rather than forbidden. Cold-history eviction downloads every chunk to prove
 * the remote copy before deleting the local one (that contract is unchanged), so on a metered network
 * without a charger slices are spaced further apart and the verification download is capped per IST day.
 */
object MaintenanceWindow {
    const val VERSION = "maintenance_window_v1_daytime_bounded"
    const val MIN_BATTERY_PCT = 20
    /** Spacing between cleanup slices on a charger or an unmetered network. */
    const val UNMETERED_INTERVAL_MS = 3 * 60_000L
    /** Spacing on a metered network while on battery. */
    const val METERED_INTERVAL_MS = 12 * 60_000L
    /** Cold-history verification download per slice. */
    const val SLICE_VERIFY_BYTES = 64L * 1024 * 1024
    /** Cold-history verification download per IST day while metered and on battery. */
    const val METERED_VERIFY_BYTES_PER_DAY = 256L * 1024 * 1024

    data class Conditions(val restorePending: Boolean, val thermal: Boolean, val batteryPct: Int,
                          val charging: Boolean, val metered: Boolean)

    fun blockedReason(k: Conditions): String? = when {
        k.restorePending -> "RESTORE_PENDING"
        k.thermal -> "THERMAL"
        !k.charging && k.batteryPct in 0 until MIN_BATTERY_PCT -> "LOW_BATTERY"
        else -> null
    }

    fun intervalMs(k: Conditions): Long = if (k.charging || !k.metered) UNMETERED_INTERVAL_MS else METERED_INTERVAL_MS
    fun meteredOnBattery(k: Conditions): Boolean = k.metered && !k.charging

    @Volatile internal var conditionsReader: (Context) -> Conditions = { read(it) }
    fun conditions(c: Context): Conditions = conditionsReader(c)
    fun allowed(c: Context): Boolean = blockedReason(conditions(c)) == null

    internal fun resetForTest() { conditionsReader = { read(it) } }

    private fun read(c: Context): Conditions {
        val restore = File(c.noBackupFilesDir, "cloud_restore_pending").exists()
        val thermal = Build.VERSION.SDK_INT >= 29 && runCatching {
            c.getSystemService(PowerManager::class.java)?.currentThermalStatus?.let { it >= PowerManager.THERMAL_STATUS_MODERATE } ?: false
        }.getOrDefault(false)
        val b = runCatching { c.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED)) }.getOrNull()
        val plugged = (b?.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
        val level = b?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = b?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val pct = if (level >= 0 && scale > 0) (level.toLong() * 100 / scale).toInt() else -1
        // Unknown network state is treated as metered: the conservative spacing and the daily cap apply.
        val metered = runCatching {
            c.getSystemService(android.net.ConnectivityManager::class.java)?.isActiveNetworkMetered ?: true
        }.getOrDefault(true)
        return Conditions(restore, thermal, pct, plugged, metered)
    }
}
