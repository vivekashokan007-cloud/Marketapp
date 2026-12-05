package com.marketradar.app

import com.marketradar.app.util.LogBuffer
import java.util.concurrent.Callable
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutionException
import java.util.concurrent.Future
import java.util.concurrent.FutureTask
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import java.util.concurrent.atomic.AtomicInteger

/**
 * H1 fix (2.6.59): an effective timeout for blocking Chaquopy `callAttr` calls.
 *
 * `withTimeoutOrNull { py.callAttr(...) }` never fires, because the block never
 * suspends. This helper runs the block on a dedicated daemon thread and waits
 * with `Future.get(timeout)`.
 *
 * - Fast path: the block's value is returned as is. An exception thrown by the
 *   block is rethrown unwrapped, not as an ExecutionException.
 * - Timeout: returns null so the caller's EXISTING timeout/fallback branch runs.
 *   The Python call is NOT interrupted (Chaquopy/CPython frames can't be
 *   interrupted safely), so it keeps running in the background.
 * - No pile-up: while a timed-out call for [key] is still running, later calls
 *   for the same key don't start a second Python call. They return null at once
 *   (the same timeout path) and log PY_TIMEOUT_INFLIGHT_SKIP.
 * - Different keys never block each other: the executor is unbounded, and the
 *   pile-up guard allows at most one stuck call per key.
 * - The caller's wait ignores interrupts, as the old undispatched
 *   withTimeoutOrNull did. Any interrupt is restored before returning.
 */
object PyTimeout {
    private const val TAG = "PyTimeout"

    enum class WaitState { COMPLETED, TIMED_OUT, IN_FLIGHT_SKIPPED }
    data class WaitResult<T>(val value: T?, val state: WaitState)

    /**
     * b553 R1: one record per timed-out call. Several same-key calls that started before either timed out each
     * get their own record, so tracking a later timeout can never orphan an earlier call's hold.
     */
    private class InFlight(val key: String, val future: Future<*>, val startedMs: Long, val timeoutMs: Long) {
        @Volatile var release: (() -> Unit)? = null
        private val released = java.util.concurrent.atomic.AtomicBoolean(false)
        fun releaseOnce() { if (released.compareAndSet(false, true)) runCatching { release?.invoke() } }
    }

    /** Guarded by [registry]. key -> every timed-out call of that key that has not been retired yet. */
    private val registry = Object()
    private val timedOutInFlight = HashMap<String, MutableList<InFlight>>()

    /** Test seam: runs in done() before (true) and after (false) its retire attempt. */
    @Volatile internal var doneHook: (key: String, beforeRetire: Boolean) -> Unit = { _, _ -> }

    private fun register(entry: InFlight) = synchronized(registry) {
        timedOutInFlight.getOrPut(entry.key) { mutableListOf() }.add(entry)
    }

    private fun entriesFor(key: String): List<InFlight> = synchronized(registry) { timedOutInFlight[key]?.toList() ?: emptyList() }

    /**
     * b553 R1: the ONLY way a record leaves the registry. The caller that wins the removal releases the record's
     * hold, so the hold is released exactly once whichever path notices completion first: done(), the post-timeout
     * gap check, or a later caller that sees the future already complete while done() has not run yet (FutureTask
     * publishes completion before it calls done()).
     */
    private fun retire(entry: InFlight, by: String): Boolean {
        val removed = synchronized(registry) {
            val list = timedOutInFlight[entry.key]
            val r = list?.remove(entry) == true
            if (list != null && list.isEmpty()) timedOutInFlight.remove(entry.key)
            r
        }
        if (removed) {
            // Gemini B10: publish the completion record BEFORE releasing the hold, so anyone who observes the
            // release (maintenance resuming, a test waiting on it) also observes the record; releasing first let
            // the log append race an observer's read (CI 47497688148 ConcurrentModificationException).
            log(
                "PY_TIMEOUT_LATE_COMPLETE: key=${entry.key} timed-out call finished after " +
                    "${System.currentTimeMillis() - entry.startedMs}ms; result discarded (retired_by=$by)"
            )
            entry.releaseOnce()
        }
        return removed
    }

    internal fun residualForTest(): Int = synchronized(registry) { timedOutInFlight.values.sumOf { it.size } }

    private val threadSeq = AtomicInteger(0)

    private val executor = ThreadPoolExecutor(
        0, Int.MAX_VALUE, 60L, TimeUnit.SECONDS, SynchronousQueue()
    ) { r ->
        Thread(r, "py-timeout-${threadSeq.incrementAndGet()}").apply { isDaemon = true }
    }

    /** Test seam: replaced in unit tests, where android.util.Log is unavailable. */
    @Volatile
    internal var logger: (String) -> Unit = { msg -> LogBuffer.add('W', TAG, msg) }

    /** True while a timed-out call for [key] is still running in the background. */
    fun isTimedOutCallInFlight(key: String): Boolean {
        return entriesFor(key).any { !it.future.isDone }
    }

    /**
     * [T] is non-null on purpose: a null return means "timed out / skipped" and
     * nothing else. A block that can legitimately yield null (for example a raw
     * PyObject? from a Python None) must not use this API unwrapped. Every current
     * call site returns `callAttr(...).toString()`, which is never null.
     * No lock is taken on the fast path, so same-key calls that haven't timed
     * out run concurrently, exactly as they did on their caller threads before.
     */
    fun <T : Any> callWithTimeout(key: String, timeoutMs: Long, block: () -> T): T? =
        callWithOutcome(key, timeoutMs, block = block).value

    /** Same wait semantics, with distinct evidence for timeout versus an in-flight skip. */
    /**
     * b553 W2: [holdWhileLate] is acquired when the wait times out and released exactly once when the abandoned
     * Python call really finishes (or at once if it finished in the gap). The poll uses it to keep
     * MaintenancePriority raised for the true lifetime of the Python work, not only for the 90 s wait.
     */
    fun <T : Any> callWithOutcome(key: String, timeoutMs: Long,
                                  holdWhileLate: ((isLive: () -> Boolean) -> (() -> Unit))? = null,
                                  block: () -> T): WaitResult<T> {
        // Retire every completed record (releasing its hold if done() has not yet), then skip if any is still live.
        val prior = entriesFor(key)
        prior.filter { it.future.isDone }.forEach { retire(it, "next_call") }
        prior.firstOrNull { !it.future.isDone }?.let { live ->
            log(
                "PY_TIMEOUT_INFLIGHT_SKIP: key=$key a previous call that timed out " +
                    "(limit ${live.timeoutMs}ms) is still running " +
                    "(age=${System.currentTimeMillis() - live.startedMs}ms); not starting a second " +
                    "Python call, taking the timeout path"
            )
            return WaitResult(null, WaitState.IN_FLIGHT_SKIPPED)
        }

        val startedMs = System.currentTimeMillis()
        val task = object : FutureTask<T>(Callable { block() }) {
            override fun done() {
                runCatching { doneHook(key, true) }
                entriesFor(key).firstOrNull { it.future === this }?.let { retire(it, "done") }
                runCatching { doneHook(key, false) }
            }
        }
        executor.execute(task)
        return try {
            WaitResult(getUninterruptibly(task, timeoutMs), WaitState.COMPLETED)
        } catch (e: TimeoutException) {
            val entry = InFlight(key, task, startedMs, timeoutMs)
            // The hold's liveness probe is the real Python lifetime, so MaintenancePriority can honour it past
            // its ordinary stale limit and still drop it the moment the call has finished.
            entry.release = holdWhileLate?.let { acquire -> runCatching { acquire { !task.isDone } }.getOrNull() }
            register(entry)
            // Finished in the gap after the timeout: done() may have missed the record, so retire it here.
            if (task.isDone) retire(entry, "gap")
            log(
                "PY_TIMEOUT: key=$key exceeded ${timeoutMs}ms; the Python call keeps running " +
                    "in the background (not interrupted); taking the timeout path"
            )
            WaitResult(null, WaitState.TIMED_OUT)
        } catch (e: ExecutionException) {
            throw e.cause ?: e
        }
    }

    private fun <T> getUninterruptibly(future: Future<T>, timeoutMs: Long): T {
        var interrupted = false
        try {
            val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs)
            while (true) {
                try {
                    return future.get(deadline - System.nanoTime(), TimeUnit.NANOSECONDS)
                } catch (_: InterruptedException) {
                    interrupted = true
                }
            }
        } finally {
            if (interrupted) Thread.currentThread().interrupt()
        }
    }

    private fun log(msg: String) {
        try {
            logger(msg)
        } catch (_: Throwable) {
            // Logging must never change the call's outcome.
        }
    }
}
