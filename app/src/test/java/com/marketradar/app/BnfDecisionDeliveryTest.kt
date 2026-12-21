package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.Executors

class BnfDecisionDeliveryTest {
    @Test fun slowOrFailedFlushCannotDelayAnAlreadyPersistedDecisionSignal() {
        val signalled = CountDownLatch(1)
        val flushStarted = CountDownLatch(1)
        val release = CountDownLatch(1)
        val worker = Executors.newSingleThreadExecutor()
        try {
            val result = worker.submit<String> {
                BnfDecisionDelivery.beforeLegacy(true, { signalled.countDown() }, { throw AssertionError(it) }) {
                    flushStarted.countDown()
                    check(release.await(5, TimeUnit.SECONDS))
                    "retry retained"
                }
            }
            assertTrue(flushStarted.await(5, TimeUnit.SECONDS))
            assertEquals(0L, signalled.count)
            assertFalse(result.isDone)
            release.countDown()
            assertEquals("retry retained", result.get(5, TimeUnit.SECONDS))
        } finally { release.countDown(); worker.shutdownNow() }
    }

    @Test fun failedDecisionDoesNotSignalButSubsequentWorkStillRuns() {
        assertEquals(7, BnfDecisionDelivery.beforeLegacy(false,
            { fail("No persisted decision") }, { throw AssertionError(it) }) { 7 })
    }

    @Test fun unavailableActivityDoesNotAbortDurableUploadAndLegacyWork() {
        var failures = 0
        assertEquals("retained", BnfDecisionDelivery.beforeLegacy(true,
            { throw IllegalStateException("receiver unavailable") }, { failures++ }) { "retained" })
        assertEquals(1, failures)
    }
}
