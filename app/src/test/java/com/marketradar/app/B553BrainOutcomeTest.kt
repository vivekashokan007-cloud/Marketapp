package com.marketradar.app

import java.io.File
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

/**
 * b553 W2. PHONE-OBSERVED reference (4 Dec 2026, IST): poll 57 saved its 454 chain rows at 13:55:10
 * (ML_CHAIN_PRE_BRAIN_SAVE saved=true), PY_TIMEOUT at 13:56:51.692, poll_brain logged outcome=OK ms=97873 at
 * 13:56:53, PY_TIMEOUT_LATE_COMPLETE after 92,212 ms, BROADCAST brain success=false; poll 58 analysed in 31,827 ms.
 */
class B553BrainOutcomeTest {
    private val logs = java.util.Collections.synchronizedList(mutableListOf<String>())
    private val releases = mutableListOf<CountDownLatch>()

    @Before fun setUp() {
        PyTimeout.logger = { logs.add(it) }
        StageTelemetry.resetForTest(); MaintenancePriority.resetForTest()
    }
    @After fun tearDown() {
        releases.forEach { it.countDown() }
        StageTelemetry.resetForTest(); MaintenancePriority.resetForTest()
    }
    private fun key() = "b553.${UUID.randomUUID()}"
    private fun latch() = CountDownLatch(1).also { releases.add(it) }
    private fun lastRow(stage: String): JSONObject {
        val rows = StageTelemetry.snapshot()
        return (rows.length() - 1 downTo 0).map { rows.getJSONObject(it) }.first { it.getString("stage") == stage }
    }

    // ---------------------------------------------------------------- stage outcome

    @Test fun theBrainStageRecordsWhatHappenedNotOkForEveryReturn() {
        val cases = listOf(
            Triple(AnalysisAuthority.Outcome.PUBLISHED, PyTimeout.WaitState.COMPLETED, "OK"),
            Triple(AnalysisAuthority.Outcome.TIMED_OUT, PyTimeout.WaitState.TIMED_OUT, "TIMEOUT"),
            Triple(AnalysisAuthority.Outcome.TIMED_OUT, PyTimeout.WaitState.IN_FLIGHT_SKIPPED, "BUSY"),
            Triple(AnalysisAuthority.Outcome.FAILED, PyTimeout.WaitState.COMPLETED, "ERROR"),
            Triple(AnalysisAuthority.Outcome.FAILED, null, "ERROR"),
            Triple(AnalysisAuthority.Outcome.SUPERSEDED_INPUT, PyTimeout.WaitState.COMPLETED, "SUPERSEDED_INPUT"),
            Triple(AnalysisAuthority.Outcome.STALE_MARKET, PyTimeout.WaitState.COMPLETED, "STALE_MARKET"),
        )
        for ((outcome, wait, expected) in cases) {
            val back = StageTelemetry.stageWithOutcome(StageTelemetry.POLL_BRAIN, "POLL",
                { o: AnalysisAuthority.Outcome -> BrainPhases.stageOutcome(o, wait) }) { outcome }
            assertSame(outcome, back)
            assertEquals("$outcome/$wait", expected, lastRow(StageTelemetry.POLL_BRAIN).getString("outcome"))
        }
        // An exception still closes the stage as a failure; a classifier that throws cannot hide the row.
        runCatching { StageTelemetry.stageWithOutcome<Int>(StageTelemetry.POLL_BRAIN, "POLL", { "OK" }) { error("boom") } }
        assertEquals("FAILED_IllegalStateException", lastRow(StageTelemetry.POLL_BRAIN).getString("outcome"))
        StageTelemetry.stageWithOutcome(StageTelemetry.POLL_BRAIN, "POLL", { _: Int -> error("classifier") }) { 1 }
        assertEquals("UNCLASSIFIED", lastRow(StageTelemetry.POLL_BRAIN).getString("outcome"))
    }

    // ---------------------------------------------------------------- PyTimeout lifetime + MaintenancePriority

    private fun hold(acquired: AtomicInteger, released: AtomicInteger): (() -> Boolean) -> (() -> Unit) = { live ->
        acquired.incrementAndGet()
        val t = MaintenancePriority.enterWhileLive("brain_late", live)
        val release: () -> Unit = { released.incrementAndGet(); MaintenancePriority.exit(t) }
        release
    }

    @Test fun anOnTimeCallNeverRaisesTheLateHold() {
        val a = AtomicInteger(); val r = AtomicInteger()
        val w = PyTimeout.callWithOutcome(key(), 2_000L, holdWhileLate = hold(a, r)) { "analysis" }
        assertEquals(PyTimeout.WaitState.COMPLETED, w.state); assertEquals("analysis", w.value)
        assertEquals(0, a.get()); assertEquals(0, r.get())
        assertFalse(MaintenancePriority.busy())
    }

    @Test fun aLateCallHoldsMaintenanceBackUntilItReallyFinishesThenTheNextCallSucceeds() {
        val k = key(); val a = AtomicInteger(); val r = AtomicInteger(); val release = latch()
        val finished = CountDownLatch(1)
        val first = PyTimeout.callWithOutcome(k, 30L, holdWhileLate = hold(a, r)) {
            release.await(5, TimeUnit.SECONDS); finished.countDown(); "late-result"
        }
        // One failed poll: no value (the late result stays discarded), state TIMED_OUT, stage TIMEOUT.
        assertNull(first.value); assertEquals(PyTimeout.WaitState.TIMED_OUT, first.state)
        assertEquals("TIMEOUT", BrainPhases.stageOutcome(AnalysisAuthority.Outcome.TIMED_OUT, first.state))
        // Before b553 the poll's priority token was gone here while Python kept running.
        assertEquals(1, a.get()); assertTrue(MaintenancePriority.busy()); assertFalse(MaintenancePriority.startAllowed())
        // A poll arriving while the abandoned call still runs is BUSY, starts no second call, raises no second hold.
        val busy = PyTimeout.callWithOutcome(k, 30L, holdWhileLate = hold(a, r)) { fail("must not start"); "x" }
        assertEquals(PyTimeout.WaitState.IN_FLIGHT_SKIPPED, busy.state)
        assertEquals("BUSY", BrainPhases.stageOutcome(AnalysisAuthority.Outcome.TIMED_OUT, busy.state))
        assertEquals(1, a.get())
        release.countDown(); assertTrue(finished.await(5, TimeUnit.SECONDS))
        val deadline = System.currentTimeMillis() + 5_000
        while (r.get() == 0 && System.currentTimeMillis() < deadline) Thread.sleep(5)
        assertEquals("released exactly once", 1, r.get()); assertFalse(MaintenancePriority.busy())
        assertTrue(logs.any { it.startsWith("PY_TIMEOUT_LATE_COMPLETE: key=$k") })
        // The next poll succeeds.
        val next = PyTimeout.callWithOutcome(k, 2_000L, holdWhileLate = hold(a, r)) { "next" }
        assertEquals(PyTimeout.WaitState.COMPLETED, next.state); assertEquals("next", next.value)
        assertEquals(1, a.get()); assertEquals(1, r.get())
    }

    @Test fun aHoldThatFailsToAcquireNeverBreaksTheTimeoutPath() {
        val k = key(); val release = latch()
        val w = PyTimeout.callWithOutcome(k, 20L, holdWhileLate = { _ -> error("no priority") }) { release.await(5, TimeUnit.SECONDS); "x" }
        assertEquals(PyTimeout.WaitState.TIMED_OUT, w.state)
        release.countDown()
    }

    // ---------------------------------------------------------------- phase line

    @Test fun thePhaseLineIsBoundedMonotonicAndCarriesNoPayload() {
        var now = 1_000L
        val p = BrainPhases("POLL", "57@2026-12-04T13:55", mono = { now })
        now += 4_200; p.prepared(8_501, 2, 85, 2, 2, 58_258, listOf("poll", "checkpoint_hash", StageTelemetry.TEACHER_RESEARCH))
        now += 3; p.workerStarted()
        now += 19_000
        p.python("""{"version":"b553_analyze_phase_timing_v1","wall_ms":18990.4,"thread_cpu_ms":17000.1,"wait_ms":1990.3,
            "gate_memo":{"enabled":true,"hits":11608,"misses":2324},
            "phases_ms":{"generate_candidates":{"calls":1,"ms":3194.4},"rank_candidates":{"calls":12,"ms":5192.1}},
            "input_bytes":{"polls":8501},"result_bytes":1831823,"ok":true}""")
        p.waited(PyTimeout.WaitState.COMPLETED, listOf("poll"))
        now += 2_500
        val line = p.finish(AnalysisAuthority.Outcome.PUBLISHED)!!
        for (f in listOf("poll=57@2026-12-04T13:55", "wait=COMPLETED", "outcome=OK", "native_prep_ms=4200", "worker_start_ms=3",
                "py_call_ms=19000", "post_ms=2500", "total_ms=25703", "in_bytes=polls:8501", "ctx:58258", "py_wait_ms=1990",
                "memo=11608/2324", "substeps=generate_candidates:3194,rank_candidates:5192", "result_bytes=1831823",
                "concurrent_start=poll+checkpoint_hash+teacher_research", "concurrent_end=poll"))
            assertTrue("$f in $line", line.contains(f))
        assertTrue(line.length <= BrainPhases.MAX_LINE)

        // Late: Python never reported, the line says so and the outcome is TIMEOUT.
        now = 0L
        val late = BrainPhases("POLL", "57", mono = { now })
        now += 7_000; late.prepared(1, 1, 1, 1, 1, 1, List(20) { "stage_$it" }); now += 1; late.workerStarted()
        now += 90_000; late.waited(PyTimeout.WaitState.TIMED_OUT, emptyList()); now += 873
        val l2 = late.finish(AnalysisAuthority.Outcome.TIMED_OUT)!!
        assertTrue(l2, l2.contains("outcome=TIMEOUT") && l2.contains("py=STILL_RUNNING_AFTER_DEADLINE") && l2.contains("py_call_ms=na")
            && l2.contains("wait_total_ms=90001") && l2.contains("concurrent_end=none"))
        assertEquals(BrainPhases.MAX_STAGES, Regex("stage_\\d+").findAll(l2).count())
        // Never reached the Python boundary and no error: nothing logged.
        assertNull(BrainPhases("POLL", "x").finish(AnalysisAuthority.Outcome.STALE_MARKET))
    }

    // ---------------------------------------------------------------- source contracts

    private fun src(name: String) = File("src/main/java/com/marketradar/app/$name").readText()

    @Test fun theServiceWiresTheOutcomeTheLateHoldAndKeepsDeadlineGuardAndPreBrainCapture() {
        val mw = src("MarketWatchService.kt")
        assertTrue(mw.contains("StageTelemetry.stageWithOutcome(StageTelemetry.POLL_BRAIN"))
        assertFalse(mw.contains("StageTelemetry.stage(StageTelemetry.POLL_BRAIN"))
        assertTrue(mw.contains("PyTimeout.callWithOutcome(PY_POLL_TIMEOUT_KEY, PY_POLL_ANALYZE_TIMEOUT_MS,"))
        assertTrue(mw.contains("holdWhileLate = { live -> val t = MaintenancePriority.enterWhileLive(\"brain_late\", live); { MaintenancePriority.exit(t) } }"))
        assertTrue(mw.contains("private const val PY_POLL_ANALYZE_TIMEOUT_MS = 90_000L"))
        assertTrue(mw.contains("private const val PY_POLL_TIMEOUT_KEY = \"poll.brain\""))
        // pre-brain chain evidence is persisted before the brain call in performPoll
        assertTrue(mw.indexOf("persistFetchedChainEvidenceBeforeBrain(bnfChainJson, nfChainJson)") < mw.indexOf("analysisAuthority.withPollLane { runBrainAnalysis("))
        // the late result is never used: a timed-out wait has no value, and only result != null publishes
        assertTrue(mw.contains("val result = wait.value"))
        val nb = src("NativeBridge.kt")
        val sched = nb.substring(nb.indexOf("private fun scheduleTeacherResearchRebuild"))
        assertTrue(sched.indexOf("teacherResearchStartAllowed()") in 0 until sched.indexOf("teacherResearchRebuildInFlight.compareAndSet"))
        assertTrue(nb.contains("MaintenancePriority.startAllowed() && !PyTimeout.isTimedOutCallInFlight(\"poll.brain\")"))
        assertEquals(2, Regex("= timedTeacherResearchReport\\(targetDate").findAll(nb).count())
        assertEquals(1, Regex("\"session_teacher_research_report\"").findAll(nb).count())
    }
}
