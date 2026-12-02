package com.marketradar.app

import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

/**
 * Post-b549 correction (Codex "b549 post-update bridge stall findings", 2 Dec 2026; version not yet bumped): the UI status of the M0 research collector
 * as an immutable precomputed snapshot.
 *
 * Why. `NativeBridge.getResearchCollectorStatus()` ran `ResearchCollector.reconcile()` and then `status()`, both under the
 * collector's shared lock, on the JavaScript bridge thread: durable recovery, an envelope scan, a walk of every session
 * manifest, protection and capacity summaries. The PWA calls it from boot and from every `renderAll()`, so reading one label
 * could wait behind the collector's long mutation lock and do disk parsing before JavaScript continued. The b549 phone log
 * shows JS probes unanswered for ~4 s after resume with the watchdog repeatedly sampling that method.
 *
 * Contract.
 *  - [read] (the bridge getter) takes NO collector lock, reads NO file, hashes and parses nothing: it returns the last
 *    snapshot's precomputed JSON text with a small `snapshot` object appended, or an honest placeholder.
 *  - States, always stated in `snapshot.state`: FRESH (computed within [FRESH_MS] and no collector change since),
 *    STALE (older, or the collector changed since it was computed: the last known data, labelled stale),
 *    INITIALIZING (no snapshot yet: no counts, no `enabled`), ERROR (no snapshot and the last refresh failed). A snapshot
 *    older than [MAX_USABLE_MS] is withheld entirely (`label` STALE, no counts): healthy numbers are never invented or
 *    left on screen indefinitely.
 *  - The data is produced by [refreshNow] on ONE background thread, single-flight, at most once per [MIN_REFRESH_GAP_MS]
 *    however often the PWA renders. It calls the unchanged read-only `ResearchCollector.status()`. It never reconciles: the
 *    existing reconcile points (service start, the interval-controlled `maybeReconcile` after polls) are untouched, so there is no second
 *    reconciliation writer. Collector/protection mutators bump [changeGen]; a snapshot computed before a bump reports STALE.
 *  - Lock wait and scan time are measured separately (`lock_wait_ms`, `scan_ms`, `compute_ms` in `snapshot`, and in the
 *    bounded `RESEARCH_STATUS_REFRESH` log line); slow bridge reads are logged as `RESEARCH_STATUS_READ_SLOW`.
 * Collection, polling and Paper behaviour are not touched.
 */
object ResearchStatusCache {
    const val VERSION = "research_status_snapshot_v1"
    /** A snapshot this young, with no collector change since, is FRESH. */
    const val FRESH_MS = 30_000L
    /** Beyond this the snapshot's counts are withheld (the refresh path is failing or blocked). */
    const val MAX_USABLE_MS = 15L * 60_000L
    /** Refresh starts are at least this far apart, whatever the render frequency. */
    const val MIN_REFRESH_GAP_MS = 10_000L
    private const val SLOW_READ_MS = 20L
    private const val SLOW_REFRESH_MS = 250L

    /** Bumped (in a finally, inside the lock) by every collector/protection mutator; a snapshot older than it is STALE. */
    val changeGen = AtomicLong(0)

    private class Snapshot(val base: String, val computedMs: Long, val gen: Long, val totalMs: Long, val lockWaitMs: Long, val scanMs: Long)

    @Volatile private var snap: Snapshot? = null
    @Volatile private var lastError: String? = null
    @Volatile private var lastStartMs = Long.MIN_VALUE / 2
    private val running = AtomicBoolean(false)
    private val computeMutex = Any()

    // test seams
    @Volatile internal var wall: () -> Long = { System.currentTimeMillis() }
    @Volatile internal var nano: () -> Long = { System.nanoTime() }
    @Volatile internal var compute: (File, Long) -> JSONObject = { d, n -> ResearchCollector.status(d, n) }
    private val executor by lazy {
        Executors.newSingleThreadExecutor { r -> Thread(r, "MR-ResearchStatus").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } }
    }
    @Volatile internal var runner: (Runnable) -> Unit = { executor.execute(it) }

    // bounded counters (diagnostics / tests)
    val refreshes = AtomicLong(0); val reads = AtomicLong(0); val failures = AtomicLong(0)
    @Volatile var maxReadMs = 0L; private set
    @Volatile var maxLockWaitMs = 0L; private set
    @Volatile var maxScanMs = 0L; private set
    private val slowReadLines = AtomicLong(0)

    private fun log(level: Char, msg: String) { try { LogBuffer.add(level, "ResearchStatus", msg) } catch (_: Throwable) {} }

    /**
     * The bridge getter. Never blocks on the collector lock or the disk; schedules a background refresh when the snapshot is
     * missing, stale or older than the usable bound.
     */
    fun read(dir: File, nowMs: Long = wall()): String {
        val t0 = nano()
        val s = snap
        var refresh = false
        val out: String = if (s == null) {
            refresh = true
            placeholder(if (lastError != null) "ERROR" else "INITIALIZING", null, nowMs)
        } else {
            val age = nowMs - s.computedMs
            if (age < 0 || age > MAX_USABLE_MS) {            // clock moved back or the refresh path has failed for too long
                refresh = true
                placeholder("STALE", s, nowMs)
            } else {
                val dirty = s.gen != changeGen.get()
                val state = if (!dirty && age <= FRESH_MS) "FRESH" else "STALE"
                refresh = state != "FRESH"
                attach(s, state, age, dirty)
            }
        }
        if (refresh) requestRefresh(dir, nowMs)
        val ms = (nano() - t0) / 1_000_000
        reads.incrementAndGet()
        if (ms > maxReadMs) maxReadMs = ms
        if (ms >= SLOW_READ_MS && slowReadLines.incrementAndGet() <= 10) log('W', "RESEARCH_STATUS_READ_SLOW: ms=$ms state=${stateOf(out)}")
        return out
    }

    /** Prewarm / invalidate hook for app and service start: never blocks, rate-limited, single-flight. */
    fun requestRefresh(dir: File, nowMs: Long = wall()): Boolean {
        if (nowMs >= lastStartMs && nowMs - lastStartMs < MIN_REFRESH_GAP_MS) return false
        if (!running.compareAndSet(false, true)) return false
        lastStartMs = nowMs
        try {
            runner(Runnable { try { refreshNow(dir) } finally { running.set(false) } })
        } catch (t: Throwable) {
            running.set(false); lastError = t.javaClass.simpleName; failures.incrementAndGet()
        }
        return true
    }

    /**
     * Compute the snapshot synchronously. Used by the background worker and, for a user-initiated toggle only, by the bridge
     * (which must read back the real state). Serialised against other refreshes by [computeMutex], never by the collector lock.
     * Lock wait and in-lock scan are timed separately.
     */
    fun refreshNow(dir: File): Boolean = synchronized(computeMutex) {
        val genBefore = changeGen.get()
        val nowMs = wall()
        val t0 = nano()
        try {
            var lockWait = 0L; var scan = 0L
            val w0 = nano()
            val st = synchronized(ResearchCollector.lock) {
                lockWait = nano() - w0
                val s0 = nano()
                val r = compute(dir, nowMs)
                scan = nano() - s0
                r
            }
            val total = nano() - t0
            val base = st.put("reconcile", JSONObject.NULL).toString()
            val totalMs = total / 1_000_000; val lockMs = lockWait / 1_000_000; val scanMs = scan / 1_000_000
            snap = Snapshot(base, nowMs, genBefore, totalMs, lockMs, scanMs)
            lastError = null
            val n = refreshes.incrementAndGet()
            if (lockMs > maxLockWaitMs) maxLockWaitMs = lockMs
            if (scanMs > maxScanMs) maxScanMs = scanMs
            if (n == 1L || totalMs >= SLOW_REFRESH_MS || n % 20L == 0L)
                log('I', "RESEARCH_STATUS_REFRESH: n=$n lockWaitMs=$lockMs scanMs=$scanMs totalMs=$totalMs bytes=${base.length} gen=$genBefore")
            true
        } catch (t: Throwable) {
            lastError = t.javaClass.simpleName
            failures.incrementAndGet()
            log('W', "RESEARCH_STATUS_REFRESH_FAILED: error=${t.javaClass.simpleName} totalMs=${(nano() - t0) / 1_000_000}")
            false
        }
    }

    private fun meta(state: String, s: Snapshot?, nowMs: Long, dirty: Boolean): JSONObject = JSONObject()
        .put("schema", VERSION).put("state", state)
        .put("computed_ms", s?.computedMs ?: JSONObject.NULL)
        .put("age_ms", if (s != null) nowMs - s.computedMs else JSONObject.NULL)
        .put("dirty", dirty)
        .put("compute_ms", s?.totalMs ?: JSONObject.NULL).put("lock_wait_ms", s?.lockWaitMs ?: JSONObject.NULL)
        .put("scan_ms", s?.scanMs ?: JSONObject.NULL)
        .put("error", lastError ?: JSONObject.NULL)

    /** The cached status text with the snapshot meta appended: string splice, no re-parse of the status. */
    private fun attach(s: Snapshot, state: String, age: Long, dirty: Boolean): String =
        s.base.dropLast(1) + ",\"snapshot\":" + meta(state, s, s.computedMs + age, dirty).toString() + "}"

    /** No usable data: a label the PWA already renders as "status unknown", no counts, no `enabled`. */
    private fun placeholder(label: String, last: Snapshot?, nowMs: Long): String {
        val text = when (label) {
            "INITIALIZING" -> "Full-day research — status initializing (no snapshot yet)"
            "ERROR" -> "Full-day research — status unavailable (refresh failed)"
            else -> "Full-day research — status stale (snapshot too old to show counts)"
        }
        return JSONObject().put("schema", ResearchCollector.SCHEMA + ":status").put("label", label).put("label_text", text)
            .put("snapshot", meta(label, last, nowMs, false)).toString()
    }

    private fun stateOf(json: String): String = Regex("\"state\":\"(\\w+)\"").find(json)?.groupValues?.get(1) ?: "?"

    internal fun resetForTest() {
        snap = null; lastError = null; lastStartMs = Long.MIN_VALUE / 2; running.set(false)
        wall = { System.currentTimeMillis() }; nano = { System.nanoTime() }
        compute = { d, n -> ResearchCollector.status(d, n) }
        runner = { executor.execute(it) }
        refreshes.set(0); reads.set(0); failures.set(0); slowReadLines.set(0)
        maxReadMs = 0; maxLockWaitMs = 0; maxScanMs = 0
    }
}

/**
 * A collector/protection mutation: same monitor as `synchronized`, plus a change-generation bump AFTER the body (in a finally,
 * still inside the lock), so a status snapshot computed before this mutation reports STALE and is refreshed.
 */
internal inline fun <T> mutating(monitor: Any, block: () -> T): T = synchronized(monitor) {
    try { block() } finally { ResearchStatusCache.changeGen.incrementAndGet() }
}
