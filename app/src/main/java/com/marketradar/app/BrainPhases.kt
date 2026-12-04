package com.marketradar.app

import org.json.JSONObject

/**
 * b553 W2: bounded, monotonic phase timing for one poll.brain call. One log line (BRAIN_PHASES) per call with
 * a fixed field set: poll identity, input sizes, native preparation, wait for the Python worker, Python execution
 * (wall, thread CPU, GIL/CPU wait, memo hits, major analyze substeps), post-processing, the stages open when the
 * call started and ended, and the outcome. Never payload contents.
 *
 * PHONE-OBSERVED gap this closes (4 Dec, 13:50-14:20 IST): Python took 32-92 s instead of 18-21 s and nothing
 * said whether it ran slowly, waited for the GIL, or what else was running.
 */
class BrainPhases(private val mode: String, private val pollId: String,
                  private val mono: () -> Long = { System.nanoTime() / 1_000_000L }) {
    private val t0 = mono()
    @Volatile private var preparedAt = -1L
    @Volatile private var workerAt = -1L
    @Volatile private var pythonDoneAt = -1L
    @Volatile private var waitedAt = -1L
    @Volatile private var python: JSONObject? = null
    @Volatile private var state: PyTimeout.WaitState? = null
    @Volatile private var errorClass: String? = null
    private val inputs = LongArray(6)
    private var openAtStart: List<String> = emptyList()
    private var openAtEnd: List<String> = emptyList()

    fun prepared(polls: Int, closed: Int, baseline: Int, open: Int, strikeOi: Int, ctx: Int, openStages: List<String>) {
        preparedAt = mono()
        listOf(polls, closed, baseline, open, strikeOi, ctx).forEachIndexed { i, v -> inputs[i] = v.toLong() }
        openAtStart = openStages.take(MAX_STAGES)
    }
    fun workerStarted() { workerAt = mono() }
    fun python(timingJson: String?) {
        pythonDoneAt = mono()
        python = timingJson?.let { runCatching { JSONObject(it) }.getOrNull() }
    }
    fun waited(s: PyTimeout.WaitState, openStages: List<String>) { waitedAt = mono(); state = s; openAtEnd = openStages.take(MAX_STAGES) }
    fun error(e: Throwable) { errorClass = e.javaClass.simpleName.take(40) }

    /** The single bounded line, or null if the call never reached the Python boundary and did not fail. */
    fun finish(outcome: AnalysisAuthority.Outcome): String? {
        if (preparedAt < 0 && errorClass == null) return null
        val end = mono()
        fun span(a: Long, b: Long) = if (a >= 0 && b >= 0) (b - a).toString() else "na"
        val py = python
        val sb = StringBuilder("BRAIN_PHASES: v=1 poll=").append(pollId.take(48)).append(" mode=").append(mode.take(16))
            .append(" wait=").append(state?.name ?: "NOT_REACHED")
            .append(" outcome=").append(stageOutcome(outcome, state, errorClass))
            .append(" native_prep_ms=").append(span(t0, preparedAt))
            .append(" worker_start_ms=").append(span(preparedAt, workerAt))
            .append(" py_call_ms=").append(span(workerAt, pythonDoneAt))
            .append(" wait_total_ms=").append(span(preparedAt, waitedAt))
            .append(" post_ms=").append(span(waitedAt, end))
            .append(" total_ms=").append(end - t0)
            .append(" in_bytes=polls:").append(inputs[0]).append(",closed:").append(inputs[1]).append(",baseline:").append(inputs[2])
            .append(",open:").append(inputs[3]).append(",strike_oi:").append(inputs[4]).append(",ctx:").append(inputs[5])
        if (py != null) {
            sb.append(" py_wall_ms=").append(py.optDouble("wall_ms").toLong())
                .append(" py_cpu_ms=").append(py.optDouble("thread_cpu_ms").toLong())
                .append(" py_wait_ms=").append(py.optDouble("wait_ms").toLong())
            py.optJSONObject("gate_memo")?.let { sb.append(" memo=").append(it.optInt("hits")).append('/').append(it.optInt("misses")) }
            py.optJSONObject("phases_ms")?.let { ph ->
                sb.append(" substeps=")
                ph.keys().asSequence().take(MAX_SUBSTEPS).forEachIndexed { i, k ->
                    if (i > 0) sb.append(',')
                    sb.append(k.trimStart('_').take(24)).append(':').append(ph.optJSONObject(k)?.optDouble("ms")?.toLong() ?: -1)
                }
            }
            sb.append(" result_bytes=").append(py.optLong("result_bytes", -1))
        } else if (state == PyTimeout.WaitState.TIMED_OUT) {
            sb.append(" py=STILL_RUNNING_AFTER_DEADLINE")
        }
        sb.append(" concurrent_start=").append(openAtStart.joinToString("+").ifEmpty { "none" })
            .append(" concurrent_end=").append(openAtEnd.joinToString("+").ifEmpty { "none" })
        errorClass?.let { sb.append(" error=").append(it) }
        return if (sb.length > MAX_LINE) sb.substring(0, MAX_LINE) else sb.toString()
    }

    companion object {
        const val MAX_STAGES = 6
        const val MAX_SUBSTEPS = 6
        const val MAX_LINE = 900

        /**
         * Stage outcome for poll_brain, using existing outcome types: OK only for a published analysis; a deadline
         * miss is TIMEOUT, a refusal while an abandoned call still runs is BUSY, an exception is ERROR, and every other
         * authority decision keeps its own name (SUPERSEDED_INPUT, STALE_MARKET, ...).
         */
        fun stageOutcome(o: AnalysisAuthority.Outcome, wait: PyTimeout.WaitState?, error: String? = null): String = when {
            o == AnalysisAuthority.Outcome.PUBLISHED -> "OK"
            o == AnalysisAuthority.Outcome.TIMED_OUT && wait == PyTimeout.WaitState.IN_FLIGHT_SKIPPED -> "BUSY"
            o == AnalysisAuthority.Outcome.TIMED_OUT -> "TIMEOUT"
            o == AnalysisAuthority.Outcome.FAILED && (error != null || wait == PyTimeout.WaitState.COMPLETED || wait == null) -> "ERROR"
            else -> o.name
        }
    }
}
