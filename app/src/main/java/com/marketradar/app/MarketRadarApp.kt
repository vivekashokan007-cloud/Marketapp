package com.marketradar.app

import android.app.Application
import android.app.ActivityManager
import android.content.ComponentCallbacks2
import android.content.Context
import android.os.Build
import android.os.Debug
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import com.marketradar.app.util.LogBuffer
import com.marketradar.app.util.LogTap
import com.marketradar.app.util.LogcatCaptureService
import kotlinx.coroutines.*
import java.util.concurrent.TimeUnit

class MarketRadarApp : Application() {
    companion object {
        val PROCESS_START_UUID: String = java.util.UUID.randomUUID().toString()

        /** The session date the background poll is writing to right now (IST). */
        fun currentSessionDate(): String =
            java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata")).toString()
    }

    private val applicationScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)

    override fun onCreate() {
        super.onCreate()
        com.tom_roush.pdfbox.android.PDFBoxResourceLoader.init(this)
        installStageTelemetry()
        CloudArchive.install(filesDir, noBackupFilesDir)
        BnfCloudAuth.install(this)
        RestoreWriteGate.install(this)
        OpenTradesStore.install(filesDir)   // lets the cloud-apply guard read the Rule B / manual close ledger
        CloudRecovery.start(this)
        // R7: arm (KEEP; never duplicates) the IST night-window storage migration. Covers first open
        // after install, boot and package replace (all start the process); ledger-only, no scan.
        runCatching { EvaluationNightScheduler.ensureScheduled(this, "process_start") }
        applicationScope.launch(Dispatchers.IO) {
            val day = java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata")).toString()
            runCatching {
                BnfReferenceCapture.daily(filesDir, day)
                BnfReferenceCapture.monthly(filesDir, day)
            }.onFailure { Log.w("BnfReferenceCapture", "REFERENCE_RETRY_AT_NEXT_POLL: ${it.javaClass.simpleName}") }
        }
        BnfSourceUploader.start(this)
        BnfCaptureMaintenance.install(this)
        try {
            LogBuffer.init(this)
            val prefs = getSharedPreferences("market_radar", MODE_PRIVATE)
            val now = System.currentTimeMillis()
            val lastProcessStart = prefs.getLong("last_process_start_ms", 0L)
            if (lastProcessStart > 0L) {
                val gapMs = now - lastProcessStart
                if (gapMs in 1 until 30_000L) {
                    Log.w("MarketRadarApp", "BL_A_PROCESS_RESTART_GAP_MS=$gapMs")
                    LogBuffer.add('W', "MarketRadarApp", "BL_A_PROCESS_RESTART_GAP_MS=$gapMs")
                }
            }
            prefs.edit().putLong("last_process_start_ms", now).commit()
            AuthAccess.setSessionEnabled(
                prefs.getBoolean(AuthAccess.PREF_SESSION_ENABLED, AuthAccess.DEFAULT_SESSION_ENABLED)
            )
            AuthAccess.setUserAccessToken(prefs.getString(AuthAccess.PREF_USER_ACCESS_TOKEN, "") ?: "")
            // B1.1: pending position ticks drain on every process start (this also
            // covers an app upgrade) and on connectivity recovery — independent of
            // open trades and of the market session. No quotes are fetched.
            if (CloudRecovery.canMonitor()) PositionTickUploadRunner.onProcessStart(this, PositionTickDrainTrigger.APP_START)
            val pid = android.os.Process.myPid()
            Log.i("MarketRadarApp", "onCreate starting pid=$pid startUuid=$PROCESS_START_UUID")
            LogBuffer.add('I', "MarketRadarApp", "APP_PROCESS_START: pid=$pid startUuid=$PROCESS_START_UUID heap=${heapLine()}")
            logHistoricalExitReasons()
            
            // Initialize Python
            if (!Python.isStarted()) {
                Python.start(AndroidPlatform(this))
            }
            Python.getInstance().getModule("cloud_archive_v1").callAttr("install", filesDir.absolutePath)
            // R7: retry any pending/attempted Daily review after an app (re)start
            if (CloudRecovery.canMonitor()) DailyReviewScheduler.request(this, "app_start")

            // b503: process-owned capture runtime. Reconcile local capture journals at process
            // start (a different run id proves the previous process ended); network drains
            // follow when the service starts.
            try {
                if (CloudRecovery.canMonitor()) {
                    CaptureRuntime.ensure(this)
                    applicationScope.launch(Dispatchers.IO) { CaptureRuntime.reconcile() }
                }
            } catch (t: Throwable) {
                LogBuffer.add('E', "MarketRadarApp", "CAPTURE_RUNTIME_INIT_FAIL: ${t.javaClass.simpleName}")
            }

            // Always install fatal crash capture regardless of log capture mode.
            LogTap.install(this)

            // ─── Log viewer probe ───
            val probeOk = try {
                val pid = android.os.Process.myPid()
                // No filters in probe — just check if we can read ANY process output
                val proc = Runtime.getRuntime().exec(arrayOf("logcat", "-d", "--pid=$pid", "-t", "5"))
                val out = proc.inputStream.bufferedReader().readText()
                proc.waitFor(2, TimeUnit.SECONDS)
                proc.destroy()
                out.isNotBlank()
            } catch (e: Exception) {
                LogBuffer.add('E', "LogProbe", "shell-out failed: ${e.message}")
                false
            }

            if (probeOk) {
                LogBuffer.captureMode = LogBuffer.CaptureMode.LOGCAT
                LogBuffer.add('I', "LogProbe",
                    "PROBE OK — capture mode = LOGCAT, " +
                    "API=${android.os.Build.VERSION.SDK_INT}, " +
                    "model=${android.os.Build.MODEL}")
                LogcatCaptureService.start(applicationScope)
            } else {
                LogBuffer.captureMode = LogBuffer.CaptureMode.LOGTAP
                LogBuffer.add('W', "LogProbe",
                    "PROBE FAILED — falling back to LOGTAP, " +
                    "API=${android.os.Build.VERSION.SDK_INT}, " +
                    "model=${android.os.Build.MODEL}")
                LogTap.installPythonStreams()
            }
            // Schedule day evaluation reminder at 4:30 PM IST (trading days)
            MarketMLService.scheduleDayEvaluationReminder(this)
            MarketOpenScheduler.scheduleNextMarketOpen(this)
            MarketOpenScheduler.maybeStartIngestionNow(this, "app_create")
            Log.i("MarketRadarApp", "onCreate complete")
        } catch (e: Exception) {
            Log.e("MarketRadarApp", "onCreate FAILED: ${e.message}", e)
            throw e
        }
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        LifecycleDiagnostics.lastTrimLevel = level
        LifecycleDiagnostics.lastTrimElapsedMs = android.os.SystemClock.elapsedRealtime()
        LogBuffer.add('W', "MarketRadarApp", "APP_TRIM_MEMORY: level=$level pid=${android.os.Process.myPid()} startUuid=$PROCESS_START_UUID heap=${heapLine()}")
        if (level >= ComponentCallbacks2.TRIM_MEMORY_BACKGROUND) {
            EvaluationLocalCache.releaseMemory(
                if (level >= ComponentCallbacks2.TRIM_MEMORY_COMPLETE) null else currentSessionDate()
            )
        }
    }

    /**
     * Stage telemetry bindings. The sampler thread exists only while an instrumented stage is
     * open, and the readings are plain `Runtime`/`Debug` values — no collection is requested and
     * none is implied.
     */
    private fun installStageTelemetry() {
        val sampler = java.util.concurrent.Executors.newSingleThreadScheduledExecutor { r ->
            Thread(r, "stage-memory-sampler").apply { isDaemon = true }
        }
        val task = java.util.concurrent.atomic.AtomicReference<java.util.concurrent.ScheduledFuture<*>?>()
        StageTelemetry.install(
            stats = object : StageTelemetry.Stats {
                override fun javaUsedBytes(): Long =
                    Runtime.getRuntime().let { it.totalMemory() - it.freeMemory() }
                override fun javaMaxBytes(): Long = Runtime.getRuntime().maxMemory()
                override fun nativeUsedBytes(): Long? =
                    runCatching { Debug.getNativeHeapAllocatedSize() }.getOrNull()?.takeIf { it > 0L }
                override fun gcCount(): Long? = null  // no verifiable counter on this runtime
                override fun elapsedMs(): Long = android.os.SystemClock.elapsedRealtime()
                override fun cpuTimeMs(): Long? =
                    runCatching { android.os.Process.getElapsedCpuTime() }.getOrNull()?.takeIf { it >= 0 }
                // TrafficStats returns UNSUPPORTED (-1) on devices that do not account per uid.
                override fun rxBytes(): Long? = runCatching {
                    android.net.TrafficStats.getUidRxBytes(android.os.Process.myUid())
                }.getOrNull()?.takeIf { it >= 0 }
                override fun txBytes(): Long? = runCatching {
                    android.net.TrafficStats.getUidTxBytes(android.os.Process.myUid())
                }.getOrNull()?.takeIf { it >= 0 }
            },
            sample = { active ->
                if (active) {
                    if (task.get() == null) task.set(sampler.scheduleWithFixedDelay(
                        { runCatching { StageTelemetry.observe() } },
                        StageTelemetry.SAMPLE_INTERVAL_MS, StageTelemetry.SAMPLE_INTERVAL_MS,
                        TimeUnit.MILLISECONDS))
                } else {
                    task.getAndSet(null)?.cancel(false)
                }
            },
            log = { level, message -> LogBuffer.add(level, "StageMemory", message) }
        )
    }

    private fun heapLine(): String {
        val rt = Runtime.getRuntime()
        val used = rt.totalMemory() - rt.freeMemory()
        return "javaUsed=$used javaMax=${rt.maxMemory()} nativeUsed=${Debug.getNativeHeapAllocatedSize()}"
    }

    private fun logHistoricalExitReasons() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return
        try {
            val am = getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
            // b512: names, IST time and new-since-last-start flags; bounded to 5 entries, no traces.
            val exits = am.getHistoricalProcessExitReasons(packageName, 0, 5).map { info ->
                LifecycleDiagnostics.Exit(info.reason, info.status, info.importance, info.pss, info.rss, info.timestamp, info.description)
            }
            val prefs = getSharedPreferences("lifecycle_diagnostics", Context.MODE_PRIVATE)
            val lastSeen = prefs.getLong("exit_info_last_seen_ms", 0L)
            LifecycleDiagnostics.formatExits(exits, lastSeen).forEach { LogBuffer.add('I', "MarketRadarApp", it) }
            prefs.edit().putLong("exit_info_last_seen_ms", LifecycleDiagnostics.newestTimestamp(exits, lastSeen)).apply()
        } catch (e: Exception) {
            LogBuffer.add('W', "MarketRadarApp", "APP_EXIT_REASON_READ_FAIL: ${e.message}")
        }
    }
}
