package com.marketradar.app

import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

/**
 * Task A: the telemetry must be bounded, must survive nesting, overlap, exceptions and
 * cancellation, must say when a runtime statistic is unavailable instead of inventing one, must
 * not keep a sampler running while idle, and must never describe a raw heap read as post-GC.
 */
class StageTelemetryTest {
    // StageTelemetry is a process singleton, and other suites in a whole-suite run open stages
    // through the checkpoint hook. Start and finish from a known-empty state.
    @Before fun setUp() = StageTelemetry.resetForTest()
    @After fun tearDown() = StageTelemetry.resetForTest()

    private class FakeStats(
        var used: Long = 10L,
        val max: Long = 256L,
        val native: Long? = 7L,
        val gc: Long? = 3L,
        var cpu: Long? = null,
        var rx: Long? = null,
        var tx: Long? = null
    ) : StageTelemetry.Stats {
        var clock = 0L
        override fun javaUsedBytes() = used
        override fun javaMaxBytes() = max
        override fun nativeUsedBytes() = native
        override fun gcCount() = gc
        override fun elapsedMs() = clock
        override fun cpuTimeMs() = cpu
        override fun rxBytes() = rx
        override fun txBytes() = tx
    }

    private fun rows(): List<JSONObject> {
        val a = StageTelemetry.snapshot()
        return (0 until a.length()).map { a.getJSONObject(it) }
    }

    @Test fun recordsBoundariesDurationAndRuntimeStats() {
        val stats = FakeStats(cpu = 0L, rx = 0L, tx = 0L)
        StageTelemetry.install(stats)
        val token = StageTelemetry.begin(StageTelemetry.POLL_BRAIN, "poll-1")
        stats.clock = 140; stats.used = 90
        StageTelemetry.end(token)
        val row = rows().single()
        assertEquals(StageTelemetry.POLL_BRAIN, row.getString("stage"))
        assertEquals("poll-1", row.getString("task"))
        assertEquals("OK", row.getString("outcome"))
        assertEquals(140L, row.getLong("duration_ms"))
        assertEquals(10L, row.getLong("java_used_start"))
        assertEquals(90L, row.getLong("java_used_end"))
        assertEquals(256L, row.getLong("java_max"))
        assertEquals(7L, row.getLong("native_used"))
        assertEquals(3L, row.getLong("gc_count"))
        assertFalse(row.has("stats_absent"))
    }

    @Test fun unsupportedRuntimeStatsAreReportedAbsentNotGuessed() {
        StageTelemetry.install(FakeStats(native = null, gc = null, cpu = 5L, rx = 5L, tx = 5L))
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.POLL_FETCH, "t"))
        val row = rows().single()
        assertFalse(row.has("native_used"))
        assertFalse(row.has("gc_count"))
        val absent = row.getJSONArray("stats_absent")
        assertEquals(setOf("native_used", "gc_count"),
            (0 until absent.length()).map { absent.getString(it) }.toSet())
        // The supported counters are still published alongside the absent ones.
        assertEquals(0L, row.getLong("cpu_ms"))
    }

    @Test fun aPeakWithoutASamplerIsLabelledAsBoundariesOnly() {
        StageTelemetry.install(FakeStats())
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.HISTORY_READ, "t"))
        val row = rows().single()
        assertEquals("STAGE_BOUNDARIES_ONLY", row.getString("peak_basis"))
        assertEquals(0, row.getInt("samples"))
        // The label never says anything about a collection having happened.
        assertFalse(row.toString().contains("post_gc", ignoreCase = true))
        assertFalse(row.toString().contains("postGc", ignoreCase = true))
    }

    @Test fun aSampledPeakIsReportedAsALowerBound() {
        val stats = FakeStats()
        StageTelemetry.install(stats)
        val token = StageTelemetry.begin(StageTelemetry.CHECKPOINT_HASH, "pass")
        stats.used = 200; StageTelemetry.observe()
        stats.used = 40
        StageTelemetry.end(token)
        val row = rows().single()
        assertEquals(200L, row.getLong("java_peak_observed"))
        assertEquals("SAMPLED_LOWER_BOUND", row.getString("peak_basis"))
        assertEquals(1, row.getInt("samples"))
    }

    @Test fun samplerStartsOnFirstStageAndStopsWhenNoneIsActive() {
        val starts = mutableListOf<Boolean>()
        StageTelemetry.install(FakeStats(), sample = { starts.add(it) })
        val a = StageTelemetry.begin(StageTelemetry.POLL_FETCH, "a")
        val b = StageTelemetry.begin(StageTelemetry.POLL_PERSIST, "b")
        assertEquals(listOf(true), starts)          // not restarted for the second stage
        StageTelemetry.end(a)
        assertEquals(listOf(true), starts)          // still one stage open
        StageTelemetry.end(b)
        assertEquals(listOf(true, false), starts)
        assertEquals(0, StageTelemetry.active())
        // Nothing to sample while idle.
        StageTelemetry.observe()
        assertEquals(0, StageTelemetry.active())
    }

    @Test fun overlappingStagesEachRecordThePeakConcurrency() {
        StageTelemetry.install(FakeStats())
        val a = StageTelemetry.begin(StageTelemetry.CHECKPOINT_UPLOAD, "a")
        val b = StageTelemetry.begin(StageTelemetry.WEBSOCKET_FLUSH, "b")
        val c = StageTelemetry.begin(StageTelemetry.SUMMARY_READ, "c")
        StageTelemetry.end(c); StageTelemetry.end(b); StageTelemetry.end(a)
        assertEquals(listOf(3, 3, 3), rows().map { it.getInt("overlap_peak") })
    }

    @Test fun oneCompletedStageDoesNotClearAnotherActiveBit() {
        val starts = mutableListOf<Boolean>()
        StageTelemetry.install(FakeStats(), sample = { starts.add(it) })
        val a = StageTelemetry.begin(StageTelemetry.POLL_FETCH, "a")
        val b = StageTelemetry.begin(StageTelemetry.POLL_BRAIN, "b")
        StageTelemetry.end(b)
        StageTelemetry.end(b)                       // duplicate end for an already-closed token
        assertEquals(1, StageTelemetry.active())
        assertFalse(starts.contains(false))
        assertEquals(1, rows().size)
        StageTelemetry.end(a)
        assertEquals(0, StageTelemetry.active())
        assertEquals(2, rows().size)
    }

    @Test fun anExceptionClosesTheStageAndRecordsTheFailure() {
        StageTelemetry.install(FakeStats())
        try {
            StageTelemetry.stage(StageTelemetry.POLL_PERSIST, "t") {
                throw IllegalStateException("boom")
            }
            fail("exception should propagate")
        } catch (_: IllegalStateException) { }
        assertEquals(0, StageTelemetry.active())
        assertEquals("FAILED_IllegalStateException", rows().single().getString("outcome"))
    }

    @Test fun cancellationIsRecordedAsCancelledNotAsAFailure() {
        StageTelemetry.install(FakeStats())
        try {
            StageTelemetry.stage(StageTelemetry.CHECKPOINT_INVENTORY, "t") {
                throw java.util.concurrent.CancellationException()
            }
            fail("cancellation should propagate")
        } catch (_: java.util.concurrent.CancellationException) { }
        assertEquals(0, StageTelemetry.active())
        assertEquals("CANCELLED", rows().single().getString("outcome"))
    }

    @Test fun retentionIsBoundedToTheNewestRecords() {
        StageTelemetry.install(FakeStats())
        repeat(StageTelemetry.MAX_RECORDS + 20) { i ->
            StageTelemetry.end(StageTelemetry.begin(StageTelemetry.POLL_FETCH, "task-$i"))
        }
        val recorded = rows()
        assertEquals(StageTelemetry.MAX_RECORDS, recorded.size)
        assertEquals("task-20", recorded.first().getString("task"))
        assertEquals("task-${StageTelemetry.MAX_RECORDS + 19}", recorded.last().getString("task"))
    }

    @Test fun anAbandonedStageIsBoundedAndRecordedRatherThanLeaked() {
        val starts = mutableListOf<Boolean>()
        StageTelemetry.install(FakeStats(), sample = { starts.add(it) })
        repeat(StageTelemetry.MAX_OPEN_STAGES + 3) {
            StageTelemetry.begin(StageTelemetry.POLL_FETCH, "never-ended-$it")
        }
        assertEquals(StageTelemetry.MAX_OPEN_STAGES, StageTelemetry.active())
        val abandoned = rows().filter { it.getString("outcome") == "ABANDONED_STAGE_LIMIT" }
        assertEquals(3, abandoned.size)
        assertEquals("never-ended-0", abandoned.first().getString("task"))
    }

    // ------------------------------------------------------------------ cpu and network

    @Test fun cpuTimeAndTrafficAreRecordedAsPerStageDeltasNotTotals() {
        val stats = FakeStats(cpu = 1_000L, rx = 50_000L, tx = 9_000L)
        StageTelemetry.install(stats)
        val token = StageTelemetry.begin(StageTelemetry.CHECKPOINT_UPLOAD, "pass-1")
        stats.cpu = 1_750L; stats.rx = 50_480L; stats.tx = 2_409_000L
        StageTelemetry.end(token)
        val row = rows().single()
        assertEquals(750L, row.getLong("cpu_ms"))
        assertEquals(480L, row.getLong("rx_bytes"))
        assertEquals(2_400_000L, row.getLong("tx_bytes"))
        assertFalse(row.has("stats_absent"))
    }

    @Test fun aPlatformWithoutPerUidTrafficOrCpuReportsThemAbsent() {
        StageTelemetry.install(FakeStats(cpu = null, rx = null, tx = null))
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.POLL_FETCH, "t"))
        val row = rows().single()
        for (key in listOf("cpu_ms", "rx_bytes", "tx_bytes")) assertFalse(key, row.has(key))
        val absent = row.getJSONArray("stats_absent")
        val names = (0 until absent.length()).map { absent.getString(it) }.toSet()
        assertTrue(names.containsAll(listOf("cpu_ms", "rx_bytes", "tx_bytes")))
    }

    @Test fun aCounterThatWentBackwardsIsAbsentRatherThanNegative() {
        // A reboot, a counter reset or an unsupported reading mid-stage must not publish a
        // negative delta that a comparison would then average in.
        val stats = FakeStats(cpu = 5_000L, rx = 1_000L, tx = 1_000L)
        StageTelemetry.install(stats)
        val token = StageTelemetry.begin(StageTelemetry.HISTORY_READ, "t")
        stats.cpu = 10L; stats.rx = 10L; stats.tx = null
        StageTelemetry.end(token)
        val row = rows().single()
        for (key in listOf("cpu_ms", "rx_bytes", "tx_bytes")) assertFalse(key, row.has(key))
    }

    @Test fun aZeroLengthStageReportsZeroNotAbsent() {
        val stats = FakeStats(cpu = 42L, rx = 7L, tx = 7L)
        StageTelemetry.install(stats)
        StageTelemetry.end(StageTelemetry.begin(StageTelemetry.SUMMARY_READ, "t"))
        val row = rows().single()
        assertEquals(0L, row.getLong("cpu_ms"))
        assertEquals(0L, row.getLong("rx_bytes"))
        assertEquals(0L, row.getLong("tx_bytes"))
    }

    @Test fun aThrowingSamplerOrLoggerNeverBreaksTheMeasuredWork() {
        StageTelemetry.install(FakeStats(),
            sample = { throw RuntimeException("sampler gone") },
            log = { _, _ -> throw RuntimeException("log gone") })
        val value = runCatching {
            StageTelemetry.stage(StageTelemetry.POLL_BRAIN, "t") { 42 }
        }
        assertEquals(42, value.getOrNull())
        assertEquals(0, StageTelemetry.active())
    }
}
