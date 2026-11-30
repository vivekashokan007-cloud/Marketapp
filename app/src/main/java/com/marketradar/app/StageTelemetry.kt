package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * Bounded memory evidence for the stages that were suspected of driving the observed heap
 * pressure: checkpoint inventory/hash/upload, poll fetch/brain/persist, WebSocket flush and
 * native history/summary reads.
 *
 * What it records and what it does NOT claim:
 *
 *  - `java_used_*` are plain `Runtime` readings at the stage boundaries. They are NOT taken after
 *    a collection and are never labelled as such; this class never calls `System.gc()`.
 *  - `java_peak_sampled` is the highest reading an opt-in ~500 ms sampler saw while at least one
 *    stage was active. It is a LOWER BOUND: a spike shorter than the interval is invisible to it.
 *  - `native_used` and GC counters are best-effort. When the runtime does not expose them, or
 *    exposes them in an unverifiable unit, the field is reported as explicitly absent rather than
 *    guessed, and `stats_absent` names what was unavailable.
 *  - `overlap_peak` is how many stages (including this one) were active at the same time, so a
 *    reading cannot be attributed to one stage when several were running.
 *
 * Reference counting is per token: `end` clears the active bit only when the LAST open stage
 * finishes, and a token can only be ended once, so a completed task cannot clear another's bit —
 * including when a stage unwinds through an exception or a cancellation.
 *
 * Android-free so it is directly JVM-testable; [Runtime] access goes through [Stats].
 */
object StageTelemetry {
    const val VERSION = "stage_memory_telemetry_v1_bounded_sampled_lower_bound"
    const val MAX_RECORDS = 64
    const val SAMPLE_INTERVAL_MS = 500L

    /**
     * A caller that opens a stage and never ends it would otherwise keep the open set — and the
     * sampler — alive for the life of the process. `runPass` always ends its stage in a `finally`,
     * but nothing in this class can rely on every future caller doing so, so the oldest open stage
     * is abandoned once this many are outstanding. The abandonment is recorded, not hidden.
     */
    const val MAX_OPEN_STAGES = 32

    /** Stage names. Kept as constants so a log grep cannot drift from the call sites. */
    const val CHECKPOINT_INVENTORY = "checkpoint_inventory"
    const val CHECKPOINT_HASH = "checkpoint_hash"
    const val CHECKPOINT_UPLOAD = "checkpoint_upload"
    const val POLL_FETCH = "poll_fetch"
    const val POLL_BRAIN = "poll_brain"
    const val POLL_PERSIST = "poll_persist"
    const val WEBSOCKET_FLUSH = "websocket_flush"
    const val HISTORY_READ = "history_read"
    const val SUMMARY_READ = "summary_read"

    /** Everything platform-specific, so tests can present supported and unsupported runtimes. */
    interface Stats {
        fun javaUsedBytes(): Long
        fun javaMaxBytes(): Long
        /** null when this runtime does not report a usable native heap figure. */
        fun nativeUsedBytes(): Long?
        /** null when GC counters are unavailable or their unit cannot be verified. */
        fun gcCount(): Long?
        fun elapsedMs(): Long

        /**
         * Process CPU time in milliseconds, monotonic, or null when unavailable. Reported as a
         * per-stage DELTA, which is what a before/after comparison needs; the OS battery screen's
         * whole-day figure cannot be attributed to a stage.
         */
        fun cpuTimeMs(): Long? = null

        /**
         * Bytes this app's uid has received / sent since boot, or null when the platform does not
         * report them. These are BYTES. The Android battery screen reports PACKETS, and the two
         * cannot be converted into one another without the packet-size distribution.
         */
        fun rxBytes(): Long? = null
        fun txBytes(): Long? = null
    }

    private object DefaultStats : Stats {
        override fun javaUsedBytes(): Long =
            Runtime.getRuntime().let { it.totalMemory() - it.freeMemory() }
        override fun javaMaxBytes(): Long = Runtime.getRuntime().maxMemory()
        override fun nativeUsedBytes(): Long? = null
        override fun gcCount(): Long? = null
        override fun elapsedMs(): Long = System.currentTimeMillis()
    }

    @Volatile private var stats: Stats = DefaultStats
    @Volatile private var sampler: ((Boolean) -> Unit)? = null
    @Volatile private var logger: ((Char, String) -> Unit)? = null

    class Token internal constructor(
        internal val stage: String,
        internal val task: String,
        internal val startMs: Long,
        internal val javaUsedStart: Long,
        internal val overlapAtStart: Int,
        internal val cpuMsStart: Long? = null,
        internal val rxBytesStart: Long? = null,
        internal val txBytesStart: Long? = null
    ) {
        @Volatile internal var closed = false
        @Volatile internal var overlapPeak = overlapAtStart
    }

    private val open = LinkedHashSet<Token>()
    private val records = ArrayDeque<JSONObject>()
    private var peakSampled = 0L
    private var samplesTaken = 0
    private val absent = linkedSetOf<String>()

    /**
     * Install the platform bindings. [sample] is called with true when sampling should start
     * (first active stage) and false when it should stop (no active stage), so no sampler thread
     * runs while the app is idle.
     */
    @Synchronized fun install(stats: Stats, sample: ((Boolean) -> Unit)? = null,
                              log: ((Char, String) -> Unit)? = null) {
        this.stats = stats; this.sampler = sample; this.logger = log
    }

    @Synchronized internal fun resetForTest() {
        stats = DefaultStats; sampler = null; logger = null
        open.clear(); records.clear(); peakSampled = 0; samplesTaken = 0; absent.clear()
    }

    @Synchronized fun begin(stage: String, task: String): Token {
        val started = open.isEmpty()
        val token = Token(stage, task, stats.elapsedMs(), stats.javaUsedBytes(), open.size + 1,
            stats.cpuTimeMs(), stats.rxBytes(), stats.txBytes())
        open.add(token)
        while (open.size > MAX_OPEN_STAGES) {
            val oldest = open.first()
            open.remove(oldest)
            oldest.closed = true
            records.addLast(JSONObject().put("stage", oldest.stage).put("task", oldest.task)
                .put("outcome", "ABANDONED_STAGE_LIMIT").put("overlap_peak", oldest.overlapPeak)
                .put("java_used_start", oldest.javaUsedStart))
            while (records.size > MAX_RECORDS) records.removeFirst()
        }
        for (other in open) if (open.size > other.overlapPeak) other.overlapPeak = open.size
        if (started) { peakSampled = 0; samplesTaken = 0; runCatching { sampler?.invoke(true) } }
        return token
    }

    /** Idempotent: a second call for the same token records nothing and clears nothing. */
    @Synchronized fun end(token: Token, outcome: String = "OK") {
        if (token.closed) return
        token.closed = true
        open.remove(token)
        val javaUsedEnd = stats.javaUsedBytes()
        val row = JSONObject()
            .put("stage", token.stage).put("task", token.task).put("outcome", outcome)
            .put("duration_ms", stats.elapsedMs() - token.startMs)
            .put("java_used_start", token.javaUsedStart)
            .put("java_used_end", javaUsedEnd)
            .put("java_max", stats.javaMaxBytes())
            .put("overlap_peak", token.overlapPeak)
            .put("samples", samplesTaken)
        // A sampled peak below the boundary readings would be misleading; report the highest
        // value actually observed anywhere, and say how it was obtained.
        val peak = maxOf(peakSampled, token.javaUsedStart, javaUsedEnd)
        row.put("java_peak_observed", peak)
        row.put("peak_basis", if (samplesTaken > 0) "SAMPLED_LOWER_BOUND" else "STAGE_BOUNDARIES_ONLY")
        stats.nativeUsedBytes()?.let { row.put("native_used", it) } ?: absent.add("native_used")
        stats.gcCount()?.let { row.put("gc_count", it) } ?: absent.add("gc_count")
        // Deltas, not totals. A counter that went backwards (boot, reset, unsupported) is
        // reported absent rather than published as a negative or a bogus figure.
        delta(token.cpuMsStart, stats.cpuTimeMs())?.let { row.put("cpu_ms", it) } ?: absent.add("cpu_ms")
        delta(token.rxBytesStart, stats.rxBytes())?.let { row.put("rx_bytes", it) } ?: absent.add("rx_bytes")
        delta(token.txBytesStart, stats.txBytes())?.let { row.put("tx_bytes", it) } ?: absent.add("tx_bytes")
        if (absent.isNotEmpty()) row.put("stats_absent", JSONArray(absent.toList()))
        records.addLast(row)
        while (records.size > MAX_RECORDS) records.removeFirst()
        // Telemetry must never be able to break the work it measures, so a failing logger or
        // sampler is swallowed here rather than propagated out of the measured block.
        runCatching { logger?.invoke(if (outcome == "OK") 'I' else 'W',
            "STAGE_MEMORY: stage=${token.stage} task=${token.task} outcome=$outcome " +
                "ms=${row.getLong("duration_ms")} javaUsedStart=${token.javaUsedStart} " +
                "javaUsedEnd=$javaUsedEnd javaMax=${row.getLong("java_max")} " +
                "peakObserved=$peak basis=${row.getString("peak_basis")} " +
                "cpuMs=${row.opt("cpu_ms") ?: "absent"} rxBytes=${row.opt("rx_bytes") ?: "absent"} " +
                "txBytes=${row.opt("tx_bytes") ?: "absent"} " +
                "overlapPeak=${token.overlapPeak} samples=$samplesTaken" +
                (row.optJSONArray("stats_absent")?.let { " absent=$it" } ?: "")) }
        if (open.isEmpty()) runCatching { sampler?.invoke(false) }
    }

    private fun delta(start: Long?, end: Long?): Long? {
        if (start == null || end == null) return null
        val d = end - start
        return if (d < 0) null else d
    }

    /** One sampler tick. Safe to call when nothing is active; it then does nothing. */
    @Synchronized fun observe() {
        if (open.isEmpty()) return
        samplesTaken++
        val used = stats.javaUsedBytes()
        if (used > peakSampled) peakSampled = used
    }

    @Synchronized fun active(): Int = open.size

    @Synchronized fun snapshot(): JSONArray = JSONArray().also { out ->
        records.forEach { out.put(it) }
    }

    /** Run [block] as one stage; the stage always closes, including on an exception. */
    inline fun <T> stage(name: String, task: String, block: () -> T): T {
        val token = begin(name, task)
        try {
            val value = block()
            end(token, "OK")
            return value
        } catch (t: Throwable) {
            end(token, if (t is java.util.concurrent.CancellationException) "CANCELLED"
                       else "FAILED_${t.javaClass.simpleName}")
            throw t
        }
    }
}
