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
 *   - BRIDGE_REPEATED_SAMPLES / _ENDED: a JavaScript-bridge thread was SAMPLED inside the same NativeBridge method on
 *     consecutive samples spanning >= bridgeMinMs. That is evidence of repeated occupancy of that method, NOT proof of
 *     one continuous call (calls are not instrumented at their boundaries): a fast method called in a loop looks the same.
 * Rate-limited per instance ([maxLines]) so a long stall cannot flood the 12,000-entry log.
 *
 * Measurement cost (Codex: log bounds do not bound CPU): every sampling cycle is timed with [addCost] and reported in
 * [summaryLine] as `wd=<cycles>c/<bridgeSamples>s/<ms>ms`, so the monitor's own cost can be read next to the app's.
 */
class StallTracker(private val blockedThresholdMs: Long = 600L, private val bridgeMinMs: Long = 1_500L,
                   private val maxLines: Int = 30) {
    private var emitted = 0
    private var blockedSince: Long? = null
    private var bridgeMethod: String? = null
    private var bridgeSince = 0L
    private var bridgeSamples = 0
    private var bridgeReported = false
    var suppressed = 0; private set
    var mainBlockedEpisodes = 0; private set
    var mainBlockedMaxMs = 0L; private set
    var bridgeRepeats = 0; private set
    var cycles = 0L; private set
    var bridgeSamplesTaken = 0L; private set
    var costNanos = 0L; private set

    private fun emit(line: String): String? { if (emitted >= maxLines) { suppressed++; return null }; emitted++; return line }

    /** One watchdog cycle's own cost (nanoseconds), so the cost of observing is reported next to what it observes. */
    @Synchronized fun addCost(nanos: Long, bridgeSampled: Boolean) { cycles++; if (bridgeSampled) bridgeSamplesTaken++; costNanos += nanos }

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

    /** [method]: the NativeBridge method a bridge thread is currently inside at this sample, or null if idle. */
    fun onBridgeSample(nowMs: Long, method: String?): String? {
        if (method != bridgeMethod) {
            val prev = bridgeMethod
            val ms = nowMs - bridgeSince
            val line = if (prev != null && bridgeReported) emit("BRIDGE_REPEATED_SAMPLES_ENDED: method=$prev samples=$bridgeSamples approxSpanMs=$ms") else null
            bridgeMethod = method; bridgeSince = nowMs; bridgeSamples = if (method != null) 1 else 0; bridgeReported = false
            return line
        }
        if (method == null) return null
        bridgeSamples++
        if (!bridgeReported && bridgeSamples >= 2 && nowMs - bridgeSince >= bridgeMinMs) {
            bridgeReported = true; bridgeRepeats++
            return emit("BRIDGE_REPEATED_SAMPLES: method=$method samples=$bridgeSamples spanMs>=${nowMs - bridgeSince} (repeated occupancy; not proof of one blocked call)")
        }
        return null
    }

    @Synchronized fun summaryLine(): String =
        "stall=main${mainBlockedEpisodes}x/max${mainBlockedMaxMs}ms bridgeRepeat=$bridgeRepeats wd=${cycles}c/${bridgeSamplesTaken}s/${costNanos / 1_000_000}ms"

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
 * Watchdog thread for one Activity instance. Runs only while [active] says the screen is visible. Pacing is windowed:
 * inside the boot/resume window ([bridgeWindow], 30 s) it checks the main queue every [windowIntervalMs] and samples the
 * bridge threads every second cycle; outside it, only the main queue every [steadyIntervalMs]. The main-thread check posts
 * one runnable at a time and looks whether it has run. [stop] interrupts and joins nothing: the thread ends at its next wake.
 */
class UiStallWatchdog(
    private val tracker: StallTracker, private val log: (String) -> Unit, private val active: () -> Boolean,
    private val bridgeWindow: () -> Boolean, private val windowIntervalMs: Long = 500L, private val steadyIntervalMs: Long = 2_000L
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
            val inWindow = bridgeWindow()
            try { Thread.sleep(if (inWindow) windowIntervalMs else steadyIntervalMs) } catch (_: InterruptedException) { return }
            if (!running) return
            if (!active()) { pendingSince.set(0L); continue }
            val t0 = System.nanoTime()
            val now = android.os.SystemClock.elapsedRealtime()
            val pend = pendingSince.get()
            if (pend == 0L) { pendingSince.set(now); main.post { pendingSince.set(0L) } }
            tracker.onMainSample(now, pend.takeIf { it != 0L }) {
                Looper.getMainLooper().thread.stackTrace.map { StallTracker.fullFrameName(it) }
            }?.let(log)
            // getAllStackTraces is the costly call: only inside the boot/resume window, every other cycle.
            var sampled = false
            if (inWindow && (cycle++ and 1) == 0) { sampled = true; tracker.onBridgeSample(now, currentBridgeMethod())?.let(log) }
            tracker.addCost(System.nanoTime() - t0, sampled)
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
