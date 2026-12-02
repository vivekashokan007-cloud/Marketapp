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

/**
 * Post-b549 regression for Codex's "b549 bridge correction review R1", item 2: no network wait on the JavaScript bridge thread
 * in the normal render path. `getPremiumHistory(7)` (called by every renderAll for a debug count) and `getOpenTrades()` (a
 * synchronous Supabase fetch whenever local state was empty and a 30 s cache had expired) are now local/cached reads; the
 * cloud is consulted by one background worker through the existing SupabaseClient path. These are JVM tests with a held
 * (pending) fake fetch: they prove the getters return promptly, that an empty answer is distinguished from an unknown one, and
 * that a local entry/exit/mark written while the fetch is pending is never overwritten. They are not device observations.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class RenderPathCachesTest {
    private lateinit var prefs: SharedPreferences
    private val held = ArrayList<CountDownLatch>()

    @Before fun setUp() {
        prefs = RuntimeEnvironment.getApplication().getSharedPreferences("render_path_test", Context.MODE_PRIVATE)
        prefs.edit().clear().commit()
        PremiumHistoryCache.resetForTest(); OpenTradesBootstrap.resetForTest()
        PremiumHistoryCache.runner = { Thread(it).apply { isDaemon = true; start() } }
        OpenTradesBootstrap.runner = { Thread(it).apply { isDaemon = true; start() } }
    }
    @After fun tearDown() { held.forEach { it.countDown() }; PremiumHistoryCache.resetForTest(); OpenTradesBootstrap.resetForTest(); prefs.edit().clear().commit() }

    private fun rows(n: Int) = JSONArray().also { a -> for (i in 0 until n) a.put(JSONObject().put("date", "2026-12-0${i + 1}").put("premium", 100 + i)) }
    private fun trade(id: String, pnl: Int = 0) = JSONObject().put("id", id).put("paper", true).put("status", "OPEN").put("current_pnl", pnl)
    private fun await(ms: Long = 10_000, cond: () -> Boolean): Boolean { val end = System.currentTimeMillis() + ms; while (System.currentTimeMillis() < end) { if (cond()) return true; Thread.sleep(10) }; return cond() }
    /** A fetch that waits on a latch ("the network is pending") and counts how often it started. */
    private fun <T> pendingFetch(started: AtomicInteger, result: () -> T): () -> T { val latch = CountDownLatch(1); held += latch; return { started.incrementAndGet(); latch.await(30, TimeUnit.SECONDS); result() } }
    private fun release() { held.forEach { it.countDown() } }
    private fun st(o: JSONObject) = o.getString("state")

    // ================================================================ premium history
    @Test fun premiumHistory_getterNeverWaitsOnTheNetwork_andUnknownIsNotZero() {
        val started = AtomicInteger(); val latch = CountDownLatch(1); held += latch
        PremiumHistoryCache.fetch = { started.incrementAndGet(); latch.await(30, TimeUnit.SECONDS); rows(7) }
        var worst = 0L
        val t0 = System.nanoTime()
        repeat(500) { val a = System.nanoTime(); assertEquals("[]", PremiumHistoryCache.read(7)); worst = maxOf(worst, (System.nanoTime() - a) / 1_000_000) }
        println("RENDER_PATH_TIMING premium_history_pending reads=500 total_ms=${(System.nanoTime() - t0) / 1_000_000} worst_ms=$worst")
        assertTrue("worst read $worst ms with the fetch pending", worst < 100)
        val s = PremiumHistoryCache.state()
        assertEquals("UNKNOWN", st(s)); assertTrue("the count is unknown, not zero", s.isNull("count")); assertTrue(s.getBoolean("refreshing"))
        assertTrue(await { started.get() == 1 }); assertEquals("one fetch, not 500", 1, started.get())
        latch.countDown()
        assertTrue(await { st(PremiumHistoryCache.state()) == "FRESH" })
        assertEquals(7, PremiumHistoryCache.state().getInt("count")); assertEquals(7, JSONArray(PremiumHistoryCache.read(7)).length())
    }

    @Test fun premiumHistory_aFailedFetchIsUnknown_anEmptyAnswerIsAuthoritative() {
        PremiumHistoryCache.fetch = { null }
        assertFalse(PremiumHistoryCache.refreshNow(7))
        var s = PremiumHistoryCache.state()
        assertEquals("UNKNOWN", st(s)); assertEquals("FETCH_FAILED", s.getString("error")); assertTrue(s.isNull("count"))
        assertEquals("[]", PremiumHistoryCache.read(7))
        PremiumHistoryCache.fetch = { JSONArray() }                       // the server answered: there are none
        assertTrue(PremiumHistoryCache.refreshNow(7))
        s = PremiumHistoryCache.state()
        assertEquals("FRESH", st(s)); assertEquals(0, s.getInt("count")); assertTrue(s.isNull("error"))
        PremiumHistoryCache.fetch = { throw java.io.IOException("secret detail") }
        assertFalse(PremiumHistoryCache.refreshNow(7))
        s = PremiumHistoryCache.state()
        assertEquals("a later failure keeps the last answer", "FRESH", st(s)); assertEquals("IOException", s.getString("error")); assertFalse(s.toString().contains("secret"))
    }

    @Test fun premiumHistory_isSingleFlightRateLimitedAndRefreshedWhenStale() {
        var t = 10_000_000L
        PremiumHistoryCache.wall = { t }
        val q = ArrayList<Runnable>(); PremiumHistoryCache.runner = { q.add(it) }
        val calls = AtomicInteger(); PremiumHistoryCache.fetch = { calls.incrementAndGet(); rows(3) }
        repeat(1_000) { PremiumHistoryCache.read(7) }
        assertEquals("1,000 renders queue one refresh", 1, q.size)
        q.removeAt(0).run(); assertEquals(1, calls.get())
        t += PremiumHistoryCache.FRESH_MS - 1
        repeat(1_000) { assertEquals(3, JSONArray(PremiumHistoryCache.read(7)).length()) }
        assertEquals("fresh data schedules nothing", 0, q.size)
        t += 2
        PremiumHistoryCache.read(7)
        assertEquals("stale data (still served) schedules one refresh", 1, q.size); assertEquals("STALE", st(PremiumHistoryCache.state()))
        assertEquals(3, JSONArray(PremiumHistoryCache.read(7)).length())
        q.removeAt(0).run(); assertEquals("FRESH", st(PremiumHistoryCache.state()))
    }

    // ================================================================ open trades
    @Test fun openTrades_localStateIsReturnedImmediately_andTheCloudIsNeverConsulted() {
        val local = JSONArray().put(trade("p1", 120)).toString()
        prefs.edit().putString("open_trades", local).commit()
        val calls = AtomicInteger(); OpenTradesBootstrap.fetch = { calls.incrementAndGet(); JSONArray().put(trade("cloud")) }
        repeat(1_000) { assertEquals(local, OpenTradesBootstrap.read(prefs)) }
        Thread.sleep(50)
        assertEquals("a non-empty local state never triggers a fetch", 0, calls.get())
        assertEquals("LOCAL", st(OpenTradesBootstrap.state(prefs))); assertEquals(1, OpenTradesBootstrap.state(prefs).getInt("local_count"))
    }

    @Test fun openTrades_emptyLocalWithTheNetworkPending_returnsPromptlyAsPending_thenAppliesTheBootstrap() {
        val started = AtomicInteger()
        OpenTradesBootstrap.fetch = pendingFetch(started) { JSONArray().put(trade("cloud-1", 55)) }
        var worst = 0L
        val t0 = System.nanoTime()
        repeat(500) { val a = System.nanoTime(); assertEquals("[]", OpenTradesBootstrap.read(prefs)); worst = maxOf(worst, (System.nanoTime() - a) / 1_000_000) }
        println("RENDER_PATH_TIMING open_trades_pending reads=500 total_ms=${(System.nanoTime() - t0) / 1_000_000} worst_ms=$worst")
        assertTrue("worst read $worst ms with the fetch pending", worst < 100)
        assertEquals("PENDING", st(OpenTradesBootstrap.state(prefs)))
        assertTrue(await { started.get() == 1 }); assertEquals("one bootstrap fetch, not 500", 1, started.get())
        release()
        assertTrue(await { OpenTradesBootstrap.state(prefs).getString("outcome") != "NONE" })
        assertEquals("APPLIED", OpenTradesBootstrap.state(prefs).getString("outcome"))
        assertEquals("once applied the positions are LOCAL state", "LOCAL", st(OpenTradesBootstrap.state(prefs)))
        assertEquals("cloud-1", JSONArray(OpenTradesBootstrap.read(prefs)).getJSONObject(0).getString("id"))
        assertEquals("the bootstrap is persisted as before", "cloud-1", JSONArray(prefs.getString("open_trades", "[]")).getJSONObject(0).getString("id"))
    }

    /** Codex: protect local Paper entries against late cloud responses. */
    @Test fun openTrades_aLocalEntryDuringTheRefreshWins_theLateCloudAnswerIsDiscarded() {
        val started = AtomicInteger()
        OpenTradesBootstrap.fetch = pendingFetch(started) { JSONArray().put(trade("stale-cloud-position")) }
        assertEquals("[]", OpenTradesBootstrap.read(prefs)); assertTrue(await { started.get() == 1 })
        val entry = JSONArray().put(trade("new-paper-entry", 0)).toString()
        prefs.edit().putString("open_trades", entry).commit(); OpenTradesBootstrap.noteLocalWrite()     // the PWA's setOpenTrades
        release()
        assertTrue(await { OpenTradesBootstrap.state(prefs).getString("outcome") != "NONE" })
        assertEquals("DISCARDED_LOCAL_WON", OpenTradesBootstrap.state(prefs).getString("outcome"))
        assertEquals("the local entry is untouched, not merged with the cloud row", entry, prefs.getString("open_trades", ""))
        assertEquals(entry, OpenTradesBootstrap.read(prefs)); assertEquals("LOCAL", st(OpenTradesBootstrap.state(prefs)))
    }

    /** An entry followed by an exit leaves local state empty again; the cloud answer must not resurrect the closed position. */
    @Test fun openTrades_anEntryThenExitDuringTheRefreshIsNotResurrectedByTheCloud() {
        val started = AtomicInteger()
        OpenTradesBootstrap.fetch = pendingFetch(started) { JSONArray().put(trade("closed-locally")) }
        assertEquals("[]", OpenTradesBootstrap.read(prefs)); assertTrue(await { started.get() == 1 })
        prefs.edit().putString("open_trades", JSONArray().put(trade("closed-locally")).toString()).commit(); OpenTradesBootstrap.noteLocalWrite()   // entry
        prefs.edit().putString("open_trades", "[]").commit(); OpenTradesBootstrap.noteLocalWrite()                                                     // exit
        release()
        assertTrue(await { OpenTradesBootstrap.state(prefs).getString("outcome") != "NONE" })
        assertEquals("DISCARDED_LOCAL_WON", OpenTradesBootstrap.state(prefs).getString("outcome"))
        assertEquals("the closed position stays closed", "[]", prefs.getString("open_trades", ""))
    }

    @Test fun openTrades_liveMarksWrittenByTheServiceDuringTheRefreshAlsoWin() {
        val started = AtomicInteger()
        OpenTradesBootstrap.fetch = pendingFetch(started) { JSONArray().put(trade("cloud", 0)) }
        assertEquals("[]", OpenTradesBootstrap.read(prefs)); assertTrue(await { started.get() == 1 })
        for (pnl in listOf(10, 25, 40)) { prefs.edit().putString("open_trades", JSONArray().put(trade("live", pnl)).toString()).commit(); OpenTradesBootstrap.noteLocalWrite() }
        release()
        assertTrue(await { OpenTradesBootstrap.state(prefs).getString("outcome") != "NONE" })
        assertEquals(40, JSONArray(prefs.getString("open_trades", "[]")).getJSONObject(0).getInt("current_pnl"))
    }

    @Test fun openTrades_offlineIsFailedUnknown_notAnAuthoritativeEmptyList_andRetriesAreRateLimited() {
        var t = 50_000_000L; OpenTradesBootstrap.wall = { t }
        val calls = AtomicInteger(); OpenTradesBootstrap.fetch = { calls.incrementAndGet(); null }
        val q = ArrayList<Runnable>(); OpenTradesBootstrap.runner = { q.add(it) }
        repeat(300) { OpenTradesBootstrap.read(prefs) }
        assertEquals(1, q.size); q.removeAt(0).run()
        assertEquals("FAILED", st(OpenTradesBootstrap.state(prefs))); assertEquals("[]", prefs.getString("open_trades", "[]"))
        assertEquals("FETCH_FAILED", OpenTradesBootstrap.state(prefs).getString("error"))
        repeat(300) { OpenTradesBootstrap.read(prefs) }
        assertEquals("no retry inside the gap", 0, q.size)
        t += OpenTradesBootstrap.FAILED_RETRY_MS
        OpenTradesBootstrap.read(prefs); assertEquals("one retry after the gap", 1, q.size)
        OpenTradesBootstrap.fetch = { calls.incrementAndGet(); JSONArray() }      // the server answers: none open
        q.removeAt(0).run()
        assertEquals("CLOUD_EMPTY", st(OpenTradesBootstrap.state(prefs)))          // only now is "[]" authoritative
        t += 1_000; repeat(300) { OpenTradesBootstrap.read(prefs) }
        assertEquals("an authoritative empty answer is re-checked slowly, not per render", 0, q.size)
        t += OpenTradesBootstrap.EMPTY_RECHECK_MS; OpenTradesBootstrap.read(prefs)
        assertEquals(1, q.size)
    }

    @Test fun openTrades_anExceptionInTheFetchIsAFailureAndTouchesNothing() {
        prefs.edit().putString("open_trades", "[]").commit()
        OpenTradesBootstrap.fetch = { throw java.io.IOException("boom") }
        assertEquals(OpenTradesBootstrap.Outcome.FAILED, OpenTradesBootstrap.bootstrapNow(prefs))
        assertEquals("[]", prefs.getString("open_trades", "")); assertEquals("IOException", OpenTradesBootstrap.state(prefs).getString("error"))
    }

    // ================================================================ the render path as a whole
    /** Verify actual progress with BOTH fetches held pending: a simulated render/input loop keeps completing on the bridge thread. */
    @Test fun renderAndInputKeepProgressingWhileBothNetworkFetchesArePending() {
        val a = AtomicInteger(); val b = AtomicInteger()
        PremiumHistoryCache.fetch = { a.incrementAndGet(); val l = CountDownLatch(1); held += l; l.await(30, TimeUnit.SECONDS); rows(7) }
        OpenTradesBootstrap.fetch = { b.incrementAndGet(); val l = CountDownLatch(1); held += l; l.await(30, TimeUnit.SECONDS); JSONArray() }
        var renders = 0; var inputs = 0
        val t0 = System.nanoTime()
        // what renderAll()/pullRenderSnapshot() asks of the bridge, many times, interleaved with "input" work
        repeat(300) {
            OpenTradesBootstrap.read(prefs); PremiumHistoryCache.read(7); OpenTradesBootstrap.state(prefs); PremiumHistoryCache.state(); renders++
            prefs.edit().putString("some_input_setting", "v$it").commit(); inputs++      // an unrelated user action completing
        }
        val ms = (System.nanoTime() - t0) / 1_000_000
        println("RENDER_PATH_TIMING both_pending render_cycles=$renders input_actions=$inputs total_ms=$ms fetches_started=${a.get()}+${b.get()}")
        assertEquals(300, renders); assertEquals(300, inputs)
        assertTrue("300 render cycles took $ms ms while both networks were pending", ms < 3_000)
        assertTrue(await { a.get() == 1 && b.get() == 1 }); assertEquals("PENDING", st(OpenTradesBootstrap.state(prefs))); assertEquals("UNKNOWN", st(PremiumHistoryCache.state()))
    }

    // ================================================================ wiring
    @Test fun theBridgeGettersAreStructurallyFreeOfTheNetwork_andTheFacadeExposesTheStateReads() {
        fun source(n: String) = listOf(File("src/main/java/com/marketradar/app/$n"), File("app/src/main/java/com/marketradar/app/$n")).first { it.exists() }.readText()
        val nb = source("NativeBridge.kt")
        for (name in listOf("fun getOpenTrades(): String", "fun getPremiumHistory(days: Int): String")) {
            val body = nb.substring(nb.indexOf(name), nb.indexOf("\n", nb.indexOf(name)))
            assertFalse("$name must not reference SupabaseClient", body.contains("SupabaseClient"))
        }
        assertTrue(nb.contains("OpenTradesBootstrap.read(prefs)")); assertTrue(nb.contains("PremiumHistoryCache.read(days)"))
        assertTrue(nb.contains("fun getOpenTradesState()")); assertTrue(nb.contains("fun getPremiumHistoryState()"))
        val facade = source("MainActivity.kt")
        assertTrue(facade.contains("getOpenTradesState: function()")); assertTrue(facade.contains("getPremiumHistoryState: function()"))
        // every local writer of open_trades marks its write, so a cloud answer fetched before it is discarded
        assertTrue(nb.contains("OpenTradesBootstrap.noteLocalWrite()"))
        assertEquals("both service writers", 2, Regex("OpenTradesBootstrap\\.noteLocalWrite\\(\\)").findAll(source("MarketWatchService.kt")).count())
    }
}
