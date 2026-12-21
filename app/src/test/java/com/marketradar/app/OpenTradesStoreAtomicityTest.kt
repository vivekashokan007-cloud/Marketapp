package com.marketradar.app

import android.app.Application
import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * Post-b549 regression for Codex's "bridge correction R2" items 1-3: ONE critical section ([OpenTradesStore]) covers the check,
 * the commit and the generation bump of every local writer of `open_trades` (the PWA's whole-list write, the service's
 * read-modify-write of live marks, and the cloud bootstrap's check-and-apply). The boundary Codex reproduced with a paused
 * thread (a local entry committed after the cloud path's final "still empty" read and before its commit) is exercised
 * deterministically through a hook that runs inside the critical section. JVM/Robolectric tests, not device observations.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class OpenTradesStoreAtomicityTest {
    private lateinit var prefs: SharedPreferences
    private lateinit var appPrefs: SharedPreferences
    private val held = ArrayList<CountDownLatch>()

    @Before fun setUp() {
        val app = RuntimeEnvironment.getApplication()
        prefs = app.getSharedPreferences("open_trades_atomic_test", Context.MODE_PRIVATE); prefs.edit().clear().commit()
        appPrefs = app.getSharedPreferences("market_radar", Context.MODE_PRIVATE); appPrefs.edit().clear().commit()
        OpenTradesBootstrap.resetForTest(); PremiumHistoryCache.resetForTest()
        OpenTradesBootstrap.runner = { Thread(it).apply { isDaemon = true; start() } }
        PremiumHistoryCache.runner = { Thread(it).apply { isDaemon = true; start() } }
    }
    @After fun tearDown() { held.forEach { it.countDown() }; OpenTradesBootstrap.resetForTest(); PremiumHistoryCache.resetForTest(); prefs.edit().clear().commit(); appPrefs.edit().clear().commit() }

    private fun trade(id: String, pnl: Int = 0) = JSONObject().put("id", id).put("paper", true).put("status", "OPEN").put("current_pnl", pnl)
    private fun list(vararg t: JSONObject) = JSONArray().also { a -> t.forEach { a.put(it) } }
    private fun ids(raw: String?) = JSONArray(raw ?: "[]").let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("id") } }
    private fun await(ms: Long = 10_000, cond: () -> Boolean): Boolean { val end = System.currentTimeMillis() + ms; while (System.currentTimeMillis() < end) { if (cond()) return true; Thread.sleep(10) }; return cond() }

    private fun enter(p: SharedPreferences, id: String, pnl: Int = 0) = OpenTradesStore.upsert(p, trade(id, pnl).toString())

    // ============================================================ item 1: the boundary Codex reproduced
    /** A local entry committed after the cloud path's FINAL empty check and before its commit can no longer be overwritten. */
    @Test fun aLocalEntryAfterTheFinalEmptyCheckCannotBeOverwrittenByTheCloudCommit() {
        val writer = AtomicReference<Thread?>(null); val writerDone = CountDownLatch(1); val blockedWhileApplying = AtomicInteger(-1)
        OpenTradesStore.insideApplyHook = {
            // we are inside the critical section: the final check has passed, the cloud commit has not happened yet
            val t = Thread { enter(prefs, "new-paper"); writerDone.countDown() }.apply { isDaemon = true; start() }
            writer.set(t)
            blockedWhileApplying.set(if (writerDone.await(400, TimeUnit.MILLISECONDS)) 0 else 1)   // 1 = the writer was blocked (correct)
        }
        val g = OpenTradesStore.generation()
        val r = OpenTradesStore.applyCloud(prefs, g, list(trade("old-cloud")))
        assertEquals("the writer must have been blocked while the cloud apply held the critical section", 1, blockedWhileApplying.get())
        assertEquals(OpenTradesStore.Cloud.APPLIED, r)
        assertTrue(writerDone.await(10, TimeUnit.SECONDS))
        assertEquals("the local entry survives: it was serialised after the cloud apply, never lost", listOf("old-cloud", "new-paper"), ids(prefs.getString("open_trades", "")))
        assertTrue("both writes bumped the generation", OpenTradesStore.generation() >= g + 2)
    }

    /** The other serialisation order: the local entry commits first, so the cloud path discards. */
    @Test fun aLocalEntryBeforeTheCloudCheckMakesTheCloudAnswerDiscarded() {
        val g = OpenTradesStore.generation()
        assertEquals(OpenTradesStore.Outcome.APPLIED, enter(prefs, "new-paper").outcome)
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.applyCloud(prefs, g, list(trade("old-cloud"))))
        assertEquals(listOf("new-paper"), ids(prefs.getString("open_trades", "")))
    }

    @Test fun anEntryThenAnExitBeforeTheCloudAnswerIsNotResurrected_andLiveMarksWin() {
        val g = OpenTradesStore.generation()
        enter(prefs, "closed-locally"); OpenTradesStore.remove(prefs, "closed-locally")
        assertEquals("back to empty, but the generation moved", OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.applyCloud(prefs, g, list(trade("closed-locally"))))
        assertEquals("[]", prefs.getString("open_trades", ""))
        val g2 = OpenTradesStore.generation()
        OpenTradesStore.update(prefs) { list(trade("live", 10)).toString() }; OpenTradesStore.update(prefs) { list(trade("live", 40)).toString() }
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.applyCloud(prefs, g2, list(trade("cloud"))))
        assertEquals(40, JSONArray(prefs.getString("open_trades", "")).getJSONObject(0).getInt("current_pnl"))
    }

    // ============================================================ service read-modify-write
    @Test fun theServiceUpdateWorksOnTheCurrentValue_soAConcurrentEntryIsNeverOverwrittenByAStaleCopy() {
        enter(prefs, "a")
        // the PWA enters "b" after the service decided to update, but before the service's transform runs: the transform sees it
        enter(prefs, "b")
        val w = OpenTradesStore.update(prefs) { cur -> JSONArray(cur).also { a -> for (i in 0 until a.length()) a.getJSONObject(i).put("current_pnl", 99) }.toString() }
        assertEquals(OpenTradesStore.Write.WRITTEN, w)
        assertEquals(listOf("a", "b"), ids(prefs.getString("open_trades", "")))
        assertEquals(99, JSONArray(prefs.getString("open_trades", "")).getJSONObject(1).getInt("current_pnl"))
        assertEquals("a transform that finds nothing to change writes nothing", OpenTradesStore.Write.UNCHANGED, OpenTradesStore.update(prefs) { null })
        val gen = OpenTradesStore.generation()
        assertEquals(OpenTradesStore.Write.UNCHANGED, OpenTradesStore.update(prefs) { it })
        assertEquals("no commit, no generation bump", gen, OpenTradesStore.generation())
        assertThrows(IllegalStateException::class.java) { OpenTradesStore.update(prefs) { throw IllegalStateException("boom") } }
        assertEquals("an exception writes nothing", listOf("a", "b"), ids(prefs.getString("open_trades", "")))
    }

    @Test fun readModifyWriteIsAtomicUnderContention_noLostUpdates() {
        val threads = (1..4).map { n -> Thread {
            repeat(150) { i ->
                OpenTradesStore.update(prefs) { cur ->
                    val a = JSONArray(cur); val id = "t$n-$i"
                    if ((0 until a.length()).none { a.getJSONObject(it).getString("id") == id }) { a.put(trade(id)); a.toString() } else null
                }
            }
        }.apply { start() } }
        threads.forEach { it.join(60_000) }
        assertEquals("every one of 600 read-modify-writes survived", 600, ids(prefs.getString("open_trades", "[]")).toSet().size)
    }

    @Test fun cloudApplyAndLocalWritesRaceWithoutEverLosingALocalEntry() {
        // 200 rounds: a cloud apply races a local write; whichever order wins, the local entry is present at the end
        repeat(200) { round ->
            prefs.edit().clear().commit(); OpenTradesStore.resetForTest()
            val g = OpenTradesStore.generation(); val start = CountDownLatch(1)
            val a = Thread { start.await(); OpenTradesStore.applyCloud(prefs, g, list(trade("cloud-$round"))) }.apply { start() }
            val b = Thread { start.await(); enter(prefs, "local-$round") }.apply { start() }
            start.countDown(); a.join(10_000); b.join(10_000)
            assertTrue("round $round: the local entry is never lost (${ids(prefs.getString("open_trades", ""))})", "local-$round" in ids(prefs.getString("open_trades", "")))
        }
    }

    // ============================================================ persistence failure is honest (modeled Android semantics)
    @Test fun aFailedCommitIsReportedNeverClaimedAsApplied_theMemoryIsRevertedAndTheGenerationDoesNotMove() {
        val failing = ModeledPrefs(); failing.failDiskWrites = Int.MAX_VALUE
        val g = OpenTradesStore.generation()
        assertEquals(OpenTradesStore.Outcome.FAILED_PERSIST, enter(failing, "x").outcome)
        assertEquals(OpenTradesStore.Write.FAILED, OpenTradesStore.update(failing) { list(trade("y")).toString() })
        assertEquals(OpenTradesStore.Write.FAILED, OpenTradesStore.write(failing, list(trade("z")).toString()))
        assertEquals(OpenTradesStore.Cloud.FAILED_PERSIST, OpenTradesStore.applyCloud(failing, g, list(trade("cloud"))))
        assertEquals("nothing changed", g, OpenTradesStore.generation())
        // Android had applied each edit to memory before the disk write failed; the store put the memory back
        assertNull("memory reverted", failing.memoryString("open_trades")); assertNull("disk never written", failing.diskString("open_trades"))
        assertTrue("the disk writes really were attempted and failed", failing.failedDiskWrites >= 4)
        // through the bootstrap: the outcome is FAILED with PERSIST_FAILED, not APPLIED, and it is retried later
        OpenTradesBootstrap.fetch = { list(trade("cloud")) }
        assertEquals(OpenTradesBootstrap.Outcome.FAILED, OpenTradesBootstrap.bootstrapNow(failing))
        val st = OpenTradesBootstrap.state(failing)
        assertEquals("FAILED", st.getString("state")); assertEquals("PERSIST_FAILED", st.getString("error"))
    }

    // ============================================================ item 3: the service start-of-day bootstrap
    @Test fun serviceBootstrap_aFailedOrUnknownResponseKeepsCarriedPaperPositions() {
        enter(prefs, "carried-1", 120); enter(prefs, "carried-2", -30)
        val carried = prefs.getString("open_trades", "")
        assertEquals(OpenTradesStore.Cloud.UNKNOWN, OpenTradesStore.bootstrapFromCloud(prefs) { null })                       // request failed
        assertEquals(OpenTradesStore.Cloud.UNKNOWN, OpenTradesStore.bootstrapFromCloud(prefs) { throw java.io.IOException("x") })
        assertEquals("carried positions are untouched (the old code wrote [] here)", carried, prefs.getString("open_trades", ""))
        // an empty local list plus a failed request also stays empty: unknown is never turned into data
        prefs.edit().clear().commit()
        assertEquals(OpenTradesStore.Cloud.UNKNOWN, OpenTradesStore.bootstrapFromCloud(prefs) { null })
        assertFalse(prefs.contains("open_trades"))
    }

    @Test fun serviceBootstrap_aSuccessfulAnswerNeverReplacesNonEmptyLocalState_andAppliesToAnEmptyOne() {
        enter(prefs, "carried-1", 120)
        val carried = prefs.getString("open_trades", "")
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("cloud-snapshot", 0)) })
        assertEquals("live P&L and local-only entries are kept", carried, prefs.getString("open_trades", ""))
        OpenTradesStore.remove(prefs, "carried-1")
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("cloud-1")) })
        assertEquals(listOf("cloud-1"), ids(prefs.getString("open_trades", "")))
        OpenTradesStore.remove(prefs, "cloud-1")
        assertEquals("an authoritative empty answer changes nothing", OpenTradesStore.Cloud.CLOUD_EMPTY, OpenTradesStore.bootstrapFromCloud(prefs) { JSONArray() })
    }

    @Test fun serviceBootstrap_anEntryOrExitWhileTheRequestIsPendingWins() {
        val latch = CountDownLatch(1); held += latch
        val result = AtomicReference<OpenTradesStore.Cloud?>(null)
        val t = Thread { result.set(OpenTradesStore.bootstrapFromCloud(prefs) { latch.await(30, TimeUnit.SECONDS); list(trade("stale-cloud")) }) }.apply { isDaemon = true; start() }
        Thread.sleep(100)                                            // the request is pending: the generation was captured before it
        enter(prefs, "entered-meanwhile")
        latch.countDown(); t.join(10_000)
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, result.get())
        assertEquals(listOf("entered-meanwhile"), ids(prefs.getString("open_trades", "")))
        // entry then exit while pending (empty again): still discarded, nothing resurrected
        val latch2 = CountDownLatch(1); held += latch2
        val result2 = AtomicReference<OpenTradesStore.Cloud?>(null)
        OpenTradesStore.remove(prefs, "entered-meanwhile")
        val t2 = Thread { result2.set(OpenTradesStore.bootstrapFromCloud(prefs) { latch2.await(30, TimeUnit.SECONDS); list(trade("closed-locally")) }) }.apply { isDaemon = true; start() }
        Thread.sleep(100)
        enter(prefs, "closed-locally"); OpenTradesStore.remove(prefs, "closed-locally")
        latch2.countDown(); t2.join(10_000)
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, result2.get()); assertEquals("[]", prefs.getString("open_trades", ""))
    }

    @Test fun everyLocalWriterOfOpenTradesIsTheStore_andTheServiceUsesTheTypedPath() {
        fun src(f: File) = f.readText()
        val root = listOf(File("src/main/java/com/marketradar/app"), File("app/src/main/java/com/marketradar/app")).first { it.exists() }
        val writers = root.walkTopDown().filter { it.isFile && it.extension == "kt" }
            .filter { Regex("(putString|remove)\\(\\s*(\"open_trades\"|\"open_trades_removed_v1\"|KEY|TOMBSTONE_KEY|PREF_OPEN_TRADES|OpenTradesStore\\.KEY)").containsMatchIn(src(it)) }.map { it.name }.toSet()
        assertEquals("no file writes open_trades or its markers by key", emptySet<String>(), writers)
        val store = src(File(root, "OpenTradesStore.kt"))
        assertEquals("the store commits only through commitEdits (one editor, with the memory revert)", 2, Regex("prefs\\.edit\\(\\)").findAll(store).count())
        val service = src(File(root, "MarketWatchService.kt"))
        assertTrue(service.contains("OpenTradesStore.bootstrapFromCloud(prefs) { SupabaseClient.getOpenTradesOrNull() }"))
        assertTrue(service.contains("OpenTradesStore.update(prefs) { tradesStr ->"))
        assertFalse("the empty-on-failure variant is gone from the service", service.contains("SupabaseClient.getOpenTrades()"))
        val bridge = src(File(root, "NativeBridge.kt"))
        assertTrue(bridge.contains("OpenTradesStore.write(prefs, json)"))
        assertTrue(bridge.contains("OpenTradesStore.upsert(prefs, rowJson)") && bridge.contains("OpenTradesStore.restore(prefs, rowJson)") && bridge.contains("OpenTradesStore.remove(prefs, id)"))
        assertTrue("the close record and the removal are one store commit", bridge.contains("OpenTradesStore.recordClosed(prefs, json)"))
        // R3-lite: the Rule B ledger is read from a lock-free, side-effect-free snapshot, never through load() (which takes a second
        // lock and may rename an unreadable file) and never inside the store's critical section
        assertFalse(store.contains("RuleBFillLedger.load("))
        assertTrue(store.contains("RuleBFillLedger.terminalClosedSnapshot("))
    }

    // ============================================================ item 2: through the real consumer entry points (NativeBridge)
    @Test fun premiumHistory_theConsumersStateReadStartsTheRefresh_andCompletionBecomesVisible() {
        val bridge = NativeBridge(RuntimeEnvironment.getApplication())
        val started = AtomicInteger(); val latch = CountDownLatch(1); held += latch
        PremiumHistoryCache.fetch = { started.incrementAndGet(); latch.await(30, TimeUnit.SECONDS); JSONArray().put(JSONObject().put("date", "2026-12-01")).put(JSONObject().put("date", "2026-12-02")) }
        // the PWA's render reads only the state: it must start the refresh itself
        val first = JSONObject(bridge.getPremiumHistoryState())
        assertEquals("UNKNOWN", first.getString("state")); assertTrue(first.getBoolean("refreshing")); assertTrue(first.isNull("count"))
        assertTrue(await { started.get() == 1 })
        var worst = 0L
        repeat(500) { val a = System.nanoTime(); bridge.getPremiumHistoryState(); worst = maxOf(worst, (System.nanoTime() - a) / 1_000_000) }
        assertTrue("renders stay bounded while the request is pending: worst $worst ms", worst < 100)
        assertEquals("one request however many renders", 1, started.get())
        latch.countDown()
        assertTrue("completion becomes visible to the consumer", await { JSONObject(bridge.getPremiumHistoryState()).getString("state") == "FRESH" })
        val done = JSONObject(bridge.getPremiumHistoryState())
        assertEquals(2, done.getInt("count")); assertEquals(2, JSONArray(bridge.getPremiumHistory(7)).length())
        assertEquals("a fresh answer starts no further request", 1, started.get())
    }

    @Test fun openTrades_throughTheBridge_localFirst_pendingBootstrap_andAPwaEntryDuringItWins() {
        val bridge = NativeBridge(RuntimeEnvironment.getApplication())
        val started = AtomicInteger(); val latch = CountDownLatch(1); held += latch
        OpenTradesBootstrap.fetch = { started.incrementAndGet(); latch.await(30, TimeUnit.SECONDS); list(trade("stale-cloud")) }
        assertEquals("[]", bridge.getOpenTrades())                                   // immediate, local
        assertEquals("PENDING", JSONObject(bridge.getOpenTradesState()).getString("state"))
        assertTrue(await { started.get() == 1 })
        repeat(300) { assertEquals("[]", bridge.getOpenTrades()) }
        assertTrue(JSONObject(bridge.openTradeUpsert(trade("pwa-entry").toString())).getBoolean("ok"))
        latch.countDown()
        assertTrue(await { OpenTradesBootstrap.state(appPrefs).getString("outcome") != "NONE" })
        assertEquals("DISCARDED_LOCAL_WON", OpenTradesBootstrap.state(appPrefs).getString("outcome"))
        assertEquals("the PWA's entry is the local truth", listOf("pwa-entry"), ids(bridge.getOpenTrades()))
        assertEquals(1, started.get())
    }
}
