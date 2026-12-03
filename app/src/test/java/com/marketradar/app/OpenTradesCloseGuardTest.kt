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
import java.nio.file.Files
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * Post-b549 regression for Codex's "bridge correction R2 review" blocking finding: a stale OPEN row returning after a manual Paper
 * close of the LAST position. The PWA closes in this order (app.js ~5108-5290): remove the trade and push the list through the
 * bridge, render immediately (which requests a bootstrap because the local list is now empty), record the close natively, then
 * write CLOSED to Supabase. Supabase can still return the position as OPEN while that update is pending or failed. The request
 * starts after the removal, so the generation alone cannot see it: the local CLOSE DECISION must be visible to the cloud-apply
 * guard by trade id, durably, for both the render and the service recovery paths, and genuine recovery must still work.
 * JVM/Robolectric tests, not device observations.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class OpenTradesCloseGuardTest {
    private lateinit var prefs: SharedPreferences
    private lateinit var filesDir: File
    private val held = ArrayList<CountDownLatch>()

    @Before fun setUp() {
        prefs = RuntimeEnvironment.getApplication().getSharedPreferences("open_trades_close_guard_test", Context.MODE_PRIVATE); prefs.edit().clear().commit()
        filesDir = Files.createTempDirectory("otcg").toFile()
        OpenTradesBootstrap.resetForTest(); PremiumHistoryCache.resetForTest()
    }
    @After fun tearDown() { held.forEach { it.countDown() }; OpenTradesBootstrap.resetForTest(); prefs.edit().clear().commit(); filesDir.deleteRecursively() }

    private fun trade(id: String, pnl: Int = 0) = JSONObject().put("id", id).put("paper", true).put("status", "OPEN").put("current_pnl", pnl)
    private fun list(vararg t: JSONObject) = JSONArray().also { a -> t.forEach { a.put(it) } }
    private fun ids(raw: String?) = JSONArray(raw ?: "[]").let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("id") } }
    private fun local() = prefs.getString("open_trades", "[]")

    /** What NativeBridge.recordClosedTrade does (recordClosedTradeToNative in the PWA), against the same preferences file. */
    private fun recordClosed(p: SharedPreferences, id: String) {
        val rec = ClosedTradeLedger.record(p.getString(ClosedTradeLedger.CLOSED_TRADES_PREF, "[]"), p.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]"),
            JSONObject().put("id", id).put("status", "CLOSED").toString())!!
        assertTrue(p.edit().putString(ClosedTradeLedger.CLOSED_TRADES_PREF, rec.closedTradesJson).putString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, rec.pendingTradesJson).commit())
    }
    private fun staleOpen(vararg id: String) = JSONArray().also { a -> id.forEach { a.put(trade(it)) } }
    private fun ruleB(id: String, state: String) {
        val dir = EvExperiment.stateDir(filesDir); dir.mkdirs()
        File(dir, "rule_b_ledger.json").writeText(JSONObject().put("schema", RuleBFillLedger.SCHEMA)
            .put("trades", JSONObject().put(id, JSONObject().put("trade_id", id).put("state", state))).toString())
        OpenTradesStore.install(filesDir)
    }

    // ================================================================ the demonstrated last-position case
    /** The PWA's real order, with the cloud still saying OPEN: removal, bootstrap requested, close recorded, then the stale answer. */
    @Test fun render_lastPositionClosed_theStaleOpenRowIsNotReAdded() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString())                 // the position exists locally
        val queued = ArrayList<Runnable>(); OpenTradesBootstrap.runner = { queued.add(it) }
        OpenTradesBootstrap.fetch = { staleOpen("p1") }                             // the remote CLOSED update is pending: still OPEN
        OpenTradesStore.write(prefs, "[]")                                          // 1. removeOpenTradeFromState -> setOpenTrades([])
        OpenTradesBootstrap.read(prefs)                                             // 2. renderAll(): the list is empty, a bootstrap is queued
        assertEquals(1, queued.size)
        recordClosed(prefs, "p1")                                                   // 3. recordClosedTradeToNative
        queued.removeAt(0).run()                                                    // 4. the worker runs; Supabase still says OPEN
        assertEquals("the closed position stays closed", "[]", local())
        assertEquals("CLOUD_EMPTY", OpenTradesBootstrap.state(prefs).getString("state"))
        assertEquals("CLOUD_ONLY_LOCALLY_CLOSED", OpenTradesBootstrap.state(prefs).getString("outcome"))
    }

    /** Even if the cloud answer lands BEFORE the close is recorded (a fast network), the removal tombstone already protects it. */
    @Test fun render_theAnswerBeforeTheCloseRecordIsStillExcludedByTheRemovalTombstone() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString())
        OpenTradesStore.write(prefs, "[]")
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.applyCloud(prefs, OpenTradesStore.generation(), staleOpen("p1")))
        assertEquals("[]", local())
        assertTrue("the tombstone was committed together with the removal", JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).has("p1"))
    }

    @Test fun service_lastPositionClosed_theStaleOpenRowIsNotReAdded_whenTheRemoteCloseIsPendingOrFailed() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString()); OpenTradesStore.write(prefs, "[]"); recordClosed(prefs, "p1")
        repeat(10) { assertEquals("every retry while the remote close is pending", OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("p1") }) }
        assertEquals("[]", local())
    }

    @Test fun restart_withAPendingClose_theCloseDecisionSurvives() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString()); OpenTradesStore.write(prefs, "[]"); recordClosed(prefs, "p1")
        // process restart: every in-memory object is new, only the preferences file survives
        OpenTradesBootstrap.resetForTest()
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("p1") })
        assertEquals("[]", local())
        // even with the tombstone gone (expired or never written), the durable pending close ledger still excludes the id
        prefs.edit().remove(OpenTradesStore.TOMBSTONE_KEY).commit()
        OpenTradesBootstrap.resetForTest()
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("p1") })
        // after the server shows the close, pending is cleared but the closed ledger still holds the id
        val remote = JSONArray().put(JSONObject().put("id", "p1").put("status", "CLOSED")).toString()
        val rec = ClosedTradeLedger.reconcileRemote(remote, prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]"))!!
        prefs.edit().putString(ClosedTradeLedger.CLOSED_TRADES_PREF, rec.closedTradesJson).putString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, rec.pendingTradesJson).commit()
        assertEquals("[]", JSONArray(prefs.getString(ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF, "[]")).toString())
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("p1") })
    }

    // ================================================================ genuine recovery still works
    @Test fun genuineEmptyCacheRecoveryStillRestoresOpenPositions() {
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("cloud-1", "cloud-2") })
        assertEquals(listOf("cloud-1", "cloud-2"), ids(local()))
        // and through the render path
        prefs.edit().clear().commit(); OpenTradesBootstrap.resetForTest()
        OpenTradesBootstrap.runner = { it.run() }; OpenTradesBootstrap.fetch = { staleOpen("cloud-3") }
        OpenTradesBootstrap.read(prefs)
        assertEquals(listOf("cloud-3"), ids(local())); assertEquals("LOCAL", OpenTradesBootstrap.state(prefs).getString("state"))
    }

    /** A stale candidate for a closed id stays excluded even when it arrives in a mixed list; the genuine rows still recover. */
    @Test fun aMixedListDropsTheClosedIdAndRecoversTheOthers_onBothPaths() {
        OpenTradesStore.write(prefs, list(trade("closed-1"), trade("kept-open")).toString())
        OpenTradesStore.write(prefs, list(trade("kept-open")).toString())              // closed-1 is closed; kept-open stays
        recordClosed(prefs, "closed-1")
        OpenTradesStore.write(prefs, "[]")                                             // later kept-open is closed too, so local is empty
        recordClosed(prefs, "kept-open")
        // a mixed answer: both closed ids plus one never seen locally (a genuine position from another install)
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("closed-1", "genuine-new", "kept-open") })
        assertEquals("only the genuine row is restored", listOf("genuine-new"), ids(local()))
        // the same through the render path
        prefs.edit().putString("open_trades", "[]").commit(); OpenTradesBootstrap.resetForTest()
        OpenTradesBootstrap.runner = { it.run() }; OpenTradesBootstrap.fetch = { staleOpen("closed-1", "genuine-2") }
        OpenTradesBootstrap.read(prefs)
        assertEquals(listOf("genuine-2"), ids(local()))
    }

    @Test fun reAddingAPositionClearsItsTombstone_butNotForeverClosedOnes() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString()); OpenTradesStore.write(prefs, "[]")
        assertTrue(JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).has("p1"))
        OpenTradesStore.write(prefs, list(trade("p1")).toString())                      // e.g. ev12InstallOpen after NOT_RECORDED: the position is restored
        assertFalse("written back: no longer a removal", JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).has("p1"))
        OpenTradesStore.write(prefs, "[]")
        assertTrue(JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).has("p1"))
    }

    @Test fun tombstonesExpireAndAreBounded() {
        var t = 1_000_000_000L; OpenTradesStore.wall = { t }
        OpenTradesStore.write(prefs, list(trade("old")).toString()); OpenTradesStore.write(prefs, "[]")
        t += OpenTradesStore.TOMBSTONE_TTL_MS + 1
        assertEquals("an expired tombstone no longer blocks (the closed ledger is the durable record)", OpenTradesStore.Cloud.APPLIED, OpenTradesStore.applyCloud(prefs, OpenTradesStore.generation(), staleOpen("old")))
        prefs.edit().clear().commit(); OpenTradesStore.resetForTest(); OpenTradesStore.wall = { t }
        for (i in 0 until 300) { OpenTradesStore.write(prefs, list(trade("t$i")).toString()); OpenTradesStore.write(prefs, "[]"); t += 1 }
        assertTrue("bounded", JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).length() <= OpenTradesStore.TOMBSTONE_MAX)
    }

    // ================================================================ Rule B / manual arbitration is read, not changed
    @Test fun ruleBAndManualTerminalStatesExcludeTheId_unresolvedDoesNot() {
        ruleB("rb-filled", "EXIT_FILLED")
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("rb-filled") })
        ruleB("rb-manual", "MANUAL_CLOSED")
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("rb-manual") })
        ruleB("rb-unresolved", "UNRESOLVED")                                              // no fill: the position is still open
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("rb-unresolved") })
        assertEquals(listOf("rb-unresolved"), ids(local()))
        assertTrue("an unreadable ledger never blocks unrelated recovery", run {
            File(EvExperiment.stateDir(filesDir), "rule_b_ledger.json").writeText("{not json"); prefs.edit().putString("open_trades", "[]").commit(); OpenTradesStore.resetForTest(); OpenTradesStore.install(filesDir)
            OpenTradesStore.bootstrapFromCloud(prefs) { staleOpen("other") } == OpenTradesStore.Cloud.APPLIED })
    }

    // ================================================================ Codex R3 item 2: generation captured at ENQUEUE time
    @Test fun renderBootstrap_queuedThenEntryAndCloseBeforeTheWorkerRuns_theLateOpenSnapshotIsDiscarded() {
        val queued = ArrayList<Runnable>(); OpenTradesBootstrap.runner = { queued.add(it) }
        OpenTradesBootstrap.fetch = { staleOpen("closed-meanwhile") }
        assertEquals("[]", OpenTradesBootstrap.read(prefs)); assertEquals(1, queued.size)    // queued while local is empty
        OpenTradesStore.write(prefs, list(trade("closed-meanwhile")).toString())               // an entry before the worker runs...
        OpenTradesStore.write(prefs, "[]")                                                     // ...and its close: the list is empty again
        queued.removeAt(0).run()                                                               // the worker runs and fetches the stale OPEN row
        assertEquals("discarded by the enqueue-time generation, not merely excluded by id", OpenTradesBootstrap.Outcome.DISCARDED_LOCAL_WON.name, OpenTradesBootstrap.state(prefs).getString("outcome"))
        assertEquals("[]", local())
    }

    // ================================================================ persistence and wiring
    @Test fun aFailedCommitWritesNeitherTheListNorItsTombstone() {
        OpenTradesStore.write(prefs, list(trade("p1")).toString())
        val failing = object : SharedPreferences by prefs {
            override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor by prefs.edit() {
                override fun putString(key: String?, value: String?) = this
                override fun commit() = false
                override fun apply() {}
            }
        }
        val gen = OpenTradesStore.generation()
        assertEquals(OpenTradesStore.Write.FAILED, OpenTradesStore.write(failing, "[]"))
        assertEquals("nothing changed: the position is still open, no tombstone, same generation", listOf("p1"), ids(local()))
        assertFalse(JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).has("p1")); assertEquals(gen, OpenTradesStore.generation())
    }

    @Test fun theRealBridgeCloseRoute_removalThenRecordClosedTrade_protectsTheLastPosition() {
        val app = RuntimeEnvironment.getApplication()
        val appPrefs = app.getSharedPreferences("market_radar", Context.MODE_PRIVATE); appPrefs.edit().clear().commit()
        val bridge = NativeBridge(app)
        try { bridge.setOpenTrades(list(trade("p1")).toString()) } catch (_: Exception) { /* PositionTickService.ensureRunning needs a device */ }
        try { bridge.setOpenTrades("[]") } catch (_: Exception) { }
        assertTrue(bridge.recordClosedTrade(JSONObject().put("id", "p1").put("status", "CLOSED").toString()))
        OpenTradesBootstrap.runner = { it.run() }; OpenTradesBootstrap.fetch = { staleOpen("p1") }
        assertEquals("[]", bridge.getOpenTrades())
        assertEquals("[]", appPrefs.getString("open_trades", "[]"))
        assertEquals("CLOUD_EMPTY", JSONObject(bridge.getOpenTradesState()).getString("state"))
        appPrefs.edit().clear().commit()
    }

    @Test fun theGuardIsWiredAtProcessStart() {
        val root = listOf(File("src/main/java/com/marketradar/app"), File("app/src/main/java/com/marketradar/app")).first { it.exists() }
        assertTrue(File(root, "MarketRadarApp.kt").readText().contains("OpenTradesStore.install(filesDir)"))
        assertTrue(File(root, "RenderPathCaches.kt").readText().contains("val genAtEnqueue = OpenTradesStore.generation()"))
    }
}
