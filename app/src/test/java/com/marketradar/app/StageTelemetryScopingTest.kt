package com.marketradar.app

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

/**
 * R1-A regressions. Each of these FAILS on b7a065f, where `peakSampled`, `samplesTaken` and the
 * missing-stat set were process-global and only reset when every stage went idle.
 */
class StageTelemetryScopingTest {
    @Before fun setUp() = StageTelemetry.resetForTest()
    @After fun tearDown() = StageTelemetry.resetForTest()

    private class Stats(
        var used: Long = 10L,
        var native: Long? = 7L,
        var cpu: Long? = 0L,
        var rx: Long? = 0L,
        var tx: Long? = 0L,
        var clock: Long = 0L,
        var failUsed: Boolean = false,
        var failElapsed: Boolean = false,
        var failMax: Boolean = false
    ) : StageTelemetry.Stats {
        override fun javaUsedBytes(): Long =
            if (failUsed) throw IllegalStateException("no heap reading") else used
        override fun javaMaxBytes(): Long =
            if (failMax) throw IllegalStateException("no max") else 256L
        override fun nativeUsedBytes() = native
        override fun gcCount(): Long? = null
        override fun elapsedMs(): Long =
            if (failElapsed) throw IllegalStateException("no clock") else clock
        override fun cpuTimeMs() = cpu
        override fun rxBytes() = rx
        override fun txBytes() = tx
    }

    private fun rows(): List<JSONObject> {
        val a = StageTelemetry.snapshot()
        return (0 until a.length()).map { a.getJSONObject(it) }
    }
    private fun row(stage: String) = rows().first { it.getString("stage") == stage }
    private fun absent(r: JSONObject): Set<String> =
        r.optJSONArray("stats_absent")?.let { a -> (0 until a.length()).map { a.getString(it) }.toSet() }
            ?: emptySet()

    // ---------------------------------------------------------------- the staggered timeline

    @Test fun aLaterStageDoesNotInheritAnEarlierStagesPeakWhileTheFirstStaysOpen() {
        val stats = Stats(used = 100)
        StageTelemetry.install(stats)
        val a = StageTelemetry.begin(StageTelemetry.CHECKPOINT_HASH, "A")
        stats.used = 220; StageTelemetry.observe()          // 220 MiB spike, inside A only
        stats.used = 80
        val b = StageTelemetry.begin(StageTelemetry.POLL_BRAIN, "B")   // B starts after the spike
        stats.used = 90; StageTelemetry.observe()
        stats.used = 80
        StageTelemetry.end(b)
        StageTelemetry.end(a)

        // B's interval never saw 220: its peak is its own highest reading.
        assertEquals(90L, row(StageTelemetry.POLL_BRAIN).getLong("java_peak_observed"))
        // A spans the whole thing and keeps the real peak.
        assertEquals(220L, row(StageTelemetry.CHECKPOINT_HASH).getLong("java_peak_observed"))
        // And B counts only the ticks that happened while B was open.
        assertEquals(1, row(StageTelemetry.POLL_BRAIN).getInt("samples"))
        assertEquals(2, row(StageTelemetry.CHECKPOINT_HASH).getInt("samples"))
    }

    @Test fun aStageEndingWhileAnotherContinuesLeavesTheOtherMeasuring() {
        val stats = Stats(used = 50)
        StageTelemetry.install(stats)
        val long = StageTelemetry.begin(StageTelemetry.CHECKPOINT_UPLOAD, "long")
        val short = StageTelemetry.begin(StageTelemetry.SUMMARY_READ, "short")
        stats.used = 70; StageTelemetry.observe()
        StageTelemetry.end(short)
        stats.used = 300; StageTelemetry.observe()          // after `short` has gone
        StageTelemetry.end(long)
        assertEquals(70L, row(StageTelemetry.SUMMARY_READ).getLong("java_peak_observed"))
        assertEquals(300L, row(StageTelemetry.CHECKPOINT_UPLOAD).getLong("java_peak_observed"))
        assertEquals(1, row(StageTelemetry.SUMMARY_READ).getInt("samples"))
        assertEquals(2, row(StageTelemetry.CHECKPOINT_UPLOAD).getInt("samples"))
    }

    @Test fun aBoundaryReadingOfAnOverlappingStageCountsAsAnObservation() {
        val stats = Stats(used = 10)
        StageTelemetry.install(stats)
        val outer = StageTelemetry.begin(StageTelemetry.POLL, "outer")
        stats.used = 500                                     // only ever seen at a boundary
        val inner = StageTelemetry.begin(StageTelemetry.POLL_FETCH, "inner")
        stats.used = 20
        StageTelemetry.end(inner)
        StageTelemetry.end(outer)
        // The outer stage was open across the 500 boundary, so it must not report 10.
        assertEquals(500L, row(StageTelemetry.POLL).getLong("java_peak_observed"))
        // No sampler ran, so the basis says so for both.
        assertEquals("STAGE_BOUNDARIES_ONLY", row(StageTelemetry.POLL).getString("peak_basis"))
        assertEquals(0, row(StageTelemetry.POLL).getInt("samples"))
    }

    @Test fun nestedTokensOfTheSameStageNameStayIndependent() {
        val stats = Stats(used = 10)
        StageTelemetry.install(stats)
        val first = StageTelemetry.begin(StageTelemetry.HISTORY_READ, "outer")
        stats.used = 400; StageTelemetry.observe()
        stats.used = 15
        val second = StageTelemetry.begin(StageTelemetry.HISTORY_READ, "inner")
        stats.used = 16; StageTelemetry.observe()
        StageTelemetry.end(second); StageTelemetry.end(first)
        val inner = rows().first { it.getString("task") == "inner" }
        val outer = rows().first { it.getString("task") == "outer" }
        assertEquals(16L, inner.getLong("java_peak_observed"))
        assertEquals(400L, outer.getLong("java_peak_observed"))
    }

    // ---------------------------------------------------------------- per-record absent set

    @Test fun anEarlierMissingCounterIsNotReportedMissingOnALaterRecordThatHasIt() {
        val stats = Stats(native = null, cpu = null)
        StageTelemetry.install(stats)
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.POLL_FETCH, "unsupported"))
        assertTrue(absent(row(StageTelemetry.POLL_FETCH)).containsAll(listOf("native_used", "cpu_ms")))

        stats.native = 11; stats.cpu = 4                      // the counters come back
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.POLL_PERSIST, "recovered"))
        val recovered = row(StageTelemetry.POLL_PERSIST)
        assertEquals(11L, recovered.getLong("native_used"))
        assertEquals(0L, recovered.getLong("cpu_ms"))
        assertFalse("a recovered counter must not stay listed absent",
            absent(recovered).contains("native_used"))
        assertFalse(absent(recovered).contains("cpu_ms"))
        assertEquals(setOf("gc_count"), absent(recovered))
    }

    // ---------------------------------------------------------------- guarded Stats access

    @Test fun aThrowingHeapReadingIsAbsentAndNeverReplacesTheResult() {
        val stats = Stats(failUsed = true)
        StageTelemetry.install(stats)
        val value = StageTelemetry.stage(StageTelemetry.POLL_BRAIN, "t") { 7 }
        assertEquals(7, value)
        val r = row(StageTelemetry.POLL_BRAIN)
        assertTrue(absent(r).containsAll(listOf("java_used_start", "java_used_end", "java_peak_observed")))
        assertEquals(0, StageTelemetry.active())
    }

    @Test fun aThrowingClockOrMaxIsAbsentAndTheBlocksExceptionStillPropagates() {
        StageTelemetry.install(Stats(failElapsed = true, failMax = true))
        val thrown = runCatching {
            StageTelemetry.stage(StageTelemetry.POLL_PERSIST, "t") {
                throw IllegalArgumentException("the work's own failure")
            }
        }.exceptionOrNull()
        assertTrue(thrown is IllegalArgumentException)
        assertEquals("the work's own failure", thrown!!.message)
        val r = row(StageTelemetry.POLL_PERSIST)
        assertEquals("FAILED_IllegalArgumentException", r.getString("outcome"))
        assertTrue(absent(r).containsAll(listOf("duration_ms", "java_max")))
    }

    @Test fun aFailedHeapReadingDuringASamplerTickIsNotCountedAsASample() {
        val stats = Stats(used = 10)
        StageTelemetry.install(stats)
        val t = StageTelemetry.begin(StageTelemetry.WEBSOCKET_FLUSH, "t")
        stats.failUsed = true
        StageTelemetry.observe(); StageTelemetry.observe()
        stats.failUsed = false
        StageTelemetry.end(t)
        assertEquals(0, row(StageTelemetry.WEBSOCKET_FLUSH).getInt("samples"))
        assertEquals("STAGE_BOUNDARIES_ONLY", row(StageTelemetry.WEBSOCKET_FLUSH).getString("peak_basis"))
    }

    @Test fun theMaxOpenBoundStillHoldsAndRecordsEachAbandonedStagesOwnPeak() {
        val stats = Stats(used = 10)
        StageTelemetry.install(stats)
        StageTelemetry.begin(StageTelemetry.POLL_FETCH, "leaked-0")
        stats.used = 999; StageTelemetry.observe()
        repeat(StageTelemetry.MAX_OPEN_STAGES + 1) {
            StageTelemetry.begin(StageTelemetry.POLL_FETCH, "leaked-${it + 1}")
        }
        assertEquals(StageTelemetry.MAX_OPEN_STAGES, StageTelemetry.active())
        val abandoned = rows().filter { it.getString("outcome") == "ABANDONED_STAGE_LIMIT" }
        assertEquals(2, abandoned.size)
        assertEquals("leaked-0", abandoned.first().getString("task"))
        assertEquals(999L, abandoned.first().getLong("java_peak_observed"))
    }
}
