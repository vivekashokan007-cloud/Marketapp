package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * Bounded memory evidence for the stages that were suspected of driving the observed heap
 * pressure: checkpoint inventory/hash/upload, poll fetch/brain/persist, WebSocket flush and
 * native history/summary reads.
 *
 * Everything a record reports is scoped to THAT record's own interval (R1-A). A peak, a sample
 * count and the set of unavailable statistics belong to one token, so a stage that begins while a
 * long-running stage is still open cannot inherit observations from before it existed, and one
 * record's missing counter cannot be reported as missing on a later record that has it.
 *
 * What it records and what it does NOT claim:
 *
 *  - `java_used_start` / `java_used_end` are plain `Runtime` readings at the stage boundaries. They
 *    are NOT taken after a collection and are never labelled as such; this class never calls
 *    `System.gc()`.
 *  - `java_peak_observed` is the highest reading seen DURING this token's own interval: its two
 *    boundaries, any boundary of a stage that opened or closed inside it, and any sampler tick
 *    while it was open. With `peak_basis = SAMPLED_LOWER_BOUND` it is a LOWER BOUND; a spike
 *    shorter than the sampling interval is invisible to it.
 *  - `native_used`, `gc_count`, `cpu_ms`, `rx_bytes` and `tx_bytes` are best-effort. When the
 *    runtime does not expose one, or a counter went backwards, the field is reported as explicitly
 *    absent for THIS record in `stats_absent` rather than guessed.
 *  - `overlap_peak` is how many stages (including this one) were active at the same time, so a
 *    reading cannot be attributed to one stage when several were running. Process CPU time and
 *    per-uid traffic include that overlapping work; they are not isolated to one stage.
 *
 * Reference counting is per token: `end` clears the active bit only for its own token, and a token
 * can only be ended once, so a completed task cannot clear another's bit — including when a stage
 * unwinds through an exception or a cancellation.
 *
 * No failure of a [Stats] getter, the sampler or the logger can change the measured work's result
 * or the exception it throws; every one of them is guarded here.
 *
 * Android-free so it is directly JVM-testable.
 */
object StageTelemetry {
    const val VERSION = "stage_memory_telemetry_v2_per_token_scoped"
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
    const val POLL = "poll"
    const val POLL_FETCH = "poll_fetch"
    const val POLL_BRAIN = "poll_brain"
    const val POLL_PERSIST = "poll_persist"
    const val WEBSOCKET_FLUSH = "websocket_flush"
    const val HISTORY_READ = "history_read"
    const val SUMMARY_READ = "summary_read"
    /** b553 W2: the teacher-research Python rebuild, so a brain call can name it as concurrent work. */
    const val TEACHER_RESEARCH = "teacher_research"
    const val COLD_SLICE = "cold_slice"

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
         * whole-day figure cannot be attributed to a stage. It covers every thread, so a stage
         * with `overlap_peak > 1` does not own its delta alone.
         */
        fun cpuTimeMs(): Long? = null

        /**
         * Bytes this app's uid has received / sent since boot, or null when the platform does not
         * report them. These are BYTES. The Android battery screen reports PACKETS, and the two
         * cannot be converted into one another without the packet-size distribution. They include
         * overlapping work for the same reason as [cpuTimeMs].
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
        internal val startMs: Long?,
        internal val javaUsedStart: Long?,
        internal val overlapAtStart: Int,
        internal val cpuMsStart: Long?,
        internal val rxBytesStart: Long?,
        internal val txBytesStart: Long?
    ) {
        @Volatile internal var closed = false
        @Volatile internal var overlapPeak = overlapAtStart
        /** Highest reading seen inside THIS token's interval. */
        internal var peakObserved: Long? = javaUsedStart
        /** Sampler ticks that happened while THIS token was open. */
        internal var samples = 0

        internal fun observe(used: Long) {
            val current = peakObserved
            if (current == null || used > current) peakObserved = used
        }
    }

    private val open = LinkedHashSet<Token>()
    private val records = ArrayDeque<JSONObject>()

    /** A Stats getter must never propagate; an unavailable reading is absent, not a crash. */
    private fun <T> safe(block: () -> T): T? = runCatching { block() }.getOrNull()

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
        open.clear(); records.clear()
    }

    @Synchronized fun begin(stage: String, task: String): Token {
        val started = open.isEmpty()
        val javaUsed = safe { stats.javaUsedBytes() }
        // A boundary reading is a real observation of the interval every OPEN stage is in, so it
        // updates their peaks — but it is not a sampler tick and does not count as one.
        javaUsed?.let { used -> open.forEach { it.observe(used) } }
        val token = Token(stage, task, safe { stats.elapsedMs() }, javaUsed, open.size + 1,
            safe { stats.cpuTimeMs() }, safe { stats.rxBytes() }, safe { stats.txBytes() })
        open.add(token)
        while (open.size > MAX_OPEN_STAGES) {
            val oldest = open.first()
            open.remove(oldest)
            oldest.closed = true
            store(JSONObject().put("stage", oldest.stage).put("task", oldest.task)
                .put("outcome", "ABANDONED_STAGE_LIMIT").put("overlap_peak", oldest.overlapPeak)
                .put("samples", oldest.samples)
                .also { r -> oldest.javaUsedStart?.let { r.put("java_used_start", it) } }
                .also { r -> oldest.peakObserved?.let { r.put("java_peak_observed", it) } })
        }
        for (other in open) if (open.size > other.overlapPeak) other.overlapPeak = open.size
        if (started) runCatching { sampler?.invoke(true) }
        return token
    }

    /** Idempotent: a second call for the same token records nothing and clears nothing. */
    @Synchronized fun end(token: Token, outcome: String = "OK") {
        if (token.closed) return
        token.closed = true
        open.remove(token)
        val absent = linkedSetOf<String>()
        val javaUsedEnd = safe { stats.javaUsedBytes() }
        javaUsedEnd?.let { used ->
            token.observe(used)
            open.forEach { it.observe(used) }   // a real observation for every still-open stage
        }
        val endMs = safe { stats.elapsedMs() }

        val row = JSONObject()
            .put("stage", token.stage).put("task", token.task).put("outcome", outcome)
            .put("overlap_peak", token.overlapPeak)
            .put("samples", token.samples)
        if (token.startMs != null && endMs != null) row.put("duration_ms", endMs - token.startMs)
        else absent.add("duration_ms")
        token.javaUsedStart?.let { row.put("java_used_start", it) } ?: absent.add("java_used_start")
        javaUsedEnd?.let { row.put("java_used_end", it) } ?: absent.add("java_used_end")
        safe { stats.javaMaxBytes() }?.let { row.put("java_max", it) } ?: absent.add("java_max")
        token.peakObserved?.let { row.put("java_peak_observed", it) } ?: absent.add("java_peak_observed")
        row.put("peak_basis",
            if (token.samples > 0) "SAMPLED_LOWER_BOUND" else "STAGE_BOUNDARIES_ONLY")
        safe { stats.nativeUsedBytes() }?.let { row.put("native_used", it) } ?: absent.add("native_used")
        safe { stats.gcCount() }?.let { row.put("gc_count", it) } ?: absent.add("gc_count")
        // Deltas, not totals. A counter that went backwards (boot, reset, unsupported) is
        // reported absent rather than published as a negative or a bogus figure.
        delta(token.cpuMsStart, safe { stats.cpuTimeMs() })?.let { row.put("cpu_ms", it) }
            ?: absent.add("cpu_ms")
        delta(token.rxBytesStart, safe { stats.rxBytes() })?.let { row.put("rx_bytes", it) }
            ?: absent.add("rx_bytes")
        delta(token.txBytesStart, safe { stats.txBytes() })?.let { row.put("tx_bytes", it) }
            ?: absent.add("tx_bytes")
        if (absent.isNotEmpty()) row.put("stats_absent", JSONArray(absent.toList()))
        store(row)

        // Telemetry must never be able to break the work it measures, so a failing logger or
        // sampler is swallowed here rather than propagated out of the measured block.
        runCatching { logger?.invoke(if (outcome == "OK") 'I' else 'W',
            "STAGE_MEMORY: stage=${token.stage} task=${token.task} outcome=$outcome " +
                "ms=${row.opt("duration_ms") ?: "absent"} " +
                "javaUsedStart=${row.opt("java_used_start") ?: "absent"} " +
                "javaUsedEnd=${row.opt("java_used_end") ?: "absent"} " +
                "javaMax=${row.opt("java_max") ?: "absent"} " +
                "peakObserved=${row.opt("java_peak_observed") ?: "absent"} " +
                "basis=${row.getString("peak_basis")} " +
                "cpuMs=${row.opt("cpu_ms") ?: "absent"} rxBytes=${row.opt("rx_bytes") ?: "absent"} " +
                "txBytes=${row.opt("tx_bytes") ?: "absent"} " +
                "overlapPeak=${token.overlapPeak} samples=${token.samples}" +
                (row.optJSONArray("stats_absent")?.let { " absent=$it" } ?: "")) }
        if (open.isEmpty()) runCatching { sampler?.invoke(false) }
    }

    private fun store(row: JSONObject) {
        records.addLast(row)
        while (records.size > MAX_RECORDS) records.removeFirst()
    }

    private fun delta(start: Long?, end: Long?): Long? {
        if (start == null || end == null) return null
        val d = end - start
        return if (d < 0) null else d
    }

    /** One sampler tick. Safe to call when nothing is active; it then does nothing. */
    @Synchronized fun observe() {
        if (open.isEmpty()) return
        val used = safe { stats.javaUsedBytes() } ?: return   // a failed read is not a sample
        for (token in open) { token.samples++; token.observe(used) }
    }

    @Synchronized fun active(): Int = open.size

    @Synchronized fun snapshot(): JSONArray = JSONArray().also { out ->
        records.forEach { out.put(it) }
    }

    /** b553 W2: names of the stages open right now (bounded, de-duplicated), for "what else was running". */
    @Synchronized fun openStageNames(limit: Int = 8): List<String> =
        open.asSequence().map { it.stage }.distinct().take(limit).toList()

    /**
     * b553 W2: like [stage], but the recorded outcome comes from the block's RESULT. A block that reports
     * failure by return value (timeout, busy, error) must not be recorded as OK because it did not throw.
     */
    inline fun <T> stageWithOutcome(name: String, task: String, outcomeOf: (T) -> String, block: () -> T): T {
        val token = begin(name, task)
        try {
            val value = block()
            end(token, runCatching { outcomeOf(value) }.getOrDefault("UNCLASSIFIED"))
            return value
        } catch (t: Throwable) {
            end(token, if (t is java.util.concurrent.CancellationException) "CANCELLED"
                       else "FAILED_${t.javaClass.simpleName}")
            throw t
        }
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
