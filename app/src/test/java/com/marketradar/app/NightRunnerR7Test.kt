package com.marketradar.app

import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.MessageDigest
import java.time.LocalDateTime
import java.time.ZoneId
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * R7 night-window execution on the REAL EvaluationStore core (no mocks of the code under test).
 * Fake monotonic + wall clocks; SYNTHETIC data. Covers the Codex R6-night test list for the runner.
 */
class NightRunnerR7Test {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var dir: File
    private lateinit var jdir: File
    private val ist = ZoneId.of("Asia/Kolkata")
    private fun at(s: String) = LocalDateTime.parse(s).atZone(ist).toInstant().toEpochMilli()
    private val old = "2026-11-10"
    private val cfg = EvaluationStore.Config(sliceBytes = 256 * 1024, minSliceBytes = 64 * 1024, budgetMs = Long.MAX_VALUE / 4, lowDiskReserveBytes = 0)

    // Fake clocks: every monotonic read costs 1 ms; wall = base + monotonic unless forced closed.
    private var el = 0L
    private var wallBase = 0L
    private var forcedWall: Long? = null
    private val elapsed: () -> Long = { el += 1; el }
    private val wall: () -> Long = { forcedWall ?: (wallBase + el) }
    private val sleeps = mutableListOf<Long>()
    private val sleep: (Long) -> Unit = { ms -> sleeps += ms; el += ms }

    @Before fun setUp() { EvaluationStore.resetForTest(); dir = tmp.newFolder("day_evaluation"); jdir = tmp.newFolder("journal") }
    @After fun tearDown() { EvaluationStore.resetForTest() }

    private fun json(rows: Int, seed: Int): ByteArray {
        val rnd = java.util.Random(seed.toLong()); val sb = StringBuilder("[")
        for (i in 0 until rows) {
            if (i > 0) sb.append(','); sb.append("{\"id\":").append(i + 1).append(",\"p\":\"")
            repeat(60 + rnd.nextInt(120)) { sb.append('a' + rnd.nextInt(26)) }
            sb.append("\",\"v\":").append(rnd.nextDouble()).append('}')
        }
        return sb.append(']').toString().toByteArray()
    }
    private fun plain(fam: String = "snapshots", date: String = old) = File(dir, "${fam}_$date.json")
    private fun write(f: File, b: ByteArray, mtime: Long = at("2026-11-11T10:00:00")) = f.also { it.writeBytes(b); it.setLastModified(mtime) }
    private fun gz(f: File) = File(f.path + ".gz")
    private fun jf(f: File) = File(jdir, f.name + EvaluationStore.JOURNAL_SUFFIX)
    private fun journal(f: File) = EvaluationStore.Journal.load(jf(f), f.name)
    private fun sha(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }
    private fun session(stopped: () -> Boolean = { false }, safety: () -> String? = { null }, c: EvaluationStore.Config = cfg,
                        active: (String) -> Boolean = { false }, sessionMs: Long = NightRunner.SESSION_MS) =
        NightRunner.runSession(dir, jdir, active, elapsed, wall, stopped, safety, sleep, sessionMs, c)
    private fun hooks(f: (String, String) -> Unit) { EvaluationStore.Migrator.hooks = object : EvaluationStore.Hooks { override fun at(point: String, basename: String) = f(point, basename) } }
    private fun big() = json(9000, 7).also { assertTrue(it.size > 1_200_000) }

    @Test fun outsideWindowTouchesNothingIncluding205959() {
        val bytes = json(800, 1); val p = write(plain(), bytes)
        for (t in listOf("2026-11-29T20:59:59", "2026-11-29T07:00:00", "2026-11-29T12:00:00")) {
            el = 0; wallBase = at(t)
            val r = session()
            assertEquals(t, "PAUSED_WINDOW", r.outcome); assertEquals(0, r.runs); assertEquals(0, r.migrated)
            assertArrayEquals(bytes, p.readBytes()); assertFalse(gz(p).exists()); assertTrue(jdir.listFiles()!!.isEmpty())
        }
    }

    @Test fun opensAt2100AndAtMidnightAndMigrates() {
        for ((t, seed) in listOf("2026-11-29T21:00:00" to 2, "2026-11-30T00:00:00" to 3, "2026-11-30T06:59:00" to 4)) {
            val p = write(plain(date = "2026-11-0$seed"), json(600, seed)); val orig = p.readBytes()
            el = 0; wallBase = at(t)
            val r = session()
            assertEquals(t, "EMPTY", r.outcome); assertEquals(1, r.migrated)
            assertFalse(p.exists()); assertArrayEquals(orig, EvaluationStore.openGzipExact(gz(p)).use { it.readBytes() })
            assertEquals(orig.size.toLong() - gz(p).length(), r.bytesSaved)
            assertTrue(r.stats!!.queueEmpty)
        }
    }

    @Test fun longFileCrossing0700PausesKeepsProgressThenResumesNextNightWithoutRestart() {
        val bytes = big(); val p = write(plain(), bytes); val size = bytes.size.toLong()
        wallBase = at("2026-11-30T06:59:59"); var commits = 0
        hooks { pt, _ -> if (pt == "after_slice_commit" && ++commits == 2) forcedWall = at("2026-11-30T07:00:00") }
        val r1 = session()
        assertEquals("PAUSED_WINDOW", r1.outcome); assertEquals(0, r1.deadlineHits); assertEquals(0, r1.migrated)
        val j1 = journal(p)!!
        assertEquals(EvaluationStore.Journal.COMPRESSING, j1.state); assertEquals(2, j1.slices.size)
        assertEquals(256 * 1024, j1.sliceBytes)                                   // pause never shrinks slices
        assertEquals(2L * 256 * 1024, j1.srcDone()); assertEquals(r1.bytesIn, j1.srcDone())
        assertArrayEquals(bytes, p.readBytes()); assertFalse(gz(p).exists())       // plain authoritative
        assertEquals(j1.compDone(), File(p.path + EvaluationStore.TMP_SUFFIX).length())
        // Daytime attempt and a process restart change nothing.
        EvaluationStore.Migrator.hooks = null; EvaluationStore.Migrator.resetForTest(); forcedWall = at("2026-11-30T12:00:00")
        assertEquals("PAUSED_WINDOW", session().outcome); assertEquals(j1.srcDone(), journal(p)!!.srcDone())
        // Next night resumes from the journal: total compressed input == file size (never from byte zero).
        forcedWall = null; el = 0; wallBase = at("2026-11-30T21:00:00")
        val r2 = session()
        assertEquals("EMPTY", r2.outcome); assertEquals(1, r2.migrated)
        assertEquals(size - j1.srcDone(), r2.bytesIn); assertEquals(size, r1.bytesIn + r2.bytesIn)
        assertFalse(p.exists()); assertArrayEquals(bytes, EvaluationStore.openGzipExact(gz(p)).use { it.readBytes() })
        assertTrue(r2.bytesSaved > 0)
    }

    @Test fun cutoffBeforeActivationKeepsVerifiedAndPlain() {
        val bytes = json(1500, 5); val p = write(plain(), bytes)
        wallBase = at("2026-11-30T06:58:00")
        hooks { pt, _ -> if (pt == "before_activate") forcedWall = at("2026-11-30T07:00:00") }
        val r = session()
        assertEquals("PAUSED_WINDOW", r.outcome)
        assertEquals(EvaluationStore.Journal.VERIFIED, journal(p)!!.state)
        assertArrayEquals(bytes, p.readBytes()); assertFalse(gz(p).exists())
        assertEquals(p, EvaluationStore.authoritative(p))
        EvaluationStore.Migrator.hooks = null; forcedWall = null; el = 0; wallBase = at("2026-11-30T21:00:00")
        assertEquals("EMPTY", session().outcome); assertFalse(p.exists())
        assertArrayEquals(bytes, EvaluationStore.openGzipExact(gz(p)).use { it.readBytes() })
    }

    @Test fun cutoffAfterRenameKeepsBothCopiesPlainAuthoritativeAndFinishesNextNight() {
        val bytes = json(1500, 6); val p = write(plain(), bytes)
        wallBase = at("2026-11-30T06:58:00")
        hooks { pt, _ -> if (pt == "after_activated") forcedWall = at("2026-11-30T07:00:00") }
        val r = session()
        assertEquals("PAUSED_WINDOW", r.outcome); assertEquals(0, r.migrated)
        assertEquals(EvaluationStore.Journal.ACTIVATED, journal(p)!!.state)
        assertTrue(p.isFile); assertTrue(gz(p).isFile); assertEquals(p, EvaluationStore.authoritative(p))
        EvaluationStore.Migrator.hooks = null; forcedWall = null; el = 0; wallBase = at("2026-11-30T21:00:00")
        val r2 = session()
        assertEquals("EMPTY", r2.outcome); assertEquals(1, r2.migrated); assertFalse(p.exists())
        assertArrayEquals(bytes, EvaluationStore.openGzipExact(gz(p)).use { it.readBytes() })
    }

    @Test fun writerHoldingThePinAtCutoffWinsAndRunnerPauses() {
        val bytes = json(800, 8); val p = write(plain(), bytes)
        val hold = CountDownLatch(1); val held = CountDownLatch(1)
        val t = Thread { EvaluationStore.withWrite(dir, jdir, old, {}) { held.countDown(); hold.await(10, TimeUnit.SECONDS) } }
        t.start(); assertTrue(held.await(5, TimeUnit.SECONDS))
        try {
            wallBase = at("2026-11-30T06:59:55")
            val r = session()
            // Pinned file is busy (never an immediate re-wake); the window closes before anything changes.
            assertTrue(r.outcome, r.outcome == "DEFERRED" || r.outcome == "PAUSED_WINDOW")
            if (r.outcome == "DEFERRED") assertEquals("BUSY", r.reason)
            assertEquals(0, r.migrated); assertArrayEquals(bytes, p.readBytes()); assertFalse(gz(p).exists())
            assertEquals(1, r.stats!!.busyFiles); assertFalse(r.stats!!.queueEmpty)
        } finally { hold.countDown(); t.join(5000) }
        // Writer inside a journal: mid-file journal + writer at cutoff => abandoned in favour of the writer.
        var commits = 0
        hooks { pt, _ -> if (pt == "after_slice_commit" && ++commits == 1) forcedWall = at("2026-11-30T07:00:00") }
        val q = write(plain(date = "2026-11-09"), big()); val qb = q.readBytes()
        forcedWall = null; el = 0; wallBase = at("2026-11-30T06:59:00")
        assertEquals("PAUSED_WINDOW", session().outcome); assertNotNull(journal(q))
        EvaluationStore.withWrite(dir, jdir, "2026-11-09", {}) { q.appendBytes(" ".toByteArray()) }
        assertNull(journal(q)); assertArrayEquals(qb + " ".toByteArray(), q.readBytes())
    }

    @Test fun cloudPassHoldingTheGuardDefersActivationKeepingVerified() {
        val bytes = json(1200, 9); val p = write(plain(), bytes)
        val hold = CountDownLatch(1); val held = CountDownLatch(1)
        val t = Thread { EvaluationStore.inventoryGuard.readLock().lock(); try { held.countDown(); hold.await(10, TimeUnit.SECONDS) } finally { EvaluationStore.inventoryGuard.readLock().unlock() } }
        t.start(); assertTrue(held.await(5, TimeUnit.SECONDS))
        try {
            wallBase = at("2026-11-29T23:00:00")
            val r = session()
            assertEquals("DEFERRED", r.outcome); assertEquals("CLOUD_PASS", r.reason)
            assertEquals(EvaluationStore.Journal.VERIFIED, journal(p)!!.state); assertArrayEquals(bytes, p.readBytes())
            assertEquals(NightRunner.MAX_BUSY_IN_ROW, r.runs)
            assertTrue(sleeps.all { it >= NightRunner.MIN_SLEEP_MS })
        } finally { hold.countDown(); t.join(5000) }
        assertEquals("EMPTY", session().outcome); assertFalse(p.exists())
    }

    @Test fun safetyGatesTakePrecedenceBeforeAnyRun() {
        val bytes = json(500, 10); val p = write(plain(), bytes)
        wallBase = at("2026-11-29T22:00:00")
        for (g in listOf("MARKET_OPEN", "RESTORE_PENDING", "THERMAL")) {
            val r = session(safety = { g })
            assertEquals("DEFERRED", r.outcome); assertEquals(g, r.reason); assertEquals(0, r.runs)
        }
        assertArrayEquals(bytes, p.readBytes()); assertTrue(jdir.listFiles()!!.isEmpty())
    }

    @Test fun osStopDozeOrConstraintLossPausesDurablyAndResumes() {
        val bytes = big(); val p = write(plain(), bytes)
        wallBase = at("2026-11-29T23:00:00"); var stop = false; var commits = 0
        hooks { pt, _ -> if (pt == "after_slice_commit" && ++commits == 3) stop = true }
        val r = session(stopped = { stop })
        assertEquals("PAUSED_STOPPED", r.outcome); assertEquals(0, r.deadlineHits)
        val done = journal(p)!!.srcDone(); assertEquals(3L * 256 * 1024, done)
        assertEquals("SYSTEM", NightPlanner.afterSession(r.outcome, wall(), null).kind) // OS reschedules; not "completed"
        EvaluationStore.Migrator.hooks = null; EvaluationStore.Migrator.resetForTest()
        val r2 = session()
        assertEquals("EMPTY", r2.outcome); assertEquals(bytes.size.toLong() - done, r2.bytesIn)
    }

    @Test fun crashInsideWindowThenRestartResumesFromJournal() {
        val bytes = big(); val p = write(plain(), bytes)
        wallBase = at("2026-11-29T23:00:00"); var commits = 0
        hooks { pt, _ -> if (pt == "after_slice_commit" && ++commits == 2) throw EvaluationStore.SimulatedCrash(pt) }
        try { session(); fail("expected crash") } catch (_: EvaluationStore.SimulatedCrash) { }
        val done = journal(p)!!.srcDone(); assertEquals(2L * 256 * 1024, done)
        EvaluationStore.Migrator.hooks = null; EvaluationStore.Migrator.resetForTest()
        val r = session()
        assertEquals("EMPTY", r.outcome); assertEquals(bytes.size.toLong() - done, r.bytesIn)
        assertArrayEquals(bytes, EvaluationStore.openGzipExact(gz(p)).use { it.readBytes() })
    }

    @Test fun emptyQueueReportsExplicitExclusionsAndNextEligible() {
        // Recent snapshot (date within 7 IST days) and a freshly written old file: excluded, not eligible.
        val recent = write(plain(date = "2026-11-27"), json(200, 11), mtime = at("2026-11-28T09:00:00"))
        val warm = write(plain(fam = "outcomes", date = old), json(200, 12), mtime = at("2026-11-29T20:00:00"))
        File(dir, "teacher_research_$old.json").writeText("[]")           // never migratable, never counted
        wallBase = at("2026-11-29T22:00:00")
        val r = session()
        assertEquals("EMPTY", r.outcome); assertEquals(0, r.migrated)
        val s = r.stats!!
        assertTrue(s.queueEmpty); assertEquals(0, s.eligibleFiles); assertEquals(2, s.waitingFiles)
        assertEquals(recent.length() + warm.length(), s.waitingBytes)
        assertEquals(at("2026-12-01T20:00:00"), s.nextEligibleAtMs)          // warm: mtime + 48 h
        val plan = NightPlanner.afterSession("EMPTY", wall(), s.nextEligibleAtMs)
        assertEquals(at("2026-12-01T21:00:00"), plan.runAtMs)                // first window at/after it; no wakeups before
        assertTrue(recent.exists() && warm.exists())
        // Nothing at all: no wakeup.
        recent.delete(); warm.delete()
        val r2 = session(); assertEquals("EMPTY", r2.outcome); assertNull(r2.stats!!.nextEligibleAtMs)
        assertEquals("NONE", NightPlanner.afterSession("EMPTY", wall(), null).kind)
    }

    @Test fun sessionWithoutProgressBacksOffInsteadOfChaining() {
        write(plain(), big())
        wallBase = at("2026-11-29T22:00:00")
        val r = session(c = cfg.copy(budgetMs = 1), sessionMs = 30_000)   // infeasible budget: no slice can commit
        assertEquals("DEFERRED", r.outcome); assertEquals("NO_PROGRESS", r.reason); assertEquals(0L, r.bytesIn)
        assertEquals(wall() + NightPlanner.DEFER_RETRY_MS, NightPlanner.afterSession(r.outcome, wall(), null).runAtMs)
        assertTrue(sleeps.all { it >= NightRunner.MIN_SLEEP_MS })
    }

    @Test fun dutyCycleSleepsAtLeastElapsedAndSessionCapContinues() {
        repeat(3) { i -> write(plain(date = "2026-11-0${i + 1}"), json(3000, 20 + i)) }
        wallBase = at("2026-11-29T21:30:00")
        val small = cfg.copy(budgetMs = 40)
        val r = session(c = small, sessionMs = 5_000)
        assertEquals("CONTINUE", r.outcome); assertEquals("session_cap", r.reason)
        assertTrue(r.runs >= 2); assertTrue(sleeps.isNotEmpty())
        assertTrue(sleeps.all { it >= NightRunner.MIN_SLEEP_MS }); assertTrue(r.sleptMs >= r.activeMs)
        el = 0; sleeps.clear()
        var guard = 0; var last: NightRunner.SessionResult
        do { last = session(c = small); guard++ } while (last.outcome == "CONTINUE" && guard < 50)
        assertEquals("EMPTY", last.outcome)
        assertTrue(sleeps.all { it >= NightRunner.MIN_SLEEP_MS })
    }
}
