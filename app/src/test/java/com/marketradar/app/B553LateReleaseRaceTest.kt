package com.marketradar.app

import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test

/**
 * b553 R1 (Codex review of f36a832, item 1). SYNTHETIC: deterministic interleavings of the late-Python hold.
 * - FutureTask publishes completion (isDone == true) before it runs done(). A caller arriving in that window
 *   used to remove the record without releasing its MaintenancePriority token: the token stayed for 10 minutes.
 * - Two same-key calls that both started before either timed out: the second record overwrote the first, and the
 *   first call's done() no longer found its record, so its hold was orphaned.
 * - A truly live late worker must keep maintenance yielding past STALE_PRIORITY_MS; ordinary tokens still go stale.
 */
class B553LateReleaseRaceTest {
    private val logs = java.util.Collections.synchronizedList(mutableListOf<String>())
    private val latches = mutableListOf<CountDownLatch>()

    @Before fun setUp() {
        PyTimeout.logger = { logs.add(it) }
        PyTimeout.doneHook = { _, _ -> }
        MaintenancePriority.resetForTest()
    }
    @After fun tearDown() {
        latches.forEach { it.countDown() }
        PyTimeout.doneHook = { _, _ -> }
        MaintenancePriority.resetForTest()
    }
    private fun key() = "b553r1.${UUID.randomUUID()}"
    private fun latch() = CountDownLatch(1).also { latches.add(it) }
    private fun hold(acquired: AtomicInteger, released: AtomicInteger): (() -> Boolean) -> (() -> Unit) = { live ->
        acquired.incrementAndGet()
        val t = MaintenancePriority.enterWhileLive("brain_late", live)
        val r: () -> Unit = { released.incrementAndGet(); MaintenancePriority.exit(t) }
        r
    }
    private fun active() = MaintenancePriority.stats().active
    private fun lateCompletes(k: String) = logs.count { it.startsWith("PY_TIMEOUT_LATE_COMPLETE: key=$k ") }
    private fun waitUntil(what: String, cond: () -> Boolean) {
        val deadline = System.currentTimeMillis() + 5_000
        while (!cond() && System.currentTimeMillis() < deadline) Thread.sleep(2)
        assertTrue(what, cond())
    }

    @Test fun aCallerArrivingAfterCompletionIsPublishedButBeforeDoneRunsReleasesTheHoldExactlyOnce() {
        val k = key(); val a = AtomicInteger(); val r = AtomicInteger()
        val pythonGate = latch(); val inDone = latch(); val resumeDone = latch(); val doneReturned = latch()
        val paused = AtomicBoolean(false)
        val pausedThread = java.util.concurrent.atomic.AtomicReference<Thread?>(null)
        PyTimeout.doneHook = { kk, before ->
            if (kk == k && before && paused.compareAndSet(false, true)) {
                pausedThread.set(Thread.currentThread()); inDone.countDown(); resumeDone.await(5, TimeUnit.SECONDS)
            } else if (kk == k && !before && Thread.currentThread() === pausedThread.get()) doneReturned.countDown()
        }
        val first = PyTimeout.callWithOutcome(k, 30L, holdWhileLate = hold(a, r)) { pythonGate.await(5, TimeUnit.SECONDS); "late" }
        assertEquals(PyTimeout.WaitState.TIMED_OUT, first.state)
        assertEquals(1, a.get()); assertEquals(1, active())

        // Completion published, done() paused before it can retire the record.
        pythonGate.countDown()
        assertTrue(inDone.await(5, TimeUnit.SECONDS))
        assertFalse("future is done, so the call is no longer in flight", PyTimeout.isTimedOutCallInFlight(k))
        assertEquals("record still registered while done() is paused", 1, PyTimeout.residualForTest())

        // The second caller wins the retirement: it must release the token.
        val second = PyTimeout.callWithOutcome(k, 2_000L, holdWhileLate = hold(a, r)) { "next" }
        assertEquals(PyTimeout.WaitState.COMPLETED, second.state); assertEquals("next", second.value)
        assertEquals("released by the winning remover", 1, r.get())
        assertEquals("zero residual priority tokens", 0, active())
        assertEquals(0, PyTimeout.residualForTest())

        // Let the paused done() run: it loses the removal and must not release again.
        resumeDone.countDown()
        assertTrue(doneReturned.await(5, TimeUnit.SECONDS))
        assertEquals("exactly one release", 1, r.get()); assertEquals(1, a.get())
        assertEquals(0, active()); assertEquals(1, lateCompletes(k))
        assertTrue(logs.any { it.startsWith("PY_TIMEOUT_LATE_COMPLETE: key=$k ") && it.endsWith("(retired_by=next_call)") })
        assertFalse(MaintenancePriority.busy())
    }

    @Test fun overlappingSameKeyCallsThatBothTimeOutEachReleaseTheirOwnHold() {
        val k = key(); val a = AtomicInteger(); val r = AtomicInteger()
        val gateA = latch(); val gateB = latch(); val bothStarted = CountDownLatch(2)
        val results = java.util.Collections.synchronizedList(mutableListOf<PyTimeout.WaitState>())
        val t1 = Thread { results.add(PyTimeout.callWithOutcome(k, 150L, holdWhileLate = hold(a, r)) { bothStarted.countDown(); gateA.await(5, TimeUnit.SECONDS); "A" }.state) }
        val t2 = Thread { results.add(PyTimeout.callWithOutcome(k, 300L, holdWhileLate = hold(a, r)) { bothStarted.countDown(); gateB.await(5, TimeUnit.SECONDS); "B" }.state) }
        t1.start(); t2.start()
        assertTrue("both started before either timed out", bothStarted.await(5, TimeUnit.SECONDS))
        t1.join(5_000); t2.join(5_000)
        assertEquals(listOf(PyTimeout.WaitState.TIMED_OUT, PyTimeout.WaitState.TIMED_OUT), results.toList())
        assertEquals(2, a.get()); assertEquals(2, active()); assertEquals(2, PyTimeout.residualForTest())
        assertTrue(PyTimeout.isTimedOutCallInFlight(k))

        // The EARLIER call finishes first; its hold must be released although a later timeout was tracked after it.
        gateA.countDown()
        waitUntil("A released") { r.get() == 1 }
        assertEquals(1, active()); assertTrue(PyTimeout.isTimedOutCallInFlight(k)); assertTrue(MaintenancePriority.busy())
        gateB.countDown()
        waitUntil("B released") { r.get() == 2 }
        assertEquals(0, active()); assertEquals(0, PyTimeout.residualForTest()); assertFalse(PyTimeout.isTimedOutCallInFlight(k))
        assertEquals(2, lateCompletes(k))
    }

    @Test fun aLiveLateWorkerKeepsMaintenanceYieldingPastTheStaleLimitWhileOrdinaryTokensStillGoStale() {
        var now = 0L
        MaintenancePriority.monoClock = { now }
        MaintenancePriority.wallClock = { 1_000_000_000L + now }
        val tenMin = MaintenancePriority.STALE_PRIORITY_MS

        // Ordinary token: stale recovery preserved.
        val ordinary = MaintenancePriority.enter("poll")
        now += tenMin + 1
        assertFalse(MaintenancePriority.busy()); assertTrue(MaintenancePriority.startAllowed())
        MaintenancePriority.exit(ordinary)

        // Live late worker: honoured past the limit for as long as the work really runs.
        val live = AtomicBoolean(true)
        val token = MaintenancePriority.enterWhileLive("brain_late", { live.get() })
        now += tenMin * 3
        assertTrue(MaintenancePriority.busy()); assertTrue(MaintenancePriority.shouldYield())
        assertFalse("maintenance admission refused", MaintenancePriority.startAllowed())

        // A running maintenance unit parks at its checkpoint and resumes only when the worker really ends.
        val unit = MaintenancePriority.Unit("cold_verify")
        var steps = 0
        MaintenancePriority.waiter = { ms -> now += ms; if (++steps == 30) live.set(false) }
        val outcome = unit.checkpoint()
        assertTrue(outcome is MaintenancePriority.Resume)
        assertEquals(30, steps)

        // Worker finished but the release never arrived (lost callback): the old token is stale, not stuck.
        assertFalse(MaintenancePriority.busy()); assertTrue(MaintenancePriority.startAllowed())
        assertEquals(1, MaintenancePriority.stats().active)
        // A young live token whose probe is false still counts under the ordinary age rule.
        val young = MaintenancePriority.enterWhileLive("brain_late", { false })
        assertTrue(MaintenancePriority.busy())
        // A probe that throws is treated as not live; only the age rule applies.
        now += tenMin + 1
        val throwing = MaintenancePriority.enterWhileLive("brain_late", { error("probe") })
        now += tenMin + 1
        assertFalse(MaintenancePriority.busy())
        MaintenancePriority.exit(token); MaintenancePriority.exit(young); MaintenancePriority.exit(throwing)
        assertEquals(0, MaintenancePriority.stats().active)
    }

    @Test fun theRealHoldUsesTheTaskLifetimeAsItsProbe() {
        // End to end through PyTimeout with a fake clock: past ten minutes the hold still counts while Python runs.
        var now = 0L
        MaintenancePriority.monoClock = { now }
        val k = key(); val a = AtomicInteger(); val r = AtomicInteger(); val gate = latch()
        val w = PyTimeout.callWithOutcome(k, 20L, holdWhileLate = hold(a, r)) { gate.await(5, TimeUnit.SECONDS); "x" }
        assertEquals(PyTimeout.WaitState.TIMED_OUT, w.state)
        now += MaintenancePriority.STALE_PRIORITY_MS * 2
        assertTrue("live Python call still holds priority", MaintenancePriority.busy())
        gate.countDown()
        waitUntil("released") { r.get() == 1 }
        assertFalse(MaintenancePriority.busy()); assertEquals(0, MaintenancePriority.stats().active)
    }
}
