package com.marketradar.app

import android.app.Application
import android.content.Context
import androidx.work.ExistingWorkPolicy
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.util.concurrent.atomic.AtomicInteger

/**
 * 4 Dec 2026: the overnight evaluation route is retired (its 8-minute compression sessions ran inside an ordinary
 * WorkManager job, which Android's excessive-CPU check does not exempt). Daytime slices migrate during active use.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class EvaluationNightRetirementTest {
    private lateinit var c: Context
    private val enqueued = AtomicInteger()
    private val cancels = AtomicInteger()

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        EvaluationNightScheduler.prefs(c).edit().clear().commit()
        EvaluationNightScheduler.enqueuerFactory = { object : EvaluationNightScheduler.Enqueuer {
            override fun night(delayMs: Long, policy: ExistingWorkPolicy, plannedAt: Long, reason: String) { enqueued.incrementAndGet() }
            override fun summary(delayMs: Long, policy: ExistingWorkPolicy) { enqueued.incrementAndGet() }
        } }
        EvaluationNightScheduler.canceller = { cancels.incrementAndGet() }
        EvaluationNightScheduler.wall = { java.time.LocalDateTime.parse("2026-12-04T10:00:00").atZone(NightWindow.ZONE).toInstant().toEpochMilli() }
    }
    @After fun tearDown() { EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest() }

    @Test fun retiredByDefault_processStartCancelsExistingRequestsAndEnqueuesNothing() {
        assertTrue(EvaluationNightScheduler.retired)
        EvaluationNightScheduler.prefs(c).edit().putLong("scheduled_at", 1L).commit()
        val plan = EvaluationNightScheduler.ensureScheduled(c, "process_start")
        assertNull(plan.runAtMs); assertEquals("RETIRED", plan.reason)
        assertEquals(0, enqueued.get()); assertEquals(1, cancels.get())
        assertEquals(0L, EvaluationNightScheduler.prefs(c).getLong("scheduled_at", -1L))
        EvaluationNightScheduler.ensureScheduled(c, "process_start")
        assertEquals("idempotent: cancelling again is harmless", 2, cancels.get()); assertEquals(0, enqueued.get())
        assertEquals("RETIRED_DAYTIME_ACTIVE_USE", EvaluationNightScheduler.diagnostics(c).getString("route"))
    }

    @Test fun anEvaluationWriteSchedulesNothing() {
        EvaluationNightScheduler.noteEvaluationWrite(c, "2026-12-03")
        assertEquals(0, enqueued.get())
    }

    @Test fun aRequestQueuedBeforeTheUpdateDoesNoWorkAndDoesNotChain() {
        val dir = EvaluationStorageMigrator.dir(c).apply { mkdirs() }
        val f = File(dir, "snapshots_2026-11-20.json").apply { writeText("[{\"id\":1}]"); setLastModified(1_700_000_000_000L) }
        val before = f.readBytes()
        val outcome = EvaluationNightScheduler.runWorker(c, plannedAt = 0L, stopped = { false }, elapsed = { 0L }, sleep = { })
        assertEquals("RETIRED", outcome)
        assertEquals(0, enqueued.get())
        assertArrayEquals("nothing migrated, nothing deleted", before, f.readBytes())
        assertFalse(File(dir, "snapshots_2026-11-20.json.gz").exists())
    }

    @Test fun theRetiredSummaryIsNotPosted() {
        EvaluationNightScheduler.postSummary(c)
        assertFalse(EvaluationNightScheduler.prefs(c).contains("last_summary"))
    }
}
