package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.security.MessageDigest
import java.time.LocalDate
import java.time.LocalDateTime
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * post-b549 regression for Codex's "b549 post-update bridge stall findings": `getResearchCollectorStatus()` used to
 * reconcile and scan under the collector lock on the JavaScript bridge thread. These tests drive the REAL ResearchCollector
 * with representative data (a full 78-slot day of 131-strike chains and envelopes, two reconciled earlier sessions) and
 * prove: with the collector lock held the getter still returns promptly (and the OLD pattern provably blocks), the getter
 * does no file work and never reconciles, refresh is single-flight and rate-limited however often the PWA renders,
 * staleness and failure are stated honestly, data changes invalidate the snapshot, and background refresh still advances
 * once the lock is free. They run on a JVM, not a device: they do not prove the phone's white screen is cured.
 */
class ResearchStatusSnapshotTest {
    private lateinit var dir: File
    private val S0 = "2026-10-20"   // Tuesday: reconciled, never captured
    private val S1 = "2026-10-22"   // Thursday: the full captured day
    private fun ms(day: String, h: Int, m: Int, s: Int = 0): Long =
        LocalDateTime.of(LocalDate.parse(day), java.time.LocalTime.of(h, m, s)).atZone(ResearchCalendar.IST).toInstant().toEpochMilli()

    private fun chain(index: String, expiry: String, n: Int, base: Int, step: Int): JSONObject {
        val data = JSONArray()
        for (i in 0 until n) {
            val k = base + i * step
            fun leg(t: String) = JSONObject().put("instrument_key", "NSE_FO|${index}${expiry.replace("-", "")}$k$t")
                .put("market_data", JSONObject().put("ltp", 101.5).put("bid_price", 101.0).put("ask_price", 102.0).put("oi", 12345))
            data.put(JSONObject().put("strike_price", k.toDouble()).put("expiry", expiry).put("call_options", leg("CE")).put("put_options", leg("PE")))
        }
        return JSONObject().put("status", "success").put("data", data)
    }

    private val raw = JSONObject().put("schema", "research_m0_raw_forecast_v1").put("status", "NEUTRAL").put("direction", "NEUTRAL")
        .put("confidence", 41.0).put("horizon", "UNDECLARED").put("brain_version", "2.6.85")
        .put("raw", JSONObject().put("action", "WAIT").put("strategy", JSONObject.NULL).put("direction", "NEUTRAL")
            .put("market_direction", "NEUTRAL").put("confidence", 41).put("market_confidence", 41)
            .put("market_bull_score", 1.2).put("market_bear_score", 1.1).put("market_view_status", "AVAILABLE")
            .put("market_view_source", "synthesize_verdict_score_rule_v1").put("market_direction_scope", "COMBINED_NF_BNF_CONTEXT"))

    /** A full captured day (78 slots, chains + envelopes) plus earlier reconciled sessions: the evidence the status scan walks. */
    private fun buildRepresentativeData() {
        ResearchCollector.setEnabled(dir, true, ms(S0, 9, 0))
        ResearchCollector.reconcile(dir, ms(S0, 16, 0))          // creates S0's manifest from the calendar
        val bnf = chain("BNF", "2026-10-28", 131, 48000, 100)
        for (s in ResearchCalendar.slotGrid(LocalDate.parse(S1))) {
            val now = s.nominalMs + 5_000
            val st = ResearchCollector.beginAttempt(dir, "BNF", "$S1|${s.ordinal}", now) as ResearchCollector.Begin.Started
            val c = ResearchCollector.captureFromChain(dir, "BNF", bnf, now, now + 900, "ml_option_chain_snapshots", now + 1500, "ts", now + 1500)
            ResearchCollector.recordCapture(dir, st.slotId, st.attemptId, c, now + 1600)
            ResearchCollector.putEnvelope(dir, ResearchCollector.buildEnvelope("$S1|${s.ordinal}",
                JSONObject(raw.toString()).put("input_last_poll_slot_key", "$S1|${s.ordinal}"), now + 2000, now + 9000, "2.6.85", 513,
                JSONObject().put("execution_mode", "paper").put("trade_mode", "swing")), now + 9100)
        }
    }

    @Before fun setUp() {
        dir = Files.createTempDirectory("m0status").toFile()
        ResearchStatusCache.resetForTest()
        buildRepresentativeData()
    }
    @After fun tearDown() { ResearchStatusCache.resetForTest(); dir.deleteRecursively() }

    private fun parse(json: String) = JSONObject(json)
    private fun state(json: String) = parse(json).getJSONObject("snapshot").getString("state")
    private fun dirDigest(): String {
        val md = MessageDigest.getInstance("SHA-256")
        for (f in dir.walkTopDown().filter { it.isFile }.sortedBy { it.path }) { md.update(f.name.toByteArray()); md.update(f.readBytes()) }
        return md.digest().joinToString("") { "%02x".format(it) }
    }
    /** Hold the collector lock on another thread until [release]; returns (acquired latch, release latch). */
    private fun holdCollectorLock(): Pair<CountDownLatch, CountDownLatch> {
        val acquired = CountDownLatch(1); val release = CountDownLatch(1)
        Thread {
            synchronized(ResearchCollector.lock) { acquired.countDown(); release.await(30, TimeUnit.SECONDS) }
        }.apply { isDaemon = true; start() }
        assertTrue(acquired.await(5, TimeUnit.SECONDS))
        return acquired to release
    }
    /** Runner that records work instead of running it, so a test controls exactly when background refresh happens. */
    private fun capturingRunner(): ArrayList<Runnable> {
        val q = ArrayList<Runnable>()
        ResearchStatusCache.runner = { synchronized(q) { q.add(it) } }
        return q
    }
    private fun awaitState(want: String, timeoutMs: Long = 20_000): String {
        val end = System.currentTimeMillis() + timeoutMs
        var last = ""
        while (System.currentTimeMillis() < end) {
            last = state(ResearchStatusCache.read(dir, System.currentTimeMillis()))
            if (last == want) return last
            Thread.sleep(25)
        }
        return last
    }

    // ---------------------------------------------------------------- the demonstrated defect
    /** The OLD getter shape (status under the collector lock) blocks while that lock is held; the new getter does not. */
    @Test fun withTheCollectorLockHeldTheGetterReturnsPromptly_whereTheOldPatternBlocks() {
        ResearchStatusCache.refreshNow(dir)                         // a snapshot exists
        val (_, release) = holdCollectorLock()
        try {
            // old pattern: ResearchCollector.status() takes the collector lock -> waits for the holder
            val oldDone = CountDownLatch(1); val oldStart = System.nanoTime(); var oldMs = 0L
            Thread { ResearchCollector.status(dir, ms(S1, 16, 0)); oldMs = (System.nanoTime() - oldStart) / 1_000_000; oldDone.countDown() }
                .apply { isDaemon = true; start() }
            assertFalse("the old pattern is blocked behind the held lock", oldDone.await(600, TimeUnit.MILLISECONDS))

            // new getter: 500 repeated reads while the lock is held, each prompt, none blocked
            capturingRunner()
            var worst = 0L
            val t0 = System.nanoTime()
            repeat(500) {
                val a = System.nanoTime(); val j = ResearchStatusCache.read(dir, System.currentTimeMillis())
                worst = maxOf(worst, (System.nanoTime() - a) / 1_000_000)
                assertTrue(parse(j).getString("label").isNotBlank())
            }
            val total = (System.nanoTime() - t0) / 1_000_000
            println("RESEARCH_STATUS_TIMING held-lock reads=500 total_ms=$total worst_ms=$worst")
            assertTrue("worst read $worst ms with the lock held", worst < 100)
            assertTrue("500 reads took $total ms", total < 1_000)
        } finally { release.countDown() }
    }

    @Test fun beforeAnySnapshotAHeldLockYieldsAnHonestInitializingPlaceholder_thenRefreshAdvances() {
        val (_, release) = holdCollectorLock()
        // the real background refresh, on its own thread, is blocked by the held lock
        ResearchStatusCache.runner = { Thread(it).apply { isDaemon = true; start() } }
        val first = ResearchStatusCache.read(dir, System.currentTimeMillis())
        val o = parse(first)
        assertEquals("INITIALIZING", o.getString("label")); assertEquals("INITIALIZING", state(first))
        assertFalse("no counts invented", o.has("sessions")); assertFalse("no enabled claim", o.has("enabled")); assertFalse(o.has("envelopes_today"))
        repeat(200) { assertEquals("INITIALIZING", state(ResearchStatusCache.read(dir, System.currentTimeMillis()))) }
        release.countDown()                                          // the lock frees: the single refresh advances
        assertEquals("FRESH", awaitState("FRESH"))
        val st = parse(ResearchStatusCache.read(dir, System.currentTimeMillis()))
        assertTrue(st.has("sessions") && st.getBoolean("enabled"))
        assertEquals("the data is the real full-day evidence", 78, st.getJSONArray("sessions").let { a ->
            (0 until a.length()).map { a.getJSONObject(it) }.first { it.getString("session_date") == S1 }.getJSONObject("BNF").getInt("expected") })
    }

    @Test fun afterACollectorChangeAHeldLockServesStaleDataLabelledStaleAndRefreshesWhenFree() {
        ResearchStatusCache.refreshNow(dir)
        assertEquals("FRESH", state(ResearchStatusCache.read(dir, System.currentTimeMillis())))
        ResearchCollector.setEnabled(dir, false, System.currentTimeMillis())    // a change: generation bumps
        val (_, release) = holdCollectorLock()
        val q = capturingRunner()
        val s = parse(ResearchStatusCache.read(dir, System.currentTimeMillis()))
        assertEquals("STALE", s.getJSONObject("snapshot").getString("state")); assertTrue(s.getJSONObject("snapshot").getBoolean("dirty"))
        assertTrue("last known data is still shown, labelled stale", s.getBoolean("enabled"))
        assertEquals(1, q.size)
        release.countDown()
        synchronized(q) { q.removeAt(0) }.run()                       // the background refresh runs now that the lock is free
        val f = parse(ResearchStatusCache.read(dir, System.currentTimeMillis()))
        assertEquals("FRESH", f.getJSONObject("snapshot").getString("state")); assertFalse("snapshot caught up with the change", f.getBoolean("enabled"))
        assertEquals("DISABLED", f.getString("label"))
    }

    // ---------------------------------------------------------------- no file work, no reconcile
    @Test fun theGetterDoesNoFileWorkAndTheRefreshNeverReconciles() {
        // evidence that a reconcile WOULD change: matured PENDING slots of the reconciled session
        ResearchStatusCache.refreshNow(dir)
        val before = dirDigest()
        capturingRunner()                                              // refresh never runs here
        repeat(2_000) { ResearchStatusCache.read(dir, System.currentTimeMillis() + it) }
        assertEquals("2,000 reads changed nothing on disk", before, dirDigest())
        ResearchStatusCache.runner = { it.run() }
        ResearchStatusCache.refreshNow(dir); ResearchStatusCache.refreshNow(dir)
        assertEquals("refresh is read-only: it never reconciles or repairs", before, dirDigest())
        // and a reconcile really does change this data, so the digest check is meaningful
        ResearchCollector.reconcile(dir, ms("2026-10-23", 9, 0))
        assertNotEquals(before, dirDigest())
    }

    @Test fun theBridgeGetterAndTheWiringAreStructurallyFree_ofReconcileAndStatus() {
        val src = listOf(File("src/main/java/com/marketradar/app/NativeBridge.kt"), File("app/src/main/java/com/marketradar/app/NativeBridge.kt")).first { it.exists() }.readText()
        val getter = src.substring(src.indexOf("fun getResearchCollectorStatus()"), src.indexOf("fun setResearchCollectorEnabled"))
        assertTrue(getter.contains("ResearchStatusCache.read("))
        for (forbidden in listOf("ResearchCollector.reconcile", "ResearchCollector.status", "isEnabled(", "listFiles", "readText"))
            assertFalse("getter must not contain $forbidden", getter.contains(forbidden))
        val toggle = src.substring(src.indexOf("fun setResearchCollectorEnabled"), src.indexOf("exportResearchEvidence"))
        assertTrue("toggle recomputes so the readback is real", toggle.contains("ResearchStatusCache.refreshNow(dir)"))
        assertTrue("toggle never returns a stale enabled on failure", toggle.contains("REFRESH_FAILED"))
        val service = listOf(File("src/main/java/com/marketradar/app/MarketWatchService.kt"), File("app/src/main/java/com/marketradar/app/MarketWatchService.kt")).first { it.exists() }.readText()
        assertTrue("reconcile points are unchanged", service.contains("ResearchCollector.reconcile(m0Dir()") && service.contains("ResearchCollector.maybeReconcile(m0Dir(), now)"))
    }

    // ---------------------------------------------------------------- single flight, rate limit, decoupled from render frequency
    @Test fun refreshIsSingleFlightAndRateLimited_howeverOftenThePwaRenders() {
        var t = 1_000_000L
        ResearchStatusCache.wall = { t }
        val q = capturingRunner()
        repeat(1_000) { ResearchStatusCache.read(dir, t) }             // 1,000 renders, no snapshot yet
        assertEquals("one refresh queued, not 1,000", 1, q.size)
        synchronized(q) { q.removeAt(0) }.run()                         // it completes
        assertEquals("FRESH", state(ResearchStatusCache.read(dir, t)))
        t += 31_000                                                     // stale by age
        repeat(1_000) { ResearchStatusCache.read(dir, t) }
        assertEquals("a stale snapshot schedules one refresh", 1, q.size)
        synchronized(q) { q.removeAt(0) }.run()
        ResearchCollector.setEnabled(dir, true, t)                      // dirty immediately after a refresh
        t += 2_000
        repeat(500) { ResearchStatusCache.read(dir, t) }
        assertEquals("inside the minimum gap no new refresh starts", 0, q.size)
        t += ResearchStatusCache.MIN_REFRESH_GAP_MS
        ResearchStatusCache.read(dir, t)
        assertEquals("after the gap exactly one", 1, q.size)
        assertEquals(2L, ResearchStatusCache.refreshes.get())
    }

    @Test fun concurrentReadersAndMutationsStaySafe_andOnlyOneRefreshRunsAtATime() {
        ResearchStatusCache.runner = { Thread(it).apply { isDaemon = true; start() } }
        val concurrentCompute = AtomicInteger(0); val maxConcurrent = AtomicInteger(0)
        ResearchStatusCache.compute = { d, n ->
            val c = concurrentCompute.incrementAndGet(); maxConcurrent.accumulateAndGet(c) { a, b -> maxOf(a, b) }
            try { Thread.sleep(15); ResearchCollector.status(d, n) } finally { concurrentCompute.decrementAndGet() }
        }
        val errors = AtomicReference<Throwable?>(null)
        val stop = CountDownLatch(1)
        val readers = (1..8).map { Thread { try { while (stop.count > 0) { val j = ResearchStatusCache.read(dir, System.currentTimeMillis()); require(JSONObject(j).getString("label").isNotBlank()) } } catch (t: Throwable) { errors.set(t) } }.apply { start() } }
        val writer = Thread { try { var i = 0; while (stop.count > 0 && i < 40) { ResearchCollector.setEnabled(dir, i % 2 == 0, System.currentTimeMillis()); i++; Thread.sleep(20) } } catch (t: Throwable) { errors.set(t) } }.apply { start() }
        writer.join(10_000); Thread.sleep(300); stop.countDown(); readers.forEach { it.join(5_000) }
        assertNull("no reader or writer failed: ${errors.get()}", errors.get())
        assertEquals("never two computations at once", 1, maxConcurrent.get())
    }

    // ---------------------------------------------------------------- freshness, staleness, failure, restart
    @Test fun freshStaleAndWithheldStatesAreStatedHonestly() {
        var t = 5_000_000L
        ResearchStatusCache.wall = { t }
        capturingRunner()
        ResearchStatusCache.refreshNow(dir)
        assertEquals("FRESH", state(ResearchStatusCache.read(dir, t + 1_000)))
        val stale = parse(ResearchStatusCache.read(dir, t + ResearchStatusCache.FRESH_MS + 1_000))
        assertEquals("STALE", stale.getJSONObject("snapshot").getString("state")); assertTrue(stale.has("sessions"))
        assertEquals(ResearchStatusCache.FRESH_MS + 1_000, stale.getJSONObject("snapshot").getLong("age_ms"))
        val old = parse(ResearchStatusCache.read(dir, t + ResearchStatusCache.MAX_USABLE_MS + 1_000))
        assertEquals("STALE", old.getString("label")); assertFalse("counts withheld", old.has("sessions")); assertFalse(old.has("enabled"))
        assertFalse(old.has("envelopes_today"))
        val back = parse(ResearchStatusCache.read(dir, t - 5_000))        // the clock moved backwards
        assertEquals("STALE", back.getString("label")); assertFalse(back.has("sessions"))
    }

    @Test fun aFailedRefreshIsReportedAsAnErrorAndNeverInventsHealthyData() {
        ResearchStatusCache.compute = { _, _ -> throw java.io.IOException("disk") }
        capturingRunner()
        assertFalse(ResearchStatusCache.refreshNow(dir))
        val none = parse(ResearchStatusCache.read(dir, System.currentTimeMillis()))
        assertEquals("ERROR", none.getString("label")); assertEquals("IOException", none.getJSONObject("snapshot").getString("error"))
        assertFalse(none.has("sessions")); assertFalse(none.toString().contains("disk"))   // class name only, not the message
        ResearchStatusCache.compute = { d, n -> ResearchCollector.status(d, n) }
        assertTrue(ResearchStatusCache.refreshNow(dir))
        ResearchStatusCache.compute = { _, _ -> throw java.io.IOException("disk") }
        assertFalse(ResearchStatusCache.refreshNow(dir))                  // later failure keeps the last good data, flagged
        val kept = parse(ResearchStatusCache.read(dir, System.currentTimeMillis()))
        assertTrue(kept.has("sessions")); assertEquals("IOException", kept.getJSONObject("snapshot").getString("error"))
    }

    @Test fun initializationAfterRestartPrewarmsAndThenServesFresh() {
        ResearchStatusCache.resetForTest()                                 // a new process: no snapshot
        val q = capturingRunner()
        assertEquals("INITIALIZING", state(ResearchStatusCache.read(dir, System.currentTimeMillis())))
        assertEquals("the first read queued one refresh", 1, q.size)
        synchronized(q) { q.removeAt(0) }.run()
        assertEquals("FRESH", state(ResearchStatusCache.read(dir, System.currentTimeMillis())))
        // prewarm (app/service start) does the same without any UI read, and never blocks the caller
        ResearchStatusCache.resetForTest()
        val q2 = capturingRunner()
        assertTrue(ResearchStatusCache.requestRefresh(dir))
        assertEquals(1, q2.size)
        assertFalse("a second prewarm while one is queued is a no-op", ResearchStatusCache.requestRefresh(dir))
        synchronized(q2) { q2.removeAt(0) }.run()
        assertEquals("FRESH", state(ResearchStatusCache.read(dir, System.currentTimeMillis())))
    }

    @Test fun everyCollectorMutationInvalidatesTheSnapshot() {
        ResearchStatusCache.refreshNow(dir)
        fun fresh() = state(ResearchStatusCache.read(dir, System.currentTimeMillis())).let { it == "FRESH" }
        capturingRunner()
        assertTrue(fresh())
        val before = ResearchStatusCache.changeGen.get()
        val S2 = "2026-10-23"
        val a = ResearchCollector.beginAttempt(dir, "BNF", "$S2|1", ms(S2, 9, 15, 5)) as ResearchCollector.Begin.Started
        assertTrue("beginAttempt", ResearchStatusCache.changeGen.get() > before); assertFalse(fresh())
        ResearchStatusCache.refreshNow(dir); assertTrue(fresh())
        val c = ResearchCollector.captureFromChain(dir, "BNF", chain("BNF", "2026-10-28", 10, 48000, 100), 1, 2, "ml_option_chain_snapshots", 3, "ts", 4)
        ResearchCollector.recordCapture(dir, a.slotId, a.attemptId, c, ms(S2, 9, 16))
        assertFalse("recordCapture", fresh()); ResearchStatusCache.refreshNow(dir); assertTrue(fresh())
        ResearchCollector.reconcile(dir, ms(S2, 11, 0)); assertFalse("reconcile", fresh()); ResearchStatusCache.refreshNow(dir)
        ResearchCollector.setEnabled(dir, false, 5); assertFalse("setEnabled", fresh()); ResearchStatusCache.refreshNow(dir)
        ResearchCollector.recordFailure(dir, "x", RuntimeException("e")); assertFalse("recordFailure", fresh())
    }

    // ---------------------------------------------------------------- data semantics are preserved
    @Test fun theSnapshotCarriesExactlyTheStatusTheOldGetterBuilt_plusOnlyTheSnapshotObject() {
        val now = ms(S1, 16, 0)
        ResearchStatusCache.wall = { now }
        ResearchStatusCache.refreshNow(dir)
        val cached = parse(ResearchStatusCache.read(dir, now))
        val direct = ResearchCollector.status(dir, now).put("reconcile", JSONObject.NULL)
        val keys = direct.keys().asSequence().toSet()
        assertEquals(keys + "snapshot", cached.keys().asSequence().toSet())
        for (k in keys) assertEquals("key $k", direct.get(k).toString(), cached.get(k).toString())
        assertEquals("FRESH", cached.getJSONObject("snapshot").getString("state"))
        assertEquals(ResearchStatusCache.VERSION, cached.getJSONObject("snapshot").getString("schema"))
    }

    // ---------------------------------------------------------------- timing evidence, phases separate
    @Test fun refreshTimingSeparatesLockWaitFromScan_andIsPublished() {
        val (_, release) = holdCollectorLock()
        val worker = Thread { ResearchStatusCache.refreshNow(dir) }.apply { isDaemon = true; start() }
        Thread.sleep(400)
        release.countDown(); worker.join(20_000)
        val snap = parse(ResearchStatusCache.read(dir, System.currentTimeMillis())).getJSONObject("snapshot")
        println("RESEARCH_STATUS_TIMING refresh lock_wait_ms=${snap.getLong("lock_wait_ms")} scan_ms=${snap.getLong("scan_ms")} compute_ms=${snap.getLong("compute_ms")}")
        assertTrue("the held lock shows up as lock wait, not as scan: ${snap}", snap.getLong("lock_wait_ms") >= 300)
        assertTrue("scan is the in-lock work only", snap.getLong("scan_ms") < snap.getLong("compute_ms"))
        assertTrue(ResearchStatusCache.maxLockWaitMs >= 300)
    }
}
