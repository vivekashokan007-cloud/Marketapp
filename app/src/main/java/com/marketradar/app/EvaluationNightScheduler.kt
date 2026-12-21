package com.marketradar.app

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.os.Build
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File
import java.time.Instant
import java.util.concurrent.TimeUnit

/**
 * R7 (Codex R6 night-window reply): schedules evaluation-storage migration into the IST night
 * window with WorkManager. Smallest route that runs with the screen off: unique one-time work,
 * constraints requiresCharging + batteryNotLow (charging also exempts the app from Doze and
 * standby-bucket job limits), self-chained per bounded session; no foreground service, no wake
 * lock held by the app (WorkManager's own job wake lock covers only the <= 8 min session).
 * Scheduling is decoupled from the recovery pass and from its outcome. A separate unconstrained
 * work posts the truthful 07:00 IST status even if no session ran.
 */
object EvaluationNightScheduler {
    const val NIGHT = "eval_storage_night_v1"
    const val SUMMARY = "eval_storage_night_summary_v1"
    const val PREFS = "eval_storage_night_v1"
    const val CHANNEL = "eval_storage_maintenance"
    const val NOTIFICATION_ID = 0x5E07
    const val KEY_PLANNED_AT = "planned_at"
    const val KEY_REASON = "reason"
    const val OS_DELAY_NOTE_MS = 5L * 60_000L
    private const val TAG = "EvalStorageNight"

    /** Narrow seam so scheduling decisions are testable without work-testing. */
    interface Enqueuer {
        fun night(delayMs: Long, policy: ExistingWorkPolicy, plannedAt: Long, reason: String)
        fun summary(delayMs: Long, policy: ExistingWorkPolicy)
    }

    class WorkManagerEnqueuer(private val c: Context) : Enqueuer {
        override fun night(delayMs: Long, policy: ExistingWorkPolicy, plannedAt: Long, reason: String) {
            val req = OneTimeWorkRequestBuilder<EvaluationNightWorker>()
                .setConstraints(Constraints.Builder().setRequiresCharging(true).setRequiresBatteryNotLow(true).build())
                .setInitialDelay(maxOf(0L, delayMs), TimeUnit.MILLISECONDS)
                .setInputData(workDataOf(KEY_PLANNED_AT to plannedAt, KEY_REASON to reason))
                .addTag(NIGHT)
                .build()
            WorkManager.getInstance(c.applicationContext).enqueueUniqueWork(NIGHT, policy, req)
        }
        override fun summary(delayMs: Long, policy: ExistingWorkPolicy) {
            val req = OneTimeWorkRequestBuilder<EvaluationNightSummaryWorker>()
                .setInitialDelay(maxOf(0L, delayMs), TimeUnit.MILLISECONDS)
                .addTag(SUMMARY)
                .build()
            WorkManager.getInstance(c.applicationContext).enqueueUniqueWork(SUMMARY, policy, req)
        }
    }

    @Volatile internal var enqueuerFactory: (Context) -> Enqueuer = { WorkManagerEnqueuer(it) }
    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    /**
     * 4 Dec 2026 (cached-process CPU review): the overnight route is RETIRED. Its sessions compress evaluation files
     * for up to 8 minutes inside an ordinary WorkManager job, i.e. while Android treats the process as unimportant;
     * the excessive-CPU check (2 % of a 5-minute window after 15 minutes unimportant) does not exempt a job, and the
     * AOSP check shows no charging exemption. Daytime slices ([DaytimeMaintenance]) now migrate the same files during
     * active use (visible Activity or the market foreground service), so nothing depends on the charger or the night.
     * Retired means: nothing is enqueued, existing requests are cancelled at process start, and a request that still
     * fires does no work and does not chain. The machinery stays (tests set this false) for a reviewed revival.
     */
    @Volatile internal var retired = true
    /** Cancels both unique requests. Seam: tests observe it without a WorkManager instance. */
    @Volatile internal var canceller: (Context) -> Unit = { c ->
        WorkManager.getInstance(c.applicationContext).cancelUniqueWork(NIGHT)
        WorkManager.getInstance(c.applicationContext).cancelUniqueWork(SUMMARY)
    }
    @Volatile private var retiredLogged = false

    internal fun resetForTest() { retired = true; retiredLogged = false; canceller = { c -> WorkManager.getInstance(c.applicationContext).cancelUniqueWork(NIGHT); WorkManager.getInstance(c.applicationContext).cancelUniqueWork(SUMMARY) }
        enqueuerFactory = { WorkManagerEnqueuer(it) }; wall = { System.currentTimeMillis() }; safety = { safetyReason(it) }; cfg = EvaluationStore.Config() }

    fun prefs(c: Context): SharedPreferences = c.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    private fun log(line: String) { runCatching { LogBuffer.add('I', TAG, line) } }

    /**
     * Process start (also after boot / package replace, which start the process) and app open.
     * Reads the ledger only (no inventory scan). KEEP: an existing request is never duplicated
     * or reset, so repeated calls and reboots reconcile to exactly one pending night request.
     */
    fun ensureScheduled(c: Context, trigger: String): NightPlanner.Plan {
        if (retired) {
            val cancelled = runCatching { canceller(c) }.isSuccess
            prefs(c).edit().putLong("scheduled_at", 0L).putString("scheduled_reason", "RETIRED").apply()
            if (!retiredLogged) { retiredLogged = true; log("EVAL_STORAGE_NIGHT_RETIRED: trigger=$trigger cancelled=$cancelled route=daytime_active_use") }
            return NightPlanner.Plan("RETIRED", null, "RETIRED")
        }
        val p = prefs(c); val now = wall()
        val plan = NightPlanner.initial(now, p.getBoolean("queue_empty", false), p.getLong("next_discovery_at", 0L).takeIf { it > 0 })
        if (plan.runAtMs == null) { log("EVAL_STORAGE_NIGHT_IDLE: trigger=$trigger reason=${plan.reason}"); return plan }
        runCatching {
            val e = enqueuerFactory(c)
            e.night(plan.runAtMs - now, ExistingWorkPolicy.KEEP, plan.runAtMs, plan.reason)
            e.summary(NightWindow.closesAt(plan.runAtMs) - now, ExistingWorkPolicy.KEEP)
            val sched = p.getLong("scheduled_at", 0L)
            if (sched <= 0L || sched < now - 86_400_000L) p.edit().putLong("scheduled_at", plan.runAtMs).putString("scheduled_reason", plan.reason).apply()
            log("EVAL_STORAGE_NIGHT_ARMED: trigger=$trigger reason=${plan.reason} next_start=${iso(plan.runAtMs)}")
        }.onFailure { log("EVAL_STORAGE_NIGHT_ENQUEUE_FAIL: trigger=$trigger ${it.javaClass.simpleName}") }
        return plan
    }

    /** A writer produced/changed [date]'s files. Only moves the next discovery earlier; never rescans now. */
    fun noteEvaluationWrite(c: Context, date: String) {
        if (retired) return
        if (!EvaluationStore.isDate(date)) return
        val p = prefs(c); val now = wall()
        if (!p.getBoolean("queue_empty", false)) { ensureScheduled(c, "evaluation_write"); return }
        val cfg = EvaluationStore.Config()
        val at = maxOf(java.time.LocalDate.parse(date).plusDays(cfg.minAgeDays).atStartOfDay(NightWindow.ZONE).toInstant().toEpochMilli(), now + cfg.coolOffMs)
        val cur = p.getLong("next_discovery_at", 0L)
        if (cur in 1..at) { ensureScheduled(c, "evaluation_write"); return }
        p.edit().putLong("next_discovery_at", at).apply()
        val runAt = NightWindow.startOnOrAfter(at)
        val sched = p.getLong("scheduled_at", 0L)
        // Pull a later pending discovery earlier. A request whose time has passed may be running: leave it (KEEP).
        val policy = if (sched > now + 60_000L && runAt < sched) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP
        runCatching {
            val e = enqueuerFactory(c)
            e.night(runAt - now, policy, runAt, "QUEUE_EMPTY_NEXT_ELIGIBLE")
            e.summary(NightWindow.closesAt(runAt) - now, ExistingWorkPolicy.KEEP)
            if (policy == ExistingWorkPolicy.REPLACE || sched <= 0L || sched < now) p.edit().putLong("scheduled_at", runAt).apply()
        }
    }

    /** Called by the worker after each session: persist the ledger and chain the next request. */
    fun afterSession(c: Context, r: NightRunner.SessionResult, startedAt: Long, plannedAt: Long, enqueueNext: Boolean): NightPlanner.Plan {
        val now = wall()
        val plan = NightPlanner.afterSession(r.outcome, now, r.stats?.nextEligibleAtMs)
        record(c, r, startedAt, plannedAt)
        if (enqueueNext && plan.runAtMs != null) runCatching {
            val e = enqueuerFactory(c)
            // Self-chain: APPEND_OR_REPLACE runs the follow-up after this request finishes (no overlap, no duplicate).
            e.night(plan.runAtMs - now, ExistingWorkPolicy.APPEND_OR_REPLACE, plan.runAtMs, plan.reason)
            e.summary(NightWindow.closesAt(now) - now, ExistingWorkPolicy.KEEP)
            prefs(c).edit().putLong("scheduled_at", plan.runAtMs).putString("scheduled_reason", plan.reason).apply()
        }.onFailure { log("EVAL_STORAGE_NIGHT_ENQUEUE_FAIL: ${it.javaClass.simpleName}") }
        else if (plan.runAtMs == null) prefs(c).edit().putLong("scheduled_at", 0L).putString("scheduled_reason", plan.reason).apply()
        log("EVAL_STORAGE_NIGHT_SESSION: outcome=${r.outcome} reason=${r.reason} runs=${r.runs} migrated=${r.migrated} " +
            "in=${r.bytesIn} saved=${r.bytesSaved} pauses=${r.pauses} errors=${r.errors} active_ms=${r.activeMs} " +
            "remaining_files=${r.stats?.remainingFiles} remaining_bytes=${r.stats?.remainingBytes} next=${plan.kind}:${plan.runAtMs?.let(::iso)}")
        return plan
    }

    /** A request that ran outside the window or late is a deferral, never a completed migration. */
    fun recordDeferral(c: Context, reason: String, plannedAt: Long, startedAt: Long) {
        val p = prefs(c); rollNight(p, startedAt)
        p.edit().putInt("deferrals", p.getInt("deferrals", 0) + 1).putString("last_defer_reason", reason)
            .putLong("os_delay_ms", maxOf(p.getLong("os_delay_ms", 0L), if (plannedAt > 0) startedAt - plannedAt else 0L)).apply()
        log("EVAL_STORAGE_NIGHT_DEFERRED: reason=$reason planned=${if (plannedAt > 0) iso(plannedAt) else "-"} started=${iso(startedAt)}")
    }

    private fun rollNight(p: SharedPreferences, at: Long) {
        val key = NightWindow.nightKey(at)
        if (p.getString("night_key", null) == key) return
        val e = p.edit().putString("night_key", key)
        for (k in listOf("sessions", "migrated", "pauses_window", "pauses_stopped", "deferrals", "errors", "abandoned")) e.putInt(k, 0)
        for (k in listOf("bytes_in", "bytes_saved", "active_ms", "os_delay_ms", "first_session_at", "last_session_at")) e.putLong(k, 0L)
        e.putString("last_defer_reason", null).putString("last_outcome", null).apply()
    }

    internal fun record(c: Context, r: NightRunner.SessionResult, startedAt: Long, plannedAt: Long) {
        val p = prefs(c); rollNight(p, startedAt)
        val e = p.edit()
            .putInt("sessions", p.getInt("sessions", 0) + 1)
            .putInt("migrated", p.getInt("migrated", 0) + r.migrated)
            .putLong("bytes_in", p.getLong("bytes_in", 0L) + r.bytesIn)
            .putLong("bytes_saved", p.getLong("bytes_saved", 0L) + r.bytesSaved)
            .putInt("errors", p.getInt("errors", 0) + r.errors)
            .putInt("abandoned", p.getInt("abandoned", 0) + r.abandoned)
            .putLong("active_ms", p.getLong("active_ms", 0L) + r.activeMs)
            .putLong("last_session_at", wall()).putString("last_outcome", r.outcome)
        if (p.getLong("first_session_at", 0L) == 0L) e.putLong("first_session_at", startedAt)
        if (r.outcome == "PAUSED_WINDOW") e.putInt("pauses_window", p.getInt("pauses_window", 0) + 1)
        if (r.outcome == "PAUSED_STOPPED") e.putInt("pauses_stopped", p.getInt("pauses_stopped", 0) + 1)
        if (r.outcome == "DEFERRED") e.putInt("deferrals", p.getInt("deferrals", 0) + 1).putString("last_defer_reason", r.reason)
        if (plannedAt > 0 && startedAt - plannedAt > OS_DELAY_NOTE_MS) e.putLong("os_delay_ms", maxOf(p.getLong("os_delay_ms", 0L), startedAt - plannedAt))
        r.stats?.let { s ->
            e.putBoolean("queue_empty", s.queueEmpty).putLong("next_discovery_at", s.nextEligibleAtMs ?: 0L)
                .putInt("remaining_files", s.remainingFiles).putLong("remaining_bytes", s.remainingBytes)
                .putInt("inflight_files", s.inFlightFiles).putInt("waiting_files", s.waitingFiles).putLong("waiting_bytes", s.waitingBytes)
                .putInt("busy_files", s.busyFiles).putLong("busy_bytes", s.busyBytes)
                .putInt("compressed_files", s.compressedFiles).putLong("compressed_bytes", s.compressedBytes).putLong("stats_at", wall())
        }
        e.apply()
    }

    /** Truthful 07:00 status text. Pure over the ledger. */
    fun summaryText(p: SharedPreferences, nowMs: Long): Pair<String, String> {
        val sessions = p.getInt("sessions", 0)
        val nightOk = p.getString("night_key", null) == NightWindow.nightKey(nowMs - 8L * 3_600_000L)
        val empty = p.getBoolean("queue_empty", false)
        val remF = p.getInt("remaining_files", -1); val remB = p.getLong("remaining_bytes", -1L)
        val next = NightPlanner.initial(nowMs, empty, p.getLong("next_discovery_at", 0L).takeIf { it > 0 }).runAtMs
        val title: String; val body = StringBuilder()
        if (!nightOk || sessions == 0) {
            title = "Storage maintenance: no session ran overnight"
            body.append("Needs the phone on the charger (battery not low) between 21:00 and 07:00 IST")
            if (nightOk && p.getInt("deferrals", 0) > 0) body.append("; deferred: ${p.getString("last_defer_reason", "?")}")
            body.append(". Nothing was migrated.")
        } else {
            title = if (empty) "Storage maintenance complete" else "Storage maintenance paused at 07:00 (incomplete)"
            body.append("Migrated ${p.getInt("migrated", 0)} files, saved ${mb(p.getLong("bytes_saved", 0L))}")
            body.append("; pauses ${p.getInt("pauses_window", 0) + p.getInt("pauses_stopped", 0)}, deferrals ${p.getInt("deferrals", 0)}, errors ${p.getInt("errors", 0)}.")
        }
        if (remF >= 0) body.append(" Remaining eligible: $remF files / ${mb(remB)}")
        val wait = p.getInt("waiting_files", 0)
        if (wait > 0) body.append("; $wait recent files not yet eligible")
        val busy = p.getInt("busy_files", 0)
        if (busy > 0) body.append("; $busy files busy (in use)")
        body.append(". Next start: ${next?.let(::istLabel) ?: "none (queue empty)"}.")
        return title to body.toString()
    }

    fun postSummary(c: Context) {
        // Retired: the 07:00 "needs the charger" notice no longer describes how storage converges.
        if (retired) { log("EVAL_STORAGE_NIGHT_SUMMARY_NOT_POSTED: retired"); return }
        val p = prefs(c); val now = wall()
        val (title, body) = summaryText(p, now)
        p.edit().putString("last_summary", "$title | $body").putLong("last_summary_at", now).apply()
        log("EVAL_STORAGE_NIGHT_SUMMARY: $title | $body")
        val allowed = (Build.VERSION.SDK_INT < 33 || ContextCompat.checkSelfPermission(c, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) &&
            NotificationManagerCompat.from(c).areNotificationsEnabled()
        if (!allowed) { log("EVAL_STORAGE_NIGHT_SUMMARY_NOT_POSTED: notifications_disabled"); return }
        runCatching {
            val nm = c.getSystemService(NotificationManager::class.java)
            if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL) == null)
                nm.createNotificationChannel(NotificationChannel(CHANNEL, "Storage maintenance", NotificationManager.IMPORTANCE_LOW)
                    .apply { description = "Overnight evaluation-storage compression status (separate from recovery)." })
            NotificationManagerCompat.from(c).notify(NOTIFICATION_ID, NotificationCompat.Builder(c, CHANNEL)
                .setSmallIcon(android.R.drawable.ic_menu_manage).setContentTitle(title)
                .setStyle(NotificationCompat.BigTextStyle().bigText(body)).setContentText(body)
                .setPriority(NotificationCompat.PRIORITY_LOW).setOnlyAlertOnce(true).setAutoCancel(true).build())
        }.onFailure { log("EVAL_STORAGE_NIGHT_SUMMARY_POST_FAIL: ${it.javaClass.simpleName}") }
    }

    fun diagnostics(c: Context): JSONObject {
        val p = prefs(c); val o = JSONObject()
        for ((k, v) in p.all.toSortedMap()) o.put(k, v ?: JSONObject.NULL)
        o.put("window", "21:00-07:00 Asia/Kolkata").put("window_open_now", NightWindow.isOpen(wall()))
            .put("route", if (retired) "RETIRED_DAYTIME_ACTIVE_USE" else "NIGHT_WINDOW")
        return o
    }

    @Volatile internal var safety: (Context) -> String? = { safetyReason(it) }
    @Volatile internal var cfg: EvaluationStore.Config = EvaluationStore.Config()

    /** Worker body (testable). Returns the session outcome or DEFERRED_OUTSIDE_WINDOW. */
    fun runWorker(c: Context, plannedAt: Long, stopped: () -> Boolean, elapsed: () -> Long, sleep: (Long) -> Unit): String {
        // A request queued before the retirement may still fire once: no session, no chain, no wake time.
        if (retired) { log("EVAL_STORAGE_NIGHT_RETIRED_REQUEST_IGNORED: planned=${if (plannedAt > 0) iso(plannedAt) else "-"}"); return "RETIRED" }
        val started = wall()
        if (!NightWindow.isOpen(started)) {
            // An OS delay pushed the request past 07:00 (or it fired early): a deferral, never a completed run.
            recordDeferral(c, "OUTSIDE_WINDOW", plannedAt, started)
            val next = NightWindow.startOnOrAfter(started)
            runCatching { enqueuerFactory(c).night(next - started, ExistingWorkPolicy.APPEND_OR_REPLACE, next, "WINDOW_CLOSED") }
            prefs(c).edit().putLong("scheduled_at", next).putString("scheduled_reason", "WINDOW_CLOSED").apply()
            return "DEFERRED_OUTSIDE_WINDOW"
        }
        // One compression route at a time: the daytime slices take this lock with tryLock.
        DaytimeMaintenance.migrationLock.lock()
        val r = try { NightRunner.runSession(
            EvaluationStorageMigrator.dir(c), EvaluationStorageMigrator.journalDir(c),
            isActive = { MarketMLService.isEvaluationSessionActive(it) },
            elapsed = elapsed, wall = wall, stopped = stopped, safety = { safety(c) }, sleep = sleep,
            cfg = cfg, log = EvaluationStorageMigrator.log) } finally { DaytimeMaintenance.migrationLock.unlock() }
        afterSession(c, r, started, plannedAt, enqueueNext = !stopped())
        return r.outcome
    }

    /** Device-safety gates that take precedence over migration (charging/battery are WorkManager constraints). */
    fun safetyReason(c: Context): String? {
        if (runCatching { MarketOpenScheduler.currentStatus().marketOpen }.getOrDefault(true)) return "MARKET_OPEN"
        if (File(c.noBackupFilesDir, "cloud_restore_pending").exists()) return "RESTORE_PENDING"
        if (Build.VERSION.SDK_INT >= 29) {
            val pm = c.getSystemService(PowerManager::class.java)
            if (pm != null && pm.currentThermalStatus >= PowerManager.THERMAL_STATUS_MODERATE) return "THERMAL"
        }
        return null
    }

    private fun mb(b: Long) = if (b < 0) "?" else String.format(java.util.Locale.US, "%.1f MB", b / 1_048_576.0)
    fun iso(ms: Long): String = Instant.ofEpochMilli(ms).atZone(NightWindow.ZONE).toOffsetDateTime().toString()
    fun istLabel(ms: Long): String = Instant.ofEpochMilli(ms).atZone(NightWindow.ZONE)
        .format(java.time.format.DateTimeFormatter.ofPattern("EEE d MMM HH:mm", java.util.Locale.US)) + " IST"
}

/** One bounded night session (<= 8 min), then self-chains. Runs with the screen off while charging. */
class EvaluationNightWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    // Released by onStopped(): the inter-run pause blocks without polling and ends at once when the OS stops us.
    private val stopSignal = java.util.concurrent.CountDownLatch(1)
    override fun onStopped() { stopSignal.countDown() }
    override fun doWork(): Result {
        val outcome = EvaluationNightScheduler.runWorker(applicationContext,
            plannedAt = inputData.getLong(EvaluationNightScheduler.KEY_PLANNED_AT, 0L),
            stopped = { isStopped },
            elapsed = { android.os.SystemClock.elapsedRealtime() },
            sleep = { ms -> stopSignal.await(ms, TimeUnit.MILLISECONDS) })
        return if (outcome == "PAUSED_STOPPED" || isStopped) Result.retry() else Result.success()
    }
}

/** Unconstrained 07:00 IST status, separate from migration success and from the recovery pass. */
class EvaluationNightSummaryWorker(context: Context, params: WorkerParameters) : Worker(context, params) {
    override fun doWork(): Result {
        runCatching { EvaluationNightScheduler.postSummary(applicationContext) }
        return Result.success()
    }
}
