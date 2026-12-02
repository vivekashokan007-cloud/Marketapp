package com.marketradar.app

import android.os.Handler
import android.os.Looper
import java.util.concurrent.atomic.AtomicLong

/**
 * b549: where is the app blocked? The b548 log showed multi-second boot gaps and a page-finished callback 4-8 s
 * after every local file was served, but nothing about the main thread or the bridge thread, so wall time could not
 * be attributed (Codex: "wall time can include blocking or suspension; it is not equivalent to CPU time").
 *
 * [StallTracker] is pure: it turns watchdog samples into at most a few bounded log lines.
 *   - MAIN_THREAD_BLOCKED / MAIN_THREAD_UNBLOCKED: the main looper did not run a posted runnable for >= threshold;
 *     the line names the top frame and up to four com.marketradar frames of the main thread's stack (class.method
 *     only: no arguments, no values).
 *   - BRIDGE_CALL_LONG: a JavaScript-bridge thread stayed inside the same NativeBridge method for >= bridgeMinMs.
 * Rate-limited per instance ([maxLines]) so a long stall cannot flood the 12,000-entry log.
 */
class StallTracker(private val blockedThresholdMs: Long = 500L, private val bridgeMinMs: Long = 700L,
                   private val maxLines: Int = 30) {
    private var emitted = 0
    private var blockedSince: Long? = null
    private var bridgeMethod: String? = null
    private var bridgeSince = 0L
    private var bridgeReported = false
    var suppressed = 0; private set
    var mainBlockedEpisodes = 0; private set
    var mainBlockedMaxMs = 0L; private set
    var bridgeLongCalls = 0; private set

    private fun emit(line: String): String? { if (emitted >= maxLines) { suppressed++; return null }; emitted++; return line }

    /**
     * [pendingSinceMs]: when the watchdog posted the runnable that has not run yet, or null if the last one ran.
     * Returns a line to log, or null. [stack] is evaluated only when an episode starts.
     */
    fun onMainSample(nowMs: Long, pendingSinceMs: Long?, stack: () -> List<String>): String? {
        val since = blockedSince
        if (pendingSinceMs == null) {
            if (since == null) return null
            blockedSince = null
            val ms = nowMs - since
            if (ms > mainBlockedMaxMs) mainBlockedMaxMs = ms
            return emit("MAIN_THREAD_UNBLOCKED: blockedMs>=$ms")
        }
        if (since == null && nowMs - pendingSinceMs >= blockedThresholdMs) {
            blockedSince = pendingSinceMs; mainBlockedEpisodes++
            return emit("MAIN_THREAD_BLOCKED: ms>=${nowMs - pendingSinceMs} where=${summarize(stack())}")
        }
        return null
    }

    /** [method]: the NativeBridge method a bridge thread is currently inside, or null if idle. */
    fun onBridgeSample(nowMs: Long, method: String?): String? {
        if (method != bridgeMethod) {
            val prev = bridgeMethod
            val ms = nowMs - bridgeSince
            val line = if (prev != null && bridgeReported) emit("BRIDGE_CALL_DONE: method=$prev approxMs=$ms") else null
            bridgeMethod = method; bridgeSince = nowMs; bridgeReported = false
            return line
        }
        if (method != null && !bridgeReported && nowMs - bridgeSince >= bridgeMinMs) {
            bridgeReported = true; bridgeLongCalls++
            return emit("BRIDGE_CALL_LONG: method=$method approxMs>=${nowMs - bridgeSince}")
        }
        return null
    }

    fun summaryLine(): String = "stall=main${mainBlockedEpisodes}x/max${mainBlockedMaxMs}ms bridgeLong=$bridgeLongCalls"

    companion object {
        /** Top frame plus up to four com.marketradar frames, class.method only, no line numbers or arguments. */
        fun summarize(frames: List<String>): String {
            if (frames.isEmpty()) return "unavailable"
            val app = frames.filter { it.startsWith("com.marketradar") }.distinct().take(4)
            return (listOf(frames.first()) + app).distinct().joinToString(" <- ")
        }
        fun frameName(e: StackTraceElement) = "${e.className.substringAfterLast('.')}.${e.methodName}"
        fun fullFrameName(e: StackTraceElement) = if (e.className.startsWith("com.marketradar")) "com.marketradar.${e.className.substringAfterLast('.')}.${e.methodName}" else frameName(e)
    }
}

/**
 * Watchdog thread for one Activity instance. Runs only while [active] says the screen is visible or a boot window is
 * open; polls every [intervalMs]. The main-thread check posts one runnable at a time and looks whether it has run.
 */
class UiStallWatchdog(
    private val tracker: StallTracker, private val log: (String) -> Unit, private val active: () -> Boolean,
    private val bridgeWindow: () -> Boolean, private val intervalMs: Long = 250L
) {
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var running = false
    private val pendingSince = AtomicLong(0L)
    private var thread: Thread? = null

    @Synchronized fun start() {
        if (running) return
        running = true
        thread = Thread({ loop() }, "MR-UiStallWatchdog").apply { isDaemon = true; start() }
    }

    @Synchronized fun stop() { running = false; thread?.interrupt(); thread = null }

    private fun loop() {
        var cycle = 0
        while (running) {
            try { Thread.sleep(intervalMs) } catch (_: InterruptedException) { return }
            if (!running) return
            if (!active()) { pendingSince.set(0L); continue }
            val now = android.os.SystemClock.elapsedRealtime()
            val pend = pendingSince.get()
            if (pend == 0L) { pendingSince.set(now); main.post { pendingSince.set(0L) } }
            tracker.onMainSample(now, pend.takeIf { it != 0L }) {
                Looper.getMainLooper().thread.stackTrace.map { StallTracker.fullFrameName(it) }
            }?.let(log)
            // getAllStackTraces is the costly call: sample the bridge threads every other cycle, and only in a boot/resume window.
            if (bridgeWindow() && (cycle++ and 1) == 0) tracker.onBridgeSample(now, currentBridgeMethod())?.let(log)
        }
    }

    /** The NativeBridge method a JavaBridge thread is inside right now, or null. */
    private fun currentBridgeMethod(): String? = try {
        Thread.getAllStackTraces().entries.asSequence()
            .filter { it.key.name.contains("JavaBridge", ignoreCase = true) }
            .mapNotNull { (_, st) -> st.firstOrNull { it.className.endsWith(".NativeBridge") }?.methodName }
            .firstOrNull()
    } catch (_: Exception) { null }
}
