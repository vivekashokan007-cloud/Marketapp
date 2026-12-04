package com.marketradar.app

/**
 * Polls and position checks outrank maintenance (checkpoint hashing/upload, integrity audit,
 * cold-history eviction, raw-capture cleanup).
 *
 * Priority work calls [enter]/[exit] (or [run]). Maintenance divides its work into bounded units
 * and calls [Unit.checkpoint] between them. A checkpoint that finds priority work running, or a
 * poll due within [YIELD_LEAD_MS], PARKS the unit: it releases the locks the caller names, keeps
 * the caller's heartbeat running (the recovery pass must keep renewing its cloud lease while it
 * waits, or `canMonitor()` lapses and the poll loop stops itself), waits for the priority work to
 * finish, re-acquires the locks and returns [Resume]. The caller must then re-validate anything a
 * writer may have changed while it was parked. A unit parked longer than [MAX_PARK_MS] is told to
 * [Abandon]; it must stop without committing partial work, and its durable cursor resumes later.
 *
 * New expensive maintenance may only START when [startAllowed]: nothing priority is running and
 * at least [START_ALLOWANCE_MS] remain before the next scheduled poll. Cheap correctness work (the
 * lease claim) is never gated by this object.
 *
 * Measurements are kept so the effect can be shown rather than asserted: the longest stretch of
 * maintenance between two checkpoints, the longest time priority work ran before maintenance
 * noticed it, and how often and how long units parked.
 */
object MaintenancePriority {
    const val VERSION = "maintenance_priority_v1_yield_park_resume"
    const val START_ALLOWANCE_MS = 150_000L
    const val YIELD_LEAD_MS = 15_000L
    const val MAX_PARK_MS = 5 * 60_000L
    /** A scheduled poll time this far in the past is stale (service stopped, market closed). */
    const val STALE_POLL_MS = 90_000L
    /**
     * A priority section older than this is treated as stuck, not running: no poll or position check
     * legitimately takes ten minutes, and a hung network call must not park maintenance for ever.
     * The section is still counted when it eventually exits.
     */
    const val STALE_PRIORITY_MS = 10 * 60_000L
    private const val WAIT_STEP_MS = 1_000L

    private val lock = Object()
    private var active = 0
    private val enteredAt = HashMap<Long, Long>()
    /** b553 R1: tokens whose priority lasts while their probe says the work is still really running. */
    private val liveProbes = HashMap<Long, () -> Boolean>()
    private var nextTokenId = 0L
    @Volatile private var nextPollWallMs: Long = Long.MIN_VALUE

    internal var wallClock: () -> Long = { System.currentTimeMillis() }
    internal var monoClock: () -> Long = { System.nanoTime() / 1_000_000L }
    /** Test seam: replaces the blocking wait so a park can be driven deterministically. */
    internal var waiter: (Long) -> kotlin.Unit = { ms -> synchronized(lock) { (lock as Object).wait(ms) } }

    @Volatile private var longestSliceMs = 0L
    @Volatile private var maxYieldLatencyMs = 0L
    @Volatile private var parks = 0L
    @Volatile private var parkedMsTotal = 0L
    @Volatile private var abandons = 0L
    @Volatile private var deniedStarts = 0L

    fun enter(tag: String): Long = synchronized(lock) {
        active++
        val id = ++nextTokenId
        enteredAt[id] = monoClock()
        id
    }

    /**
     * b553 R1: a hold for work whose real lifetime is known, such as an abandoned Python call that is still
     * computing. It keeps priority past [STALE_PRIORITY_MS] for as long as [isLive] returns true. Once [isLive]
     * returns false (or throws) the token falls back to the ordinary age rule, so a release that never arrives
     * cannot park maintenance for ever. The probe runs under this object's lock and must be cheap and non-blocking.
     */
    fun enterWhileLive(tag: String, isLive: () -> Boolean): Long = synchronized(lock) {
        val id = enter(tag)
        liveProbes[id] = isLive
        id
    }

    fun exit(token: Long) {
        synchronized(lock) {
            liveProbes.remove(token)
            if (enteredAt.remove(token) != null) active = (active - 1).coerceAtLeast(0)
            lock.notifyAll()
        }
    }

    inline fun <T> run(tag: String, block: () -> T): T {
        val token = enter(tag)
        try { return block() } finally { exit(token) }
    }

    /** The wall time of the next scheduled poll, or null when none is scheduled. */
    fun setNextPoll(wallMs: Long?) {
        synchronized(lock) {
            nextPollWallMs = wallMs ?: Long.MIN_VALUE
            lock.notifyAll()
        }
    }

    fun busy(): Boolean = synchronized(lock) {
        if (active == 0) return@synchronized false
        val now = monoClock()
        enteredAt.entries.any { holdsPriority(it.key, it.value, now) }
    }

    /** Caller holds [lock]. Young tokens hold priority; an old token only while its live probe says so. */
    private fun holdsPriority(id: Long, at: Long, now: Long): Boolean =
        now - at < STALE_PRIORITY_MS || liveProbes[id]?.let { probe -> runCatching { probe() }.getOrDefault(false) } == true

    /** Milliseconds until the next poll, or [Long.MAX_VALUE] when none is scheduled or it is stale. */
    fun msUntilNextPoll(): Long {
        val next = nextPollWallMs
        if (next == Long.MIN_VALUE) return Long.MAX_VALUE
        val until = next - wallClock()
        return if (until < -STALE_POLL_MS) Long.MAX_VALUE else until
    }

    fun shouldYield(): Boolean = busy() || msUntilNextPoll() < YIELD_LEAD_MS

    fun startAllowed(): Boolean {
        val ok = !busy() && msUntilNextPoll() >= START_ALLOWANCE_MS
        if (!ok) deniedStarts++
        return ok
    }

    sealed class Outcome
    object Continue : Outcome()
    data class Resume(val parkedMs: Long) : Outcome()
    data class Abandon(val parkedMs: Long) : Outcome()

    /** One bounded maintenance unit. Not thread-safe; one per worker. */
    class Unit(val name: String) {
        private var sliceStart = monoClock()
        var slices = 0; private set
        var parkedMs = 0L; private set

        /**
         * Call between bounded pieces of work. [release]/[reacquire] bracket the park and must
         * release EVERY lock a poll or reader could need. [heartbeat] runs about once a second
         * while parked (lease renewal); an exception from it ends the park and propagates.
         */
        fun checkpoint(release: () -> kotlin.Unit = {}, reacquire: () -> kotlin.Unit = {},
                       heartbeat: () -> kotlin.Unit = {}): Outcome {
            val now = monoClock()
            recordSlice(now - sliceStart)
            slices++
            if (!shouldYield()) { sliceStart = monoClock(); return Continue }
            synchronized(lock) {
                enteredAt.entries.filter { holdsPriority(it.key, it.value, now) }.minOfOrNull { it.value }
                    ?.let { maxYieldLatencyMs = maxOf(maxYieldLatencyMs, now - it) }
            }
            val parkStart = monoClock()
            parks++
            release()
            var abandoned = false
            try {
                while (shouldYield()) {
                    if (monoClock() - parkStart >= MAX_PARK_MS) { abandoned = true; break }
                    heartbeat()
                    waiter(WAIT_STEP_MS)
                }
            } finally {
                reacquire()
            }
            val parked = monoClock() - parkStart
            parkedMs += parked
            parkedMsTotal += parked
            sliceStart = monoClock()
            return if (abandoned) { abandons++; Abandon(parked) } else Resume(parked)
        }

        /** Closes the final slice so it is measured too. */
        fun finish() { recordSlice(monoClock() - sliceStart); sliceStart = monoClock() }
    }

    private fun recordSlice(ms: Long) { if (ms > longestSliceMs) longestSliceMs = ms }

    data class Stats(val longestSliceMs: Long, val maxYieldLatencyMs: Long, val parks: Long,
                     val parkedMsTotal: Long, val abandons: Long, val deniedStarts: Long, val active: Int)

    fun stats(): Stats = synchronized(lock) {
        Stats(longestSliceMs, maxYieldLatencyMs, parks, parkedMsTotal, abandons, deniedStarts, active)
    }

    fun diagnostic(): String = stats().let {
        "version=$VERSION longestSliceMs=${it.longestSliceMs} maxYieldLatencyMs=${it.maxYieldLatencyMs} " +
            "parks=${it.parks} parkedMs=${it.parkedMsTotal} abandons=${it.abandons} deniedStarts=${it.deniedStarts}"
    }

    internal fun resetForTest() {
        synchronized(lock) {
            active = 0; enteredAt.clear(); liveProbes.clear(); nextTokenId = 0L; nextPollWallMs = Long.MIN_VALUE
            longestSliceMs = 0L; maxYieldLatencyMs = 0L; parks = 0L; parkedMsTotal = 0L
            abandons = 0L; deniedStarts = 0L
        }
        wallClock = { System.currentTimeMillis() }
        monoClock = { System.nanoTime() / 1_000_000L }
        waiter = { ms -> synchronized(lock) { (lock as Object).wait(ms) } }
    }
}
