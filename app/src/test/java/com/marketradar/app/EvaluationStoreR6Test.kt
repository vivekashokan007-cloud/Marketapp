package com.marketradar.app

import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.security.MessageDigest
import java.util.zip.GZIPOutputStream

/**
 * R6 (Codex R5 correction) deterministic fault-injection suite for the day_evaluation
 * storage contract, on the REAL EvaluationStore helpers (no mocks of the code under test).
 * SYNTHETIC data. Groups G1..G6 map 1:1 to the Codex test groups; G7 lives in
 * CloudRecoveryLargeInventoryTest (real CloudRecovery.runPass).
 */
class EvaluationStoreR6Test {
    @get:Rule val tmp = TemporaryFolder()
    private lateinit var dir: File
    private lateinit var jdir: File
    private val today = "2026-11-29"
    private val old = "2026-11-10"
    private val wallNow = System.currentTimeMillis()
    private val cfg = EvaluationStore.Config(sliceBytes = 64 * 1024, minSliceBytes = 16 * 1024, budgetMs = Long.MAX_VALUE / 4, lowDiskReserveBytes = 0)

    @Before fun setUp() {
        EvaluationStore.resetForTest()
        dir = tmp.newFolder("day_evaluation")
        jdir = tmp.newFolder("journal")
    }
    @After fun tearDown() { EvaluationStore.resetForTest() }

    // ---------------------------------------------------------------- helpers
    private fun json(rows: Int, seed: Int): ByteArray {
        val rnd = java.util.Random(seed.toLong())
        val sb = StringBuilder("[")
        for (i in 0 until rows) {
            if (i > 0) sb.append(',')
            sb.append("{\"id\":").append(i + 1).append(",\"seed\":").append(seed).append(",\"p\":\"")
            repeat(60 + rnd.nextInt(120)) { sb.append(('a' + rnd.nextInt(26))) }
            sb.append("\",\"v\":").append(rnd.nextDouble()).append('}')
        }
        return sb.append(']').toString().toByteArray()
    }
    private fun plainFile(fam: String = "snapshots", date: String = old) = File(dir, "${fam}_$date.json")
    private fun gzOf(p: File) = File(p.parentFile, p.name + ".gz")
    private fun tmpOf(p: File) = File(p.parentFile, p.name + EvaluationStore.TMP_SUFFIX)
    private fun journalOf(p: File) = File(jdir, p.name + EvaluationStore.JOURNAL_SUFFIX)
    private fun write(p: File, bytes: ByteArray, ageMs: Long = 72L * 3600_000L): File {
        p.writeBytes(bytes); p.setLastModified(wallNow - ageMs); return p
    }
    private fun writeGz(target: File, bytes: ByteArray) { GZIPOutputStream(target.outputStream()).use { it.write(bytes) } }
    private fun sha(b: ByteArray) = MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }
    private fun logical(p: File): ByteArray? = EvaluationStore.authoritative(p)?.let { f ->
        if (f.name.endsWith(".gz")) EvaluationStore.openGzipExact(f).use { it.readBytes() } else f.readBytes()
    }
    private fun run(c: EvaluationStore.Config = cfg, clock: () -> Long = { System.nanoTime() / 1_000_000 }, active: (String) -> Boolean = { false }) =
        EvaluationStore.Migrator.runOnce(dir, jdir, today, active, clock = clock, wallClockMs = { wallNow }, cfg = c)
    private fun runToIdle(max: Int = 500, c: EvaluationStore.Config = cfg, clock: () -> Long = { System.nanoTime() / 1_000_000 }): List<EvaluationStore.Report> {
        val out = mutableListOf<EvaluationStore.Report>()
        repeat(max) {
            val r = run(c, clock)
            out += r
            if (r.outcome == "IDLE" && (jdir.listFiles()?.isEmpty() != false)) return out
        }
        fail("did not reach IDLE: ${out.takeLast(5)}"); return out
    }
    private fun assertOnlyGz(p: File, expected: ByteArray) {
        assertFalse("plain must be gone", p.exists())
        assertTrue("gz present", gzOf(p).isFile)
        assertFalse("no temp", tmpOf(p).exists())
        assertFalse("no journal", journalOf(p).exists())
        assertArrayEquals(expected, EvaluationStore.openGzipExact(gzOf(p)).use { it.readBytes() })
    }
    private fun assertOnlyPlain(p: File, expected: ByteArray) {
        assertTrue("plain present", p.isFile)
        assertArrayEquals(expected, p.readBytes())
        assertFalse("no gz", gzOf(p).exists())
        assertFalse("no temp", tmpOf(p).exists())
        assertFalse("no journal", journalOf(p).exists())
    }
    /** What a new process starts with: no in-memory pins/epochs/baselines; files + journal persist. */
    private fun simulateRestart() { EvaluationStore.resetForTest() }
    private fun crashAt(point: String, nth: Int = 1) {
        var seen = 0
        EvaluationStore.Migrator.hooks = object : EvaluationStore.Hooks {
            override fun at(point0: String, basename: String) {
                if (point0 == point && ++seen == nth) throw EvaluationStore.SimulatedCrash(point)
            }
        }
    }
    private fun hookAt(point: String, nth: Int = 1, action: () -> Unit) {
        var seen = 0
        EvaluationStore.Migrator.hooks = object : EvaluationStore.Hooks {
            override fun at(point0: String, basename: String) { if (point0 == point && ++seen == nth) action() }
        }
    }

    // ================================================================ G1 new plain + old gz
    @Test fun g1_newerPlainBesideOlderGzIsAuthoritativeForEveryReaderAndIsNeverReplaced() {
        val p = plainFile()
        val oldBytes = json(400, 1)
        writeGz(gzOf(p), oldBytes)
        val newBytes = json(400, 2)
        write(p, newBytes)
        gzOf(p).setLastModified(wallNow + 3_600_000L) // gz NEWER by mtime: must not matter
        assertEquals(p, EvaluationStore.authoritative(p))
        assertArrayEquals(newBytes, EvaluationStore.openAuthoritativeReader(p)!!.use { it.readText() }.toByteArray())
        // Migrator: the gz has no journal -> superseded; plain kept, then migrated as NEW.
        val reports = runToIdle()
        assertTrue(reports.sumOf { it.abandoned } >= 1)
        assertOnlyGz(p, newBytes)
    }

    @Test fun g1_writerSupersedesOldGzBesidePlainUnderTheLock() {
        val p = plainFile("outcomes")
        writeGz(gzOf(p), json(50, 1))
        val newBytes = json(50, 9)
        write(p, newBytes)
        EvaluationStore.withWrite(dir, jdir, old) {
            assertFalse("superseded gz removed before caller code", gzOf(p).exists())
            assertArrayEquals(newBytes, p.readBytes())
        }
        assertOnlyPlain(p, newBytes)
    }

    // ================================================================ G2 exact hashing
    @Test fun g2_exactHashingNeverResolvesASiblingEvenForEqualSizeDifferentContents() {
        val p = plainFile()
        val a = "[{\"id\":1,\"v\":\"AAAA\"}]".toByteArray()
        val b = "[{\"id\":1,\"v\":\"BBBB\"}]".toByteArray()
        assertEquals(a.size, b.size)
        write(p, a); writeGz(gzOf(p), b)
        assertEquals(sha(a), EvaluationStore.sha256Plain(p))
        assertEquals(sha(b), EvaluationStore.sha256Gzip(gzOf(p)))
        assertEquals(b.size.toLong(), EvaluationStore.lengthGzip(gzOf(p)))
        assertEquals(a.size.toLong(), EvaluationStore.authoritativeLength(p))
        assertNotEquals(EvaluationStore.sha256Plain(p), EvaluationStore.sha256Gzip(gzOf(p)))
        // Migration of A never "matches" the stale B and never deletes A before its own verified gz exists.
        runToIdle()
        assertOnlyGz(p, a)
    }

    @Test fun g2_multiMemberGzipReaderVerifiesEveryMemberCrc() {
        val p = plainFile()
        val bytes = json(2_000, 3)
        write(p, bytes)
        runToIdle() // 64 KiB slices => many members
        val gz = gzOf(p)
        assertArrayEquals(bytes, EvaluationStore.openGzipExact(gz).use { it.readBytes() })
        // Flip one byte inside the deflate body of member 1: CRC/inflate must fail loudly.
        RandomAccessFile(gz, "rw").use { raf -> raf.seek(40); val b = raf.read(); raf.seek(40); raf.write(b xor 0x55) }
        assertThrows(IOException::class.java) { EvaluationStore.openGzipExact(gz).use { it.readBytes() } }
    }

    // ================================================================ G3 writer at each race point
    @Test fun g3a_writerPinnedBeforeEligibilityBlocksMigration() {
        val p = plainFile(); val bytes = json(800, 4); write(p, bytes)
        EvaluationStore.beginWrite(dir, jdir, old)
        val r = run()
        assertEquals("IDLE", r.outcome)
        assertOnlyPlain(p, bytes)
        EvaluationStore.endWrite(old)
        runToIdle()
        assertOnlyGz(p, bytes)
    }

    @Test fun g3b_writerDuringCompressionAbandonsTheMigrationAndKeepsItsNewPlain() {
        val p = plainFile(); write(p, json(1_500, 5))
        val newer = json(1_600, 6)
        hookAt("between_slices", 2) {
            EvaluationStore.withWrite(dir, jdir, old) { p.writeBytes(newer) }
        }
        val r = run()
        assertEquals("ABANDONED_BY_WRITER", r.outcome)
        assertOnlyPlain(p, newer)
    }

    @Test fun g3b_concurrentWriterMidSliceWaitsForTheSliceThenWinsFairly() {
        val p = plainFile(); write(p, json(3_000, 7))
        val newer = json(3_000, 8)
        var writer: Thread? = null
        hookAt("mid_slice", 3) {
            writer = Thread { EvaluationStore.withWrite(dir, jdir, old) { p.writeBytes(newer) } }.also { it.start() }
            Thread.sleep(200)
            assertTrue("writer must block while the slice holds the date lock", writer!!.isAlive)
        }
        val r = run()
        writer!!.join(10_000)
        assertFalse(writer!!.isAlive)
        assertTrue(r.outcome, r.outcome in setOf("DEFER_BUSY", "ABANDONED_BY_WRITER"))
        run()
        assertOnlyPlain(p, newer)
    }

    @Test fun g3c_writerAfterVerificationBeforeActivationWins() {
        val p = plainFile(); write(p, json(900, 9))
        val newer = json(950, 10)
        hookAt("after_verified") { EvaluationStore.withWrite(dir, jdir, old) { p.writeBytes(newer) } }
        val r = run()
        assertEquals("ABANDONED_BY_WRITER", r.outcome)
        assertOnlyPlain(p, newer)
    }

    @Test fun g3d_writerArrivingJustBeforeActivationOrRemovalIsSerializedAndSeesTheSameData() {
        for (point in listOf("before_activate", "before_remove")) {
            EvaluationStore.resetForTest()
            val p = plainFile(date = "2026-11-0" + (if (point == "before_activate") "3" else "4"))
            val original = json(700, 11); write(p, original)
            val seenByWriter = arrayOfNulls<ByteArray>(1)
            var writer: Thread? = null
            hookAt(point) {
                writer = Thread {
                    EvaluationStore.withWrite(dir, jdir, p.name.substringAfter("_").removeSuffix(".json")) { seenByWriter[0] = p.readBytes() }
                }.also { it.start() }
                Thread.sleep(200)
                assertTrue("$point: writer blocked by the activation critical section", writer!!.isAlive)
            }
            val r = run()
            assertEquals(point, "DONE", r.outcome)
            writer!!.join(10_000)
            assertArrayEquals("$point: writer restored the identical generation", original, seenByWriter[0])
            assertOnlyPlain(p, original) // writer's pin restored plain; gz superseded
        }
    }

    @Test fun g3e_unpinnedSourceChangeIsCaughtByTheStatSignature() {
        val p = plainFile(); write(p, json(1_500, 12))
        val newer = json(1_700, 13)
        hookAt("between_slices", 2) { p.writeBytes(newer) } // bypasses pins (defence in depth)
        val r = run()
        assertEquals("ABANDONED", r.outcome)
        assertOnlyPlain(p, newer)
    }

    // ================================================================ G4 restart / faults
    @Test fun g4_crashAtEveryPhaseRecoversIdempotentlyWithoutEverLosingTheLogicalFile() {
        val points = listOf(
            "after_journal_create" to 1, "mid_slice" to 2, "after_slice_commit" to 2, "after_verified" to 1,
            "before_activate" to 1, "after_rename" to 1, "after_activated" to 1, "before_remove" to 1, "after_remove" to 1
        )
        points.forEachIndexed { i, (point, nth) ->
            EvaluationStore.resetForTest()
            val p = plainFile(date = "2026-10-%02d".format(i + 1))
            val bytes = json(1_200, 100 + i)
            write(p, bytes)
            crashAt(point, nth)
            assertThrows(point, EvaluationStore.SimulatedCrash::class.java) { run() }
            assertArrayEquals("logical content intact right after crash at $point", bytes, logical(p))
            simulateRestart()
            runToIdle()
            assertOnlyGz(p, bytes)
            // Idempotent: further runs change nothing.
            assertEquals("IDLE", run().outcome)
            assertOnlyGz(p, bytes)
        }
    }

    @Test fun g4_changedSourceAfterCrashIsKeptAndTheStaleTempDropped() {
        val p = plainFile(); write(p, json(1_200, 20))
        crashAt("after_slice_commit", 2)
        assertThrows(EvaluationStore.SimulatedCrash::class.java) { run() }
        val newer = json(1_250, 21); write(p, newer)
        simulateRestart()
        val r = run()
        assertEquals("ABANDONED", r.outcome)
        assertOnlyPlain(p, newer)
        runToIdle(); assertOnlyGz(p, newer)
    }

    @Test fun g4_corruptAndTruncatedCandidatesAreRejected() {
        // corrupt verified temp
        val p = plainFile(); val bytes = json(1_200, 22); write(p, bytes)
        crashAt("after_verified")
        assertThrows(EvaluationStore.SimulatedCrash::class.java) { run() }
        RandomAccessFile(tmpOf(p), "rw").use { raf -> raf.seek(30); val b = raf.read(); raf.seek(30); raf.write(b xor 0x33) }
        simulateRestart()
        assertEquals("ABANDONED", run().outcome)
        assertOnlyPlain(p, bytes)
        // truncated temp during compression
        crashAt("after_slice_commit", 2)
        assertThrows(EvaluationStore.SimulatedCrash::class.java) { run() }
        RandomAccessFile(tmpOf(p), "rw").use { it.setLength(it.length() - 10) }
        simulateRestart()
        assertEquals("ABANDONED", run().outcome)
        assertOnlyPlain(p, bytes)
        // corrupt gz after activation (both present): plain stays, bad gz dropped
        crashAt("after_activated")
        assertThrows(EvaluationStore.SimulatedCrash::class.java) { run() }
        RandomAccessFile(gzOf(p), "rw").use { raf -> raf.seek(30); val b = raf.read(); raf.seek(30); raf.write(b xor 0x11) }
        simulateRestart()
        assertEquals("ABANDONED", run().outcome)
        assertOnlyPlain(p, bytes)
        runToIdle(); assertOnlyGz(p, bytes)
    }

    @Test fun g4_corruptGzOnlyGenerationFailsTruthfullyAndIsNeverDeleted() {
        val p = plainFile("chain_filtered_v3")
        writeGz(gzOf(p), json(300, 23))
        RandomAccessFile(gzOf(p), "rw").use { it.setLength(it.length() - 9) } // truncated trailer
        val e = assertThrows(IOException::class.java) { EvaluationStore.beginWrite(dir, jdir, old) }
        assertTrue(e.message!!.startsWith("EVAL_STORAGE_RESTORE_FAILED"))
        assertTrue(gzOf(p).exists()); assertFalse(p.exists())
        assertFalse(File(dir, p.name + EvaluationStore.RESTORE_SUFFIX).exists())
        assertEquals(0, EvaluationStore.pins(old))
    }

    @Test fun g4_malformedOrStaleJournalsAreDiscardedWithStrictNameValidation() {
        val outside = File(tmp.root, "outside.json").apply { writeText("keep") }
        val p = plainFile(); val bytes = json(300, 24); write(p, bytes)
        File(jdir, p.name + ".journal").writeText("garbage\u0000\u0001")
        File(jdir, "snapshots_2026-11-11.json.journal").writeText(
            "schema=${EvaluationStore.JOURNAL_SCHEMA}\nbasename=../outside.json\nstate=ACTIVATED\n")
        File(jdir, "teacher_research_2026-11-10.json.journal").writeText("schema=${EvaluationStore.JOURNAL_SCHEMA}\n")
        File(jdir, "outcomes_2026-11-12.json.journal").writeText( // stale: source gone
            "schema=${EvaluationStore.JOURNAL_SCHEMA}\nbasename=outcomes_2026-11-12.json\nstate=COMPRESSING\nsrc_signature=1|2|3\n" +
                "src_size=10\nslice_bytes=65536\nnext_verify=0\nslice_count=0\ntotal_sha256=\n")
        val teacher = write(File(dir, "teacher_research_2026-11-10.json"), "{\"ok\":true}".toByteArray())
        runToIdle()
        assertEquals("keep", outside.readText())
        assertTrue(teacher.exists()); assertFalse(gzOf(teacher).exists()) // teacher_research is never migrated
        assertOnlyGz(p, bytes)
        assertEquals(0, jdir.listFiles()!!.size)
    }

    @Test fun g4_failedRenameKeepsPlainAndRetries() {
        val p = plainFile(); val bytes = json(800, 25); write(p, bytes)
        var fails = 1
        EvaluationStore.ops = object : EvaluationStore.FileOps by EvaluationStore.RealFileOps {
            override fun atomicMove(from: File, to: File) {
                if (fails-- > 0) throw java.nio.file.AtomicMoveNotSupportedException(from.path, to.path, "simulated")
                EvaluationStore.RealFileOps.atomicMove(from, to)
            }
        }
        val r = run()
        assertEquals("DEFER_RENAME_FAILED", r.outcome)
        assertEquals(1, r.errors)
        assertArrayEquals(bytes, p.readBytes()); assertFalse(gzOf(p).exists())
        runToIdle(); assertOnlyGz(p, bytes)
    }

    @Test fun g4_failedSourceRemovalLeavesPlainAuthoritativeThenCompletesAfterRestart() {
        val p = plainFile(); val bytes = json(800, 26); write(p, bytes)
        var fails = 1
        EvaluationStore.ops = object : EvaluationStore.FileOps by EvaluationStore.RealFileOps {
            override fun delete(f: File): Boolean = if (f == p && fails-- > 0) false else EvaluationStore.RealFileOps.delete(f)
        }
        val r = run()
        assertEquals("DEFER_REMOVE_FAILED", r.outcome)
        assertTrue(p.isFile && gzOf(p).isFile)
        assertEquals(p, EvaluationStore.authoritative(p))
        val ops = EvaluationStore.ops
        simulateRestart(); EvaluationStore.ops = ops
        runToIdle(); assertOnlyGz(p, bytes)
    }

    @Test fun g4_lowDiskDefersAndEnospcMidSliceTruncatesBackToTheLastMember() {
        val p = plainFile(); val bytes = json(1_500, 27); write(p, bytes)
        var space = 0L
        var enospc = 0
        EvaluationStore.ops = object : EvaluationStore.FileOps by EvaluationStore.RealFileOps {
            override fun usableSpace(dir: File) = space
            override fun beforeWrite(target: File, bytes: Long) { if (enospc-- > 0) throw IOException("ENOSPC (simulated)") }
        }
        val low = cfg.copy(lowDiskReserveBytes = 1024)
        assertEquals("DEFER_LOW_DISK", run(low).outcome)
        assertFalse(journalOf(p).exists())
        space = Long.MAX_VALUE
        crashAt("after_slice_commit", 2)
        assertThrows(EvaluationStore.SimulatedCrash::class.java) { run(low) }
        EvaluationStore.Migrator.hooks = null
        val committed = tmpOf(p).length()
        enospc = 1
        val r = run(low)
        assertEquals("DEFER_IO", r.outcome)
        assertEquals(committed, tmpOf(p).length())
        assertArrayEquals(bytes, p.readBytes())
        runToIdle(c = low); assertOnlyGz(p, bytes)
    }

    // ================================================================ G5 large file under the budget
    @Test fun g5_fileLargerThanManySlicesCompletesAcrossBoundedRunsWithDeadlinePauses() {
        val p = plainFile(); val bytes = json(40_000, 30); write(p, bytes) // ~5 MiB
        assertTrue(bytes.size > 20 * 64 * 1024)
        var ticks = 0L
        val clock = { ticks++ } // one tick per deadline check (every <= 64 KiB)
        val c = cfg.copy(sliceBytes = 256 * 1024, minSliceBytes = 64 * 1024, budgetMs = 12)
        val reports = runToIdle(max = 2_000, c = c, clock = clock)
        val runs = reports.size
        val hits = reports.sumOf { it.deadlineHits }
        val inBytes = reports.sumOf { it.bytesCompressedIn }
        println("R6_MEASURE scenario=g5_sliced file_bytes=${bytes.size} runs=$runs deadline_hits=$hits compressed_in=$inBytes " +
            "verified=${reports.sumOf { it.bytesVerified }} max_checks_per_run=${c.budgetMs}")
        assertTrue("multiple bounded runs", runs > 10)
        assertTrue("deadline pauses happened", hits > 0)
        assertTrue("every run bounded by the budget in checks", reports.all { it.elapsedMs <= c.budgetMs + 2 })
        assertTrue("bounded rework (<= 3x source bytes compressed in total)", inBytes <= 3L * bytes.size)
        assertOnlyGz(p, bytes)
    }

    @Test fun g5_sliceThatCannotFitTheBudgetShrinksAdaptivelyAndStillProgresses() {
        val p = plainFile(); val bytes = json(12_000, 31); write(p, bytes)
        var ticks = 0L
        val c = cfg.copy(sliceBytes = 1024 * 1024, minSliceBytes = 64 * 1024, budgetMs = 10)
        val reports = runToIdle(max = 2_000, c = c, clock = { ticks++ })
        assertTrue(reports.take(3).all { it.deadlineHits > 0 })
        assertOnlyGz(p, bytes)
    }

    @Test fun g5_realClockEightSecondBudgetOnAFileLargerThanOneSlice() {
        val p = plainFile(); val bytes = ByteArray(24 * 1024 * 1024).also { b ->
            val rnd = java.util.Random(5); for (i in b.indices) b[i] = (if (i % 7 == 0) 32 + rnd.nextInt(90) else 97 + (i % 13)).toByte()
        }
        write(p, bytes)
        val c = cfg.copy(sliceBytes = 4 * 1024 * 1024, minSliceBytes = 256 * 1024, budgetMs = 8_000)
        val t0 = System.nanoTime()
        val reports = runToIdle(max = 50, c = c)
        val wall = (System.nanoTime() - t0) / 1_000_000
        println("R6_MEASURE scenario=g5_real_budget file_bytes=${bytes.size} runs=${reports.size} wall_ms=$wall " +
            "per_run_ms=${reports.map { it.elapsedMs }} gz_bytes=${gzOf(p).length()}")
        assertTrue(reports.all { it.elapsedMs <= 8_000 + 1_500 })
        assertOnlyGz(p, bytes)
        val shortBudget = cfg.copy(sliceBytes = 4 * 1024 * 1024, minSliceBytes = 256 * 1024, budgetMs = 150)
        val p2 = plainFile("outcomes"); write(p2, bytes)
        val r2 = runToIdle(max = 2_000, c = shortBudget)
        println("R6_MEASURE scenario=g5_real_short_budget runs=${r2.size} deadline_hits=${r2.sumOf { it.deadlineHits }} max_run_ms=${r2.maxOf { it.elapsedMs }}")
        assertTrue(r2.size > 2)
        assertTrue(r2.all { it.elapsedMs <= 150 + 1_000 })
        assertOnlyGz(p2, bytes)
    }

    // ================================================================ G6 caller paths
    @Test fun g6_coldGzReadAndWriterRestoreSatisfyEveryExistsGateAndCounter() {
        val snap = plainFile("snapshots"); val chain = plainFile("chain_filtered_v3"); val outs = plainFile("outcomes")
        val complete = File(dir, "chain_filtered_v3_$old.complete").apply { writeText("ok") } // real marker name (MarketMLService.evaluationPrepareCompletePath)
        val sb = json(500, 40); val cb = json(500, 41); val ob = json(500, 42)
        write(snap, sb); write(chain, cb); write(outs, ob)
        runToIdle()
        listOf(snap to sb, chain to cb, outs to ob).forEach { (f, b) -> assertOnlyGz(f, b) }
        assertTrue("completion marker is never migrated", complete.exists())
        // Cold read (NativeBridge.loadLocalSavedSnapshots path): read pin + authoritative reader.
        val cold = EvaluationStore.withRead(old) { EvaluationStore.openAuthoritativeReader(snap)!!.use { org.json.JSONArray(it.readText()) } }
        assertEquals(500, cold.length())
        assertEquals(sb.size.toLong(), EvaluationStore.authoritativeLength(snap))
        // Rerun (MarketMLService.runDayEvaluation / metrics / NativeBridge rebuild path): writer pin.
        EvaluationStore.withWrite(dir, jdir, old) {
            // ensureEvaluationInputFiles gates, verbatim shape:
            assertTrue(snap.exists() && complete.exists() && snap.length() > 0L)
            assertTrue(chain.exists())
            assertTrue(outs.exists())
            assertEquals(500, org.json.JSONArray(outs.readText()).length()) // countJsonArrayFile equivalent
            outs.writeBytes(json(510, 43)) // rerun rewrites outcomes
        }
        assertOnlyPlain(snap, sb); assertOnlyPlain(chain, cb)
        assertEquals(510, org.json.JSONArray(outs.readText()).length())
        assertFalse("no stale duplicate regrows", gzOf(outs).exists())
        // Later migration compresses the NEW generation, never the old one.
        outs.setLastModified(wallNow - 72L * 3600_000L); snap.setLastModified(wallNow - 72L * 3600_000L); chain.setLastModified(wallNow - 72L * 3600_000L)
        runToIdle()
        assertEquals(510, org.json.JSONArray(String(EvaluationStore.openGzipExact(gzOf(outs)).use { it.readBytes() })).length())
    }

    @Test fun g6_eligibilityExcludesRecentActiveCoolingAndTeacherFiles() {
        write(plainFile(date = "2026-11-25"), json(10, 1))          // < 7 days old
        write(plainFile(date = "2026-11-01"), json(10, 2), ageMs = 3_600_000L) // touched 1 h ago
        write(plainFile("outcomes", "2026-11-02"), json(10, 3))      // active session
        write(File(dir, "teacher_research_2026-11-01.json"), "{}".toByteArray())
        write(File(dir, "outcomes_2026-11-03.json.abc.retained"), json(10, 4))
        write(File(dir, "outcomes_2026-11-03.json.metrics.validated.json"), json(10, 5))
        val r = run(active = { it == "2026-11-02" })
        assertEquals("IDLE", r.outcome)
        assertEquals(0, r.pendingEligible)
        assertEquals(0, dir.listFiles()!!.count { it.name.endsWith(".gz") })
    }
}
