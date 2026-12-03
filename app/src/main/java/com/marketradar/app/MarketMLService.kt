// MarketMLService.kt
// Market Radar v2.1 — Nightly ML Training Service
// Add to: E:\APP\Marketapp-main\app\src\main\java\com\marketradar\app\
//
// Wires together:
//   - AlarmManager: triggers at 11 PM nightly
//   - Chaquopy: runs ml_train.py on device
//   - Supabase: stores training results to ml_models + ml_performance
//   - NativeBridge: exposes ML model status to WebView
//
// Manifest entry (add to AndroidManifest.xml inside <application>):
//   <service android:name=".MarketMLService" android:exported="false"/>
//   <receiver android:name=".MLAlarmReceiver" android:exported="false"/>

package com.marketradar.app

import android.app.AlarmManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.IBinder
import android.util.JsonReader
import android.util.JsonToken
import android.util.Log
import androidx.core.app.NotificationCompat
import com.chaquo.python.Python
import com.chaquo.python.PyObject
import com.marketradar.app.util.LogBuffer
import kotlinx.coroutines.*
import java.io.File
import java.io.FileOutputStream
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone

// ─────────────────────────────────────────────────────────────────────────────
// ALARM RECEIVER — wakes up at 11 PM and starts training
// ─────────────────────────────────────────────────────────────────────────────

class MLAlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        Log.i("MLAlarmReceiver", "Ignoring stale 11 PM ML alarm — nightly training is disabled")
        MarketMLService.cancelNightlyTraining(context)
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// EVALUATION ALARM RECEIVER — fires at 4:30 PM, shows notification with button
// ─────────────────────────────────────────────────────────────────────────────

class EvaluationAlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        // R7: the evening alarm also requests the polling-independent Daily review catch-up (never blocked by
        // the teacher evaluation below; the review job has its own ledger and retries).
        DailyReviewScheduler.request(context, "evening_evaluation_alarm")
        val isContinuation = intent.getBooleanExtra("continuation", false)
        val requestedSessionDate = intent.getStringExtra("session_date")
        val istToday = MarketMLService.todayIstDate()
        val targetDate = MarketMLService.resolveEvaluationAlarmSessionDate(
            isContinuation = isContinuation,
            requestedSessionDate = requestedSessionDate,
            todayIst = istToday
        )
        val prefs = context.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
        val firedAt = System.currentTimeMillis()
        prefs.edit()
            .putString("evaluation_alarm_fired_date", targetDate)
            .putLong("evaluation_alarm_fired_at_ms", firedAt)
            .putBoolean("evaluation_alarm_continuation", isContinuation)
            .commit()
        if (targetDate == prefs.getString("evaluation_done_date", null)) {
            Log.i(
                "EvaluationAlarmReceiver",
                "Skipping — evaluation already done for $targetDate (continuation=$isContinuation)"
            )
            MarketMLService.clearEvaluationStatusNotification(context)
            return
        }
        // Ordinary daily alarms still obey the same-day reminder window.
        // True continuations must resume historical sessions even outside it.
        if (!MarketMLService.shouldBypassEvaluationReminderWindow(isContinuation)) {
            val nowIst = Calendar.getInstance(MarketMLService.IST)
            val marketStatus = MarketOpenScheduler.currentStatus(nowIst)
            if (!MarketMLService.isEvaluationReminderWindow(nowIst, marketStatus)) {
                Log.i("EvaluationAlarmReceiver", "Skipping — outside evaluation reminder window")
                MarketMLService.scheduleDayEvaluationReminder(context)
                return
            }
        }
        if (targetDate == prefs.getString("evaluation_running_date", null)) {
            Log.i(
                "EvaluationAlarmReceiver",
                "Evaluation already running for $targetDate; retaining a retry reminder"
            )
            MarketMLService.publishEvaluationStatus(
                context,
                "Day Evaluation Running",
                if (isContinuation) {
                    "Historical evaluation for $targetDate is still running. Progress is available in ML status."
                } else {
                    "Today's evaluation is still running. Progress is available in ML status."
                },
                sessionDate = targetDate,
                allowRetry = false
            )
            if (isContinuation) {
                MarketMLService.scheduleEvaluationContinuation(context, targetDate)
            } else {
                MarketMLService.scheduleNextEvaluationReminder(context)
            }
            return
        }

        Log.i(
            "EvaluationAlarmReceiver",
            "Evaluation alarm fired — starting evaluation for $targetDate (continuation=$isContinuation)"
        )
        val runIntent = Intent(context, MarketMLService::class.java).apply {
            action = "ACTION_DAY_EVALUATION"
            putExtra("session_date", targetDate)
        }
        var autoStartStatus = "STARTED"
        var autoStartError = ""
        try {
            context.startForegroundService(runIntent)
        } catch (e: Exception) {
            autoStartStatus = "FAILED"
            autoStartError = e.message ?: e.javaClass.simpleName
            Log.e("EvaluationAlarmReceiver", "DAY_EVAL_AUTO_START_FAIL: $autoStartError")
        }
        prefs.edit()
            .putString("evaluation_auto_start_date", targetDate)
            .putLong("evaluation_auto_start_at_ms", System.currentTimeMillis())
            .putString("evaluation_auto_start_status", autoStartStatus)
            .putString("evaluation_auto_start_error", autoStartError)
            .putBoolean("evaluation_auto_start_continuation", isContinuation)
            .commit()
        MarketMLService.publishEvaluationStatus(
            context,
            if (autoStartStatus == "STARTED") "Day Evaluation Running" else "Day Evaluation Needs Retry",
            if (autoStartStatus == "STARTED") {
                if (isContinuation) {
                    "Continuing evaluation for $targetDate from the saved checkpoint. Open ML status to follow progress."
                } else {
                    "Today's evaluation started automatically. Open ML status to follow progress."
                }
            } else {
                if (isContinuation) {
                    "Automatic continuation for $targetDate failed. Tap to retry from the saved checkpoint."
                } else {
                    "Automatic start failed. Tap to retry today's evaluation."
                }
            },
            sessionDate = targetDate,
            allowRetry = autoStartStatus != "STARTED"
        )

        // Continuations already own the one-minute resume path; ordinary alarms
        // keep the 30-minute reminder cadence.
        if (isContinuation) {
            // Do not overwrite the continuation with a same-day reminder that
            // would discard the historical session_date.
        } else {
            MarketMLService.scheduleNextEvaluationReminder(context)
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────────
// ML SERVICE
// ─────────────────────────────────────────────────────────────────────────────

class MarketMLService : Service() {

    private data class TeacherResearchBuildResult(
        val success: Boolean,
        val error: String? = null
    )

    companion object {
        private const val TAG = "MarketMLService"
        private const val EVALUATION_NOTIFICATION_CHANNEL = "ml_evaluation"
        private const val EVALUATION_NOTIFICATION_ID = 2003
        private const val EVENING_EVAL_TIMEOUT_MS = 45 * 60 * 1000L
        private const val EVAL_BATCH_SIZE = 4
        private const val EVAL_BATCH_TIMEOUT_MS = 180_000L
        private const val MONTHLY_RETRAIN_GATE_ROWS = 500
        private const val RETRAIN_DISABLED_REASON = "Retrain paused until canonical won-label unification is completed."
        private const val TEACHER_RESEARCH_GENERATED_CANDIDATE_CAP = 20
        private const val TEACHER_RESEARCH_RANKED_CANDIDATE_CAP = 30
        private const val TEACHER_RESEARCH_REJECTED_CANDIDATE_CAP = 12
        private const val TEACHER_RESEARCH_REJECTED_OUTCOME_CAP = 500
        /**
         * Contract-identity / lot / DTE keys retained by compactTeacherResearchCandidate.
         * Nested `contract_identity` object is kept whole when present.
         * index / expiry / tDTE remain in the main allowlist below.
         */
        /** Decision 10: existing bounds, unchanged (measure before tuning). */
        internal const val ONLINE_UPDATE_TIMEOUT_MS = 30_000L
        internal const val TEMPORAL_TRAIN_TIMEOUT_MS = 45_000L

        internal val CONTRACT_IDENTITY_COMPACTION_KEYS = arrayOf(
            "index_key",
            "expiry_cycle",
            "calendar_dte",
            "trading_dte",
            "dte_basis",
            "dte_source",
            "dte_calendar_version",
            "contract_lot_size",
            "number_of_lots",
            "lot_size",
            "quantity_units",
            "quantity_unit",
            "lot_source",
            "lot_table_version",
            "lot_as_of",
            "lot_conflict",
            "matched_rule_id",
            "captured_contract_lot",
            "rule_contract_lot",
            "contract_identity_quarantine",
            "evaluation_ineligible",
            "calibration_ineligible",
            "contract_identity",
            "contract_identity_digest",
            "identity_complete",
            "exclusion_reason",
            "retained_for_recovery"
        )
        internal val IST: TimeZone = TimeZone.getTimeZone("Asia/Kolkata")
        internal const val EVAL_STALE_AFTER_MS = 15 * 60 * 1000L
        private const val EVAL_REMINDER_START_MIN = 16 * 60 + 30
        private const val EVAL_REMINDER_END_MIN = 18 * 60 + 30
        // `onStartCommand` can receive an alarm launch and a notification tap
        // back-to-back. Keep foreground ownership until every accepted action
        // finishes, and allow only one evaluator in this app process.
        private val serviceActionLock = Any()
        private val activeServiceActions = mutableSetOf<Int>()
        private var activeEvaluationSession: String? = null

        internal fun isEvaluationSessionActive(sessionDate: String): Boolean = synchronized(serviceActionLock) {
            activeEvaluationSession == sessionDate
        }

        // File paths inside app's internal storage
        fun backtestPath(ctx: Context): String =
            File(ctx.filesDir, "backtest_trades.csv").absolutePath

        fun appTradesPath(ctx: Context): String {
            val root = File(ctx.filesDir, "paper_trades_export")
            val read = CanonicalExportStore.readCurrentPaper(root)
            require(read.ok && read.manifest != null) { "paper_export_unavailable:${read.reason}" }
            val generationId = read.manifest.optString("generation_id")
            return File(File(File(root, CanonicalExportStore.GENERATIONS_DIR), generationId), "paper_trades.json").absolutePath
        }

        fun canonicalEvaluationInputPaths(ctx: Context): Pair<String, String> {
            val root = File(ctx.filesDir, "canonical_eval_export")
            val resolved = CanonicalExportStore.resolveCurrentFiles(root)
            require(resolved.ok && resolved.outcomesFile != null && resolved.snapshotsFile != null) {
                "canonical_eval_export_unavailable:${resolved.reason}"
            }
            return resolved.outcomesFile.absolutePath to resolved.snapshotsFile.absolutePath
        }

        fun modelPath(ctx: Context): String =
            File(ctx.filesDir, "ml_model.json").absolutePath

        fun temporalModelPath(ctx: Context): String =
            File(ctx.filesDir, "temporal_model.json").absolutePath

        private fun evaluationDir(ctx: Context): File =
            File(ctx.filesDir, "day_evaluation").apply { mkdirs() }

        fun evaluationSnapshotsPath(ctx: Context, sessionDate: String): String =
            File(evaluationDir(ctx), "snapshots_$sessionDate.json").absolutePath

        fun evaluationChainPath(ctx: Context, sessionDate: String): String =
            File(evaluationDir(ctx), "chain_filtered_v3_$sessionDate.json").absolutePath

        fun evaluationPrepareCompletePath(ctx: Context, sessionDate: String): String =
            File(evaluationDir(ctx), "chain_filtered_v3_$sessionDate.complete").absolutePath

        fun evaluationOutcomesPath(ctx: Context, sessionDate: String): String =
            File(evaluationDir(ctx), "outcomes_$sessionDate.json").absolutePath

        fun evaluationResearchReportPath(ctx: Context, sessionDate: String): String =
            File(evaluationDir(ctx), "teacher_research_$sessionDate.json").absolutePath

        // ── Schedule nightly 11 PM alarm ─────────────────────────────────
        fun scheduleNightlyTraining(context: Context) {
            cancelNightlyTraining(context)
            Log.i(TAG, "Nightly ML training schedule skipped — manual/monthly gated retraining only")
        }

        // ── Cancel alarm ─────────────────────────────────────────────────
        fun cancelNightlyTraining(context: Context) {
            val am = context.getSystemService(ALARM_SERVICE) as AlarmManager
            val intent = PendingIntent.getBroadcast(
                context, 0,
                Intent(context, MLAlarmReceiver::class.java),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            am.cancel(intent)
        }

        // ── Schedule first evaluation reminder at 4:30 PM IST (one-shot) ──
        fun scheduleDayEvaluationReminder(context: Context) {
            val istToday = todayIstDate()
            val prefs = context.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
            if (istToday == prefs.getString("evaluation_done_date", null)) {
                Log.i(TAG, "Skipping schedule — evaluation already done today")
                cancelDayEvaluationReminder(context)
                return
            }

            val am = context.getSystemService(ALARM_SERVICE) as AlarmManager
            val intent = PendingIntent.getBroadcast(
                context, 1002,
                Intent(context, EvaluationAlarmReceiver::class.java),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )

            val cal = nextEvaluationReminderAt()

            am.set(AlarmManager.RTC_WAKEUP, cal.timeInMillis, intent)
            Log.i(TAG, "First evaluation reminder scheduled at ${cal.time}")
        }

        // ── Schedule next evaluation reminder 30 min from now (one-shot) ──
        fun scheduleNextEvaluationReminder(context: Context) {
            val prefs = context.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
            val today = todayIstDate()
            if (prefs.getString("evaluation_done_date", null) == today) {
                cancelDayEvaluationReminder(context)
                return
            }
            val nowIst = Calendar.getInstance(IST)
            val marketStatus = MarketOpenScheduler.currentStatus(nowIst)
            if (!isEvaluationReminderWindow(nowIst, marketStatus)) {
                scheduleDayEvaluationReminder(context)
                return
            }
            val am = context.getSystemService(ALARM_SERVICE) as AlarmManager
            val intent = PendingIntent.getBroadcast(
                context, 1002,
                Intent(context, EvaluationAlarmReceiver::class.java),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )

            val cal = Calendar.getInstance(IST).apply {
                timeInMillis = System.currentTimeMillis() + 30 * 60 * 1000L
                set(Calendar.SECOND, 0)
                set(Calendar.MILLISECOND, 0)
            }

            am.set(AlarmManager.RTC_WAKEUP, cal.timeInMillis, intent)
            Log.i(TAG, "Next evaluation reminder scheduled in 30 min at ${cal.time}")
        }

        // A long evaluation must continue automatically from its atomic
        // checkpoint.  Waiting for the normal 30-minute reminder makes a
        // recoverable timeout look like a failed day and invites duplicate
        // manual retries.
        fun scheduleEvaluationContinuation(context: Context, sessionDate: String) {
            val prefs = context.getSharedPreferences("market_radar", Context.MODE_PRIVATE)
            if (prefs.getString("evaluation_done_date", null) == sessionDate) {
                cancelDayEvaluationReminder(context)
                return
            }
            val am = context.getSystemService(ALARM_SERVICE) as AlarmManager
            val intent = PendingIntent.getBroadcast(
                context, 1002,
                Intent(context, EvaluationAlarmReceiver::class.java).apply {
                    putExtra("session_date", sessionDate)
                    putExtra("continuation", true)
                },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            am.set(AlarmManager.RTC_WAKEUP, System.currentTimeMillis() + 60_000L, intent)
            Log.i(TAG, "Evaluation continuation scheduled in 1 min for $sessionDate")
        }

        fun cancelDayEvaluationReminder(context: Context) {
            val am = context.getSystemService(ALARM_SERVICE) as AlarmManager
            val intent = PendingIntent.getBroadcast(
                context, 1002,
                Intent(context, EvaluationAlarmReceiver::class.java),
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            am.cancel(intent)
            clearEvaluationStatusNotification(context)
        }

        fun publishEvaluationStatus(
            context: Context,
            title: String,
            body: String,
            sessionDate: String = todayIstDate(),
            allowRetry: Boolean
        ) {
            val manager = context.getSystemService(android.app.NotificationManager::class.java) ?: return
            if (android.os.Build.VERSION.SDK_INT >= android.os.Build.VERSION_CODES.O) {
                manager.createNotificationChannel(
                    android.app.NotificationChannel(
                        EVALUATION_NOTIFICATION_CHANNEL,
                        "Day Evaluation",
                        android.app.NotificationManager.IMPORTANCE_DEFAULT
                    )
                )
            }
            val targetIntent = if (allowRetry) {
                Intent(context, MarketMLService::class.java).apply {
                    action = "ACTION_DAY_EVALUATION"
                    putExtra("session_date", sessionDate)
                }
            } else {
                context.packageManager.getLaunchIntentForPackage(context.packageName)?.apply {
                    putExtra("openTab", "ml")
                    flags = Intent.FLAG_ACTIVITY_SINGLE_TOP
                } ?: Intent(context, MainActivity::class.java).apply {
                    putExtra("openTab", "ml")
                    flags = Intent.FLAG_ACTIVITY_SINGLE_TOP
                }
            }
            val pending = if (allowRetry) {
                PendingIntent.getForegroundService(
                    context,
                    1002,
                    targetIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
            } else {
                PendingIntent.getActivity(
                    context,
                    EVALUATION_NOTIFICATION_ID,
                    targetIntent,
                    PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
                )
            }
            val notification = android.app.Notification.Builder(context, EVALUATION_NOTIFICATION_CHANNEL)
                .setContentTitle(title)
                .setContentText(body)
                .setSmallIcon(android.R.drawable.ic_menu_manage)
                .setContentIntent(pending)
                .setAutoCancel(true)
                .build()
            manager.notify(EVALUATION_NOTIFICATION_ID, notification)
        }

        fun clearEvaluationStatusNotification(context: Context) {
            context.getSystemService(android.app.NotificationManager::class.java)
                ?.cancel(EVALUATION_NOTIFICATION_ID)
        }

        internal fun todayIstDate(): String {
            return java.text.SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
                timeZone = IST
            }.format(Date())
        }

        internal fun isEvaluationReminderWindow(
            now: Calendar = Calendar.getInstance(IST),
            status: MarketOpenScheduler.MarketClockStatus = MarketOpenScheduler.currentStatus(now)
        ): Boolean {
            if (!status.marketDay) return false
            val minutes = now.get(Calendar.HOUR_OF_DAY) * 60 + now.get(Calendar.MINUTE)
            return minutes in EVAL_REMINDER_START_MIN..EVAL_REMINDER_END_MIN
        }

        /**
         * Continuations preserve the historical session_date from the intent.
         * Ordinary alarms always target today IST.
         */
        internal fun resolveEvaluationAlarmSessionDate(
            isContinuation: Boolean,
            requestedSessionDate: String?,
            todayIst: String
        ): String {
            val requested = requestedSessionDate?.trim().orEmpty()
            return if (isContinuation && requested.isNotEmpty()) requested else todayIst
        }

        /** Only true continuations may bypass the same-day reminder window. */
        internal fun shouldBypassEvaluationReminderWindow(isContinuation: Boolean): Boolean =
            isContinuation

        private fun nextEvaluationReminderAt(from: Calendar = Calendar.getInstance(IST)): Calendar {
            val next = Calendar.getInstance(IST).apply {
                timeInMillis = from.timeInMillis
                set(Calendar.SECOND, 0)
                set(Calendar.MILLISECOND, 0)
            }
            while (true) {
                val status = MarketOpenScheduler.currentStatus(next)
                val minutes = next.get(Calendar.HOUR_OF_DAY) * 60 + next.get(Calendar.MINUTE)
                if (status.marketDay && minutes < EVAL_REMINDER_START_MIN) {
                    next.set(Calendar.HOUR_OF_DAY, 16)
                    next.set(Calendar.MINUTE, 30)
                    return next
                }
                if (status.marketDay && minutes in EVAL_REMINDER_START_MIN..EVAL_REMINDER_END_MIN) {
                    // App/service startup during the active post-close window
                    // must catch up today, not replace the pending reminder with
                    // tomorrow's 16:30 alarm.
                    next.add(Calendar.MINUTE, 1)
                    return next
                }
                next.add(Calendar.DATE, 1)
                next.set(Calendar.HOUR_OF_DAY, 16)
                next.set(Calendar.MINUTE, 30)
                if (MarketOpenScheduler.currentStatus(next).marketDay) return next
            }
        }

        // ── Validate model is loaded and usable ───────────────────────────
        fun validateModel(context: Context): MLModelStatus {
            return try {
                val py = Python.getInstance()
                val module = py.getModule("ml_train")
                val result = runBlocking {
                    withTimeoutOrNull(10_000L) {
                        module.callAttr("validate_model", modelPath(context)).toString()
                    }
                } ?: return MLModelStatus(ok = false, error = "Timeout")
                val json = org.json.JSONObject(result)
                MLModelStatus(
                    ok          = json.optBoolean("ok", false),
                    version     = json.optString("version", "unknown"),
                    nTrain      = json.optInt("n_train", 0),
                    thrTake     = json.optDouble("thr_take", 0.70),
                    thrWatch    = json.optDouble("thr_watch", 0.58),
                    baseWr      = json.optDouble("base_wr", 0.588),
                    sampleP     = json.optDouble("sample_p", 0.5),
                    error       = json.optString("error", "")
                )
            } catch (e: Exception) {
                Log.e(TAG, "Model validation failed: ${e.message}")
                MLModelStatus(ok = false, error = e.message ?: "unknown")
            }
        }

        // ── Predict on a candidate dict (call from NativeBridge) ──────────
        fun predictCandidate(candidateJson: String): String {
            return try {
                val py = Python.getInstance()
                val json = py.getModule("json")
                val mle = py.getModule("ml_engine")
                val engine = mle.get("_ML_ENGINE") ?: return "{}" // MLS2: use _ML_ENGINE
                
                // MLS1: Use json.loads instead of eval() to avoid RCE vulnerabilities
                val cand = json.callAttr("loads", candidateJson)
                
                val result = runBlocking {
                    withTimeoutOrNull(5_000L) {
                        engine.callAttr("predict", cand)
                    }
                } ?: return "{}"
                result.toString()
            } catch (e: Exception) {
                Log.w(TAG, "Predict failed: ${e.message}")
                "{}"
            }
        }
    }

    private val scope = CoroutineScope(Dispatchers.IO + SupervisorJob())
    private val prefs by lazy { getSharedPreferences("market_radar", Context.MODE_PRIVATE) }
    private val istTz: TimeZone = TimeZone.getTimeZone("Asia/Kolkata")

    override fun onCreate() {
        super.onCreate()
        Log.i(TAG, "MarketMLService created: pid=${android.os.Process.myPid()}")
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!CloudRecovery.canMonitor()) { stopSelf(); return START_NOT_STICKY }
        val action = intent?.action
        // B3: Must promote to foreground within 5s on Android 8+
        val channel = android.app.NotificationChannel(
            "ml_training", "ML Engine Updates",
            android.app.NotificationManager.IMPORTANCE_LOW
        )
        val nm = getSystemService(android.app.NotificationManager::class.java)
        nm?.createNotificationChannel(channel)
        
        val notification = NotificationCompat.Builder(this, "ml_training")
            .setContentTitle("ML Engine")
            .setContentText(when (action) {
                "ACTION_CHECK_RETRAIN" -> "Checking retrain readiness"
                "ACTION_CONFIRM_TRAIN", "ACTION_TRAIN_NIGHTLY" -> "Training ML model"
                "ACTION_ONLINE_UPDATE" -> "Updating from closed trade"
                "ACTION_TRAIN_TEMPORAL" -> "Training temporal model"
                "ACTION_DAY_EVALUATION" -> "Running day evaluation"
                "ACTION_PERCENTILE_FINALIZE" -> "Finalizing context percentiles"
                else -> "Working"
            })
            .setSmallIcon(android.R.drawable.ic_menu_manage)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setOngoing(true)
            .build()
        
        startForeground(2002, notification)
        registerServiceAction(startId)
        Log.i(TAG, "onStartCommand: action=$action sessionDate=${intent?.getStringExtra("session_date")}")
        
        when (action) {
            "ACTION_CHECK_RETRAIN" -> {
                scope.launch {
                    try {
                        checkRetrainReadiness()
                    } catch (t: Throwable) {
                        Log.e(TAG, "RETRAIN_ACTION_FAIL: ${t.message}", t)
                    } finally {
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_CONFIRM_TRAIN", "ACTION_TRAIN_NIGHTLY" -> {
                scope.launch {
                    try {
                        runNightlyTraining()
                    } catch (t: Throwable) {
                        Log.e(TAG, "TRAIN_ACTION_FAIL: ${t.message}", t)
                    } finally {
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_ONLINE_UPDATE" -> {
                val tradeJson = intent.getStringExtra("trade_json")
                if (tradeJson == null) {
                    finishServiceAction(startId)
                    return START_NOT_STICKY
                }
                scope.launch {
                    try {
                        runOnlineUpdate(tradeJson)
                    } catch (t: Throwable) {
                        Log.e(TAG, "ONLINE_UPDATE_ACTION_FAIL: ${t.message}", t)
                    } finally {
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_TRAIN_TEMPORAL" -> {
                scope.launch {
                    try {
                        runTemporalTraining()
                    } catch (t: Throwable) {
                        Log.e(TAG, "TEMPORAL_TRAIN_ACTION_FAIL: ${t.message}", t)
                    } finally {
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_DAY_EVALUATION" -> {
                val sessionDate = intent.getStringExtra("session_date")?.ifBlank { null } ?: todayIstDate()
                val forceAnyway = intent.getBooleanExtra("force_anyway", false)
                if (!claimEvaluationSession(sessionDate)) {
                    Log.w(TAG, "DAY_EVAL_DUPLICATE_IGNORED: requested=$sessionDate active=${activeEvaluationSessionSnapshot()}")
                    finishServiceAction(startId)
                    return START_NOT_STICKY
                }
                scope.launch {
                    try {
                        Log.i(TAG, "DAY_EVAL_LAUNCHED: sessionDate=$sessionDate force=$forceAnyway")
                        prefs.edit()
                            .putString("teacher_research_report_status", "PENDING")
                            .remove("teacher_research_report_error")
                            .commit()
                        runDayEvaluation(sessionDate, forceAnyway)
                    } catch (t: Throwable) {
                        updateEvaluationJobState(sessionDate, "FAILED", "Evaluation stopped; saved progress is retained. Retry resumes this session.",
                            running = false, lastError = "${t.javaClass.simpleName}: ${t.message}")
                        Log.e(TAG, "DAY_EVAL_ACTION_FAIL: ${t.message}", t)
                        LogBuffer.recordCrash(
                            TAG,
                            "DAY_EVAL_ACTION_FAIL: ${t.message}",
                            t
                        )
                    } finally {
                        releaseEvaluationSession(sessionDate)
                        clearPostCloseHandoffState(reason = "day_evaluation_action")
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_PERCENTILE_FINALIZE" -> {
                val sessionDate = intent.getStringExtra("session_date")?.ifBlank { null } ?: todayIstDate()
                scope.launch {
                    try {
                        runC3PercentileFinalization(sessionDate)
                    } catch (t: Throwable) {
                        Log.e(TAG, "C3_FINALIZE_ACTION_FAIL: ${t.message}", t)
                        // Do not overwrite a terminal, evidence-based
                        // INELIGIBLE/DONE result with a late service exception.
                        val phase = prefs.getString("c3_finalization_phase", "") ?: ""
                        if (phase !in setOf("DONE", "INELIGIBLE")) {
                            updateC3FinalizationState(sessionDate, "FAILED", "C3 finalization failed: ${t.message}", running = false, lastError = t.message)
                        }
                    } finally {
                        finishServiceAction(startId)
                    }
                }
            }
            "ACTION_EXPORT_BACKTEST" -> {
                finishServiceAction(startId)
            }
            else -> {
                // Unknown action — shouldn't happen but don't leak foreground
                finishServiceAction(startId)
            }
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        synchronized(serviceActionLock) {
            activeServiceActions.clear()
            activeEvaluationSession = null
        }
        clearPostCloseHandoffState(reason = "service_destroy")
        scope.cancel()
        super.onDestroy()
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "FGS_ON_TIMEOUT: startId=$startId fgsType=$fgsType")
        val activeDate = activeEvaluationSessionSnapshot()
        if (!activeDate.isNullOrBlank()) {
            val done = prefs.getString("evaluation_done_date", "") == activeDate
            val currentPhase = prefs.getString("evaluation_phase", "") ?: ""
            updateEvaluationJobState(
                sessionDate = activeDate,
                phase = if (done) currentPhase.ifBlank { "LABELS_SAVED" } else "STALLED",
                message = "Evaluation paused at foreground service limit; saved progress retained.",
                running = false,
                lastError = "FGS_TIMEOUT_$fgsType"
            )
            scheduleEvaluationContinuation(this, activeDate)
        }
        stopForeground(STOP_FOREGROUND_DETACH)
        stopSelf(startId)
    }

    private fun registerServiceAction(startId: Int) {
        synchronized(serviceActionLock) {
            activeServiceActions += startId
        }
    }

    private fun finishServiceAction(startId: Int) {
        val shouldStop = synchronized(serviceActionLock) {
            activeServiceActions.remove(startId)
            activeServiceActions.isEmpty()
        }
        if (shouldStop) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    private fun claimEvaluationSession(sessionDate: String): Boolean = synchronized(serviceActionLock) {
        if (activeEvaluationSession != null) {
            false
        } else {
            activeEvaluationSession = sessionDate
            true
        }
    }

    private fun releaseEvaluationSession(sessionDate: String) {
        synchronized(serviceActionLock) {
            if (activeEvaluationSession == sessionDate) activeEvaluationSession = null
        }
    }

        private fun activeEvaluationSessionSnapshot(): String? = synchronized(serviceActionLock) {
            activeEvaluationSession
        }

    private fun updateEvaluationJobState(
        sessionDate: String,
        phase: String,
        message: String,
        totalSnapshots: Int? = null,
        completedSnapshots: Int? = null,
        producedCount: Int? = null,
        persistedCount: Int? = null,
        running: Boolean,
        lastError: String? = null
    ) {
        val now = System.currentTimeMillis()
        val editor = prefs.edit()
            .putString("evaluation_job_date", sessionDate)
            .putString("evaluation_phase", phase)
            .putString("last_evaluation_message", message)
            .putLong("evaluation_job_updated_at_ms", now)
            .putString("evaluation_running_date", if (running) sessionDate else "")
            .putLong("evaluation_started_at_ms", if (running) {
                val existing = prefs.getLong("evaluation_started_at_ms", 0L)
                if (existing > 0L) existing else now
            } else 0L)

        if (totalSnapshots != null) editor.putInt("evaluation_total_snapshots", totalSnapshots)
        if (completedSnapshots != null) editor.putInt("evaluation_completed_snapshots", completedSnapshots)
        if (producedCount != null) editor.putInt("last_evaluation_produced_count", producedCount)
        if (persistedCount != null) editor.putInt("last_evaluation_outcome_count", persistedCount)
        if (lastError.isNullOrBlank()) editor.remove("evaluation_last_error") else editor.putString("evaluation_last_error", lastError)
        editor.commit()
    }

    private fun updateC3FinalizationState(
        sessionDate: String,
        phase: String,
        message: String,
        frameCount: Int? = null,
        rowCount: Int? = null,
        verifiedRows: Int? = null,
        running: Boolean,
        lastError: String? = null,
        reasonCode: String? = null,
        reason: String? = null
    ) {
        // Batch B: phase / reason / error / sessionDate are separate fields.
        // INELIGIBLE and SKIPPED_NO_FRAMES must never populate c3_finalization_last_error.
        // FAILED retains a real exception/failure error. DONE clears obsolete error/reason.
        val normalizedPhase = phase.trim().uppercase(Locale.US)
        val editor = prefs.edit()
            .putString("c3_finalization_date", sessionDate)
            .putString("c3_finalization_session_date", sessionDate)
            .putString("c3_finalization_phase", normalizedPhase)
            .putString("c3_finalization_message", message)
            .putLong("c3_finalization_updated_at_ms", System.currentTimeMillis())
            .putBoolean("c3_finalization_running", running)
        if (frameCount != null) editor.putInt("c3_finalization_frame_count", frameCount)
        if (rowCount != null) editor.putInt("c3_finalization_row_count", rowCount)
        if (verifiedRows != null) editor.putInt("c3_finalization_verified_rows", verifiedRows)

        when (normalizedPhase) {
            "INELIGIBLE", "SKIPPED_NO_FRAMES" -> {
                editor.remove("c3_finalization_last_error")
                val code = reasonCode?.takeIf { it.isNotBlank() } ?: "C3_INELIGIBLE"
                val text = reason?.takeIf { it.isNotBlank() } ?: message
                editor.putString("c3_finalization_reason_code", code)
                editor.putString("c3_finalization_reason", text)
            }
            "DONE" -> {
                editor.remove("c3_finalization_last_error")
                editor.remove("c3_finalization_reason_code")
                editor.remove("c3_finalization_reason")
            }
            "FAILED" -> {
                val err = lastError?.takeIf { it.isNotBlank() } ?: message
                editor.putString("c3_finalization_last_error", err)
                if (!reasonCode.isNullOrBlank()) editor.putString("c3_finalization_reason_code", reasonCode)
                else editor.putString("c3_finalization_reason_code", "C3_FAILED")
                if (!reason.isNullOrBlank()) editor.putString("c3_finalization_reason", reason)
                else editor.putString("c3_finalization_reason", message)
            }
            else -> {
                // PENDING/RUNNING/QUEUED/PREPARING/BUILDING/UPLOADING: keep reason optional, never invent error.
                if (lastError.isNullOrBlank()) editor.remove("c3_finalization_last_error")
                else editor.putString("c3_finalization_last_error", lastError)
                if (!reasonCode.isNullOrBlank()) editor.putString("c3_finalization_reason_code", reasonCode)
                if (!reason.isNullOrBlank()) editor.putString("c3_finalization_reason", reason)
            }
        }
        editor.commit()
        Log.i(
            TAG,
            "C3_STATE: date=$sessionDate phase=$normalizedPhase reasonCode=${prefs.getString("c3_finalization_reason_code","")} " +
                "hasError=${!prefs.getString("c3_finalization_last_error","").isNullOrBlank()}"
        )
    }

    private fun startC3PercentileFinalization(sessionDate: String) {
        updateC3FinalizationState(sessionDate, "QUEUED", "C3 percentile finalization queued after evaluation.", running = false)
        try {
            startForegroundService(Intent(this, MarketMLService::class.java).apply {
                action = "ACTION_PERCENTILE_FINALIZE"
                putExtra("session_date", sessionDate)
            })
        } catch (e: Exception) {
            Log.e(TAG, "C3_FINALIZE_START_FAIL: ${e.message}", e)
            updateC3FinalizationState(sessionDate, "FAILED", "C3 finalization could not start: ${e.message}", running = false, lastError = e.message)
        }
    }

    private fun currentCoverageIntegrity(sessionDate: String): String {
        val integrityDate = prefs.getString("coverage_integrity_date", "") ?: ""
        if (integrityDate != sessionDate) return ""
        val issue = currentCoverageIntegrityIssue(sessionDate)
        return when ((prefs.getString("coverage_integrity", "") ?: "").uppercase(Locale.US)) {
            "CLEAN" -> "COMPLETE"
            "PARTIAL_COVERAGE" -> "PARTIAL"
            "INTEGRITY_BROKEN" -> normalizeBrokenCoverageIntegrity(issue)
            else -> prefs.getString("coverage_integrity", "") ?: ""
        }
    }

    private fun currentCoverageIntegrityIssue(sessionDate: String): String {
        val integrityDate = prefs.getString("coverage_integrity_date", "") ?: ""
        if (integrityDate != sessionDate) return ""
        return prefs.getString("coverage_integrity_issue", "") ?: ""
    }

    private fun normalizeBrokenCoverageIntegrity(issue: String): String {
        return when (issue.uppercase(Locale.US)) {
            "", "NONE" -> "COMPLETE"
            "SNAPSHOT_OVERRUN" -> "COMPLETE_WITH_RETRIES"
            else -> "INTEGRITY_BROKEN"
        }
    }

    private fun markIncompleteSession(sessionDate: String, reason: String, totalSnapshots: Int) {
        prefs.edit()
            .remove("evaluation_done_date")
            .putString("teacher_research_report_status", "NOT_APPLICABLE")
            .putString("teacher_research_report_error", reason)
            .commit()
        updateEvaluationJobState(
            sessionDate = sessionDate,
            phase = "INCOMPLETE_SESSION",
            message = "Evaluation blocked for $sessionDate because session integrity is broken ($reason). Normal teacher evaluation is disabled for this session.",
            totalSnapshots = totalSnapshots,
            completedSnapshots = 0,
            producedCount = 0,
            persistedCount = 0,
            running = false,
            lastError = reason
        )
    }

    private fun readJsonArrayFile(file: File): org.json.JSONArray {
        if (!file.exists()) return org.json.JSONArray()
        val raw = file.readText().trim()
        if (raw.isBlank()) throw IllegalStateException("Evaluation output ${file.name} is empty")
        return try {
            org.json.JSONArray(raw)
        } catch (t: Throwable) {
            throw IllegalStateException("Evaluation output ${file.name} is malformed", t)
        }
    }

    private fun writeJsonArrayFile(file: File, body: org.json.JSONArray) {
        writeJsonArrayFileStreamed(file, body)
    }

    private fun writeJsonArrayFileStreamed(file: File, body: org.json.JSONArray) {
        file.parentFile?.mkdirs()
        val temp = File(file.parentFile, "${file.name}.tmp")
        if (temp.exists()) temp.delete()
        temp.bufferedWriter().use { writer ->
            writer.write("[")
            var first = true
            for (i in 0 until body.length()) {
                val row = body.optJSONObject(i) ?: continue
                if (!first) writer.write(",")
                writer.write(row.toString())
                first = false
            }
            writer.write("]")
        }
        if (!temp.renameTo(file)) {
            temp.delete()
            throw IllegalStateException("Could not atomically replace evaluation output ${file.name}")
        }
    }

    private fun countJsonArrayFile(file: File): Int {
        if (!file.exists()) return 0
        if (file.length() == 0L) throw IllegalStateException("Evaluation output ${file.name} is empty")
        return try {
            file.reader().buffered().use { source ->
                JsonReader(source).use { reader ->
                    if (reader.peek() != JsonToken.BEGIN_ARRAY) {
                        throw IllegalStateException("Evaluation output ${file.name} is not a JSON array")
                    } else {
                        var count = 0
                        reader.beginArray()
                        while (reader.hasNext()) {
                            reader.skipValue()
                            count += 1
                        }
                        reader.endArray()
                        count
                    }
                }
            }
        } catch (t: Throwable) {
            throw IllegalStateException("Evaluation output ${file.name} is malformed", t)
        }
    }

    private fun closingJsonArrayBracketOffset(file: File): Long {
        file.inputStream().buffered().use { input ->
            var offset = 0L
            var lastNonWhitespaceOffset = -1L
            var lastNonWhitespace = -1
            while (true) {
                val value = input.read()
                if (value < 0) break
                if (!value.toChar().isWhitespace()) {
                    lastNonWhitespaceOffset = offset
                    lastNonWhitespace = value
                }
                offset += 1
            }
            if (lastNonWhitespaceOffset < 0L || lastNonWhitespace.toChar() != ']') {
                throw IllegalStateException("Evaluation output ${file.name} is missing its closing bracket")
            }
            return lastNonWhitespaceOffset
        }
    }

    private fun copyFilePrefix(source: File, target: File, byteCount: Long) {
        source.inputStream().buffered().use { input ->
            target.outputStream().buffered().use { output ->
                val buffer = ByteArray(8192)
                var remaining = byteCount
                while (remaining > 0L) {
                    val read = input.read(buffer, 0, minOf(buffer.size.toLong(), remaining).toInt())
                    if (read <= 0) throw IllegalStateException("Unexpected EOF copying ${source.name}")
                    output.write(buffer, 0, read)
                    remaining -= read.toLong()
                }
            }
        }
    }

    private fun appendJsonArrayFile(file: File, rows: org.json.JSONArray, existingCountHint: Int = -1): Int {
        val encodedRows = ArrayList<String>(rows.length())
        for (i in 0 until rows.length()) {
            rows.optJSONObject(i)?.let { encodedRows += it.toString() }
        }
        // A corrupt checkpoint mid-run must not crash in a loop, but it must also not
        // be swallowed. b460 archived the file and continued from this batch while
        // leaving completedSnapshots untouched, so a corruption at batch 20 of 34
        // uploaded only batches 20-34 while still reporting the session complete —
        // and the same change suppressed EVAL_OUTPUT_COUNT_RECONCILED (the one line
        // that would have shown the shortfall) by requiring existingCount > 0.
        //
        // Archive the regenerable file, then abort this run with an actionable
        // message. Because the corrupt file is now renamed away, the retry finds no
        // outputs file, takes the !canResume branch, resets completedSnapshots to 0
        // and re-evaluates the full session — self-healing and complete, rather than
        // silently short. The strict reader stays the shared failure mode.
        val existingCount = try {
            countJsonArrayFile(file)
        } catch (t: IllegalStateException) {
            val line = "EVAL_APPEND_DISCARDED_MALFORMED_OUTPUTS: file=${file.name} " +
                "bytes=${file.length()} checkpoint=$existingCountHint error=${t.message}"
            Log.w(TAG, line)
            LogBuffer.add('W', TAG, line)
            archiveEvaluationOutput(file, "append_malformed_outputs")
            throw IllegalStateException(
                "EVAL_APPEND_RESTART_REQUIRED: ${file.name} was malformed mid-run and has been " +
                    "retained for inspection; the next run re-evaluates the session from snapshot 1.",
                t
            )
        }
        if (existingCountHint >= 0 && existingCountHint != existingCount) {
            Log.w(TAG, "EVAL_OUTPUT_COUNT_RECONCILED: file=${file.name} checkpoint=$existingCountHint actual=$existingCount")
            LogBuffer.add(
                'W',
                TAG,
                "EVAL_OUTPUT_COUNT_RECONCILED: file=${file.name} checkpoint=$existingCountHint actual=$existingCount"
            )
        }
        if (encodedRows.isEmpty()) return existingCount

        file.parentFile?.mkdirs()
        if (!file.exists() || file.length() == 0L || existingCount <= 0) {
            writeJsonArrayFile(file, org.json.JSONArray("[${encodedRows.joinToString(",")}]"))
            return encodedRows.size
        }

        val temp = File(file.parentFile, "${file.name}.append.tmp")
        if (temp.exists()) temp.delete()
        val closingOffset = closingJsonArrayBracketOffset(file)
        copyFilePrefix(file, temp, closingOffset)
        // copyFilePrefix has already written the valid array prefix into temp.
        // Reopening with File.outputStream() would truncate that prefix and
        // leave a file beginning with ',' on the second evaluator batch.
        FileOutputStream(temp, true).buffered().use { output ->
            output.write(",".toByteArray(Charsets.UTF_8))
            output.write(encodedRows.joinToString(",").toByteArray(Charsets.UTF_8))
            output.write("]".toByteArray(Charsets.UTF_8))
        }
        if (!temp.renameTo(file)) {
            temp.delete()
            throw IllegalStateException("Could not atomically append evaluation output ${file.name}")
        }
        return existingCount + encodedRows.size
    }

    private fun evalHeapLine(): String {
        val runtime = Runtime.getRuntime()
        val javaUsed = runtime.totalMemory() - runtime.freeMemory()
        val javaMax = runtime.maxMemory()
        val nativeUsed = android.os.Debug.getNativeHeapAllocatedSize()
        return "javaUsed=$javaUsed javaMax=$javaMax nativeUsed=$nativeUsed"
    }

    private fun parseJsonObject(value: Any?): org.json.JSONObject? {
        return when (value) {
            is org.json.JSONObject -> value
            is String -> {
                val trimmed = value.trim()
                if (trimmed.startsWith("{")) {
                    try {
                        org.json.JSONObject(trimmed)
                    } catch (_: Exception) {
                        null
                    }
                } else {
                    null
                }
            }
            else -> null
        }
    }

    private fun parseJsonArray(value: Any?): org.json.JSONArray? {
        return when (value) {
            is org.json.JSONArray -> value
            is String -> {
                val trimmed = value.trim()
                if (trimmed.startsWith("[")) {
                    try {
                        org.json.JSONArray(trimmed)
                    } catch (_: Exception) {
                        null
                    }
                } else {
                    null
                }
            }
            else -> null
        }
    }

    private fun streamJsonArrayFile(file: File, onRow: (org.json.JSONObject) -> Unit) {
        // Exact-file reader (R6): callers hold an EvaluationStore pin and pass the authoritative plain path.
        if (!file.exists() || file.length() <= 0L) return
        file.bufferedReader().use { buffered ->
            JsonReader(buffered).use { reader ->
                reader.beginArray()
                while (reader.hasNext()) {
                    onRow(readJsonObject(reader))
                }
                reader.endArray()
            }
        }
    }

    private fun readJsonObject(reader: JsonReader): org.json.JSONObject {
        val obj = org.json.JSONObject()
        reader.beginObject()
        while (reader.hasNext()) {
            obj.put(reader.nextName(), readJsonValue(reader))
        }
        reader.endObject()
        return obj
    }

    private fun readJsonArray(reader: JsonReader): org.json.JSONArray {
        val arr = org.json.JSONArray()
        reader.beginArray()
        while (reader.hasNext()) {
            arr.put(readJsonValue(reader))
        }
        reader.endArray()
        return arr
    }

    private fun readJsonValue(reader: JsonReader): Any? {
        return when (reader.peek()) {
            JsonToken.BEGIN_OBJECT -> readJsonObject(reader)
            JsonToken.BEGIN_ARRAY -> readJsonArray(reader)
            JsonToken.STRING -> reader.nextString()
            JsonToken.BOOLEAN -> reader.nextBoolean()
            JsonToken.NULL -> {
                reader.nextNull()
                org.json.JSONObject.NULL
            }
            JsonToken.NUMBER -> {
                val raw = reader.nextString()
                raw.toLongOrNull() ?: raw.toDoubleOrNull() ?: raw
            }
            else -> {
                reader.skipValue()
                org.json.JSONObject.NULL
            }
        }
    }

    private fun buildSnapshotLabelableMap(file: File): Map<Int, Boolean> {
        val map = mutableMapOf<Int, Boolean>()
        if (!file.exists() || file.length() <= 0L) return map
        file.bufferedReader().use { buffered ->
            JsonReader(buffered).use { reader ->
                reader.beginArray()
                while (reader.hasNext()) {
                    var sid = -1
                    var labelable = false
                    reader.beginObject()
                    while (reader.hasNext()) {
                        when (reader.nextName()) {
                            "id" -> {
                                sid = when (reader.peek()) {
                                    JsonToken.NUMBER -> runCatching { reader.nextInt() }.getOrElse { reader.skipValue(); -1 }
                                    JsonToken.STRING -> reader.nextString().trim().toIntOrNull() ?: -1
                                    else -> { reader.skipValue(); -1 }
                                }
                            }
                            "is_labelable" -> {
                                labelable = when (reader.peek()) {
                                    JsonToken.BOOLEAN -> reader.nextBoolean()
                                    JsonToken.NUMBER -> runCatching { reader.nextInt() != 0 }.getOrElse { reader.skipValue(); false }
                                    JsonToken.STRING -> reader.nextString().trim().equals("true", ignoreCase = true)
                                    else -> { reader.skipValue(); false }
                                }
                            }
                            else -> reader.skipValue()
                        }
                    }
                    reader.endObject()
                    if (sid > 0) map[sid] = labelable
                }
                reader.endArray()
            }
        }
        return map
    }

    private data class EvaluationIdentityManifest(
        val labelableBySnapshot: Map<Int, Boolean>,
        val expectedPrimaryCompositeKeys: List<String>
    )

    /**
     * Freeze both labelability and the exact chosen-primary identity from the
     * saved snapshot input. A labelable snapshot without a primary candidate is
     * malformed evidence and must not be satisfiable by a secondary outcome.
     */
    private fun buildEvaluationIdentityManifest(file: File): EvaluationIdentityManifest {
        val labelable = linkedMapOf<Int, Boolean>()
        val expectedPrimary = mutableListOf<String>()
        streamJsonArrayFile(file) { row ->
            val sid = row.optInt("id", -1)
            if (sid <= 0) return@streamJsonArrayFile
            val isLabelable = row.optBoolean("is_labelable", false)
            labelable[sid] = isLabelable
            if (!isLabelable) return@streamJsonArrayFile
            val primary = parseJsonObject(row.opt("primary_candidate_json"))
                ?: throw IllegalStateException("Labelable snapshot $sid has no parseable primary_candidate_json")
            val candidateId = primary.opt("id")?.toString()?.trim().orEmpty().ifBlank {
                primary.opt("candidate_id")?.toString()?.trim().orEmpty()
            }
            if (candidateId.isBlank() || candidateId == "null") {
                throw IllegalStateException("Labelable snapshot $sid has no primary candidate identity")
            }
            expectedPrimary.add("$sid|$candidateId|primary")
        }
        return EvaluationIdentityManifest(labelable, expectedPrimary.distinct().sorted())
    }

    private fun compactTeacherResearchCandidate(raw: Any?): org.json.JSONObject? {
        val cand = parseJsonObject(raw) ?: return null
        val compact = org.json.JSONObject()
        val keys = arrayOf(
            "id",
            "candidate_id",
            "rank",
            "watchlist_rank",
            "type",
            "strategy_type",
            "index",
            "lane",
            "trade_mode",
            "poll_ts",
            "session_date",
            "brain_version",
            "expiry",
            "width",
            "tDTE",
            "premiumEdge",
            "ev",
            "evPer1k",
            "creditWidthRatio",
            "creditToRisk",
            "generationQualityShadow",
            "directionalGenerationShadow",
            "sigmaOTM",
            "ivRichness",
            "probProfit",
            "prob_source",
            "prob_status",
            "trueProb",
            "riskReward",
            "sellStrike",
            "sellLTP",
            "buyStrike",
            "buyLTP",
            "sellType",
            "buyType",
            "sellStrike2",
            "sellLTP2",
            "buyStrike2",
            "buyLTP2",
            "sellType2",
            "buyType2",
            "netPremium",
            "maxProfit",
            "maxLoss",
            "targetProfit",
            "stopLoss",
            "estCost",
            "isCredit",
            "capitalBlocked",
            "executionReady",
            "executionGate",
            "entryAction",
            "directionSafe",
            "marketConfidence",
            "entryConfidence",
            "entryEligible",
            "entryGate",
            "entryEligibility",
            "paperAnalysisEligible",
            "paperAnalysisGate",
            "paperAnalysisEligibility",
            "brainScore",
            "contextPercentileScore",
            "p_ml",
            "mlAction",
            "mlEdge",
            "mlRegime",
            "mlUnsure",
            "mlOodFlag",
            "deterministic_rank",
            "teacher_shadow_rank",
            "stage2a_live_rank",
            "pc2PaperRank",
            "pc2PaperResearchRank",
            "pc2PaperPrimaryEligible",
            "pc2PaperSelectorVersion",
            "pc2PaperMode",
            "pc2PaperSortComponents",
            "pc2PaperSortKey",
            "pc2PaperRandomControl",
            "pc2CompositeShadow",
            "pc2SupplyWidthSource",
            "pc2SupplyWidthExpanded",
            "pc2SupplyLadderVersion",
            "pc2BatchFCandleScore",
            "pc2BatchFCandleComponents",
            "pc2BatchFCandleExcludedPatterns",
            "pc2BatchFCandleScoringMethod",
            "reason_code",
            "reject_reason",
            "rejection_stage",
            "rejection_reason",
            "gate_name",
            "gate_field",
            "gate_basis",
            "pc2_gate_basis",
            "gate_basis_summary",
            "pct_target",
            "slice_key",
            "basis_support_count",
            "basis_stability_ratio",
            "basis_stability_bar",
            "basis_stability_pass",
            "counterfactual_basis",
            "observed_value",
            "threshold_value",
            "margin",
            "margin_pct",
            "marginRequired",
            "marginForSizing",
            "marginSource",
            "marginFallbackUsed",
            "marginFallbackValue",
            "marginFallbackReason",
            "marginModelVersion",
            "brainMaxLoss",
            "marginSizingBehavior",
            "marginQuoteStatus",
            "marginQuoteSource",
            "marginQuotedAt",
            "marginRequestUrl",
            "marginQuoteError",
            "realMargin",
            "upstoxRequiredMargin",
            "upstoxFinalMargin",
            "upstoxSpanMargin",
            "upstoxExposureMargin",
            "upstoxNetBuyPremium"
        ) + CONTRACT_IDENTITY_COMPACTION_KEYS + EvaluationEvidenceMenu.PROVENANCE_KEYS
        for (key in keys) {
            val value = cand.opt(key)
            if (value != null && value != org.json.JSONObject.NULL) {
                compact.put(key, value)
            }
        }
        parseJsonArray(cand.opt("legs"))?.let { legs ->
            if (legs.length() > 0) {
                compact.put("legs", legs)
            }
        }
        return if (compact.length() > 0) compact else null
    }

    private fun compactTeacherResearchCandidates(
        raw: Any?,
        limit: Int = Int.MAX_VALUE
    ): org.json.JSONArray {
        val source = parseJsonArray(raw) ?: return org.json.JSONArray()
        val compact = org.json.JSONArray()
        val end = minOf(source.length(), limit)
        for (i in 0 until end) {
            compactTeacherResearchCandidate(source.opt(i))?.let(compact::put)
        }
        return compact
    }

    private fun compactTeacherResearchSnapshot(snapshot: org.json.JSONObject): org.json.JSONObject {
        val compact = org.json.JSONObject()
        compact.put("id", snapshot.opt("id"))
        compact.put("action", snapshot.opt("action"))
        compact.put("strategy", snapshot.opt("strategy"))
        compact.put("is_labelable", snapshot.opt("is_labelable"))

        compactTeacherResearchCandidate(snapshot.opt("primary_candidate_json"))?.let {
            compact.put("primary_candidate_json", it.toString())
        }

        val context = parseJsonObject(snapshot.opt("context_json")) ?: org.json.JSONObject()
        val generated = parseJsonArray(context.opt("snapshot_generated_candidates"))
            ?: parseJsonArray(snapshot.opt("top_candidates_json"))
            ?: org.json.JSONArray()
        val rankedFull = parseJsonArray(context.opt("snapshot_ranked_candidates_full"))
        val rejected = parseJsonArray(context.opt("snapshot_rejected_candidates_full"))
            ?: parseJsonArray(context.opt("snapshot_rejected_candidates"))

        val compactContext = org.json.JSONObject()
        val scalarKeys = arrayOf("vix", "bnfSpot", "nfSpot", "significant_move")
        for (key in scalarKeys) {
            val value = context.opt(key)
            if (value != null && value != org.json.JSONObject.NULL) {
                compactContext.put(key, value)
            }
        }

        parseJsonObject(context.opt("gap"))?.let { gap ->
            val gapType = gap.opt("type")
            if (gapType != null && gapType != org.json.JSONObject.NULL) {
                compactContext.put("gap", org.json.JSONObject().put("type", gapType))
            }
        }

        val compactGenerated = compactTeacherResearchCandidates(generated, TEACHER_RESEARCH_GENERATED_CANDIDATE_CAP)
        val compactRejected = compactTeacherResearchCandidates(rejected, TEACHER_RESEARCH_REJECTED_CANDIDATE_CAP)
        compactContext.put("snapshot_generated_candidates", compactGenerated)
        rankedFull?.let {
            val compactRankedFull = compactTeacherResearchCandidates(it, TEACHER_RESEARCH_RANKED_CANDIDATE_CAP)
            if (compactRankedFull.length() > 0) {
                compactContext.put("snapshot_ranked_candidates_full", compactRankedFull)
            }
        }
        if (compactRejected.length() > 0) {
            compactContext.put("snapshot_rejected_candidates", compactRejected)
        }
        parseJsonObject(context.opt("snapshot_rejected_candidate_stats"))?.let { stats ->
            compactContext.put("snapshot_rejected_candidate_stats", stats)
        }
        parseJsonObject(context.opt("snapshot_build3_gate"))?.let { gate ->
            compactContext.put("snapshot_build3_gate", gate)
        }
        parseJsonObject(context.opt("snapshot_build3_lane_gate"))?.let { gate ->
            compactContext.put("snapshot_build3_lane_gate", gate)
        }
        parseJsonObject(context.opt("snapshot_build3_flow"))?.let { flow ->
            compactContext.put("snapshot_build3_flow", flow)
        }
        parseJsonObject(context.opt("snapshot_pc2_paper_primary"))?.let { policy ->
            compactContext.put("snapshot_pc2_paper_primary", policy)
        }
        parseJsonObject(context.opt("snapshot_daily_risk_state"))?.let { riskState ->
            compactContext.put("snapshot_daily_risk_state", riskState)
        }
        parseJsonObject(context.opt("snapshot_pc2_composite_shadow"))?.let { shadow ->
            compactContext.put("snapshot_pc2_composite_shadow", shadow)
        }
        parseJsonObject(context.opt("snapshot_pc2_supply_quality_shadow"))?.let { shadow ->
            val sample = compactTeacherResearchCandidates(
                parseJsonArray(shadow.opt("sample_candidates")),
                16
            )
            shadow.put("sample_candidates", sample)
            compactContext.put("snapshot_pc2_supply_quality_shadow", shadow)
        }
        parseJsonObject(context.opt("snapshot_pc2_batch_f_paper_context"))?.let { batchF ->
            compactContext.put("snapshot_pc2_batch_f_paper_context", batchF)
        }
        val skipReason = context.opt("snapshot_generation_skip_reason")
        if (skipReason != null && skipReason != org.json.JSONObject.NULL) {
            compactContext.put("snapshot_generation_skip_reason", skipReason)
        }
        val skipReasons = parseJsonArray(context.opt("snapshot_generation_skip_reasons"))
        if (skipReasons != null && skipReasons.length() > 0) {
            compactContext.put("snapshot_generation_skip_reasons", skipReasons)
        }

        EvaluationEvidenceMenu.copyCoverageEvidence(context, compactContext) { raw, cap ->
            compactTeacherResearchCandidates(raw, cap)
        }
        compact.put("context_json", compactContext.toString())
        compact.put("top_candidates_json", compactGenerated.toString())
        return compact
    }

    private fun buildTeacherResearchSnapshotPayload(file: File): org.json.JSONArray {
        val compact = org.json.JSONArray()
        streamJsonArrayFile(file) { row ->
            compact.put(compactTeacherResearchSnapshot(row))
        }
        return compact
    }

    private fun streamTeacherResearchSnapshotFile(source: File, target: File): Int {
        target.parentFile?.mkdirs()
        var count = 0
        target.bufferedWriter().use { writer ->
            writer.write("[")
            streamJsonArrayFile(source) { row ->
                if (count > 0) writer.write(",")
                writer.write(compactTeacherResearchSnapshot(row).toString())
                count++
            }
            writer.write("]")
        }
        return count
    }

    private fun writeTeacherResearchBridgeInput(file: File, payload: org.json.JSONArray) {
        file.parentFile?.mkdirs()
        file.bufferedWriter().use { writer -> writer.write(payload.toString()) }
    }

    private fun optStringAny(obj: org.json.JSONObject, vararg names: String): String {
        for (name in names) {
            val value = obj.opt(name) ?: continue
            val text = value.toString().trim()
            if (text.isNotBlank() && text != "null") return text
        }
        return ""
    }

    private fun optDoubleAny(obj: org.json.JSONObject, vararg names: String): Double {
        for (name in names) {
            val value = obj.opt(name) ?: continue
            val parsed = when (value) {
                is Number -> value.toDouble()
                is String -> value.trim().toDoubleOrNull()
                else -> null
            }
            if (parsed != null && !parsed.isNaN()) return parsed
        }
        return Double.NaN
    }

    private fun extractEvaluationLegKeys(snapshots: org.json.JSONArray): List<SupabaseClient.EvaluationLegKey> {
        val keys = linkedSetOf<SupabaseClient.EvaluationLegKey>()
        for (i in 0 until snapshots.length()) {
            snapshots.optJSONObject(i)?.let { collectEvaluationLegKeysFromSnapshot(it, keys) }
        }
        return keys.toList()
    }

    private fun collectEvaluationLegKeysFromSnapshot(
        snapshot: org.json.JSONObject,
        out: MutableCollection<SupabaseClient.EvaluationLegKey>
    ) {
        out.addAll(EvaluationEvidenceMenu.legKeys(snapshot).map {
            SupabaseClient.EvaluationLegKey(it.index, it.expiry, it.strike, it.optionType)
        })
    }

    private data class EvaluationInputPreparation(
        val snapshotsFile: File,
        val chainFile: File,
        val snapshotCount: Int,
        val legKeyCount: Int,
        val emptyReason: String? = null,
        val h2CoverageOk: Boolean = true,
        val h2RequiredLegs: Int = 0,
        val h2PresentLegs: Int = 0,
        val h2MissingPreview: String = ""
    )

    private fun evaluationInputGateHost(sessionDate: String, file: File) = object : EvaluationInputCoverageGate.Host {
        override fun fetchRemoteIdentities() = SupabaseClient.fetchEvaluationSnapshotIdentities(sessionDate)
        override fun persistReplay(snapshot: org.json.JSONObject): Boolean {
            LogBuffer.add('I', TAG, "EVAL_SNAPSHOT_REPLAY: date=$sessionDate poll=${snapshot.optString("poll_ts")}")
            return SupabaseClient.saveBrainSnapshot(snapshot)
        }
        override fun resolvePreparedInput(reconciler: EvaluationIdentity.SnapshotReconciler) =
            resolveEvaluationSnapshotIds(sessionDate, file, reconciler)
        override fun invalidatePreparedMarker() {
            File(evaluationPrepareCompletePath(this@MarketMLService, sessionDate)).delete()
        }
        override fun log(level: Char, message: String) = LogBuffer.add(level, TAG, message)
    }

    private fun resolveEvaluationSnapshotIds(
        sessionDate: String,
        file: File,
        reconciler: EvaluationIdentity.SnapshotReconciler
    ): Set<Long> {
        val ids = linkedSetOf<Long>()
        val temp = File(file.parentFile, "${file.name}.identity.tmp")
        var repaired = 0
        try {
            temp.bufferedWriter().use { writer ->
                writer.write("[")
                var first = true
                streamJsonArrayFile(file) { row ->
                    val id = reconciler.resolve(row)
                    check(ids.add(id)) { "EVAL_DUPLICATE_SNAPSHOT: id=$id; inputs retained" }
                    if (EvaluationIdentity.positiveId(row.opt("id")) != id) repaired += 1
                    row.put("id", id)
                    if (!first) writer.write(",")
                    writer.write(row.toString())
                    first = false
                }
                writer.write("]")
            }
            check(temp.renameTo(file)) { "EVAL_IDENTITY_REPLACE_FAILED: original inputs retained" }
        } finally {
            if (temp.exists()) temp.delete()
        }
        // Coverage of every remote identity is proven by EvaluationInputCoverageGate.verify.
        LogBuffer.add('I', TAG, "EVAL_SNAPSHOT_IDENTITIES_READY: date=$sessionDate rows=${ids.size} repaired=$repaired replayed=${reconciler.replayed}")
        return ids
    }

    private fun archiveEvaluationOutput(file: File, reason: String) {
        if (!file.exists()) return
        val archive = File(file.parentFile, "${file.name}.${java.util.UUID.randomUUID()}.retained")
        check(file.renameTo(archive)) { "EVAL_OUTPUT_ARCHIVE_FAILED: original results retained" }
        LogBuffer.add('W', TAG, "EVAL_OUTPUT_RETAINED: reason=$reason file=${archive.name} bytes=${archive.length()}")
    }

    private suspend fun ensureEvaluationInputFiles(sessionDate: String): EvaluationInputPreparation = withContext(Dispatchers.IO) {
        val snapshotsFile = File(evaluationSnapshotsPath(this@MarketMLService, sessionDate))
        val chainFile = File(evaluationChainPath(this@MarketMLService, sessionDate))
        val completeFile = File(evaluationPrepareCompletePath(this@MarketMLService, sessionDate))
        if (snapshotsFile.exists() && completeFile.exists() && snapshotsFile.length() > 0L) {
            val completeMeta = try {
                org.json.JSONObject(completeFile.readText())
            } catch (_: Exception) {
                null
            }
            val preparedCount = completeMeta?.optInt("snapshot_count", -1) ?: -1
            val cachedLegKeyCount = completeMeta?.optInt("leg_key_count", -1) ?: -1
            val cachedEmptyReason = completeMeta?.optString("empty_reason", "")?.ifBlank { null }
            val cachedH2CoverageKnown = completeMeta?.has("h2_coverage_ok") == true
            if (preparedCount > 0) {
                val cacheReady = if (cachedLegKeyCount == 0) {
                    cachedEmptyReason != null && chainFile.exists()
                } else {
                    chainFile.exists() && chainFile.length() > 0L && cachedH2CoverageKnown
                }
                if (cacheReady) {
                    return@withContext EvaluationInputPreparation(
                        snapshotsFile = snapshotsFile,
                        chainFile = chainFile,
                        snapshotCount = preparedCount,
                        legKeyCount = maxOf(cachedLegKeyCount, 0),
                        emptyReason = cachedEmptyReason,
                        h2CoverageOk = completeMeta?.optBoolean("h2_coverage_ok", cachedLegKeyCount == 0) ?: false,
                        h2RequiredLegs = completeMeta?.optInt("h2_coverage_required_legs", 0) ?: 0,
                        h2PresentLegs = completeMeta?.optInt("h2_coverage_present_legs", 0) ?: 0,
                        h2MissingPreview = completeMeta?.optString("h2_missing_preview", "") ?: ""
                    )
                }
            }
            Log.w(
                TAG,
                "EVAL_INPUT_CACHE_INVALID: prepared snapshot_count=$preparedCount legKeys=$cachedLegKeyCount date=$sessionDate"
            )
            snapshotsFile.delete()
            chainFile.delete()
            completeFile.delete()
        }

        completeFile.delete()
        chainFile.delete()
        File("${chainFile.absolutePath}.tmp").delete()
        val snapshotLegKeys = linkedSetOf<SupabaseClient.EvaluationLegKey>()
        var authorityReplayEligible = 0
        var authorityReplaySaved = 0

        fun replayAuthorityTelemetry(snapshot: org.json.JSONObject) {
            val context = snapshot.optJSONObject("context_json") ?: try {
                org.json.JSONObject(snapshot.optString("context_json", ""))
            } catch (_: Exception) {
                null
            }
            val decisions = context?.optJSONArray("snapshot_pc2_authority_decisions")
            if (decisions == null || decisions.length() == 0) return
            authorityReplayEligible += 1
            if (SupabaseClient.savePc2AuthorityDecisions(snapshot)) {
                authorityReplaySaved += 1
            }
        }

        val snapshotResult = SupabaseClient.fetchEvaluationSnapshots(
            sessionDate,
            snapshotsFile,
            onRow = { snap ->
                collectEvaluationLegKeysFromSnapshot(snap, snapshotLegKeys)
                replayAuthorityTelemetry(snap)
            },
            maxPages = 80
        )

        var preparedSnapshotCount = if (snapshotResult.complete) snapshotResult.count else 0
        // C3 R4 provenance (metadata only; not part of any identity/manifest hash).
        val preparedSnapshotSource = when {
            snapshotResult.complete && snapshotResult.count > 0 -> C3ExpectedCountResolver.SNAPSHOT_SOURCE_REMOTE_COMPLETE
            else -> C3ExpectedCountResolver.SNAPSHOT_SOURCE_LOCAL_FALLBACK
        }
        if (!snapshotResult.complete || snapshotResult.count == 0) {
            if (snapshotResult.count > 0) {
                Log.w(
                    TAG,
                    "EVAL_SNAPSHOT_REMOTE_INCOMPLETE: date=$sessionDate source=${snapshotResult.source} rows=${snapshotResult.count} pages=${snapshotResult.pageCount}; using local fallback"
                )
                LogBuffer.add(
                    'W',
                    TAG,
                    "EVAL_SNAPSHOT_REMOTE_INCOMPLETE: date=$sessionDate rows=${snapshotResult.count} pages=${snapshotResult.pageCount}"
                )
                snapshotsFile.delete()
                snapshotLegKeys.clear()
            }
            preparedSnapshotCount = EvaluationLocalCache.streamBrainSnapshotsToJsonArrayFile(
                this@MarketMLService,
                sessionDate,
                snapshotsFile
            ) { snapshot ->
                collectEvaluationLegKeysFromSnapshot(snapshot, snapshotLegKeys)
                replayAuthorityTelemetry(snapshot)
            }
            if (preparedSnapshotCount > 0) {
                Log.w(TAG, "EVAL_SNAPSHOT_LOCAL_FALLBACK: date=$sessionDate rows=$preparedSnapshotCount")
                LogBuffer.add('W', TAG, "EVAL_SNAPSHOT_LOCAL_FALLBACK: date=$sessionDate rows=$preparedSnapshotCount")
            }
        }

        if (authorityReplayEligible > 0) {
            val level = if (authorityReplaySaved == authorityReplayEligible) 'I' else 'W'
            val message = "PC2_AUTHORITY_POST_CLOSE_REPLAY: date=$sessionDate saved=$authorityReplaySaved/$authorityReplayEligible"
            LogBuffer.add(level, TAG, message)
            if (level == 'I') Log.i(TAG, message) else Log.w(TAG, message)
        }

        val snapshotCount = preparedSnapshotCount
        val legKeys = snapshotLegKeys.toList()
        val emptyReason = if (snapshotCount > 0 && legKeys.isEmpty()) {
            "EVAL_NO_LEGKEYS: no candidate option legs found across ${snapshotCount} snapshots."
        } else {
            null
        }
        updateEvaluationJobState(
            sessionDate = sessionDate,
            phase = "PREPARING",
            message = "Preparing teacher evaluation for ${snapshotCount} snapshots and ${legKeys.size} candidate legs...",
            totalSnapshots = snapshotCount,
            completedSnapshots = 0,
            running = true
        )
        Log.i(TAG, "EVAL_SNAPSHOTS_WRITE_START: snapshots=$snapshotCount date=$sessionDate")
        updateEvaluationJobState(
            sessionDate = sessionDate,
            phase = "PREPARING",
            message = "Writing ${snapshotCount} snapshot rows to disk before teacher evaluation...",
            totalSnapshots = snapshotCount,
            completedSnapshots = 0,
            running = true
        )
        Log.i(
            TAG,
            "EVAL_SNAPSHOTS_WRITE_DONE: snapshots=${snapshotCount} bytes=${snapshotsFile.length()} date=$sessionDate"
        )
        if (emptyReason != null) {
            writeJsonArrayFile(chainFile, org.json.JSONArray())
            completeFile.writeText(
                org.json.JSONObject().apply {
                    put("session_date", sessionDate)
                    put("snapshot_count", snapshotCount)
                    put("leg_key_count", 0)
                    put("chain_row_count", 0)
                    put("source", "none")
                    put("snapshot_source", if (snapshotCount > 0) preparedSnapshotSource else C3ExpectedCountResolver.SNAPSHOT_SOURCE_NONE)
                    put("page_count", 0)
                    put("empty_reason", emptyReason)
                    put("completed_at", java.time.Instant.now().toString())
                }.toString()
            )
            Log.i(TAG, "EVAL_EMPTY_PREP: date=$sessionDate snapshots=$snapshotCount reason=$emptyReason")
            return@withContext EvaluationInputPreparation(
                snapshotsFile = snapshotsFile,
                chainFile = chainFile,
                snapshotCount = snapshotCount,
                legKeyCount = 0,
                emptyReason = emptyReason,
                h2CoverageOk = true
            )
        }
        val chainFeed = SupabaseClient.writeEvaluationChainCandlesForLegs(sessionDate, legKeys, chainFile) { source, pages, rows ->
            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = "PREPARING",
                message = "Fetching relevant chain paths from $source: page $pages, rows $rows...",
                totalSnapshots = snapshotCount,
                completedSnapshots = 0,
                running = true
            )
        }
        if (chainFeed.capped) {
            chainFile.delete()
            throw IllegalStateException("EVAL_CHAIN_TRUNCATED: ${chainFeed.source} hit page cap after ${chainFeed.pageCount} pages and ${chainFeed.rowCount} filtered rows.")
        }
        if (snapshotCount > 0 && chainFeed.rowCount == 0) {
            chainFile.delete()
            throw IllegalStateException("EVAL_NO_CHAINROWS: no matching chain rows found for ${legKeys.size} candidate legs from ${chainFeed.source}.")
        }
        val h2Coverage = evaluateH2ChainCoverage(chainFile, legKeys)
        if (!h2Coverage.ok) {
            Log.w(
                TAG,
                "EVAL_CHAIN_H2_INCOMPLETE_BLOCKING: ${h2Coverage.present}/${h2Coverage.required} candidate legs have H2 rows from ${chainFeed.source}; missing=${h2Coverage.missingPreview}"
            )
            LogBuffer.add(
                'E',
                TAG,
                "EVAL_CHAIN_H2_INCOMPLETE_BLOCKING: ${h2Coverage.present}/${h2Coverage.required} candidate legs have H2 rows from ${chainFeed.source}"
            )
        }
        completeFile.writeText(
            org.json.JSONObject().apply {
                put("session_date", sessionDate)
                put("snapshot_count", snapshotCount)
                put("leg_key_count", legKeys.size)
                put("chain_row_count", chainFeed.rowCount)
                put("h2_coverage_ok", h2Coverage.ok)
                put("h2_coverage_required_legs", h2Coverage.required)
                put("h2_coverage_present_legs", h2Coverage.present)
                put("h2_missing_preview", h2Coverage.missingPreview)
                put("source", chainFeed.source)
                put("snapshot_source", preparedSnapshotSource)
                put("page_count", chainFeed.pageCount)
                put("completed_at", java.time.Instant.now().toString())
            }.toString()
        )
        Log.i(
            TAG,
            "EVAL_INPUTS_FILTERED_STREAM: snapshots=${snapshotCount} legKeys=${legKeys.size} chainSlices=${chainFeed.rowCount} pages=${chainFeed.pageCount} source=${chainFeed.source} date=$sessionDate snapshotBytes=${snapshotsFile.length()} chainBytes=${chainFile.length()}"
        )
        if (chainFeed.rowCount == 0) {
            Log.w(TAG, "EVAL_CHAIN_FALLBACK: no chain rows found for $sessionDate source=${chainFeed.source}")
        }
        return@withContext EvaluationInputPreparation(
            snapshotsFile = snapshotsFile,
            chainFile = chainFile,
            snapshotCount = snapshotCount,
            legKeyCount = legKeys.size,
            h2CoverageOk = h2Coverage.ok,
            h2RequiredLegs = h2Coverage.required,
            h2PresentLegs = h2Coverage.present,
            h2MissingPreview = h2Coverage.missingPreview
        )
    }

    private data class H2ChainCoverage(
        val ok: Boolean,
        val required: Int,
        val present: Int,
        val missingPreview: String
    )

    private fun evaluateH2ChainCoverage(
        chainFile: File,
        legKeys: List<SupabaseClient.EvaluationLegKey>
    ): H2ChainCoverage {
        if (legKeys.isEmpty()) return H2ChainCoverage(true, 0, 0, "")
        val required = legKeys.distinctBy { evaluationLegKeyToken(it) }
        val h2Rows = mutableListOf<org.json.JSONObject>()
        val rows = readJsonArrayFile(chainFile)
        for (i in 0 until rows.length()) {
            val row = rows.optJSONObject(i) ?: continue
            if (!isH2EvaluationWindow(row.optString("poll_ts"))) continue
            h2Rows.add(row)
        }
        val missing = required.filterNot { key -> h2Rows.any { row -> chainRowMatchesLegKey(row, key) } }
        return H2ChainCoverage(
            ok = missing.isEmpty(),
            required = required.size,
            present = required.size - missing.size,
            missingPreview = missing.take(8).joinToString(";") { evaluationLegKeyToken(it) }
        )
    }

    private fun chainRowMatchesLegKey(row: org.json.JSONObject, key: SupabaseClient.EvaluationLegKey): Boolean {
        val indexKey = row.optString("index_key").trim()
        val expiry = row.optString("expiry").trim()
        val optionType = normalizeOptionType(row.optString("option_type"))
        val strike = row.optDouble("strike", Double.NaN)
        return key.indexKey.equals(indexKey, ignoreCase = true) &&
            (key.expiry.isBlank() || expiry.isBlank() || key.expiry == expiry) &&
            normalizeOptionType(key.optionType) == optionType &&
            !strike.isNaN() &&
            kotlin.math.abs(key.strike - strike) < 0.01
    }

    private fun evaluationLegKeyToken(key: SupabaseClient.EvaluationLegKey): String =
        listOf(
            key.indexKey.trim().uppercase(Locale.US),
            key.expiry.trim(),
            normalizeOptionType(key.optionType),
            "%.2f".format(Locale.US, key.strike)
        ).joinToString("|")

    private fun normalizeOptionType(value: String): String {
        return when (value.trim().uppercase(Locale.US)) {
            "CALL", "C" -> "CE"
            "PUT", "P" -> "PE"
            else -> value.trim().uppercase(Locale.US)
        }
    }

    private fun isH2EvaluationWindow(pollTs: String): Boolean {
        if (pollTs.isBlank()) return false
        return try {
            val instant = java.time.OffsetDateTime.parse(pollTs).toInstant()
            val cal = Calendar.getInstance(IST).apply { timeInMillis = instant.toEpochMilli() }
            val hour = cal.get(Calendar.HOUR_OF_DAY)
            val minute = cal.get(Calendar.MINUTE)
            hour == 15 && minute in 15..40
        } catch (_: Exception) {
            false
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // CHECK RETRAIN READINESS — counts closed trades, shows notification
    // ─────────────────────────────────────────────────────────────────────────

    private suspend fun checkRetrainReadiness() = withContext(Dispatchers.IO) {
        try {
            // Build a PendingIntent that starts training when tapped
            val trainIntent = Intent(this@MarketMLService, MarketMLService::class.java).apply {
                action = "ACTION_CONFIRM_TRAIN"
            }
            val pendingIntent = android.app.PendingIntent.getForegroundService(
                this@MarketMLService, 0, trainIntent,
                android.app.PendingIntent.FLAG_UPDATE_CURRENT or android.app.PendingIntent.FLAG_IMMUTABLE
            )

            val title = "⏸ ML Retrain Paused"
            val body = RETRAIN_DISABLED_REASON

            // Show actionable notification
            val channel = android.app.NotificationChannel(
                "ml_training", "ML Engine Updates",
                android.app.NotificationManager.IMPORTANCE_HIGH
            )
            val nm = getSystemService(android.app.NotificationManager::class.java)
            nm.createNotificationChannel(channel)

            val notification = android.app.Notification.Builder(this@MarketMLService, "ml_training")
                .setContentTitle(title)
                .setContentText(body)
                .setSmallIcon(android.R.drawable.ic_menu_manage)
                .setContentIntent(pendingIntent)
                .setAutoCancel(true)
                .build()

            nm.notify(2001, notification)
            Log.i(TAG, "Retrain check: paused pending canonical label unification")

        } catch (e: Exception) {
            Log.w(TAG, "Retrain check failed: ${e.message}")
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // NIGHTLY FULL TRAINING
    // ─────────────────────────────────────────────────────────────────────────

    private suspend fun runNightlyTraining() = withContext(Dispatchers.IO) {
        Log.i(TAG, "=== ML training starting ===")
        val startMs = System.currentTimeMillis()

        try {
            Log.i(TAG, "ML training blocked: $RETRAIN_DISABLED_REASON")
            NotificationHelper.send(
                this@MarketMLService,
                "ML Training Paused",
                RETRAIN_DISABLED_REASON,
                "info"
            )
            // R2.9: hard-disable. Preference-based force bypass removed from production path.
            // A future separate authorization commit is required to re-enable training.
            // Export paper research artifacts only — never pass paper to live trainer.
            exportAppTrades()
            exportCanonicalEvaluationInputs()
            return@withContext
            // Live trainer remains hard-disabled. Paper exports above are research-only
            // (paper_trades.json) and must never be passed to a live-model trainer interface.
            // Re-enable requires a dedicated authorization commit — no preference bypass.

        } catch (e: Exception) {
            Log.e(TAG, "ML training ERROR: ${e.message}", e)
            NotificationHelper.send(this@MarketMLService,
                "❌ ML Training Failed",
                e.message ?: "Unknown error",
                "urgent")
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // ONLINE UPDATE — called when a trade closes
    // ─────────────────────────────────────────────────────────────────────────

    private suspend fun runOnlineUpdate(tradeJson: String) = withContext(Dispatchers.IO) {
        try {
            val py  = Python.getInstance()
            val mod = py.getModule("ml_train")

            // Parse trade dict
            val tradeDict = org.json.JSONObject(tradeJson)
            if (EvExperiment.isExperimentTrade(tradeDict)) {
                Log.i(TAG, "Online update skipped: implied-EV experiment trade (Rule B) is not v7 training data")
                return@withContext
            }

            // MLS13: Pass numeric fields as numbers, not strings, to avoid 'None' rejection in Python
            val pyDict = py.builtins.callAttr("dict")
            tradeDict.keys().forEach { key ->
                val rawVal = tradeDict.get(key)
                if (listOf("pnl", "id", "days_held").contains(key)) {
                    val numVal = tradeDict.optDouble(key, 0.0)
                    pyDict.callAttr("__setitem__", key, numVal)
                } else {
                    pyDict.callAttr("__setitem__", key, rawVal.toString())
                }
            }

            // Decision 10: timed + recorded; the 30 s bound is unchanged.
            val onlineTimed = runTimedMl(ONLINE_UPDATE_TIMEOUT_MS) {
                mod.callAttr(
                    "online_update",
                    modelPath(this@MarketMLService),
                    pyDict,
                    null  // no log_fn for online update
                ).toString()
            }
            recordPostCloseMlDuration("online_update", onlineTimed, ONLINE_UPDATE_TIMEOUT_MS)
            val result = (onlineTimed as? TimedMlResult.Completed)?.value
            
            if (result == null) {
                Log.w(TAG, "ONLINE_UPDATE_TIMEOUT: Python online_update timed out after 30s")
                return@withContext
            }
            
            val json = org.json.JSONObject(result)
            val success = json.optBoolean("success", false)
            val reason = json.optString("reason", "")
            val pBefore = json.optDouble("p_before", 0.5)
            val pAfter  = json.optDouble("p_after", 0.5)
            val correct = json.optBoolean("direction_correct", false)

            if (success) {
                Log.i(TAG, "Online update: p $pBefore → $pAfter  correct=$correct")
            } else {
                Log.i(TAG, "Online update skipped: ${if (reason.isNotBlank()) reason else "no reason"}")
            }

            // Store prediction record in ml_features table
            val tradeId = tradeDict.optInt("id", -1)
            val won = when {
                tradeDict.has("canonical_won") -> tradeDict.optBoolean("canonical_won", false)
                tradeDict.has("outcome_h2") -> tradeDict.optInt("outcome_h2", 0) == 1
                else -> tradeDict.optBoolean("won", false)
            }
            if (tradeId > 0) {
                updateMLFeatureOutcome(tradeId, won, tradeDict.optDouble("pnl", 0.0))
            }
            Unit

        } catch (e: Exception) {
            Log.w(TAG, "Online update failed: ${e.message}")
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // TEMPORAL MODEL TRAINING
    // ─────────────────────────────────────────────────────────────────────────

    /** Decision 10: bounded duration log for post-close ML (measure first, limits later). */
    private fun recordPostCloseMlDuration(stage: String, result: TimedMlResult<*>, limitMs: Long) {
        try {
            val session = java.text.SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
                timeZone = TimeZone.getTimeZone("Asia/Kolkata")
            }.format(Date())
            val updated = appendMlDurationSample(
                prefs.getString(POST_CLOSE_ML_TIMING_PREFS_KEY, null), stage, session,
                result.elapsedMs, result.outcomeLabel(), limitMs
            )
            prefs.edit().putString(POST_CLOSE_ML_TIMING_PREFS_KEY, updated).apply()
            val line = mlDurationLogLine(result, limitMs, summarizeMlDurations(updated, stage))
            Log.i(TAG, line)
            LogBuffer.add('I', TAG, line)
        } catch (e: Exception) {
            Log.w(TAG, "POST_CLOSE_ML_DURATION_RECORD_FAIL: ${e.message}")
        }
    }

    private suspend fun runTemporalTraining() = withContext(Dispatchers.IO) {
        try {
            val py  = Python.getInstance()
            val mod = py.getModule("ml_temporal")

            // Fetch poll sequences from Supabase for real training
            val sequences   = fetchPollSequencesForTraining()
            val nReal       = sequences.length()

            Log.i(TAG, "Temporal training: $nReal real sequences available")

            // Train (synthetic if <20 real sequences, real path otherwise).
            // G8: Python train_temporal accepts 5th arg is_real (arity aligned).
            // Decision 10: explicit Completed(value?) / TimedOut; 45 s bound unchanged.
            val temporalTimed = runTimedMl(TEMPORAL_TRAIN_TIMEOUT_MS) {
                if (nReal >= 20) {
                    // Real-sequence path — must not be certified by synthetic models.
                    mod.callAttr("train_temporal",
                        null,                                    // csv_path
                        buildPyListFromRows(py, sequences),      // rows
                        8,                                       // epochs
                        py.builtins.callAttr("print"),
                        true                                     // is_real=True (G8 arity)
                    )
                } else {
                    // Synthetic pre-training from backtest CSV
                    mod.callAttr("train_temporal",
                        backtestPath(this@MarketMLService),      // csv_path
                        null,                                    // rows
                        8,                                       // epochs
                        py.builtins.callAttr("print")
                    )
                }
            }
            recordPostCloseMlDuration("train_temporal", temporalTimed, TEMPORAL_TRAIN_TIMEOUT_MS)
            val te = when (temporalTimed) {
                is TimedMlResult.TimedOut -> {
                    Log.w(TAG, "TEMPORAL_TRAIN_TIMED_OUT: limit_ms=${temporalTimed.limitMs} (model not saved)")
                    return@withContext
                }
                is TimedMlResult.Completed -> temporalTimed.value ?: run {
                    Log.w(TAG, "TEMPORAL_TRAIN_COMPLETED_WITHOUT_MODEL: ms=${temporalTimed.elapsedMs} (model not saved)")
                    return@withContext
                }
            }

            mod.callAttr("save_temporal", te, temporalModelPath(this@MarketMLService))
            Log.i(TAG, "Temporal model saved")

        } catch (e: Exception) {
            Log.w(TAG, "Temporal training failed (non-critical): ${e.message}")
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // SUPABASE HELPERS
    // ─────────────────────────────────────────────────────────────────────────

    private suspend fun saveModelMetaToSupabase(
        version: String, nTrain: Int, accGbt: Double, accEns: Double,
        deployed: Boolean, reason: String, topFeatures: String
    ) {
        try {
            val body = org.json.JSONObject().apply {
                put("version",       version)
                put("n_train",       nTrain)
                put("gbt_val_acc",   accGbt)
                put("ensemble_acc",  accEns)
                put("deployed",      deployed)
                put("deploy_reason", reason)
                put("top_features",  org.json.JSONArray(topFeatures))
            }
            // MLS11: Use onConflict to prevent duplication in ml_models
            SupabaseClient.upsert("ml_models", body, onConflict = "version")
            Log.i(TAG, "ML model meta saved to Supabase")
        } catch (e: Exception) {
            Log.w(TAG, "Failed to save model meta: ${e.message}")
        }
    }

    private suspend fun savePerformanceToSupabase(accuracy: Double) {
        try {
            val today = java.text.SimpleDateFormat("yyyy-MM-dd", java.util.Locale.US)
                .format(java.util.Date())
            val body = org.json.JSONObject().apply {
                put("date",         today)
                put("accuracy_all", accuracy)
            }
            SupabaseClient.upsert("ml_performance", body, onConflict = "date")
        } catch (e: Exception) {
            Log.w(TAG, "Failed to save performance: ${e.message}")
        }
    }

    private suspend fun updateMLFeatureOutcome(tradeId: Int, won: Boolean, pnl: Double) {
        try {
            val body = org.json.JSONObject().apply {
                put("canonical_won", won)
                put("won", won)
                put("outcome_h2", if (won) 1 else 0)
                put("actual_pnl", pnl)
            }
            SupabaseClient.update("ml_features", body, "trade_id=eq.$tradeId")
        } catch (e: Exception) {
            Log.w(TAG, "Failed to update ml_feature outcome: ${e.message}")
        }
    }

    private suspend fun fetchPollSequencesForTraining(): org.json.JSONArray {
        return try {
            val resp = SupabaseClient.select(
                "ml_poll_sequences",
                filter = "won=not.is.null",
                order  = "date.desc",
                limit  = 500
            )
            resp  // MLS12: already JSONArray, don't double-wrap
        } catch (e: Exception) {
            Log.w(TAG, "Could not fetch poll sequences: ${e.message}")
            org.json.JSONArray()
        }
    }

    // ── Export app trades to JSON file for ml_train.run() ─────────────────────
    // G8: paper is boolean (not REAL string); order by exit_date/created_at.
    // G8+/G10: multi-page deterministic fetch (replaces page-0 + incomplete-only).
    // Still write explicit incomplete_truncated when maxPages ceiling is hit.
    private suspend fun exportAppTrades() {
        try {
            val pageSize = 500
            val maxPages = 40
            // Paper research cohort only — never labelled or consumed as live training.
            val paged = SupabaseClient.selectAllPages(
                table = "trades_v2",
                filter = "status=eq.CLOSED&paper=eq.true",
                order = "exit_date.asc,created_at.asc,id.asc",
                pageSize = pageSize,
                maxPages = maxPages
            )
            // Codex R4: implied-EV v1.2 Rule B experiment trades follow a different exit policy and are
            // excluded from every v7 learning export (counted, not silently dropped).
            val (resp, experimentExcluded) = EvExperiment.excludeExperimentTrades(
                paged.optJSONArray("rows") ?: org.json.JSONArray())
            val truncated = paged.optBoolean("truncated_at_max_pages", false)
            val statusName = paged.optString("status", if (resp.length() == 0) "empty" else "complete")
            val status = org.json.JSONObject()
                .put("kind", "paper_trades_export")
                .put("dataset_label", "paper_research_not_live")
                .put("paper_lanes", org.json.JSONArray().put("paper_primary").put("paper_analysis"))
                .put("live_training_eligible", false)
                .put("status", statusName)
                .put("filter", "status=eq.CLOSED&paper=eq.true")
                .put("order", paged.optString("order", "exit_date.asc,created_at.asc,id.asc"))
                .put("page_size", pageSize)
                .put("max_pages", maxPages)
                .put("pages_fetched", paged.optInt("pages_fetched", 0))
                .put("returned", resp.length())
                .put("truncated_at_max_pages", truncated)
                .put("multi_page", true)
                .put("training_enabled", false)
                .put("row_count", resp.length())
                .put("experiment_rows_excluded", experimentExcluded)
                .put("checksum_sha256", sha256Hex(resp.toString().toByteArray(Charsets.UTF_8)))
                .put("note", when (statusName) {
                    "incomplete_error" -> "Page failure — retained last good export; do not train."
                    "incomplete_truncated" -> "Hit maxPages ceiling; incomplete cohort."
                    else -> "Paper research export only — never feed into live training paths."
                })
            // R3.5/R3.6/R4.2: sole canonical paper_trades.json inside the verified
            // generation selected by current.json; no fixed-name mirror or sidecar status.
            status.put("export_cutoff", paged.opt("export_cutoff") ?: org.json.JSONObject.NULL)
            status.put("filter", paged.optString("filter", status.optString("filter")))
            val write = CanonicalExportStore.writePaperResearchExport(
                root = File(filesDir, "paper_trades_export").apply { mkdirs() },
                rowsJson = resp.toString(),
                status = status
            )
            if (!write.ok) {
                Log.w(TAG, "Paper export incomplete ($statusName); retaining last good; reason=${write.reason}")
            }
            Log.i(TAG, "Paper trades export status=${status.optString("status")} pages=${paged.optInt("pages_fetched", 0)} gen=${write.generationId}")
        } catch (e: Exception) {
            Log.w(TAG, "Could not export paper trades: ${e.message}")
        }
    }

    private fun sha256Hex(bytes: ByteArray): String {
        val digest = java.security.MessageDigest.getInstance("SHA-256").digest(bytes)
        return digest.joinToString("") { b -> "%02x".format(b) }
    }

    private fun atomicReplace(target: File, content: String): Boolean {
        val tmp = File(target.absolutePath + ".tmp")
        tmp.writeText(content)
        return if (tmp.renameTo(target)) {
            true
        } else {
            try {
                target.writeText(content)
                tmp.delete()
                true
            } catch (_: Exception) {
                tmp.delete()
                false
            }
        }
    }

    /**
     * Export canonical evaluation inputs with fail-closed completeness.
     * Calculate/validate complete manifest BEFORE replacing last-good files.
     * Atomic replace of outcomes+snapshots+manifest only when both datasets complete
     * and join coverage passes. On error, write attempt/status only — preserve last-good.
     */
    private suspend fun exportCanonicalEvaluationInputs() {
        val attemptPath = File(filesDir, "canonical_eval_export_attempt.json")
        try {
            val pageSize = 500
            val maxPages = 20
            val exportCutoff = SupabaseClient.exportFreezeCutoffIso()
            val outcomePage = SupabaseClient.fetchRecentEvaluationOutcomesPaged(pageSize, maxPages, exportCutoff)
            val snapshotPage = SupabaseClient.fetchRecentBrainSnapshotsPaged(pageSize, maxPages, exportCutoff)
            val outcomes = outcomePage.optJSONArray("rows") ?: org.json.JSONArray()
            val snapshots = snapshotPage.optJSONArray("rows") ?: org.json.JSONArray()
            val outcomeStatus = outcomePage.optString("status", "empty")
            val snapshotStatus = snapshotPage.optString("status", "empty")
            val truncated = outcomePage.optBoolean("truncated_at_max_pages", false) ||
                snapshotPage.optBoolean("truncated_at_max_pages", false)
            var primary = 0
            var primaryWithSnap = 0
            val snapIds = HashSet<String>()
            for (i in 0 until snapshots.length()) {
                val sid = snapshots.optJSONObject(i)?.optString("id")
                    ?: snapshots.optJSONObject(i)?.optString("snapshot_id")
                    ?: ""
                if (sid.isNotBlank()) snapIds.add(sid)
            }
            for (i in 0 until outcomes.length()) {
                val row = outcomes.optJSONObject(i) ?: continue
                val role = row.optString("role", row.optString("training_role", "secondary"))
                if (role.equals("primary", true) || role.equals("selected", true) ||
                    role.equals("recommendation", true)
                ) {
                    primary++
                    val sid = row.optString("snapshot_id", "")
                    if (sid.isNotBlank() && snapIds.contains(sid)) primaryWithSnap++
                }
            }
            val pageError = outcomeStatus == "incomplete_error" || snapshotStatus == "incomplete_error"
            val joinIncomplete = primary > 0 && primaryWithSnap < primary
            val statusName = when {
                pageError -> "incomplete_error"
                outcomes.length() == 0 && snapshots.length() == 0 -> "empty"
                truncated || joinIncomplete -> "incomplete_truncated"
                outcomeStatus != "complete" && outcomeStatus != "empty" -> outcomeStatus
                snapshotStatus != "complete" && snapshotStatus != "empty" -> snapshotStatus
                else -> "complete"
            }
            val outcomesBytes = outcomes.toString().toByteArray(Charsets.UTF_8)
            val snapshotsBytes = snapshots.toString().toByteArray(Charsets.UTF_8)
            val status = org.json.JSONObject()
                .put("kind", "canonical_eval_export")
                .put("dataset_label", "canonical_evaluation_inputs")
                .put("live_training_eligible", false)
                .put("status", statusName)
                .put("n_outcomes", outcomes.length())
                .put("n_snapshots", snapshots.length())
                .put("n_primary", primary)
                .put("n_primary_joined", primaryWithSnap)
                .put("page_size", pageSize)
                .put("max_pages", maxPages)
                .put("outcomes_pages_fetched", outcomePage.optInt("pages_fetched", 0))
                .put("snapshots_pages_fetched", snapshotPage.optInt("pages_fetched", 0))
                .put("outcomes_source_table", outcomePage.optString("source_table", ""))
                .put("outcomes_status", outcomeStatus)
                .put("snapshots_status", snapshotStatus)
                .put("outcomes_order", outcomePage.optString("order", ""))
                .put("snapshots_order", snapshotPage.optString("order", ""))
                .put("outcomes_cursor_mode", outcomePage.optString("cursor_mode", "frozen_offset"))
                .put("snapshots_cursor_mode", snapshotPage.optString("cursor_mode", "frozen_offset"))
                .put("outcomes_page_error", outcomePage.opt("page_error") ?: org.json.JSONObject.NULL)
                .put("snapshots_page_error", snapshotPage.opt("page_error") ?: org.json.JSONObject.NULL)
                .put("selection_reason", outcomePage.optString("selection_reason", ""))
                .put("truncated_at_max_pages", truncated)
                .put("multi_page", true)
                .put("capped_or_incomplete", statusName != "complete" && statusName != "empty")
                .put("training_enabled", false)
                .put("row_count", org.json.JSONObject()
                    .put("outcomes", outcomes.length())
                    .put("snapshots", snapshots.length()))
                .put("checksum_sha256", org.json.JSONObject()
                    .put("outcomes", sha256Hex(outcomesBytes))
                    .put("snapshots", sha256Hex(snapshotsBytes)))
                .put("note", when (statusName) {
                    "incomplete_error" -> "Page failure — retained last good export; do not train."
                    "incomplete_truncated" -> "Max-page ceiling and/or missing snapshot joins; cohort incomplete — do not train as full set."
                    "empty" -> "Empty export window."
                    else -> "Multi-page joined coverage complete for exported window."
                })

            // R3.6: immutable generation dir + atomic current pointer only.
            status.put("export_cutoff", exportCutoff)
            val exportRoot = File(filesDir, "canonical_eval_export")
            exportRoot.mkdirs()
            val write = CanonicalExportStore.writeGeneration(
                root = exportRoot,
                outcomesBytes = outcomesBytes,
                snapshotsBytes = snapshotsBytes,
                status = status,
                cutoff = status.optString("export_cutoff").ifBlank { null }
            )
            // Project only last_attempt into the diagnostic attempt file. The
            // committed current/last_good pointers remain inside exportRoot.
            val attemptFile = File(exportRoot, CanonicalExportStore.LAST_ATTEMPT_POINTER)
            if (attemptFile.exists()) {
                attemptPath.writeText(attemptFile.readText())
            } else {
                attemptPath.writeText(status.toString())
            }
            if (!write.ok) {
                // Incomplete attempt must NOT overwrite committed complete last-good status/data.
                Log.w(TAG, "Canonical export incomplete ($statusName); last-good unchanged reason=${write.reason}")
            }
            Log.i(
                TAG,
                "Canonical evaluator inputs exported: outcomes=${outcomes.length()} snapshots=${snapshots.length()} status=$statusName multi_page=true"
            )
        } catch (e: Exception) {
            try {
                val err = org.json.JSONObject()
                    .put("kind", "canonical_eval_export")
                    .put("status", "incomplete_error")
                    .put("error", e.message ?: "exception")
                    .put("training_enabled", false)
                    .put("note", "Exception during export — last-good files unchanged")
                attemptPath.writeText(err.toString())
            } catch (_: Exception) {
            }
            Log.w(TAG, "Could not export canonical evaluator inputs: ${e.message}")
        }
    }

    // ── Hot-reload ML engine module after training ─────────────────────────────
    private fun reloadMLEngine(py: Python) {
        try {
            val importlib = py.getModule("importlib")
            val mlEngineModule = py.getModule("ml_engine")
            val brainModule = py.getModule("brain")
            
            // 1. Reload ml_engine module (fresh class definitions)
            importlib.callAttr("reload", mlEngineModule)
            
            // 2. Invalidate brain's cached engine reference
            // brainModule.put("_ML_ENGINE", null) // Replaced by _ml_invalidate in v2.2.7
            
            // 3. Trigger re-load by calling brain's loader
            brainModule.callAttr("_ml_invalidate")
            brainModule.callAttr("_ml_load_if_needed")
            
            Log.i(TAG, "ML engine hot-reloaded (brain cache invalidated)")
        } catch (e: Exception) {
            Log.w(TAG, "ML engine reload failed (non-critical): ${e.message}")
        }
    }


    // ── G5 evaluation-run ledger helpers ─────────────────────────────────────
    private var activeEvaluationRun: org.json.JSONObject? = null

    private fun persistEvaluationRun(run: org.json.JSONObject) {
        if (!run.has("installed_model_at_run_start")) {
            run.put("installed_model_at_run_start", LearningModelEvidence.read(File(filesDir, "ml_model.json")))
        }
        activeEvaluationRun = run
        EvaluationRunLedger.persistLocal(this@MarketMLService, prefs, run)
    }

    private fun updateRunStage(
        name: String,
        state: String,
        reasonCode: String = "",
        expectedCount: Int? = null,
        writtenCount: Int? = null,
        verifiedCount: Int? = null,
        nonlabelableCount: Int? = null,
        lastError: String = "",
        detail: org.json.JSONObject? = null
    ) {
        val current = activeEvaluationRun ?: return
        val updated = EvaluationRunLedger.setStage(
            current,
            name,
            state,
            reasonCode = reasonCode,
            expectedCount = expectedCount,
            writtenCount = writtenCount,
            verifiedCount = verifiedCount,
            nonlabelableCount = nonlabelableCount,
            lastError = lastError,
            detail = detail
        )
        persistEvaluationRun(updated)
    }

    private fun c3PhaseLog(sessionDate: String, phase: String, detail: String = "") {
        // Privacy-safe counters only: never log frames, trades, or credentials.
        Log.i(TAG, "C3_PHASE: date=$sessionDate phase=$phase $detail ${evalHeapLine()}")
    }

    /**
     * C3 R4: authoritative expected snapshot count for the local fallback —
     * local evaluation-run ledger input manifest, accepted only when the
     * evaluation inputs came from a COMPLETE remote read (prepare metadata).
     */
    private fun c3ExpectedSnapshotCount(sessionDate: String): C3ExpectedCount {
        val run = activeEvaluationRun?.takeIf { it.optString("session_date") == sessionDate }
            ?: EvaluationRunLedger.loadLocal(this@MarketMLService, prefs, sessionDate)
        val meta = try {
            val f = File(evaluationPrepareCompletePath(this@MarketMLService, sessionDate))
            if (f.exists()) org.json.JSONObject(f.readText()) else null
        } catch (_: Exception) {
            null
        }
        return C3ExpectedCountResolver.resolve(sessionDate, run, meta)
    }

    private suspend fun runC3PercentileFinalization(sessionDate: String) = withContext(Dispatchers.IO) {
        if (activeEvaluationRun == null) {
            activeEvaluationRun = EvaluationRunLedger.loadLocal(this@MarketMLService, prefs, sessionDate)
        }
        val c3Phase = prefs.getString("c3_finalization_phase", "") ?: ""
        if (prefs.getString("c3_finalization_date", "") == sessionDate &&
            c3Phase in setOf("DONE", "INELIGIBLE")
        ) {
            Log.i(TAG, "C3_FINALIZE_SKIP: already $c3Phase for $sessionDate")
            maybeRunPerformanceMetricsStage(sessionDate)
            return@withContext
        }
        // Also skip when durable ledger already terminal-ok for C3.
        val ledgerC3 = activeEvaluationRun
            ?.optJSONObject("stages")
            ?.optJSONObject("percentile_finalization")
            ?.optString("state")
        if (ledgerC3 in setOf("verified", "ineligible")) {
            Log.i(TAG, "C3_FINALIZE_SKIP: ledger stage=$ledgerC3 for $sessionDate")
            maybeRunPerformanceMetricsStage(sessionDate)
            return@withContext
        }
        updateC3FinalizationState(sessionDate, "PREPARING", "Reading captured C3 frames for $sessionDate...", running = true)
        updateRunStage("percentile_finalization", "running")
        c3PhaseLog(sessionDate, "before_remote_fetch")
        // C3 R2: explicit COMPLETE / EMPTY / FAILED paging. FAILED remote
        // frames are discarded inside the collector and never finalized.
        val collected = C3FrameCollector.collect(
            sessionDate,
            remoteFetch = { sink -> SupabaseClient.forEachC3FinalizationCompactSnapshot(sessionDate, sink) },
            localFetch = { sink -> EvaluationLocalCache.forEachBrainSnapshotStrict(this@MarketMLService, sessionDate, sink) },
            trimEvidence = { EvaluationLocalCache.readC3TrimEvidence(this@MarketMLService, sessionDate) },
            expectedCount = { c3ExpectedSnapshotCount(sessionDate) },
            onPhase = { phase, detail -> c3PhaseLog(sessionDate, phase, detail) }
        )
        val terminal = C3FrameCollector.terminalPlan(collected)
        if (terminal != null) {
            val snapshotCount = (collected as? C3CollectOutcome.NoFrames)?.snapshotCount
                ?: (collected as? C3CollectOutcome.RemoteFailed)?.localSnapshots
                ?: (collected as? C3CollectOutcome.LocalFailed)?.local?.rowsBeforeFailure
                ?: (collected as? C3CollectOutcome.LocalRejected)?.localRows ?: 0
            if (terminal.c3Phase == "FAILED") {
                // Retryable: FAILED is not in the DONE/INELIGIBLE skip set and the
                // ledger stage "failed" keeps learning_complete=false.
                updateC3FinalizationState(
                    sessionDate, "FAILED", terminal.reason,
                    frameCount = 0, rowCount = 0, verifiedRows = 0, running = false,
                    lastError = terminal.lastError,
                    reasonCode = terminal.reasonCode,
                    reason = terminal.reason
                )
                updateRunStage(
                    "percentile_finalization",
                    terminal.ledgerState,
                    reasonCode = terminal.reasonCode,
                    expectedCount = 0,
                    writtenCount = 0,
                    verifiedCount = 0,
                    lastError = terminal.lastError
                )
                val failPhase = when (collected) {
                    is C3CollectOutcome.LocalFailed -> "local_read_failed"
                    is C3CollectOutcome.LocalRejected -> "local_fallback_rejected"
                    else -> "remote_fetch_failed"
                }
                val localTag = (collected as? C3CollectOutcome.LocalFailed)?.let { C3LocalSnapshotReader.describe(it.local) }
                    ?: (collected as? C3CollectOutcome.LocalRejected)?.let { "localRejected=${it.reasonCode} ${it.detail}" }
                    ?: "localSnapshots=$snapshotCount"
                c3PhaseLog(sessionDate, failPhase, "${C3SnapshotPager.describe(collected.remote)} $localTag")
                Log.e(TAG, "C3_FINALIZE_READ_FAIL: date=$sessionDate reasonCode=${terminal.reasonCode} ${C3SnapshotPager.describe(collected.remote)} $localTag")
                return@withContext
            }
            updateC3FinalizationState(
                sessionDate, "SKIPPED_NO_FRAMES",
                "No C3 recording frames were captured for $sessionDate. Labels may be saved; learning is not complete until C3 is verified or explicitly ineligible.",
                frameCount = 0, rowCount = 0, verifiedRows = 0, running = false,
                reasonCode = terminal.reasonCode,
                reason = terminal.reason
            )
            updateRunStage(
                "percentile_finalization",
                terminal.ledgerState,
                reasonCode = terminal.reasonCode,
                expectedCount = 0,
                writtenCount = 0,
                verifiedCount = 0,
                lastError = ""
            )
            Log.w(TAG, "C3_FINALIZE_NO_FRAMES: date=$sessionDate snapshots=$snapshotCount")
            maybeRunPerformanceMetricsStage(sessionDate)
            return@withContext
        }
        val frameOutcome = collected as C3CollectOutcome.Frames
        val frames = frameOutcome.frames
        c3PhaseLog(
            sessionDate, "after_frame_extract",
            "source=${frameOutcome.source} snapshots=${frameOutcome.snapshotCount} frames=${frames.length()} " +
                "candidateSlices=${frameOutcome.candidateSliceCount}"
        )

        // G5: assess original-frame provenance BEFORE any C3 write. Capped /
        // incomplete populations are ineligible — never fabricate verified rows.
        val assessment = EvaluationRunLedger.assessC3Frames(frames)
        if (!assessment.optBoolean("eligible", false)) {
            val reason = assessment.optString("reason_code", EvaluationRunLedger.REASON_CAPPED_POPULATION)
            val message = assessment.optString("message", "C3 provenance ineligible")
            updateC3FinalizationState(
                sessionDate, "INELIGIBLE", message,
                frameCount = frames.length(), rowCount = 0, verifiedRows = 0, running = false,
                reasonCode = reason,
                reason = message
            )
            val run = activeEvaluationRun ?: EvaluationRunLedger.loadLocal(this@MarketMLService, prefs, sessionDate)
            if (run != null) {
                persistEvaluationRun(EvaluationRunLedger.applyC3Assessment(run, assessment))
            } else {
                updateRunStage(
                    "percentile_finalization",
                    "ineligible",
                    reasonCode = reason,
                    expectedCount = frames.length(),
                    lastError = "",
                    detail = assessment
                )
            }
            Log.w(TAG, "C3_FINALIZE_INELIGIBLE: date=$sessionDate reason=$reason frames=${frames.length()}")
            maybeRunPerformanceMetricsStage(sessionDate)
            return@withContext
        }
        val frameCount = frames.length()
        updateC3FinalizationState(sessionDate, "BUILDING", "Building C3 rows from $frameCount captured frames...", frameCount = frameCount, running = true)
        c3PhaseLog(sessionDate, "before_history_outcome_seed", "frames=$frameCount")
        val historySeed = SupabaseClient.fetchC3PercentileHistorySeed(sessionDate)
        val outcomePrior = SupabaseClient.fetchC3OutcomePrior(sessionDate)
        c3PhaseLog(
            sessionDate, "after_history_outcome_seed",
            "historyKeys=${historySeed.length()} outcomeKeys=${outcomePrior.length()}"
        )

        val workDir = File(cacheDir, "c3_finalize").apply { mkdirs() }
        val framesFile = File(workDir, "frames_$sessionDate.json")
        val rowsFile = File(workDir, "rows_$sessionDate.ndjson")
        try {
            framesFile.writeText(frames.toString())
            val framesBytes = framesFile.length()
            // Release the in-memory frames array before the Python bridge.
            while (frames.length() > 0) {
                frames.remove(frames.length() - 1)
            }
            c3PhaseLog(sessionDate, "before_python_bridge", "framesFileBytes=$framesBytes")
            val brain = Python.getInstance().getModule("brain")
            val raw = withTimeoutOrNull(120_000L) {
                brain.callAttr(
                    "c3_finalize_frames_to_path",
                    framesFile.absolutePath,
                    historySeed.toString(),
                    outcomePrior.toString(),
                    rowsFile.absolutePath
                ).toString()
            } ?: throw IllegalStateException("C3 finalization timed out")
            c3PhaseLog(sessionDate, "after_python_bridge", "statusBytes=${raw.length} rowsFileBytes=${rowsFile.length()}")
            val result = org.json.JSONObject(raw)
            if (!result.optBoolean("ok", false)) {
                throw IllegalStateException(result.optString("error", "C3 finalization failed"))
            }
            val rowCount = result.optInt("row_count", 0)
            if (rowCount <= 0 || !rowsFile.exists() || rowsFile.length() == 0L) {
                throw IllegalStateException("C3 finalization produced no rows from $frameCount frames")
            }
            c3PhaseLog(sessionDate, "after_kotlin_status_parse", "rowCount=$rowCount")
            updateC3FinalizationState(
                sessionDate, "UPLOADING", "Uploading $rowCount C3 rows...",
                frameCount = frameCount, rowCount = rowCount, running = true
            )
            c3PhaseLog(sessionDate, "before_persist_chunks", "rowCount=$rowCount")
            val write = SupabaseClient.saveC3PercentileRowsFromNdjson(sessionDate, rowsFile)
            c3PhaseLog(
                sessionDate, "after_persist_chunks",
                "success=${write.success} expected=${write.expectedRows} verified=${write.verifiedRows} already=${write.alreadyPresentRows}"
            )
            if (!write.success) {
                updateC3FinalizationState(
                    sessionDate, "FAILED", write.message,
                    frameCount = frameCount, rowCount = write.expectedRows,
                    verifiedRows = write.verifiedRows, running = false, lastError = write.message
                )
                updateRunStage(
                    "percentile_finalization",
                    "failed",
                    reasonCode = "C3_WRITE_FAIL",
                    expectedCount = write.expectedRows,
                    writtenCount = write.verifiedRows,
                    verifiedCount = write.verifiedRows,
                    lastError = write.message ?: ""
                )
                Log.e(TAG, "C3_FINALIZE_WRITE_FAIL: date=$sessionDate ${write.message}")
                return@withContext
            }
            updateC3FinalizationState(
                sessionDate, "DONE",
                "C3 percentile finalization verified: ${write.verifiedRows}/${write.expectedRows} rows.",
                frameCount = frameCount, rowCount = write.expectedRows,
                verifiedRows = write.verifiedRows, running = false
            )
            updateRunStage(
                "percentile_finalization",
                "verified",
                expectedCount = write.expectedRows,
                writtenCount = write.expectedRows,
                verifiedCount = write.verifiedRows
            )
            Log.i(
                TAG,
                "C3_FINALIZE_DONE: date=$sessionDate frames=$frameCount rows=${write.expectedRows} existing=${write.alreadyPresentRows}"
            )
            maybeRunPerformanceMetricsStage(sessionDate)
        } finally {
            try { framesFile.delete() } catch (_: Exception) {}
            try { rowsFile.delete() } catch (_: Exception) {}
        }
    }


    // G6: versioned performance ledger. Runs after C3 is terminal-ok (verified/ineligible).
    // Shadow variants are log-only; active p_ml gate and recommendation stay unchanged.
    // R6: the metrics stage reads/validates outcomes_<date>.json, so it holds the writer pin
    // (gz-only history is restored to plain before the `.exists()` gate below).
    private suspend fun maybeRunPerformanceMetricsStage(sessionDate: String) = withContext(Dispatchers.IO) {
        try {
            EvaluationStorageMigrator.withWrite(this@MarketMLService, sessionDate) {
                maybeRunPerformanceMetricsStagePinned(sessionDate)
            }
        } catch (e: java.io.IOException) {
            Log.e(TAG, "G6_METRICS_STORAGE_FAIL: date=$sessionDate ${e.message}")
        }
    }

    private suspend fun maybeRunPerformanceMetricsStagePinned(sessionDate: String) = withContext(Dispatchers.IO) {
        try {
            val run = activeEvaluationRun
                ?: EvaluationRunLedger.loadLocal(this@MarketMLService, prefs, sessionDate)
                ?: return@withContext
            val stages = run.optJSONObject("stages") ?: org.json.JSONObject()
            val metricsState = stages.optJSONObject("performance_metrics")?.optString("state")
            if (metricsState in setOf("verified", "ineligible", "disabled")) {
                Log.i(TAG, "G6_METRICS_SKIP: already $metricsState for $sessionDate")
                return@withContext
            }
            val c3State = stages.optJSONObject("percentile_finalization")?.optString("state")
            if (c3State !in setOf("verified", "ineligible")) {
                Log.i(TAG, "G6_METRICS_DEFER: C3 state=$c3State for $sessionDate")
                return@withContext
            }
            updateRunStage("performance_metrics", "running")
            val rows = org.json.JSONArray()
            val metricsSource = File(evaluationOutcomesPath(this@MarketMLService, sessionDate))
            val metricsInput = if (metricsSource.exists()) EvaluationOutcomeFile.validate(sessionDate, metricsSource,
                File(metricsSource.parentFile, metricsSource.name + ".metrics.validated.json")).file else null
            val brain = Python.getInstance().getModule("brain")
            val result = try { EvaluationMetricsLedger.runStage(
                context = this@MarketMLService,
                brain = brain,
                runId = run.optString("run_id"),
                sessionDate = sessionDate,
                rows = rows,
                rowsFile = metricsInput,
                policySelectorVersion = metricsInput?.let { brain.callAttr("evaluation_policy_selector", it.absolutePath).toString() } ?: "no_evaluated_candidates",
                activeRecommendationId = null
            ) } finally { metricsInput?.delete() }
            // Re-load run after updateRunStage(running) mutated activeEvaluationRun
            val latest = activeEvaluationRun ?: run
            val updated = EvaluationRunLedger.applyPerformanceMetricsResult(latest, result)
            persistEvaluationRun(updated)
            Log.i(
                TAG,
                "G6_METRICS_DONE: date=$sessionDate state=${result.optString("state")} " +
                    "written=${result.optInt("written_count")} " +
                    "activeUnchanged=${result.optBoolean("active_recommendation_unchanged", true)}"
            )
        } catch (e: Exception) {
            Log.e(TAG, "G6_METRICS_FAIL: ${e.message}", e)
            updateRunStage(
                "performance_metrics",
                "failed",
                reasonCode = "METRICS_STAGE_FAIL",
                lastError = e.message ?: "metrics_failed"
            )
        }
    }

    // ── ML Arch V2: Run Day Evaluation (evening evaluator) ────────────────────
    // R6: every day_evaluation writer/reader of this run (ensureEvaluationInputFiles `.exists()`
    // gates, Supabase/local snapshot writers, chain writer, Python evaluation_job_prepare/step,
    // outcome counters/streams/validate, teacher research, archive) runs inside one writer pin:
    // a gz-only historical generation is restored to plain first and an in-flight migration
    // for this date is abandoned, so plain stays the single authoritative generation.
    private suspend fun runDayEvaluation(sessionDateOverride: String? = null, forceAnyway: Boolean = false) = withContext(Dispatchers.IO) {
        val sessionDate = sessionDateOverride?.takeIf { it.isNotBlank() } ?: todayIstDate()
        try {
            EvaluationStorageMigrator.withWrite(this@MarketMLService, sessionDate) {
                runDayEvaluationPinned(sessionDate, forceAnyway)
            }
            runCatching { EvaluationNightScheduler.noteEvaluationWrite(this@MarketMLService, sessionDate) }
        } catch (e: java.io.IOException) {
            if (e.message?.startsWith("EVAL_STORAGE_") != true) throw e
            Log.e(TAG, "EVAL_STORAGE_RESTORE_FAIL: date=$sessionDate ${e.message}")
            prefs.edit().putString("last_evaluation_message", "Evaluation storage restore failed for $sessionDate; inputs retained").apply()
        }
    }

    private suspend fun runDayEvaluationPinned(sessionDate: String, forceAnyway: Boolean) = withContext(Dispatchers.IO) {
        val evaluationBudget = EvaluationBudget(EVENING_EVAL_TIMEOUT_MS)
        val outputsFile = File(evaluationOutcomesPath(this@MarketMLService, sessionDate))
        var evalPhase = "PREPARING"
        var runId = "eval-$sessionDate-${System.currentTimeMillis()}"
        val leaseHolder = EvaluationRunLedger.stableLeaseHolder(android.os.Build.MODEL, sessionDate)
        var leaseAcquired = false
        // When identity coverage is incomplete, keep post-close handoff/recovery
        // so continuation can resume the same frozen session manifest.
        var preserveRecoveryState = false
        var totalSnapshots = 0
        var completedSnapshots = 0
        var producedCount = 0
        var brain: PyObject? = null
        val teacherDropReasons = linkedMapOf<String, Int>()
        val teacherDropSamples = org.json.JSONArray()
        fun mergeTeacherDropReasons(obj: org.json.JSONObject?) {
            if (obj == null) return
            val keys = obj.keys()
            while (keys.hasNext()) {
                val key = keys.next().toString().ifBlank { "UNKNOWN" }
                val count = obj.optInt(key, 0)
                if (count > 0) {
                    teacherDropReasons[key] = (teacherDropReasons[key] ?: 0) + count
                }
            }
        }
        fun appendTeacherDropSamples(arr: org.json.JSONArray?) {
            if (arr == null) return
            var i = 0
            while (i < arr.length() && teacherDropSamples.length() < 12) {
                teacherDropSamples.put(arr.opt(i))
                i += 1
            }
        }
        fun teacherDropSummary(): String =
            teacherDropReasons.entries
                .sortedWith(compareByDescending<Map.Entry<String, Int>> { it.value }.thenBy { it.key })
                .take(6)
                .joinToString(", ") { "${it.key}:${it.value}" }
        Log.i(TAG, "EVAL_START: sessionDate=$sessionDate runId=$runId")
        try {
            evaluationBudget.check("preparing")
            if (!forceAnyway && prefs.getString("evaluation_done_date", null) == sessionDate) {
                val priorPhase = prefs.getString("evaluation_phase", "") ?: ""
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = if (priorPhase == EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY) priorPhase else "DONE",
                    message = if (priorPhase == EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY) {
                        "Research evaluation already completed for $sessionDate; no trade decisions were labelable and no training labels were saved."
                    } else if (sessionDate == todayIstDate()) "Today's evaluation already done." else "Evaluation already done for $sessionDate.",
                    producedCount = prefs.getInt("last_evaluation_produced_count", 0),
                    persistedCount = prefs.getInt("last_evaluation_outcome_count", 0),
                    running = false
                )
                Log.i(TAG, "EVAL_SKIP: already done for $sessionDate")
                return@withContext
            }

            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = evalPhase,
                message = "Preparing full-session teacher evaluation for $sessionDate...",
                running = true
            )

            val py = Python.getInstance()
            brain = py.getModule("brain")
            val preparedInputs = ensureEvaluationInputFiles(sessionDate)
            val snapshotsFile = preparedInputs.snapshotsFile
            val chainFile = preparedInputs.chainFile
            if (
                preparedInputs.snapshotCount > 0 &&
                preparedInputs.legKeyCount > 0 &&
                !preparedInputs.h2CoverageOk
            ) {
                preserveRecoveryState = true
                archiveEvaluationOutput(outputsFile, "incomplete_h2_market_data")
                prefs.edit().remove("evaluation_done_date").commit()
                val coverage = "${preparedInputs.h2PresentLegs}/${preparedInputs.h2RequiredLegs}"
                val reason = "INCOMPLETE_H2_MARKET_DATA: required closing-window option marks are missing ($coverage legs present)."
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = "INCOMPLETE_H2_MARKET_DATA",
                    message = "$reason Labels are NOT saved and C3 will not run. Retry will refetch the selected session without fabricating prices.",
                    totalSnapshots = preparedInputs.snapshotCount,
                    completedSnapshots = 0,
                    producedCount = 0,
                    persistedCount = 0,
                    running = false,
                    lastError = reason
                )
                LogBuffer.add(
                    'E',
                    TAG,
                    "EVAL_BLOCKED_INCOMPLETE_H2: date=$sessionDate coverage=$coverage missing=${preparedInputs.h2MissingPreview}"
                )
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Missing Closing Data",
                    "Closing option marks cover $coverage required legs. No training labels were saved. Tap retry only after data recovery.",
                    sessionDate = sessionDate,
                    allowRetry = true
                )
                // Invalidate only the prepared-input cache. A later retry must
                // refetch Supabase instead of reusing the known-incomplete chain.
                File(evaluationPrepareCompletePath(this@MarketMLService, sessionDate)).delete()
                chainFile.delete()
                scheduleNextEvaluationReminder(this@MarketMLService)
                return@withContext
            }
            // This also checks cached/local-fallback inputs before Python consumes
            // them. Missing or ambiguous remote identity stops without an upload.
            val inputCoverage = EvaluationInputCoverageGate.verify(
                sessionDate,
                preparedInputs.snapshotCount,
                evaluationInputGateHost(sessionDate, snapshotsFile)
            )
            val evaluationSnapshotIds = inputCoverage.ids
            Log.i(
                TAG,
                "EVAL_INPUT_FILES_READY: date=$sessionDate snapshots=${preparedInputs.snapshotCount} " +
                    "snapshotsBytes=${snapshotsFile.length()} chainBytes=${chainFile.length()} ${evalHeapLine()}"
            )
            val inputManifest = org.json.JSONObject()
                .put("snapshot_count", preparedInputs.snapshotCount)
                .put("snapshot_ids", org.json.JSONArray(evaluationSnapshotIds.toList().sorted()))
                .put("snapshots_bytes", snapshotsFile.length())
                .put("chain_bytes", chainFile.length())
                .put("coverage_integrity", currentCoverageIntegrity(sessionDate))
            val (begunRun, leaseOk, leaseReason) = EvaluationRunLedger.beginOrResume(
                this@MarketMLService,
                prefs,
                sessionDate,
                holder = leaseHolder,
                inputManifest = inputManifest
            )
            if (!leaseOk) {
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = "LEASE_HELD",
                    message = "Another evaluation run holds the lease for this identity ($leaseReason). Not duplicating outcomes.",
                    running = false,
                    lastError = leaseReason
                )
                Log.w(TAG, "EVAL_LEASE_DENIED: date=$sessionDate reason=$leaseReason holder=$leaseHolder runId=${begunRun.optString("run_id")}")
                return@withContext
            }
            leaseAcquired = true
            activeEvaluationRun = begunRun
            val resumeStage = EvaluationRunLedger.nextResumableStage(begunRun)
            Log.i(TAG, "EVAL_RUN_LEASED: runId=${begunRun.optString("run_id")} resumeStage=$resumeStage labelsSaved=${begunRun.optBoolean("labels_saved")} learningComplete=${begunRun.optBoolean("learning_complete")}")
            updateRunStage(
                "input_coverage",
                "running",
                expectedCount = preparedInputs.snapshotCount
            )
            val coverageIntegrity = currentCoverageIntegrity(sessionDate).uppercase(Locale.US)
            val coverageIntegrityIssue = currentCoverageIntegrityIssue(sessionDate).ifBlank { "UNKNOWN_INTEGRITY_ISSUE" }
            if (coverageIntegrity == "INTEGRITY_BROKEN" && !forceAnyway) {
                writeJsonArrayFile(outputsFile, org.json.JSONArray())
                markIncompleteSession(sessionDate, coverageIntegrityIssue, preparedInputs.snapshotCount)
                cancelDayEvaluationReminder(this@MarketMLService)
                Log.w(TAG, "EVAL_BLOCKED_INCOMPLETE_SESSION: date=$sessionDate issue=$coverageIntegrityIssue snapshots=${preparedInputs.snapshotCount}")
                return@withContext
            }
            if (preparedInputs.emptyReason != null) {
                writeJsonArrayFile(outputsFile, org.json.JSONArray())
                prefs.edit().putString("evaluation_done_date", sessionDate).commit()
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = "DONE",
                    message = "Evaluation done for $sessionDate: no evaluable candidate legs were captured for this session.",
                    totalSnapshots = preparedInputs.snapshotCount,
                    completedSnapshots = preparedInputs.snapshotCount,
                    producedCount = 0,
                    persistedCount = 0,
                    running = false,
                    lastError = null
                )
                cancelDayEvaluationReminder(this@MarketMLService)
                Log.i(TAG, "EVAL_SKIP: empty evaluable session for $sessionDate reason=${preparedInputs.emptyReason}")
                return@withContext
            }
            val prepareStr = withTimeoutOrNull(EVAL_BATCH_TIMEOUT_MS) {
                brain.callAttr(
                    "evaluation_job_prepare",
                    runId,
                    snapshotsFile.absolutePath,
                    chainFile.absolutePath,
                    TeacherTruthConfig.toJson().toString()
                ).toString()
            } ?: throw IllegalStateException("Evaluation preparation timed out.")
            evaluationBudget.check("preparation")

            val prepareJson = org.json.JSONObject(prepareStr)
            if (!prepareJson.optBoolean("ok", false)) {
                throw IllegalStateException(prepareJson.optString("error", "Evaluation preparation failed."))
            }
            totalSnapshots = prepareJson.optInt("snapshot_count", 0)
            producedCount = 0
            Log.i(
                TAG,
                "EVAL_PREPARED: date=$sessionDate totalSnapshots=$totalSnapshots " +
                    "outputsBytes=${outputsFile.length()} ${evalHeapLine()}"
            )
            val identityManifest = try {
                buildEvaluationIdentityManifest(snapshotsFile)
            } catch (e: Exception) {
                Log.e(TAG, "EVAL_IDENTITY_MANIFEST_PARSE_FAIL: ${e.message}", e)
                updateRunStage(
                    "input_coverage",
                    "failed",
                    reasonCode = EvaluationIdentityCoverage.REASON_MANIFEST_PARSE_FAILED,
                    lastError = e.message ?: "identity_manifest_parse_failed"
                )
                if (prefs.getString("evaluation_done_date", null) == sessionDate) {
                    prefs.edit().remove("evaluation_done_date").commit()
                }
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = EvaluationIdentityCoverage.PHASE_FAILED_IDENTITY_COVERAGE,
                    message = "Evaluation for $sessionDate failed closed: identity manifest could not be parsed. Labels are NOT saved.",
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = 0,
                    producedCount = 0,
                    persistedCount = 0,
                    running = false,
                    lastError = e.message ?: "identity_manifest_parse_failed"
                )
                preserveRecoveryState = true
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Needs Retry",
                    "Identity manifest parse failed. Tap to retry the same session.",
                    sessionDate = sessionDate,
                    allowRetry = true
                )
                scheduleNextEvaluationReminder(this@MarketMLService)
                return@withContext
            }
            val labelableMap = identityManifest.labelableBySnapshot
            val expectedPrimaryCompositeKeys = identityManifest.expectedPrimaryCompositeKeys
            if (labelableMap.isEmpty() && totalSnapshots > 0) {
                Log.e(TAG, "EVAL_IDENTITY_MANIFEST_EMPTY: date=$sessionDate totalSnapshots=$totalSnapshots")
                updateRunStage(
                    "input_coverage",
                    "failed",
                    reasonCode = EvaluationIdentityCoverage.REASON_EMPTY_EXPECTED_NONEMPTY_SNAPSHOTS,
                    expectedCount = totalSnapshots,
                    lastError = "empty_labelable_map_with_nonzero_snapshots"
                )
                if (prefs.getString("evaluation_done_date", null) == sessionDate) {
                    prefs.edit().remove("evaluation_done_date").commit()
                }
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = EvaluationIdentityCoverage.PHASE_FAILED_IDENTITY_COVERAGE,
                    message = "Evaluation for $sessionDate failed closed: identity manifest was empty while snapshots were present. Labels are NOT saved.",
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = 0,
                    producedCount = 0,
                    persistedCount = 0,
                    running = false,
                    lastError = "empty_labelable_map_with_nonzero_snapshots"
                )
                preserveRecoveryState = true
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Needs Retry",
                    "Identity manifest was empty while snapshots existed. Tap to retry.",
                    sessionDate = sessionDate,
                    allowRetry = true
                )
                scheduleNextEvaluationReminder(this@MarketMLService)
                return@withContext
            }
            val nonlabelable = labelableMap.values.count { !it }
            val labelable = labelableMap.values.count { it }
            updateRunStage(
                "input_coverage",
                "verified",
                reasonCode = if (nonlabelable > 0) "NONLABELABLE_SNAPSHOTS_ACCOUNTED" else "",
                expectedCount = totalSnapshots,
                verifiedCount = labelable.coerceAtLeast(0),
                nonlabelableCount = nonlabelable,
                detail = org.json.JSONObject()
                    .put("labelable", labelable)
                    .put("nonlabelable", nonlabelable)
                    .put("reconciled_snapshot_ids", evaluationSnapshotIds.size)
            )
            // Batch C: freeze expected evaluation identities from the input manifest.
            // Do not hardcode 75 — derive from this run's labelable snapshot set.
            val expectedIdentityIds = labelableMap.filterValues { it }.keys.map { it.toString() }
            val nonlabelableIdentityIds = labelableMap.filterValues { !it }.keys.map { it.toString() }
            activeEvaluationRun?.let { run ->
                val stamped = EvaluationRunLedger.setExpectedPrimaryCompositeKeys(
                    EvaluationRunLedger.setExpectedIdentities(run, expectedIdentityIds, nonlabelableIdentityIds),
                    expectedPrimaryCompositeKeys
                )
                persistEvaluationRun(stamped)
                Log.i(
                    TAG,
                    "EVAL_IDENTITY_EXPECTATIONS: date=$sessionDate expected=${expectedIdentityIds.size} " +
                        "nonlabelable=${nonlabelableIdentityIds.size} runId=${stamped.optString("run_id")}"
                )
            }
            updateRunStage("outcome_computation", "running", expectedCount = totalSnapshots)

            if (totalSnapshots == 0) {
                val pollCount = prefs.getInt("poll_count", 0)
                val lastPollDate = prefs.getString("last_poll_date", "") ?: ""
                when (EvaluationInputCoverageGate.decideZeroSnapshots(
                    sessionDate, inputCoverage, coverageIntegrity, forceAnyway, lastPollDate, pollCount
                )) {
                    EvaluationInputCoverageGate.ZeroSnapshotDecision.BLOCKED_INCOMPLETE_SESSION -> {
                        writeJsonArrayFile(outputsFile, org.json.JSONArray())
                        markIncompleteSession(sessionDate, coverageIntegrityIssue, 0)
                        cancelDayEvaluationReminder(this@MarketMLService)
                        Log.w(TAG, "EVAL_BLOCKED_NO_SNAPSHOTS_INCOMPLETE_SESSION: date=$sessionDate issue=$coverageIntegrityIssue")
                        return@withContext
                    }
                    EvaluationInputCoverageGate.ZeroSnapshotDecision.FAIL_POLLED_WITHOUT_SNAPSHOTS -> throw IllegalStateException(
                        "EVAL_NO_SNAPSHOTS_AFTER_POLLING: $sessionDate has $pollCount polls but no evaluation snapshots were prepared."
                    )
                    EvaluationInputCoverageGate.ZeroSnapshotDecision.DONE_EMPTY -> Unit
                }
                writeJsonArrayFile(outputsFile, org.json.JSONArray())
                prefs.edit().putString("evaluation_done_date", sessionDate).commit()
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = "DONE",
                    message = "Evaluation done for $sessionDate: no brain snapshots found.",
                    totalSnapshots = 0,
                    completedSnapshots = 0,
                    producedCount = 0,
                    persistedCount = 0,
                    running = false
                )
                cancelDayEvaluationReminder(this@MarketMLService)
                Log.i(TAG, "EVAL_SKIP: no brain snapshots for $sessionDate")
                return@withContext
            }

            // An existing output file is not necessarily a resumable checkpoint:
            // process death can leave a malformed derived outcomes file. Keep the
            // strict JSON reader, but discard only that regenerable checkpoint
            // when validation fails and restart from the saved snapshots.
            var canResume = (prefs.getString("evaluation_job_date", "") == sessionDate) &&
                (prefs.getInt("evaluation_total_snapshots", 0) == totalSnapshots) &&
                outputsFile.exists()
            if (canResume) {
                val existingProduced = try {
                    countJsonArrayFile(outputsFile)
                } catch (t: IllegalStateException) {
                    Log.w(
                        TAG,
                        "EVAL_RESUME_DISCARDED_MALFORMED_OUTPUTS: date=$sessionDate " +
                            "file=${outputsFile.name} bytes=${outputsFile.length()} error=${t.message}"
                    )
                    LogBuffer.add(
                        'W',
                        TAG,
                        "EVAL_RESUME_DISCARDED_MALFORMED_OUTPUTS: date=$sessionDate " +
                            "file=${outputsFile.name} bytes=${outputsFile.length()} error=${t.message}"
                    )
                    canResume = false
                    0
                }
                if (canResume) {
                    var invalidIdentityRows = 0
                    streamJsonArrayFile(outputsFile) { row ->
                        if (!EvaluationIdentity.hasSnapshotIdentity(row, evaluationSnapshotIds)) invalidIdentityRows += 1
                    }
                    if (invalidIdentityRows > 0) {
                        // Old primary outcomes lack poll provenance; assigning IDs
                        // by row position/candidate would fabricate attribution.
                        // Retain the original and regenerate from reconciled inputs.
                        archiveEvaluationOutput(outputsFile, "missing_or_unknown_snapshot_id:$invalidIdentityRows")
                        canResume = false
                    }
                }
                if (canResume) {
                    completedSnapshots = prefs.getInt("evaluation_completed_snapshots", 0)
                        .coerceIn(0, totalSnapshots)
                    producedCount = existingProduced
                    if (completedSnapshots > 0 && producedCount == 0) {
                        completedSnapshots = 0
                    }
                }
            }
            if (!canResume) {
                archiveEvaluationOutput(outputsFile, "checkpoint_not_resumable")
                writeJsonArrayFile(outputsFile, org.json.JSONArray())
                completedSnapshots = 0
                producedCount = 0
            }
            LogBuffer.add('I', TAG, "EVAL_RESUME_CURSOR: date=$sessionDate completed=$completedSnapshots/$totalSnapshots produced=$producedCount")
            Log.i(
                TAG,
                "EVAL_RESUME_CHECKPOINT: date=$sessionDate completed=$completedSnapshots/$totalSnapshots " +
                    "produced=$producedCount outputBytes=${outputsFile.length()} ${evalHeapLine()}"
            )

            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = evalPhase,
                message = if (completedSnapshots > 0) {
                    "Resuming teacher evaluation for $sessionDate from snapshot $completedSnapshots of $totalSnapshots."
                } else {
                    "Prepared full-session inputs for $sessionDate with $totalSnapshots snapshots."
                },
                totalSnapshots = totalSnapshots,
                completedSnapshots = completedSnapshots,
                producedCount = producedCount,
                persistedCount = 0,
                running = true
            )

            while (completedSnapshots < totalSnapshots) {
                evaluationBudget.check("batch_checkpoint_$completedSnapshots")
                evalPhase = "RUNNING"
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = evalPhase,
                    message = "Evaluating $sessionDate snapshots ${completedSnapshots + 1}-${minOf(completedSnapshots + EVAL_BATCH_SIZE, totalSnapshots)} of $totalSnapshots...",
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = completedSnapshots,
                    producedCount = producedCount,
                    persistedCount = 0,
                    running = true
                )

                val batchStr = withTimeoutOrNull(EVAL_BATCH_TIMEOUT_MS) {
                    brain.callAttr(
                        "evaluation_job_run_batch",
                        runId,
                        completedSnapshots,
                        EVAL_BATCH_SIZE
                    ).toString()
                } ?: throw IllegalStateException("Evaluation batch timed out at snapshot $completedSnapshots of $totalSnapshots.")

                val batchJson = org.json.JSONObject(batchStr)
                if (!batchJson.optBoolean("ok", false)) {
                    throw IllegalStateException(batchJson.optString("error", "Evaluation batch failed."))
                }

                evaluationBudget.commitBatch {
                    val batchOutcomes = batchJson.optJSONArray("outcomes") ?: org.json.JSONArray()
                    mergeTeacherDropReasons(batchJson.optJSONObject("teacher_drop_reasons"))
                    appendTeacherDropSamples(batchJson.optJSONArray("teacher_drop_samples"))
                    val beforeBytes = outputsFile.length()
                    producedCount = appendJsonArrayFile(outputsFile, batchOutcomes, producedCount)
                    completedSnapshots = batchJson.optInt("end", completedSnapshots).coerceIn(completedSnapshots, totalSnapshots)
                    Log.i(
                        TAG,
                        "EVAL_BATCH_CHECKPOINT: date=$sessionDate completed=$completedSnapshots/$totalSnapshots " +
                            "batchRows=${batchOutcomes.length()} produced=$producedCount " +
                            "teacherDrops=${batchJson.optInt("teacher_drop_count", 0)} topTeacherDrops=${teacherDropSummary()} " +
                            "bytes=$beforeBytes->${outputsFile.length()} ${evalHeapLine()}"
                    )

                    val batchErrorCount = batchJson.optInt("error_count", 0)
                    val fatalSnapshotErrorCount = batchJson.optInt("fatal_snapshot_error_count", 0)
                    val batchErrors = batchJson.optJSONArray("errors") ?: org.json.JSONArray()
                    val batchErrorHint = if (batchErrorCount > 0 && batchErrors.length() > 0) {
                        batchErrors.optJSONObject(0)?.optString("error", "") ?: ""
                    } else {
                        ""
                    }
                    updateEvaluationJobState(
                        sessionDate = sessionDate,
                        phase = evalPhase,
                        message = buildString {
                            append("Evaluated $sessionDate snapshots $completedSnapshots/$totalSnapshots. Produced $producedCount outcomes.")
                            if (batchOutcomes.length() == 0 && teacherDropReasons.isNotEmpty()) {
                                append(" Teacher drops: ${teacherDropSummary().take(240)}.")
                            }
                            if (batchErrorCount > 0) {
                                append(" Skipped $batchErrorCount malformed rows in the last batch")
                                if (batchErrorHint.isNotBlank()) append(" ($batchErrorHint)")
                                append(".")
                            }
                        },
                        totalSnapshots = totalSnapshots,
                        completedSnapshots = completedSnapshots,
                        producedCount = producedCount,
                        persistedCount = 0,
                        running = true,
                        lastError = if (batchErrorCount > 0) batchErrorHint else null
                    )
                    if (fatalSnapshotErrorCount > 0) {
                        throw IllegalStateException(
                            "Evaluation batch stopped after $fatalSnapshotErrorCount snapshot failure(s) at checkpoint $completedSnapshots/$totalSnapshots" +
                                if (batchErrorHint.isBlank()) "." else ": $batchErrorHint"
                        )
                    }
                    LogBuffer.add('I', TAG, "EVAL_BATCH_SAVED: date=$sessionDate completed=$completedSnapshots/$totalSnapshots produced=$producedCount")
                }
            }

            Log.i(
                TAG,
                "EVAL_LOCAL_COMPLETE: date=$sessionDate produced=$producedCount " +
                    "outputBytes=${outputsFile.length()} ${evalHeapLine()}"
            )
            updateRunStage(
                "outcome_computation",
                "verified",
                expectedCount = totalSnapshots,
                writtenCount = producedCount,
                verifiedCount = producedCount
            )
            updateRunStage("outcome_persistence", "running", expectedCount = producedCount)
            // The original outcome file can exceed the entire Android heap. Validate every
            // row before any upload, retaining only compact identity hashes between rows.
            evalPhase = "SAVING"
            val validatedOutcomes = EvaluationOutcomeFile.validate(sessionDate, outputsFile,
                File(outputsFile.parentFile, outputsFile.name + ".validated.json"))
            check(validatedOutcomes.count + validatedOutcomes.duplicateCount == producedCount) {
                "Evaluation output count mismatch: checkpoint=$producedCount parsed=${validatedOutcomes.count} duplicates=${validatedOutcomes.duplicateCount}"
            }
            producedCount = validatedOutcomes.count
            LogBuffer.add('I', TAG, "EVAL_OUTCOMES_STREAM_VALIDATED: date=$sessionDate rows=$producedCount duplicates=${validatedOutcomes.duplicateCount} bytes=${outputsFile.length()}")
            val teacherDropReasonsJson = org.json.JSONObject()
            teacherDropReasons.forEach { (key, value) -> teacherDropReasonsJson.put(key, value) }
            if (teacherDropReasons.isNotEmpty()) {
                prefs.edit().putString("last_evaluation_teacher_drop_reasons", teacherDropReasonsJson.toString())
                    .putString("last_evaluation_teacher_drop_samples", teacherDropSamples.toString()).commit()
            } else {
                prefs.edit().remove("last_evaluation_teacher_drop_reasons")
                    .remove("last_evaluation_teacher_drop_samples").commit()
            }
            evaluationBudget.check("saving")
            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = evalPhase,
                message = "Saving $producedCount evaluated outcomes for $sessionDate to Supabase...",
                totalSnapshots = totalSnapshots,
                completedSnapshots = completedSnapshots,
                producedCount = producedCount,
                persistedCount = 0,
                running = true
            )

            // E3 honesty (2026-09-13): remote outcome upsert remains END-OF-RUN.
            // Per-batch local atomic checkpoints exist; mid-loop remote upsert is NOT
            // wired here because partial remote success mid-evaluation risks false-
            // complete learning flags. e3_persistence_contract.py encodes the cursor
            // for a future mid-run path; runtime write path is still this call.
            // Batch C corrective (R1): persisted identities come ONLY from Supabase
            // readback of snapshot_id+candidate_id+role. Local evaluatedOutcomes are
            // the produced set, never the persisted proof. Aggregate counts are not proof.
            val expectedSnapshotIds = activeEvaluationRun?.let { run ->
                val arr = run.optJSONArray("expected_identity_ids")
                val out = mutableListOf<String>()
                if (arr != null) {
                    for (i in 0 until arr.length()) {
                        val v = arr.opt(i)?.toString()?.trim().orEmpty()
                        if (v.isNotEmpty() && v != "null") out.add(v)
                    }
                }
                out
            } ?: emptyList()
            // b513 R1–R3: verification-first recovery via EvaluationPersistenceOrchestrator. The ack is bound to the
            // full validated stream bytes (incremental SHA-256) + frozen run contract and is only a hint. Each read
            // phase freezes its own created_at boundary (post-write boundaries are taken AFTER the write), and a
            // failed/untrusted verify-first read never triggers a full re-upload.
            val ackContract = EvaluationCertification.contractDigest(sessionDate, expectedSnapshotIds,
                expectedPrimaryCompositeKeys, EvaluationCertification.frozenContractOf(activeEvaluationRun))
            val currentAck = EvaluationCertification.UploadAck.forStream(sessionDate, validatedOutcomes, ackContract)
            val priorAck = EvaluationCertification.UploadAck.fromJson(prefs.getString("evaluation_upload_ack", null))
            fun boundedReadback(label: String, cutoff: String): SupabaseClient.OutcomeIdentityReadback = try {
                SupabaseClient.readEvaluationOutcomeIdentityKeysBounded(sessionDate,
                    includeRejected = validatedOutcomes.rejectedCount > 0, cutoffIso = cutoff) { attempt, f ->
                    LogBuffer.add('W', TAG, "EVAL_IDENTITY_READBACK_ATTEMPT_FAILED: mode=$label attempt=$attempt " +
                        (f?.line() ?: "class=unclassified"))
                }
            } catch (e: Exception) {
                Log.e(TAG, "EVAL_IDENTITY_READBACK_EXCEPTION: ${e.message}", e)
                SupabaseClient.OutcomeIdentityReadback(ok = false, status = "exception",
                    error = "stage=unknown class=transport_${e.javaClass.simpleName} " +
                        EvaluationReadbackDiagnostics.describeException(e), cutoffIso = cutoff)
            }
            val persistence = EvaluationPersistenceOrchestrator.run(priorAck, currentAck, validatedOutcomes.count,
                EvaluationPersistenceOrchestrator.Ports(
                    readback = ::boundedReadback,
                    save = { SupabaseClient.saveEvaluationOutcomes(sessionDate, validatedOutcomes) },
                    certify = { rb -> EvaluationCertification.certify(expectedSnapshotIds, validatedOutcomes.compositeKeys,
                        expectedPrimaryCompositeKeys, rb) },
                    log = { msg -> LogBuffer.add('I', TAG, "EVAL_VERIFY_FIRST: date=$sessionDate $msg") }
                ))
            LogBuffer.add('I', TAG, "EVAL_PERSISTENCE_DECISION: date=$sessionDate outcome=${persistence.outcome} " +
                "writes=${persistence.writes} cutoffs=${persistence.phaseCutoffs}")
            val saveResult = persistence.saveResult
            if (!saveResult.success) {
                updateRunStage(
                    "outcome_persistence",
                    "failed",
                    reasonCode = "OUTCOME_PERSISTENCE_FAILED",
                    expectedCount = saveResult.producedCount,
                    writtenCount = saveResult.persistedCount,
                    verifiedCount = saveResult.persistedCount,
                    lastError = saveResult.message
                )
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = "FAILED_SAVE",
                    message = "Evaluation for $sessionDate finished locally with ${saveResult.producedCount} outcomes, but Supabase persistence failed. Retry will reuse the saved local output. Labels are NOT saved; learning is incomplete.",
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = completedSnapshots,
                    producedCount = saveResult.producedCount,
                    persistedCount = saveResult.persistedCount,
                    running = false,
                    lastError = saveResult.message
                )
                Log.w(TAG, "EVAL_SAVE_FAIL: ${saveResult.message}")
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Needs Retry",
                    "Local results are retained, but not every required Supabase output was verified. Tap to retry.",
                    sessionDate = sessionDate,
                    allowRetry = true
                )
                scheduleNextEvaluationReminder(this@MarketMLService)
                return@withContext
            }

            persistence.ackToStore?.let { ack ->
                prefs.edit().putString("evaluation_upload_ack", ack.toJson().toString()).commit()
            }
            val identityReadback = persistence.readback
            val finalAssessment = persistence.assessment
            val assessment = finalAssessment
            activeEvaluationRun?.let { run ->
                // Record only identities proven present by server readback ∩ produced set.
                val stamped = EvaluationRunLedger.recordVerifiedPrimaryCompositeKeys(
                    EvaluationRunLedger.recordPersistedIdentities(run, assessment.verifiedSnapshotIds),
                    assessment.verifiedCompositeKeys
                )
                persistEvaluationRun(stamped)
                Log.i(
                    TAG,
                    "EVAL_IDENTITY_READBACK: date=$sessionDate ok=${identityReadback.ok} " +
                        "serverKeys=${identityReadback.compositeKeys.size} " +
                        "verifiedSnaps=${assessment.verifiedSnapshotIds.size} " +
                        "expectedSnaps=${expectedSnapshotIds.size} " +
                        "missing=${assessment.missingCount} " +
                        "pages=${identityReadback.pagesFetched} status=${identityReadback.status} " +
                        "labelsSaved=${stamped.optBoolean("labels_saved")}"
                )
            }
            LogBuffer.add(if (finalAssessment.complete) 'I' else 'W', TAG, "EVAL_IDENTITY_VERIFICATION: " +
                EvaluationCertification.honestStatusLine(sessionDate, saveResult.persistedCount, identityReadback, finalAssessment))
            val identityTransition = EvaluationIdentityCoverage.transitionFor(finalAssessment)
            if (!identityTransition.writeEvaluationDoneDate) {
                val assessment = finalAssessment
                val detail = EvaluationIdentityCoverage.detailJson(assessment, identityReadback.error)
                    .put("primary_persisted", saveResult.primaryPersistedCount)
                    .put("evaluation_persisted", saveResult.evaluationPersistedCount)
                    .put("rejected_persisted", saveResult.rejectedPersistedCount)
                    .put("aggregate_count_not_identity_proof", true)
                    .put("recommendation_readback_keys", identityReadback.recommendationCompositeKeys.size)
                    .put("readback_failure", identityReadback.failure?.toJson() ?: org.json.JSONObject.NULL)
                    .put("readback_attempts", identityReadback.attempts)
                    .put("rows_written_ack", saveResult.persistedCount)
                    .put("verification", if (!identityReadback.ok) "FAILED" else "INCOMPLETE")
                updateRunStage(
                    "outcome_persistence",
                    "failed",
                    reasonCode = assessment.reasonCode.ifBlank { EvaluationIdentityCoverage.REASON_PARTIAL_IDENTITY },
                    expectedCount = expectedSnapshotIds.size,
                    writtenCount = saveResult.persistedCount,
                    verifiedCount = assessment.verifiedSnapshotIds.size,
                    lastError = "missing_identities=${assessment.missingCount}",
                    detail = detail
                )
                // Ensure labels_saved stays false (persistence stage not verified).
                activeEvaluationRun?.let { persistEvaluationRun(it) }
                val phase = identityTransition.phase
                val preview = assessment.missingPreview.joinToString(",")
                if (prefs.getString("evaluation_done_date", null) == sessionDate) {
                    prefs.edit().remove("evaluation_done_date").commit()
                }
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = phase,
                    message = if (!identityReadback.ok) {
                        "Evaluation for $sessionDate: ${saveResult.persistedCount} result rows were written (upload acknowledged), but server identity verification FAILED after ${identityReadback.attempts} attempt(s) (${identityReadback.error ?: identityReadback.status}). ${assessment.missingCount} identities are unverified; this does not prove rows are missing. Labels are NOT saved. Retry reuses the same session date and frozen manifest and verifies first before any re-upload."
                    } else {
                        "Evaluation for $sessionDate is incomplete: identity coverage missing ${assessment.missingCount} required identities (preview=$preview). Labels are NOT saved; learning is incomplete. Retry will reuse the same session date and frozen input manifest."
                    },
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = completedSnapshots,
                    producedCount = saveResult.producedCount,
                    persistedCount = saveResult.persistedCount,
                    running = false,
                    lastError = if (!identityReadback.ok) {
                        "IDENTITY_READBACK_FAILED: ${identityReadback.error ?: identityReadback.status}"
                    } else "missing_identities=${assessment.missingCount}"
                )
                // Explicitly do NOT write evaluation_done_date, do NOT LABELS_SAVED,
                // do NOT start C3, do NOT cancel reminder, do NOT EVAL_COMPLETE.
                preserveRecoveryState = true
                Log.w(
                    TAG,
                    "EVAL_IDENTITY_INCOMPLETE: date=$sessionDate phase=$phase missingCount=${assessment.missingCount} " +
                        "missingPreview=$preview readbackOk=${identityReadback.ok} " +
                        "sessionPreserved=$sessionDate manifestPreserved=true"
                )
                LogBuffer.add('W', TAG, "EVAL_IDENTITY_INCOMPLETE: date=$sessionDate phase=$phase " +
                    "unverified=${assessment.missingCount} readbackOk=${identityReadback.ok} " +
                    "status=${identityReadback.status} error=${identityReadback.error.orEmpty()}")
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Incomplete Identity",
                    if (!identityReadback.ok) "Server identity verification failed. Saved results retained; tap to retry the same session."
                    else "Missing ${assessment.missingCount} required identities. Labels not saved. Tap to retry the same session.",
                    sessionDate = sessionDate,
                    allowRetry = true
                )
                if (identityTransition.scheduleContinuation) {
                    scheduleEvaluationContinuation(this@MarketMLService, sessionDate)
                }
                return@withContext
            }
            updateRunStage(
                "outcome_persistence",
                "verified",
                expectedCount = expectedSnapshotIds.size,
                writtenCount = saveResult.persistedCount,
                verifiedCount = if (identityTransition.phase == EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY) {
                    finalAssessment.verifiedCompositeKeys.size
                } else finalAssessment.verifiedSnapshotIds.size,
                detail = EvaluationIdentityCoverage.detailJson(finalAssessment)
                    .put("primary_persisted", saveResult.primaryPersistedCount)
                    .put("evaluation_persisted", saveResult.evaluationPersistedCount)
                    .put("rejected_persisted", saveResult.rejectedPersistedCount)
                    .put("research_only", identityTransition.phase == EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY)
                    .put("recommendation_readback_keys", identityReadback.recommendationCompositeKeys.size)
            )
            // Persist evaluation_done_date right after verified outcome_persistence so any late
            // research/aggregation interruption never loses the verified label completion record.
            prefs.edit().putString("evaluation_done_date", sessionDate).commit()

            val reportingSummary = sanitizedTeacherOutcomesWithStats(validatedOutcomes.file)
            val reportableOutcomes = reportingSummary.file
            val gradeableTeacherRows = reportingSummary.gradeableRows
            var teacherResearchResult = TeacherResearchBuildResult(success = producedCount <= 0)
            if (producedCount > 0) {
                evalPhase = "AGGREGATING"
                updateRunStage("research_aggregation", "running")
                evaluationBudget.check("aggregation")
                updateEvaluationJobState(
                    sessionDate = sessionDate,
                    phase = evalPhase,
                    message = "Aggregating lane summaries and teacher comparison for $sessionDate...",
                    totalSnapshots = totalSnapshots,
                    completedSnapshots = completedSnapshots,
                    producedCount = saveResult.producedCount,
                    persistedCount = saveResult.persistedCount,
                    running = true
                )
                runAggregationPipeline(sessionDate, snapshotsFile, reportableOutcomes)
                teacherResearchResult = buildTeacherResearchReport(
                    brain, sessionDate, snapshotsFile, reportableOutcomes, reportingSummary.totalRows
                )
            }

            val researchOnly = identityTransition.phase == EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY
            val saveDetails = saveResult.message.take(700)
            val evaluationMessage = if (producedCount > 0 && !teacherResearchResult.success) {
                "Evaluation persisted for $sessionDate, but teacher research generation failed. Retry is recommended to restore teacher evidence. $saveDetails"
            } else if (researchOnly) {
                "Research evaluation done for $sessionDate: ${saveResult.producedCount} research outcomes produced and verified. No trade decisions were labelable; no training labels were saved. $saveDetails"
            } else if (producedCount > 0 && gradeableTeacherRows == 0) {
                "Evaluation done for $sessionDate: ${saveResult.producedCount} outcomes produced, ${saveResult.persistedCount} persisted to Supabase, but 0 gradeable teacher outcomes passed integrity checks. $saveDetails"
            } else if (producedCount > 0) {
                "Evaluation done for $sessionDate: ${saveResult.producedCount} outcomes produced, ${saveResult.persistedCount} persisted to Supabase. $saveDetails"
            } else {
                buildString {
                    append("Evaluation done for $sessionDate: 0 evaluable shadow teacher outcomes saved from the day's recommendations.")
                    val dropSummary = teacherDropSummary()
                    if (dropSummary.isNotBlank()) append(" Teacher drops: $dropSummary.")
                }
            }
            if (producedCount > 0 && !teacherResearchResult.success) {
                updateRunStage(
                    "research_aggregation",
                    "failed",
                    reasonCode = "TEACHER_RESEARCH_FAILED",
                    lastError = teacherResearchResult.error ?: "teacher_research_report_missing"
                )
            } else {
                updateRunStage(
                    "research_aggregation",
                    "verified",
                    expectedCount = saveResult.producedCount,
                    verifiedCount = gradeableTeacherRows
                )
            }
            // Labels-saved is recorded by outcome_persistence=verified. Learning
            // complete requires C3 (and other stages) verified or explicitly ineligible.
            prefs.edit().putString("evaluation_done_date", sessionDate).commit()
            val labelsSaved = activeEvaluationRun?.optBoolean("labels_saved", false) == true
            val evidenceReady = activeEvaluationRun?.optBoolean("evidence_ready", false) == true
            val truthfulMessage = buildString {
                append(evaluationMessage)
                append(" Labels saved: ")
                append(if (labelsSaved) "YES" else "NO")
                append(". Evidence ready: ")
                append(if (evidenceReady) "YES" else "NO (awaiting C3 / remaining stages)")
                append(". Model training: DISABLED; no model update performed")
                append(".")
            }
            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = if (producedCount > 0 && !teacherResearchResult.success) "FAILED_RESEARCH"
                    else if (researchOnly) EvaluationIdentityCoverage.PHASE_RESEARCH_ONLY else "LABELS_SAVED",
                message = truthfulMessage,
                totalSnapshots = totalSnapshots,
                completedSnapshots = completedSnapshots,
                producedCount = saveResult.producedCount,
                persistedCount = saveResult.persistedCount,
                running = false,
                lastError = if (producedCount > 0 && !teacherResearchResult.success) {
                    teacherResearchResult.error ?: "teacher_research_report_missing"
                } else {
                    null
                }
            )
            // C3 is a separate restartable stage. Its failure/ineligibility must
            // never be described as full learning completion.
            updateRunStage("percentile_finalization", "pending")
            startC3PercentileFinalization(sessionDate)
            cancelDayEvaluationReminder(this@MarketMLService)
            if (producedCount > 0 && !teacherResearchResult.success) {
                publishEvaluationStatus(
                    this@MarketMLService,
                    "Day Evaluation Completed with Warning",
                    "Outcomes were saved, but the teacher research report needs recovery. Open ML status for details.",
                    sessionDate = sessionDate,
                    allowRetry = false
                )
                Log.w(
                    TAG,
                    "EVAL_COMPLETE_WITH_WARNINGS: produced=${saveResult.producedCount} persisted=${saveResult.persistedCount} teacherResearchError=${teacherResearchResult.error} for $sessionDate — reminder cancelled"
                )
            } else {
                Log.i(
                    TAG,
                    "EVAL_COMPLETE: produced=${saveResult.producedCount} persisted=${saveResult.persistedCount} primaryPersisted=${saveResult.primaryPersistedCount} evalPersisted=${saveResult.evaluationPersistedCount} rejectedPersisted=${saveResult.rejectedPersistedCount}/${saveResult.rejectedExpectedCount} rejectedMode=${saveResult.rejectedSaveMode} for $sessionDate — reminder cancelled"
                )
            }
        } catch (e: Throwable) {
            preserveRecoveryState = true
            val crashExtra = org.json.JSONObject()
                .put("session_date", sessionDate)
                .put("eval_phase", evalPhase)
                .put("completed_snapshots", completedSnapshots)
                .put("total_snapshots", totalSnapshots)
                .put("produced_count", producedCount)
            updateEvaluationJobState(
                sessionDate = sessionDate,
                phase = if (evalPhase == "SAVING") "FAILED_SAVE" else if (evalPhase == "RUNNING") "FAILED" else "FAILED",
                message = "Evaluation failed during ${evalPhase.lowercase(java.util.Locale.US)} at $completedSnapshots/$totalSnapshots snapshots. Retry will resume from the last completed batch.",
                totalSnapshots = totalSnapshots,
                completedSnapshots = completedSnapshots,
                producedCount = producedCount,
                persistedCount = prefs.getInt("last_evaluation_outcome_count", 0),
                running = false,
                lastError = e.message ?: "unknown"
            )
            Log.e(TAG, "EVAL_FAIL: ${e.message}", e)
            LogBuffer.recordCrash(TAG, "EVAL_FAIL[$evalPhase]: ${e.message}", e, crashExtra)
            publishEvaluationStatus(
                this@MarketMLService,
                "Day Evaluation Needs Retry",
                "Evaluation stopped during ${evalPhase.lowercase(Locale.US)}. Tap to retry from the saved checkpoint.",
                sessionDate = sessionDate,
                allowRetry = true
            )
            if ((e.message ?: "").contains("EVALUATION_TIME_BUDGET_EXCEEDED") ||
                e is kotlinx.coroutines.CancellationException
            ) {
                scheduleEvaluationContinuation(this@MarketMLService, sessionDate)
            } else {
                scheduleNextEvaluationReminder(this@MarketMLService)
            }
        } finally {
            File(outputsFile.parentFile, outputsFile.name + ".validated.json").delete()
            File(outputsFile.parentFile, outputsFile.name + ".validated.json.report.json").delete()
            try {
                brain?.callAttr("evaluation_job_finalize", runId)
            } catch (_: Exception) {
            }
            // Release after Python job finalization so a handled timeout's
            // one-minute continuation can reclaim immediately on this device.
            if (leaseAcquired) {
                try {
                    val current = activeEvaluationRun
                        ?: EvaluationRunLedger.loadLocal(this@MarketMLService, prefs, sessionDate)
                    if (current != null) {
                        val released = EvaluationRunLedger.releaseLease(current, leaseHolder)
                        persistEvaluationRun(released)
                        Log.i(
                            TAG,
                            "EVAL_LEASE_RELEASED: date=$sessionDate holder=$leaseHolder runId=${released.optString("run_id")}"
                        )
                    }
                } catch (e: Exception) {
                    Log.w(TAG, "EVAL_LEASE_RELEASE_FAIL: date=$sessionDate holder=$leaseHolder err=${e.message}")
                }
            }
            if (preserveRecoveryState) {
                Log.i(TAG, "DAY_EVAL_HANDOFF_STATE_PRESERVED: date=$sessionDate reason=incomplete_or_failed_identity_coverage")
            } else {
                clearPostCloseHandoffState(reason = "day_evaluation_complete")
            }
        }
    }

    private fun clearPostCloseHandoffState(reason: String) {
        val hadLatch = prefs.getBoolean("hasDayEvalRun", false)
        val hadTs = prefs.contains("day_eval_handoff_ts")
        val hadRunning = prefs.getString("evaluation_running_date", "") == todayIstDate()
        if (!hadLatch && !hadTs && !hadRunning) return
        val result = prefs.edit()
            .putBoolean("hasDayEvalRun", false)
            .remove("day_eval_handoff_ts")
            .remove("day_eval_handoff_date")
            .remove("evaluation_running_date")
            .remove("evaluation_job_updated_at_ms")
            .putLong("evaluation_job_updated_at_ms", 0L)
            .commit()
        Log.i(
            TAG,
            "DAY_EVAL_HANDOFF_STATE_CLEARED: reason=$reason hadLatch=$hadLatch hadTs=$hadTs hadRunning=$hadRunning commit=$result"
        )
    }

    private data class SanitizedOutcomesStats(val file: File, val totalRows: Int, val gradeableRows: Int)

    private fun sanitizedTeacherOutcomesForReporting(source: File): File =
        sanitizedTeacherOutcomesWithStats(source).file

    private fun sanitizedTeacherOutcomesWithStats(source: File): SanitizedOutcomesStats {
        val target = File(source.parentFile, source.name + ".report.json")
        val temp = File(target.parentFile, target.name + ".tmp")
        var rejectedKept = 0
        var totalRows = 0
        var gradeableRows = 0
        try {
            temp.bufferedWriter().use { writer ->
                writer.write("[")
                var first = true
                EvaluationOutcomeFile.forEach(source) { row ->
                    val role = row.optString("role", "secondary").trim().lowercase(Locale.US).ifBlank { "secondary" }
                    if (!role.equals("rejected", ignoreCase = true) || rejectedKept < TEACHER_RESEARCH_REJECTED_OUTCOME_CAP) {
                        val compact = sanitizeReportingOutcomeRow(row, role)
                        if (!first) writer.write(",")
                        writer.write(compact.toString())
                        first = false
                        totalRows++
                        if (role in setOf("primary", "secondary") && !compact.isNull("r_multiple")) {
                            gradeableRows++
                        }
                        if (role == "rejected") rejectedKept++
                    }
                }
                writer.write("]")
            }
            check(temp.renameTo(target)) { "Could not commit reporting projection" }
            return SanitizedOutcomesStats(target, totalRows, gradeableRows)
        } finally { temp.delete() }
    }

    private fun sanitizeReportingOutcomeRow(src: org.json.JSONObject, normalizedRole: String): org.json.JSONObject {
        val row = org.json.JSONObject()
        row.put("role", normalizedRole)
        for (key in REPORTING_OUTCOME_KEYS) {
            val value = src.opt(key)
            if (value != null && value != org.json.JSONObject.NULL) {
                row.put(key, value)
            }
        }
        if (row.optString("price_integrity").equals("FAIL", ignoreCase = true)) {
            for (dropKey in REPORTING_FAIL_STRIP_KEYS) row.remove(dropKey)
        }
        return row
    }

    private fun sanitizedTeacherOutcomesForReporting(source: org.json.JSONArray): org.json.JSONArray {
        val out = org.json.JSONArray()
        var rejectedKept = 0
        for (i in 0 until source.length()) {
            val src = source.optJSONObject(i) ?: continue
            val role = src.optString("role", "secondary").trim().lowercase(Locale.US).ifBlank { "secondary" }
            if (role == "rejected") {
                if (rejectedKept >= TEACHER_RESEARCH_REJECTED_OUTCOME_CAP) continue
                rejectedKept += 1
            }
            out.put(sanitizeReportingOutcomeRow(src, role))
        }
        return out
    }

    private val REPORTING_FAIL_STRIP_KEYS = listOf(
        "managed_pnl", "managed_gross_pnl", "friction_cost", "r_multiple", "captured_pct", "is_success"
    )

    private val REPORTING_OUTCOME_KEYS = arrayOf(
            "snapshot_id",
            "session_date",
            "poll_ts",
            "candidate_id",
            "lane",
            "index_key",
            "trade_mode",
            "strategy_type",
            "sim_pnl_h2",
            "outcome_h2",
            "canonical_won",
            "learning_result_net",
            "learning_won_net",
            "learning_flat_net",
            "net_target_version",
            "position_exit_policy_version",
            "legacy_position_policy_version",
            "net_basis_alignment_is_new_policy_version",
            "managed_pnl",
            "managed_gross_pnl",
            "friction_cost",
            "exit_reason",
            "exit_step",
            "exit_ts",
            "path_points_count",
            "r_multiple",
            "captured_pct",
            "is_success",
            "peak_pnl",
            "trough_pnl",
            "max_capture_pct",
            "near_target_pct",
            "target_gap_pnl",
            "time_to_peak_step",
            "target_was_reached",
            "risk_at_entry",
            "regime_bucket",
            "label_version",
            "teacher_config_version",
            "tp_threshold",
            "sl_threshold",
            "break_even_win_rate_pct",
            "price_integrity",
            "h2_price_integrity_reason",
            "premium_edge",
            "credit_width_ratio",
            "sigma_otm",
            "iv_richness",
            "width",
            "prob_profit",
            "rejection_stage",
            "rejection_reason",
            "gate_name",
            "gate_field",
            "observed_value",
            "threshold_value",
            "margin",
            "margin_pct",
            "rejected_rank_in_snapshot",
            "rejected_eval_rank",
            "rejected_eval_cap",
            "rejected_eval_source",
            "source_record_type",
            "candidate_menu_source",
            "evidence_source",
            "ranked_population_size",
            "ranked_evidence_retention_cap",
            "sampling_rule_version",
            "sampling_frame",
            "sampling_frame_size",
            "sampling_frame_digest",
            "sampling_sample_cap",
            "sampling_selected_count",
            "sampling_sample_rank",
            "sampling_inclusion_probability",
            "sampling_hash_prefix"
        )

    private fun countGradeableTeacherRows(source: File): Int {
        var count = 0
        EvaluationOutcomeFile.forEach(source) { row ->
            val role = row.optString("role", "secondary").trim().lowercase(Locale.US)
            if (role in setOf("primary", "secondary") && !row.isNull("r_multiple")) count++
        }
        return count
    }

    // ── Batch 6: daily/weekly/monthly aggregation loop ───────────────────────
    private suspend fun runAggregationPipeline(
        sessionDate: String,
        snapshotsFile: File,
        evaluatedOutcomes: File
    ) = withContext(Dispatchers.IO) {
        try {
            val snapshotIdToLabelable = buildSnapshotLabelableMap(snapshotsFile)

            var labeledRows = 0
            var wins = 0
            EvaluationOutcomeFile.forEach(evaluatedOutcomes) { row ->
                if (!row.optString("role", "secondary").equals("primary", ignoreCase = true)) return@forEach
                val sid = row.optInt("snapshot_id", -1)
                val labelable = snapshotIdToLabelable[sid] == true
                if (!labelable) return@forEach
                val won = when {
                    row.has("canonical_won") -> row.optInt("canonical_won", -1)
                    row.has("outcome_h2") -> row.optInt("outcome_h2", -1)
                    row.has("won") -> if (row.optBoolean("won", false)) 1 else 0
                    else -> -1
                }
                if (won !in listOf(0, 1)) return@forEach
                labeledRows += 1
                if (won == 1) wins += 1
            }

            val accuracyPct = if (labeledRows > 0) (wins * 100.0) / labeledRows else 0.0
            val dayBody = org.json.JSONObject()
                .put("session_date", sessionDate)
                .put("labeled_rows", labeledRows)
                .put("wins", wins)
                .put("accuracy_pct", String.format(java.util.Locale.US, "%.2f", accuracyPct).toDouble())
                .put("method", "h2_primary_labelable")
                .put("updated_at", nowIsoUtc())
            postAggregateRow(
                tableNames = listOf("ml_daily_accuracy", "ml_accuracy_daily"),
                body = dayBody,
                onConflict = "session_date"
            )

            NotificationHelper.send(
                this@MarketMLService,
                "Brain accuracy today",
                "${String.format(java.util.Locale.US, "%.1f", accuracyPct)}% on $labeledRows recommendations",
                "info"
            )

            maybeAggregateWeek(sessionDate)
            maybeAggregateMonth(sessionDate)
        } catch (e: Exception) {
            Log.w(TAG, "AGGREGATION_FAIL: ${e.message}")
        }
    }

    private fun buildTeacherResearchReport(
        brain: PyObject?,
        sessionDate: String,
        snapshotsFile: File,
        evaluatedOutcomes: File,
        knownOutcomeCount: Int? = null
    ): TeacherResearchBuildResult {
        if (brain == null) {
            val error = "python_brain_module_unavailable"
            prefs.edit()
                .putString("teacher_research_report_status", "FAILED")
                .putString("teacher_research_report_error", error)
                .commit()
            return TeacherResearchBuildResult(success = false, error = error)
        }
        try {
            val inputDir = File(cacheDir, "teacher_research_inputs").apply { mkdirs() }
            val snapshotsInput = File.createTempFile("${sessionDate}_snapshots_", ".json", inputDir)
            val outcomesInput = evaluatedOutcomes
            val snapshotCount = streamTeacherResearchSnapshotFile(snapshotsFile, snapshotsInput)
            val outcomeCount = knownOutcomeCount ?: countJsonArrayFile(evaluatedOutcomes)
            Log.i(
                TAG,
                "TEACHER_RESEARCH_PAYLOAD_READY: session=$sessionDate snapshots=$snapshotCount outcomes=$outcomeCount snapshotBytes=${snapshotsInput.length()} outcomeBytes=${outcomesInput.length()}"
            )
            val reportRaw = try {
                brain.callAttr(
                    "session_teacher_research_report",
                    sessionDate,
                    snapshotsInput.absolutePath,
                    outcomesInput.absolutePath
                ).toString()
            } finally {
                snapshotsInput.delete()
                outcomesInput.delete()
            }
            val report = org.json.JSONObject(reportRaw)
            if (!report.optBoolean("ok", false)) {
                val error = report.optString("error", "unknown")
                prefs.edit()
                    .putString("teacher_research_report_status", "FAILED")
                    .putString("teacher_research_report_error", error)
                    .commit()
                Log.w(TAG, "TEACHER_RESEARCH_REPORT_FAIL: $error")
                return TeacherResearchBuildResult(success = false, error = error)
            }
            val outputPath = evaluationResearchReportPath(this@MarketMLService, sessionDate)
            val outFile = File(outputPath)
            outFile.parentFile?.mkdirs()
            outFile.writeText(report.toString())
            val readbackPath = evaluationResearchReportPath(this@MarketMLService, sessionDate)
            val readbackFile = File(readbackPath)
            if (!readbackFile.exists()) {
                val error = "teacher_research_report_missing_after_write"
                prefs.edit()
                    .putString("teacher_research_report_status", "FAILED")
                    .putString("teacher_research_report_error", error)
                    .commit()
                Log.w(
                    TAG,
                    "TEACHER_RESEARCH_REPORT_FAIL: $error session=$sessionDate writePath=$outputPath readPath=$readbackPath"
                )
                return TeacherResearchBuildResult(success = false, error = error)
            }
            val verifiedReport = try {
                val raw = readbackFile.readText().trim()
                val parsed = org.json.JSONObject(raw)
                if (!parsed.optBoolean("ok", false)) {
                    val error = parsed.optString("error", "teacher_research_report_not_ok_after_write")
                    prefs.edit()
                        .putString("teacher_research_report_status", "FAILED")
                        .putString("teacher_research_report_error", error)
                        .commit()
                    Log.w(
                        TAG,
                        "TEACHER_RESEARCH_REPORT_FAIL: $error session=$sessionDate writePath=$outputPath readPath=$readbackPath"
                    )
                    return TeacherResearchBuildResult(success = false, error = error)
                }
                parsed
            } catch (e: Exception) {
                val error = "teacher_research_report_readback_${e.javaClass.simpleName}"
                prefs.edit()
                    .putString("teacher_research_report_status", "FAILED")
                    .putString("teacher_research_report_error", error)
                    .commit()
                Log.w(
                    TAG,
                    "TEACHER_RESEARCH_REPORT_FAIL: $error session=$sessionDate writePath=$outputPath readPath=$readbackPath detail=${e.message}"
                )
                return TeacherResearchBuildResult(success = false, error = error)
            }
            prefs.edit()
                .putString("teacher_research_report_date", sessionDate)
                .putString("teacher_research_report", verifiedReport.toString())
                .putString("teacher_research_report_status", "READY")
                .remove("teacher_research_report_error")
                .commit()
            val pvb = verifiedReport.optJSONObject("primary_vs_best") ?: org.json.JSONObject()
            Log.i(
                TAG,
                "TEACHER_RESEARCH_REPORT: session=$sessionDate compared=${pvb.optInt("snapshots_compared", 0)} better=${pvb.optInt("better_candidate_available", 0)} upliftR=${pvb.optDouble("avg_best_minus_primary_r", 0.0)} writePath=$outputPath readPath=$readbackPath"
            )
            return TeacherResearchBuildResult(success = true)
        } catch (t: Throwable) {
            val error = t.message ?: t.javaClass.simpleName
            prefs.edit()
                .putString("teacher_research_report_status", "FAILED")
                .putString("teacher_research_report_error", error)
                .commit()
            val runtime = Runtime.getRuntime()
            val memory = "mem used=${(runtime.totalMemory() - runtime.freeMemory()) / 1048576}MB max=${runtime.maxMemory() / 1048576}MB"
            Log.w(TAG, "TEACHER_RESEARCH_REPORT_FAIL: ${t.javaClass.simpleName}: $error $memory")
            return TeacherResearchBuildResult(success = false, error = error)
        }
    }

    private fun maybeAggregateWeek(sessionDate: String) {
        try {
            val dayCal = istCalendarFromDate(sessionDate)
            if (dayCal.get(Calendar.DAY_OF_WEEK) != Calendar.SATURDAY) return

            val weekEnd = dateFromIstCal(dayCal)
            dayCal.add(Calendar.DAY_OF_YEAR, -6)
            val weekStart = dateFromIstCal(dayCal)

            val rows = SupabaseClient.select(
                table = "ml_daily_accuracy",
                filter = "session_date=gte.$weekStart&session_date=lte.$weekEnd",
                order = "session_date.asc",
                limit = 10
            )
            if (rows.length() == 0) return

            var labeled = 0
            var wins = 0
            for (i in 0 until rows.length()) {
                val r = rows.optJSONObject(i) ?: continue
                labeled += r.optInt("labeled_rows", 0)
                wins += r.optInt("wins", 0)
            }
            if (labeled <= 0) return
            val acc = (wins * 100.0) / labeled
            val body = org.json.JSONObject()
                .put("week_start", weekStart)
                .put("week_end", weekEnd)
                .put("labeled_rows", labeled)
                .put("wins", wins)
                .put("accuracy_pct", String.format(java.util.Locale.US, "%.2f", acc).toDouble())
                .put("updated_at", nowIsoUtc())
            postAggregateRow(
                tableNames = listOf("ml_weekly_accuracy", "ml_accuracy_weekly"),
                body = body,
                onConflict = "week_start"
            )
        } catch (e: Exception) {
            Log.w(TAG, "WEEKLY_AGG_FAIL: ${e.message}")
        }
    }

    private fun maybeAggregateMonth(sessionDate: String) {
        try {
            val dayCal = istCalendarFromDate(sessionDate)
            val isLastFriday = dayCal.get(Calendar.DAY_OF_WEEK) == Calendar.FRIDAY &&
                dayCal.clone().let {
                    val c = it as Calendar
                    c.add(Calendar.DAY_OF_YEAR, 7)
                    c.get(Calendar.MONTH) != dayCal.get(Calendar.MONTH)
                }
            if (!isLastFriday) return

            val monthKey = String.format(
                java.util.Locale.US,
                "%04d-%02d",
                dayCal.get(Calendar.YEAR),
                dayCal.get(Calendar.MONTH) + 1
            )
            val startCal = dayCal.clone() as Calendar
            startCal.set(Calendar.DAY_OF_MONTH, 1)
            val monthStart = dateFromIstCal(startCal)
            val monthEnd = sessionDate

            val rows = SupabaseClient.select(
                table = "ml_daily_accuracy",
                filter = "session_date=gte.$monthStart&session_date=lte.$monthEnd",
                order = "session_date.asc",
                limit = 40
            )
            if (rows.length() == 0) return

            var labeled = 0
            var wins = 0
            for (i in 0 until rows.length()) {
                val r = rows.optJSONObject(i) ?: continue
                labeled += r.optInt("labeled_rows", 0)
                wins += r.optInt("wins", 0)
            }
            if (labeled <= 0) return
            val acc = (wins * 100.0) / labeled
            val body = org.json.JSONObject()
                .put("month_key", monthKey)
                .put("month_start", monthStart)
                .put("month_end", monthEnd)
                .put("labeled_rows", labeled)
                .put("wins", wins)
                .put("accuracy_pct", String.format(java.util.Locale.US, "%.2f", acc).toDouble())
                .put("hard_gate_triggered", labeled >= MONTHLY_RETRAIN_GATE_ROWS)
                .put("updated_at", nowIsoUtc())
            postAggregateRow(
                tableNames = listOf("ml_monthly_summary", "ml_accuracy_monthly"),
                body = body,
                onConflict = "month_key"
            )

            if (labeled >= MONTHLY_RETRAIN_GATE_ROWS) {
                NotificationHelper.send(
                    this@MarketMLService,
                    "ML Retrain Gate Triggered",
                    "Month $monthKey reached $labeled labeled rows. Review calibration and run retrain.",
                    "important"
                )
                scope.launch { checkRetrainReadiness() }
            }
        } catch (e: Exception) {
            Log.w(TAG, "MONTHLY_AGG_FAIL: ${e.message}")
        }
    }

    private fun postAggregateRow(tableNames: List<String>, body: org.json.JSONObject, onConflict: String): Boolean {
        for (table in tableNames) {
            if (SupabaseClient.upsert(table, body, onConflict = onConflict)) return true
        }
        return false
    }

    private fun istCalendarFromDate(date: String): Calendar {
        val cal = Calendar.getInstance(istTz)
        val parsed = java.text.SimpleDateFormat("yyyy-MM-dd", java.util.Locale.US).apply {
            timeZone = istTz
        }.parse(date)
        if (parsed != null) cal.time = parsed
        return cal
    }

    private fun dateFromIstCal(cal: Calendar): String {
        return java.text.SimpleDateFormat("yyyy-MM-dd", java.util.Locale.US).apply {
            timeZone = istTz
        }.format(cal.time)
    }

    private fun nowIsoUtc(): String {
        return java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", java.util.Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }.format(java.util.Date())
    }

    // ── Build Python list from JSONArray (for passing to Chaquopy) ────────────
    private fun buildPyListFromRows(py: Python, arr: org.json.JSONArray): PyObject {
        val pyList = py.builtins.callAttr("list")
        for (i in 0 until arr.length()) {
            val obj = arr.getJSONObject(i)
            val d   = py.builtins.callAttr("dict")
            obj.keys().forEach { k -> d.callAttr("__setitem__", k, obj.get(k).toString()) }
            pyList.callAttr("append", d)
        }
        return pyList
    }

    // ── MLS8: Model File Cleanup ──────────────────────────────────────────────
    private fun cleanupOldModels() {
        try {
            val dir = applicationContext.filesDir
            val models = dir.listFiles { _, name -> name.startsWith("ml_model.json.v") } ?: return
            if (models.size <= 5) return

            // Sort by version number (descending)
            val sorted = models.sortedByDescending { it.name.substringAfterLast(".v").toIntOrNull() ?: 0 }
            
            // Delete anything beyond the first 5
            for (i in 5 until sorted.size) {
                if (sorted[i].delete()) {
                    Log.d(TAG, "MLS8: Deleted old model: ${sorted[i].name}")
                }
            }
            Log.i(TAG, "MLS8: Model cleanup complete. Retained ${minOf(sorted.size, 5)} versions.")
        } catch (e: Exception) {
            Log.w(TAG, "MLS8: Cleanup failed: ${e.message}")
        }
    }
}

data class MLModelStatus(
    val ok: Boolean = false,
    val version: String = "unknown",
    val nTrain: Int = 0,
    val thrTake: Double = 0.0,
    val thrWatch: Double = 0.0,
    val baseWr: Double = 0.0,
    val sampleP: Double = 0.0,
    val error: String = ""
)
