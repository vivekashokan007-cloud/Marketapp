package com.marketradar.app

import android.app.Application
import android.content.Context
import androidx.work.ExistingWorkPolicy
import org.json.JSONArray
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.time.LocalDateTime
import java.time.ZoneId
import java.util.TimeZone

/**
 * R7 scheduling: unique-work reconciliation (no duplicates across restart/reboot), window-only
 * wakeups, empty-queue silence, OS delay = deferral, ledger + truthful 07:00 summary, and the
 * worker body on a real Context. The Enqueuer fake models WorkManager unique one-time work.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class EvaluationNightSchedulerR7Test {
    private lateinit var c: Context
    private val ist = ZoneId.of("Asia/Kolkata")
    private fun at(s: String) = LocalDateTime.parse(s).atZone(ist).toInstant().toEpochMilli()
    private var now = 0L
    private val savedTz = TimeZone.getDefault()

    /** WorkManager unique one-time work model: name -> chain of pending (runAt) entries. */
    class FakeWm : EvaluationNightScheduler.Enqueuer {
        var now = 0L
        val pending = linkedMapOf<String, MutableList<Long>>()
        val running = mutableSetOf<String>()
        val calls = mutableListOf<String>()
        private fun put(name: String, runAt: Long, policy: ExistingWorkPolicy) {
            calls += "$name:$policy:$runAt"
            val cur = pending[name]
            val alive = (cur != null && cur.isNotEmpty()) || name in running
            when (policy) {
                ExistingWorkPolicy.KEEP -> if (!alive) pending[name] = mutableListOf(runAt)
                ExistingWorkPolicy.REPLACE -> { running.remove(name); pending[name] = mutableListOf(runAt) }
                ExistingWorkPolicy.APPEND_OR_REPLACE, ExistingWorkPolicy.APPEND ->
                    if (alive) (pending.getOrPut(name) { mutableListOf() }).add(runAt) else pending[name] = mutableListOf(runAt)
            }
        }
        override fun night(delayMs: Long, policy: ExistingWorkPolicy, plannedAt: Long, reason: String) {
            assertTrue("negative delay", delayMs >= 0); assertEquals(now + delayMs, plannedAt); put(EvaluationNightScheduler.NIGHT, plannedAt, policy)
        }
        override fun summary(delayMs: Long, policy: ExistingWorkPolicy) { assertTrue(delayMs >= 0); put(EvaluationNightScheduler.SUMMARY, now + delayMs, policy) }
        fun nightQueue() = pending[EvaluationNightScheduler.NIGHT].orEmpty()
        /** Start the head request (as WorkManager would once due + constraints met). */
        fun startNight(): Long { val q = pending[EvaluationNightScheduler.NIGHT]!!; val h = q.removeAt(0); running += EvaluationNightScheduler.NIGHT; return h }
        fun finishNight() { running -= EvaluationNightScheduler.NIGHT }
    }
    private val wm = FakeWm()

    @Before fun setUp() {
        c = RuntimeEnvironment.getApplication()
        EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest()
        EvaluationNightScheduler.prefs(c).edit().clear().commit()
        EvaluationStorageMigrator.dir(c).deleteRecursively(); EvaluationStorageMigrator.journalDir(c).deleteRecursively()
        EvaluationStorageMigrator.dir(c).mkdirs()
        EvaluationNightScheduler.enqueuerFactory = { wm }
        EvaluationNightScheduler.retired = false // these tests cover the retained machinery; retirement is EvaluationNightRetirementTest
        EvaluationNightScheduler.wall = { now }
        EvaluationNightScheduler.safety = { null }
        EvaluationNightScheduler.cfg = EvaluationStore.Config(sliceBytes = 256 * 1024, minSliceBytes = 64 * 1024, lowDiskReserveBytes = 0)
    }
    @After fun tearDown() { EvaluationStore.resetForTest(); EvaluationNightScheduler.resetForTest(); TimeZone.setDefault(savedTz) }
    private fun setNow(s: String) { now = at(s); wm.now = now }
    private fun p() = EvaluationNightScheduler.prefs(c)
    private fun write(date: String, rows: Int, mtime: Long = at("2026-11-11T10:00:00")): File =
        File(EvaluationStorageMigrator.dir(c), "snapshots_$date.json").also { f ->
            f.writeText(JSONArray().also { a -> (1..rows).forEach { a.put(org.json.JSONObject().put("id", it).put("p", "x".repeat(80 + it % 50))) } }.toString())
            f.setLastModified(mtime)
        }
    private fun runWorker(stopped: () -> Boolean = { false }): String {
        var el = 0L
        return EvaluationNightScheduler.runWorker(c, wm.startNight(), stopped, { el += 1; el }, { ms -> el += ms; now += ms; wm.now = now })
            .also { wm.finishNight() }
    }

    @Test fun ensureScheduledArmsNextWindowOnceAcrossRestartsAndReboot() {
        setNow("2026-11-29T10:22:00")
        EvaluationNightScheduler.ensureScheduled(c, "process_start")
        assertEquals(listOf(at("2026-11-29T21:00:00")), wm.nightQueue())
        assertEquals(listOf(at("2026-11-30T07:00:00")), wm.pending[EvaluationNightScheduler.SUMMARY])
        // App reopened, process restart, boot / package replaced -> same single pending request (KEEP).
        setNow("2026-11-29T13:00:00"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
        setNow("2026-11-29T18:00:00"); EvaluationNightScheduler.ensureScheduled(c, "boot")
        assertEquals(listOf(at("2026-11-29T21:00:00")), wm.nightQueue())
        assertTrue(wm.calls.filter { it.startsWith(EvaluationNightScheduler.NIGHT) }.all { it.contains(":KEEP:") })
        assertEquals(at("2026-11-29T21:00:00"), p().getLong("scheduled_at", 0))
        // Inside the window: start immediately.
        wm.pending.clear(); setNow("2026-11-29T23:10:00"); EvaluationNightScheduler.ensureScheduled(c, "boot")
        assertEquals(listOf(at("2026-11-29T23:10:00")), wm.nightQueue())
    }

    @Test fun deviceZoneDoesNotChangeScheduling() {
        for (tz in listOf("UTC", "America/Los_Angeles", "Pacific/Kiritimati")) {
            TimeZone.setDefault(TimeZone.getTimeZone(tz)); wm.pending.clear(); p().edit().clear().commit()
            setNow("2026-11-29T10:22:00"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
            assertEquals(tz, listOf(at("2026-11-29T21:00:00")), wm.nightQueue())
        }
    }

    @Test fun workerOutsideWindowIsADeferralNotACompletion() {
        val f = write("2026-11-10", 400); val bytes = f.readBytes()
        setNow("2026-11-29T21:00:00"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
        // OS delayed the request until after 07:00 (Doze / no charger overnight).
        setNow("2026-11-30T07:40:00")
        assertEquals("DEFERRED_OUTSIDE_WINDOW", runWorker())
        assertArrayEquals(bytes, f.readBytes())
        assertEquals(0, p().getInt("migrated", 0)); assertEquals(1, p().getInt("deferrals", 0))
        assertEquals("OUTSIDE_WINDOW", p().getString("last_defer_reason", null))
        assertTrue(p().getLong("os_delay_ms", 0) >= 10 * 3_600_000L)
        assertEquals(listOf(at("2026-11-30T21:00:00")), wm.nightQueue())
        // Late but still inside the window: runs, and the OS delay is noted (not treated as a failure).
        setNow("2026-11-30T23:30:00")
        assertEquals("EMPTY", runWorker()); assertEquals(1, p().getInt("migrated", 0)); assertFalse(f.exists())
    }

    @Test fun workerSessionsChainThenPauseAt0700ThenResumeNextNightThenGoSilentWhenEmpty() {
        val files = (1..3).map { write("2026-11-0$it", 9000) }; val sizes = files.sumOf { it.length() }
        EvaluationNightScheduler.cfg = EvaluationNightScheduler.cfg.copy(budgetMs = 5)
        setNow("2026-11-30T06:59:50"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
        var outcomes = mutableListOf<String>()
        var guard = 0
        while (wm.nightQueue().isNotEmpty() && guard++ < 200) {
            val head = wm.nightQueue().first(); if (head > now) { now = head; wm.now = now }
            outcomes += runWorker()
            if (outcomes.last() == "PAUSED_WINDOW") break
        }
        assertEquals("PAUSED_WINDOW", outcomes.last())
        assertTrue(outcomes.dropLast(1).all { it == "CONTINUE" })
        assertEquals(listOf(at("2026-11-30T21:00:00")), wm.nightQueue())         // exactly one next-night request
        assertFalse(p().getBoolean("queue_empty", true))
        val inAfterNight1 = p().getLong("bytes_in", 0)
        assertTrue(inAfterNight1 in 1 until sizes)
        // 07:00 summary: incomplete with remaining work and the exact next start.
        val (t, b) = EvaluationNightScheduler.summaryText(p(), at("2026-11-30T07:00:00"))
        assertTrue(t, t.contains("incomplete")); assertTrue(b, b.contains("Next start: Mon 30 Nov 21:00 IST"))
        assertTrue(b, b.contains("Remaining eligible:"))
        // Next night: resume to completion; total compressed input == total size (no restart from zero).
        var night2In = 0L; guard = 0
        EvaluationNightScheduler.cfg = EvaluationNightScheduler.cfg.copy(budgetMs = 8_000)   // production budget
        while (wm.nightQueue().isNotEmpty() && guard++ < 400) {
            val head = wm.nightQueue().first(); if (head > now) { now = head; wm.now = now }
            val o = runWorker(); night2In = p().getLong("bytes_in", 0)
            if (o == "EMPTY") break
            assertTrue(o, o == "CONTINUE")
        }
        assertEquals(sizes, inAfterNight1 + night2In)
        assertTrue(files.none { it.exists() })
        assertTrue(p().getBoolean("queue_empty", false)); assertEquals(0L, p().getLong("scheduled_at", -1))
        assertTrue(wm.nightQueue().isEmpty())                                      // empty queue -> no wakeups
        val calls = wm.calls.size
        setNow("2026-12-01T12:00:00"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
        assertTrue(wm.nightQueue().isEmpty()); assertEquals(calls, wm.calls.size)  // no rescans / no enqueue
        val (t2, _) = EvaluationNightScheduler.summaryText(p(), at("2026-12-01T07:00:00"))
        assertTrue(t2, t2.contains("complete"))
    }

    @Test fun evaluationWriteOnEmptyQueueSchedulesOnlyTheNecessaryDiscovery() {
        setNow("2026-11-29T22:00:00"); p().edit().putBoolean("queue_empty", true).commit()
        EvaluationNightScheduler.ensureScheduled(c, "process_start"); assertTrue(wm.nightQueue().isEmpty())
        // Today's evaluation (2026-11-29) becomes eligible at IST midnight of 12-06 (7 days) -> 12-06 00:00 is inside the window.
        EvaluationNightScheduler.noteEvaluationWrite(c, "2026-11-29")
        assertEquals(listOf(at("2026-12-06T00:00:00")), wm.nightQueue())
        // A later date does not move it; an earlier backfill (2026-11-25) pulls it in with REPLACE.
        EvaluationNightScheduler.noteEvaluationWrite(c, "2026-11-30"); assertEquals(listOf(at("2026-12-06T00:00:00")), wm.nightQueue())
        EvaluationNightScheduler.noteEvaluationWrite(c, "2026-11-25")
        assertEquals(listOf(at("2026-12-02T00:00:00")), wm.nightQueue())
        assertTrue(wm.calls.any { it.contains(":REPLACE:") })
        EvaluationNightScheduler.noteEvaluationWrite(c, "not-a-date"); assertEquals(1, wm.nightQueue().size)
    }

    @Test fun duplicateSchedulingAndStopDoNotDuplicateWorkers() {
        write("2026-11-10", 9000)
        EvaluationNightScheduler.cfg = EvaluationNightScheduler.cfg.copy(budgetMs = 30)
        setNow("2026-11-29T21:00:00")
        repeat(5) { EvaluationNightScheduler.ensureScheduled(c, "dup$it") }
        assertEquals(1, wm.nightQueue().size)
        // OS stops the worker (constraint lost / Doze): no self-chain; WorkManager reschedules the same request.
        var reads = 0
        assertEquals("PAUSED_STOPPED", runWorker(stopped = { ++reads > 3 }))
        assertTrue(wm.nightQueue().isEmpty())
        assertEquals(1, p().getInt("pauses_stopped", 0)); assertEquals(0, p().getInt("migrated", 0))
        // While a request is running, ensureScheduled (e.g. app opened) must not add a second one.
        EvaluationNightScheduler.ensureScheduled(c, "process_start"); wm.startNight()
        EvaluationNightScheduler.ensureScheduled(c, "process_start"); assertTrue(wm.nightQueue().isEmpty())
    }

    @Test fun summaryWhenNoSessionRanSaysChargingIsNeeded() {
        p().edit().putBoolean("queue_empty", false).putInt("remaining_files", 586).putLong("remaining_bytes", 14_000_000_000L)
            .putInt("waiting_files", 21).commit()
        val (t, b) = EvaluationNightScheduler.summaryText(p(), at("2026-11-30T07:00:00"))
        assertEquals("Storage maintenance: no session ran overnight", t)
        assertTrue(b, b.contains("on the charger")); assertTrue(b, b.contains("Nothing was migrated"))
        assertTrue(b, b.contains("586 files")); assertTrue(b, b.contains("21 recent files not yet eligible"))
        assertTrue(b, b.contains("Next start: Mon 30 Nov 21:00 IST"))
        EvaluationNightScheduler.postSummary(c)    // Robolectric: posts or logs; never throws
        assertTrue(p().getString("last_summary", "")!!.startsWith("Storage maintenance"))
    }

    @Test fun safetyGateDefersWithinWindowAndRetriesInsideWindowOnly() {
        write("2026-11-10", 300)
        EvaluationNightScheduler.safety = { "THERMAL" }
        setNow("2026-11-30T06:50:00"); EvaluationNightScheduler.ensureScheduled(c, "process_start")
        assertEquals("DEFERRED", runWorker())
        assertEquals(listOf(at("2026-11-30T21:00:00")), wm.nightQueue())            // 15 min retry would cross 07:00
        assertEquals("THERMAL", p().getString("last_defer_reason", null))
    }

    @Test fun diagnosticsExposeLedgerAndWindow() {
        setNow("2026-11-29T22:00:00")
        val d = EvaluationStorageMigrator.diagnostics(c)
        assertEquals("21:00-07:00 Asia/Kolkata", d.getString("window")); assertTrue(d.getBoolean("window_open_now"))
    }

    @Test fun realWorkManagerUniqueWorkKeepsOneRequestWithChargingConstraint() {
        val wmReal = try {
            androidx.work.WorkManager.initialize(c, androidx.work.Configuration.Builder()
                .setExecutor(java.util.concurrent.Executors.newSingleThreadExecutor()).build())
            androidx.work.WorkManager.getInstance(c)
        } catch (e: IllegalStateException) { androidx.work.WorkManager.getInstance(c) }
        val e = EvaluationNightScheduler.WorkManagerEnqueuer(c)
        repeat(3) { e.night(3_600_000L, ExistingWorkPolicy.KEEP, 0L, "test") }
        val infos = wmReal.getWorkInfosForUniqueWork(EvaluationNightScheduler.NIGHT).get(10, java.util.concurrent.TimeUnit.SECONDS)
        assertEquals(1, infos.size)
        assertEquals(androidx.work.WorkInfo.State.ENQUEUED, infos[0].state)
        assertTrue(infos[0].constraints.requiresCharging()); assertTrue(infos[0].constraints.requiresBatteryNotLow())
        assertFalse(infos[0].constraints.requiresStorageNotLow())
        wmReal.cancelUniqueWork(EvaluationNightScheduler.NIGHT).result.get(10, java.util.concurrent.TimeUnit.SECONDS)
    }
}
