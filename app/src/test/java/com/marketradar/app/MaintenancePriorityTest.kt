package com.marketradar.app

import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import java.util.concurrent.atomic.AtomicLong

/** Polls and position checks outrank maintenance; a parked unit releases its locks, keeps its heartbeat
 *  and resumes; nothing can park for ever. Deterministic: both clocks and the wait are fakes. */
class MaintenancePriorityTest {
    private val wall = AtomicLong(1_796_000_000_000L)
    private val mono = AtomicLong(5_000_000L)

    @Before fun setUp() {
        MaintenancePriority.resetForTest()
        MaintenancePriority.wallClock = { wall.get() }
        MaintenancePriority.monoClock = { mono.get() }
        MaintenancePriority.waiter = { ms -> mono.addAndGet(ms); wall.addAndGet(ms) }
    }
    @After fun tearDown() = MaintenancePriority.resetForTest()

    @Test fun noScheduledPollAndNothingRunningAllowsStartAndNeverYields() {
        assertTrue(MaintenancePriority.startAllowed())
        assertFalse(MaintenancePriority.shouldYield())
        assertEquals(Long.MAX_VALUE, MaintenancePriority.msUntilNextPoll())
    }

    @Test fun startNeedsOneHundredFiftySecondsOfHeadroomBeforeThePoll() {
        MaintenancePriority.setNextPoll(wall.get() + 149_999)
        assertFalse(MaintenancePriority.startAllowed())
        MaintenancePriority.setNextPoll(wall.get() + 150_000)
        assertTrue(MaintenancePriority.startAllowed())
        // Running work yields only inside the shorter lead, so a started unit is not cut off at once.
        MaintenancePriority.setNextPoll(wall.get() + 20_000)
        assertFalse(MaintenancePriority.shouldYield())
        MaintenancePriority.setNextPoll(wall.get() + 14_999)
        assertTrue(MaintenancePriority.shouldYield())
    }

    @Test fun aStaleScheduledPollDoesNotBlockMaintenanceForever() {
        MaintenancePriority.setNextPoll(wall.get() - MaintenancePriority.STALE_POLL_MS - 1)
        assertTrue(MaintenancePriority.startAllowed())
        MaintenancePriority.setNextPoll(null)
        assertTrue(MaintenancePriority.startAllowed())
    }

    @Test fun aRunningPollParksTheUnitReleasingAndReacquiringItsLocksWithTheHeartbeatRunning() {
        val token = MaintenancePriority.enter("poll")
        val unit = MaintenancePriority.Unit("checkpoint")
        val events = ArrayList<String>()
        var beats = 0
        var waits = 0
        MaintenancePriority.waiter = { ms ->
            mono.addAndGet(ms); wall.addAndGet(ms)
            if (++waits == 20) MaintenancePriority.exit(token)
        }
        val out = unit.checkpoint(release = { events += "release" }, reacquire = { events += "reacquire" },
            heartbeat = { beats++ })
        assertTrue(out is MaintenancePriority.Resume)
        assertEquals(listOf("release", "reacquire"), events)
        assertEquals(20, beats)
        assertEquals(20_000L, (out as MaintenancePriority.Resume).parkedMs)
        assertEquals(1L, MaintenancePriority.stats().parks)
    }

    @Test fun aParkBeyondTheLimitAbandonsTheUnitAndStillReacquiresTheLocks() {
        MaintenancePriority.enter("poll") // never exits within the window
        val unit = MaintenancePriority.Unit("checkpoint")
        var reacquired = false
        val out = unit.checkpoint(reacquire = { reacquired = true })
        assertTrue(out is MaintenancePriority.Abandon)
        assertTrue(reacquired)
        assertEquals(1L, MaintenancePriority.stats().abandons)
    }

    @Test fun aHeartbeatFailureEndsTheParkButNeverLeavesTheLocksReleased() {
        MaintenancePriority.enter("poll")
        var reacquired = false
        try {
            MaintenancePriority.Unit("checkpoint").checkpoint(reacquire = { reacquired = true },
                heartbeat = { error("CLOUD_REVISION_CONFLICT") })
            fail("the lease failure must propagate")
        } catch (e: IllegalStateException) { assertEquals("CLOUD_REVISION_CONFLICT", e.message) }
        assertTrue(reacquired)
    }

    @Test fun aStuckPriorityTokenStopsBlockingAfterTheStaleLimit() {
        MaintenancePriority.enter("poll")
        assertTrue(MaintenancePriority.busy())
        mono.addAndGet(MaintenancePriority.STALE_PRIORITY_MS)
        assertFalse("a hung poll thread cannot park maintenance for ever", MaintenancePriority.busy())
    }

    @Test fun positionTicksAndPollsNestAndOnlyTheLastExitReleasesMaintenance() {
        val poll = MaintenancePriority.enter("poll")
        val tick = MaintenancePriority.enter("position_tick")
        MaintenancePriority.exit(poll)
        assertTrue(MaintenancePriority.busy())
        MaintenancePriority.exit(tick)
        assertFalse(MaintenancePriority.busy())
        MaintenancePriority.exit(tick) // a double exit is harmless
        assertFalse(MaintenancePriority.busy())
        assertEquals(0, MaintenancePriority.stats().active)
    }

    @Test fun measuresTheLongestUninterruptedSliceAndTheYieldLatency() {
        val unit = MaintenancePriority.Unit("checkpoint")
        mono.addAndGet(1_200); assertEquals(MaintenancePriority.Continue, unit.checkpoint())
        mono.addAndGet(300); assertEquals(MaintenancePriority.Continue, unit.checkpoint())
        val token = MaintenancePriority.enter("poll")
        mono.addAndGet(700) // maintenance noticed the poll 700 ms after it started
        MaintenancePriority.waiter = { ms -> mono.addAndGet(ms); MaintenancePriority.exit(token) }
        unit.checkpoint()
        unit.finish()
        val s = MaintenancePriority.stats()
        assertEquals(1_200L, s.longestSliceMs)
        assertEquals(700L, s.maxYieldLatencyMs)
        assertTrue(MaintenancePriority.diagnostic().contains("longestSliceMs=1200"))
    }

    @Test fun runReleasesPriorityEvenWhenTheBodyThrows() {
        try { MaintenancePriority.run("poll") { error("boom") } } catch (_: IllegalStateException) { }
        assertFalse(MaintenancePriority.busy())
    }
}
