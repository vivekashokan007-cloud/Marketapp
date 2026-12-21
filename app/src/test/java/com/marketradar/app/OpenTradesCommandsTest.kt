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
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * Codex R3-lite regressions (native side): ID-scoped commands instead of whole-list snapshots, the legacy whole-list write that
 * can no longer remove or tombstone, honest persistence under the real Android commit semantics, and a Rule B ledger read that
 * is lock-free, side-effect-free and bounded. JVM/Robolectric tests, not device observations.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class OpenTradesCommandsTest {
    private lateinit var prefs: SharedPreferences
    private lateinit var filesDir: File
    private val held = ArrayList<CountDownLatch>()

    @Before fun setUp() {
        prefs = RuntimeEnvironment.getApplication().getSharedPreferences("open_trades_commands_test", Context.MODE_PRIVATE); prefs.edit().clear().commit()
        filesDir = Files.createTempDirectory("otcmd").toFile()
        OpenTradesBootstrap.resetForTest(); PremiumHistoryCache.resetForTest()
    }
    @After fun tearDown() { held.forEach { it.countDown() }; OpenTradesBootstrap.resetForTest(); prefs.edit().clear().commit(); filesDir.deleteRecursively() }

    private fun trade(id: String, pnl: Int = 0) = JSONObject().put("id", id).put("paper", true).put("status", "OPEN").put("current_pnl", pnl)
    private fun list(vararg t: JSONObject) = JSONArray().also { a -> t.forEach { a.put(it) } }
    private fun ids(raw: String?) = JSONArray(raw ?: "[]").let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("id") } }
    private fun open(p: SharedPreferences) = ids(p.getString("open_trades", "[]"))
    private fun markers(p: SharedPreferences) = JSONObject(p.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).keys().asSequence().toSet()
    private fun enter(p: SharedPreferences, id: String, pnl: Int = 0) = OpenTradesStore.upsert(p, trade(id, pnl).toString())
    private fun ruleBDir(): File = EvExperiment.stateDir(filesDir).also { it.mkdirs() }
    private fun ruleB(id: String, state: String) {
        File(ruleBDir(), "rule_b_ledger.json").writeText(JSONObject().put("schema", RuleBFillLedger.SCHEMA)
            .put("trades", JSONObject().put(id, JSONObject().put("trade_id", id).put("state", state))).toString())
        OpenTradesStore.install(filesDir)
    }
    private fun closedMarkers(p: SharedPreferences, id: String) = OpenTradesStore.recordClosed(p, JSONObject().put("id", id).put("status", "CLOSED").toString())

    // ============================================================ the passive startup/resume write can no longer defeat the guard
    /** The late-recovered position: the cloud bootstrap restores it natively AFTER the PWA read its (empty) list. */
    @Test fun aLateRecoveredPosition_survivesAnOlderEmptyOrStaleWholeListWrite_andLeavesNoCloseMarker() {
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("recovered", 40)) })
        // the older PWA's boot/resume `setOpenTrades(<its older copy>)`: empty, then stale with other content
        assertEquals(OpenTradesStore.Write.UNCHANGED, OpenTradesStore.write(prefs, "[]"))
        assertEquals(listOf("recovered"), open(prefs)); assertTrue("no close marker was created", markers(prefs).isEmpty())
        OpenTradesStore.write(prefs, list(trade("stale-other")).toString())
        assertEquals("the stale copy adds its own missing row but never removes the recovered one", listOf("recovered", "stale-other"), open(prefs))
        assertTrue(markers(prefs).isEmpty())
        // and a later cloud/bootstrap guard still sees no close decision for the recovered position
        assertFalse("recovered" in OpenTradesStore.closeDecisionIds(prefs))
    }

    @Test fun theLegacyWholeListWrite_neverOverwritesAPresentRow_neverRemoves_neverTouchesMarkers() {
        enter(prefs, "a", 10); enter(prefs, "b", 20)
        OpenTradesStore.update(prefs) { JSONArray(it).also { a -> a.getJSONObject(0).put("current_pnl", 99) }.toString() }   // the service's live mark
        OpenTradesStore.write(prefs, list(trade("a", -5)).toString())                                                       // a stale copy of "a", without "b"
        val now = JSONArray(prefs.getString("open_trades", ""))
        assertEquals(listOf("a", "b"), ids(now.toString())); assertEquals("live mark kept", 99, now.getJSONObject(0).getInt("current_pnl"))
        // a recorded close is neither resurrected by a stale write nor cleared by it
        OpenTradesStore.remove(prefs, "b"); closedMarkers(prefs, "b")
        val before = markers(prefs)
        OpenTradesStore.write(prefs, list(trade("a"), trade("b")).toString())
        assertEquals(listOf("a"), open(prefs)); assertEquals("a stale write cannot clear a marker", before, markers(prefs))
    }

    @Test fun onlyIntentionalRemovalsCreateCloseMarkers() {
        enter(prefs, "p1"); enter(prefs, "p2")
        OpenTradesStore.update(prefs) { list(trade("p1")).toString() }                       // the service's transform dropped p2: not a close decision
        OpenTradesStore.write(prefs, "[]")                                                   // a passive empty snapshot: not a close decision
        assertTrue("neither a transform nor a snapshot creates a marker", markers(prefs).isEmpty())
        assertEquals(OpenTradesStore.Outcome.APPLIED, OpenTradesStore.remove(prefs, "p1").outcome)
        assertEquals(setOf("p1"), markers(prefs))
        assertEquals("the marker is written even when the row is absent (the cloud may still say OPEN)", OpenTradesStore.Outcome.APPLIED, OpenTradesStore.remove(prefs, "ghost").outcome)
        assertEquals(setOf("p1", "ghost"), markers(prefs))
        assertEquals("idempotent", OpenTradesStore.Outcome.UNCHANGED, OpenTradesStore.remove(prefs, "ghost").outcome)
        assertEquals(OpenTradesStore.Outcome.REJECTED_INVALID, OpenTradesStore.remove(prefs, "  ").outcome)
    }

    @Test fun commandsRejectInvalidRows_andAreBounded() {
        assertEquals(OpenTradesStore.Outcome.REJECTED_INVALID, OpenTradesStore.upsert(prefs, "[1]").outcome)
        assertEquals(OpenTradesStore.Outcome.REJECTED_INVALID, OpenTradesStore.upsert(prefs, "not json").outcome)
        assertEquals("a row without an id is refused", OpenTradesStore.Outcome.REJECTED_INVALID, OpenTradesStore.upsert(prefs, JSONObject().put("paper", true).toString()).outcome)
        assertEquals(OpenTradesStore.Outcome.REJECTED_INVALID, OpenTradesStore.upsert(prefs, JSONObject().put("id", "x").put("blob", "z".repeat(OpenTradesStore.MAX_ROW_CHARS)).toString()).outcome)
        assertFalse(prefs.contains("open_trades"))
        repeat(OpenTradesStore.MAX_ROWS) { assertTrue(enter(prefs, "r$it").ok) }
        assertEquals("the list is bounded", OpenTradesStore.Outcome.REJECTED_INVALID, enter(prefs, "one-too-many").outcome)
        assertEquals(OpenTradesStore.MAX_ROWS, open(prefs).size)
        assertEquals("an identical re-send is UNCHANGED, not a rewrite", OpenTradesStore.Outcome.UNCHANGED, enter(prefs, "r0").outcome)
    }

    @Test fun anEntryIsRefusedForEveryKindOfLocalCloseDecision_andWritesNothing() {
        ruleB("rb-filled", "EXIT_FILLED")
        assertEquals(OpenTradesStore.Outcome.REFUSED_CLOSED, enter(prefs, "rb-filled").outcome)
        ruleB("rb-manual", "MANUAL_CLOSED")
        assertEquals(OpenTradesStore.Outcome.REFUSED_CLOSED, enter(prefs, "rb-manual").outcome)
        ruleB("rb-unresolved", "UNRESOLVED")
        assertEquals("UNRESOLVED means still open", OpenTradesStore.Outcome.APPLIED, enter(prefs, "rb-unresolved").outcome)
        closedMarkers(prefs, "ledger-closed")
        assertEquals(OpenTradesStore.Outcome.REFUSED_CLOSED, enter(prefs, "ledger-closed").outcome)
        OpenTradesStore.remove(prefs, "removed")
        assertEquals(OpenTradesStore.Outcome.REFUSED_CLOSED, enter(prefs, "removed").outcome)
        assertEquals(listOf("rb-unresolved"), open(prefs))
        // the allowed rollback: a bare removal marker can be undone, a recorded or arbitrated close cannot
        assertEquals(OpenTradesStore.Outcome.APPLIED, OpenTradesStore.restore(prefs, trade("removed").toString()).outcome)
        ruleB("rb-manual", "MANUAL_CLOSED")
        assertEquals(OpenTradesStore.Outcome.REFUSED_DURABLE_CLOSE, OpenTradesStore.restore(prefs, trade("rb-manual").toString()).outcome)
        assertEquals(OpenTradesStore.Outcome.REFUSED_DURABLE_CLOSE, OpenTradesStore.restore(prefs, trade("ledger-closed").toString()).outcome)
        assertEquals(listOf("rb-unresolved", "removed"), open(prefs))
    }

    // ============================================================ entry and close stay available while the cloud is unknown / offline (Paper)
    @Test fun paperEntryAndCloseWork_whileTheCloudBootstrapIsPendingOrFailed_andFailedStaysDistinctFromEmpty() {
        val latch = CountDownLatch(1); held += latch
        val queued = ArrayList<Runnable>(); OpenTradesBootstrap.runner = { queued.add(it) }
        OpenTradesBootstrap.fetch = { latch.await(30, TimeUnit.SECONDS); null }
        assertEquals("[]", OpenTradesBootstrap.read(prefs)); assertEquals("PENDING", OpenTradesBootstrap.state(prefs).getString("state"))
        assertEquals("entry while the bootstrap is pending", OpenTradesStore.Outcome.APPLIED, enter(prefs, "paper-local-1").outcome)
        assertEquals("close while the bootstrap is pending", OpenTradesStore.Outcome.APPLIED, OpenTradesStore.remove(prefs, "paper-local-1").outcome)
        // the request fails (offline): FAILED = unknown, never an authoritative empty list; entry and close still work
        latch.countDown(); OpenTradesBootstrap.fetch = { throw java.io.IOException("offline") }
        queued.removeAt(0).run()
        assertEquals("FAILED", OpenTradesBootstrap.state(prefs).getString("state"))
        assertEquals(OpenTradesStore.Outcome.APPLIED, enter(prefs, "paper-local-2").outcome)
        assertEquals("LOCAL", OpenTradesBootstrap.state(prefs).getString("state"))
        assertEquals(OpenTradesStore.Outcome.APPLIED, OpenTradesStore.remove(prefs, "paper-local-2").outcome)
        assertEquals("still FAILED, not CLOUD_EMPTY: a failed check is not an empty cloud", "FAILED", OpenTradesBootstrap.state(prefs).getString("state"))
        // an authoritative empty answer is a different state
        OpenTradesBootstrap.fetch = { JSONArray() }; OpenTradesBootstrap.bootstrapNow(prefs)
        assertEquals("CLOUD_EMPTY", OpenTradesBootstrap.state(prefs).getString("state"))
        assertFalse("nothing was ever entered under a closed id again", "paper-local-1" in open(prefs))
    }

    // ============================================================ honest persistence (Android memory-before-disk semantics)
    @Test fun theModeledEditorReallyBehavesLikeAndroid_memoryFirst_failedEditsPersistWithALaterWrite() {
        val p = ModeledPrefs(); p.failDiskWrites = 1
        assertFalse(p.edit().putString("a", "1").commit())
        assertEquals("memory has the failed edit", "1", p.getString("a", null)); assertNull("disk does not", p.diskString("a"))
        assertTrue("a LATER successful commit of another key writes the whole map", p.edit().putString("b", "2").commit())
        assertEquals("so the failed edit became durable", "1", p.diskString("a"))
        assertEquals("1", p.restart().getString("a", null))
    }

    @Test fun aFailedClose_isNotAnAcknowledgedClose_afterARestart_andIsRetriedAndStaysVisible() {
        val p = ModeledPrefs()
        assertEquals(OpenTradesStore.Outcome.APPLIED, enter(p, "pos").outcome)
        p.failDiskWrites = Int.MAX_VALUE
        val failed = OpenTradesStore.remove(p, "pos")
        assertEquals(OpenTradesStore.Outcome.FAILED_PERSIST, failed.outcome); assertFalse(failed.ok)
        assertEquals("the failed close did not claim anything: the position is still open in memory", listOf("pos"), open(p))
        assertTrue("and no marker was left behind", markers(p).isEmpty())
        assertFalse("a failed recordClosed is not recorded", closedMarkers(p, "pos"))
        assertTrue("the failed close ledger edit was reverted too", p.getString(ClosedTradeLedger.CLOSED_TRADES_PREF, null) == null)
        // an unrelated later write that succeeds must NOT persist the failed close (memory was reverted)
        p.failDiskWrites = 0
        assertTrue(p.edit().putString("unrelated", "x").commit())
        val restarted = p.restart()
        assertEquals("after a restart the position is still open: no unacknowledged close", listOf("pos"), open(restarted))
        assertTrue(markers(restarted).isEmpty()); assertNull(restarted.getString(ClosedTradeLedger.CLOSED_TRADES_PREF, null))
        // the cloud still says OPEN and nothing says it was closed: the bootstrap does not hide it, and it is not re-added twice
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.bootstrapFromCloud(restarted) { list(trade("pos")) })
        // retry succeeds and IS durable across a restart
        assertEquals(OpenTradesStore.Outcome.APPLIED, OpenTradesStore.remove(p, "pos").outcome)
        assertTrue(closedMarkers(p, "pos"))
        val after = p.restart()
        assertEquals(emptyList<String>(), open(after)); assertEquals(setOf("pos"), markers(after))
        assertEquals(OpenTradesStore.Cloud.ALL_LOCALLY_CLOSED, OpenTradesStore.bootstrapFromCloud(after) { list(trade("pos")) })
    }

    @Test fun aFailedEntryOrRestoreIsReportedAndLeavesTheMarkerInPlace() {
        val p = ModeledPrefs()
        enter(p, "pos"); OpenTradesStore.remove(p, "pos")
        p.failDiskWrites = 1
        val r = OpenTradesStore.restore(p, trade("pos").toString())
        assertEquals(OpenTradesStore.Outcome.FAILED_PERSIST, r.outcome)
        assertEquals("rollback not applied: still removed, marker still there", emptyList<String>(), open(p)); assertEquals(setOf("pos"), markers(p))
        assertEquals(setOf("pos"), markers(p.restart()))
        assertEquals("the retry works", OpenTradesStore.Outcome.APPLIED, OpenTradesStore.restore(p, trade("pos").toString()).outcome)
        assertEquals(listOf("pos"), open(p.restart())); assertTrue(markers(p.restart()).isEmpty())
    }

    // ============================================================ the Rule B ledger read: not under the lock, no side effects, bounded
    @Test fun aSlowOrHeldRuleBLedgerLockCannotBlockTheStoresWriters() {
        ruleB("rb", "EXIT_FILLED")
        val lockField = RuleBFillLedger::class.java.getDeclaredField("lock").also { it.isAccessible = true }
        val ledgerLock = lockField.get(null)
        val holding = CountDownLatch(1); val release = CountDownLatch(1); held += release
        val t = Thread { synchronized(ledgerLock) { holding.countDown(); release.await(60, TimeUnit.SECONDS) } }.apply { isDaemon = true; start() }
        assertTrue(holding.await(5, TimeUnit.SECONDS))
        val done = CountDownLatch(1); val acks = ArrayList<String>()
        val worker = Thread {
            acks.add(enter(prefs, "while-ledger-locked").outcome.name)
            acks.add(OpenTradesStore.remove(prefs, "while-ledger-locked").outcome.name)
            acks.add(OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("rb")) }.name)
            done.countDown()
        }.apply { isDaemon = true; start() }
        val finished = done.await(10, TimeUnit.SECONDS)
        release.countDown(); t.join(5_000); worker.join(5_000)
        assertTrue("every command completed while another thread held the ledger's own lock: $acks", finished)
        assertEquals(listOf("APPLIED", "APPLIED", "ALL_LOCALLY_CLOSED"), acks)
    }

    @Test fun anUnreadableRuleBLedgerIsReportedNotRenamed_andNeverBlocksUnrelatedPositions() {
        val f = File(ruleBDir(), "rule_b_ledger.json"); f.writeText("{not json"); OpenTradesStore.install(filesDir)
        val ack = enter(prefs, "unrelated")
        assertEquals(OpenTradesStore.Outcome.APPLIED, ack.outcome); assertTrue(ack.detail.orEmpty().contains("RULE_B_LEDGER_UNREADABLE"))
        assertEquals(OpenTradesStore.Cloud.DISCARDED_LOCAL_WON, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("x")) })
        OpenTradesStore.remove(prefs, "unrelated")
        assertEquals(OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("other")) })
        assertTrue("the store never renamed or rewrote the unreadable file", f.exists() && f.readText() == "{not json")
        assertTrue(ruleBDir().listFiles()!!.none { it.name.contains("corrupt") })
        // the ledger's OWN writers keep their existing recovery path (rename aside), unchanged
        RuleBFillLedger.load(ruleBDir())
        assertTrue(ruleBDir().listFiles()!!.any { it.name.contains("corrupt") })
    }

    @Test fun anOversizeRuleBLedgerIsNotReadWholeIntoMemory() {
        val f = File(ruleBDir(), "rule_b_ledger.json")
        f.outputStream().use { o -> val chunk = ByteArray(1024 * 1024) { ' '.code.toByte() }; repeat(5) { o.write(chunk) } }
        OpenTradesStore.install(filesDir)
        val snap = RuleBFillLedger.terminalClosedSnapshot(ruleBDir())
        assertFalse(snap.readable); assertTrue(snap.ids.isEmpty()); assertTrue("a stable (non-negative) revision", snap.revision >= 0)
        assertEquals(OpenTradesStore.Outcome.APPLIED, enter(prefs, "ok").outcome)
    }

    @Test fun aLedgerChangeBetweenTheReadAndTheLockIsDetectedAndRetried() {
        ruleB("other", "UNRESOLVED")
        val fired = AtomicBoolean(false)
        OpenTradesStore.afterRuleBReadHook = {
            if (fired.compareAndSet(false, true)) {   // another writer closes "late" after the snapshot was read but before the lock was taken
                assertEquals("MANUAL_PENDING", RuleBFillLedger.manualCloseRequest(ruleBDir(), "late", null, "{\"status\":\"CLOSED\"}", 1L))
            }
        }
        assertEquals("the retry re-reads the ledger and sees the close", OpenTradesStore.Outcome.REFUSED_CLOSED, enter(prefs, "late").outcome)
        assertTrue(open(prefs).isEmpty())
    }

    @Test fun aLedgerThatKeepsChangingYieldsContended_andChangesNothing() {
        ruleB("other", "UNRESOLVED")
        val n = AtomicInteger()
        OpenTradesStore.afterRuleBReadHook = { RuleBFillLedger.manualCloseRequest(ruleBDir(), "churn-${n.incrementAndGet()}", null, "{\"status\":\"CLOSED\"}", 1L) }
        val ack = enter(prefs, "x")
        assertEquals(OpenTradesStore.Outcome.CONTENDED, ack.outcome); assertFalse(ack.ok)
        assertEquals("bounded attempts", 3, n.get()); assertFalse(prefs.contains("open_trades"))
        val before = n.get()                       // (new ids each time: a repeated close request would not change the ledger)
        assertEquals(OpenTradesStore.Cloud.UNKNOWN, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("cloud")) })
        assertEquals("bounded attempts on the cloud path too", before + 3, n.get())
        assertFalse("nothing applied", prefs.contains("open_trades"))
        OpenTradesStore.afterRuleBReadHook = null
        assertEquals("and it works once the ledger is quiet", OpenTradesStore.Cloud.APPLIED, OpenTradesStore.bootstrapFromCloud(prefs) { list(trade("cloud")) })
    }

    @Test fun theSnapshotIsConsistentWithTheLedgersOwnWriters_andPureReadsLeaveTheRevisionAlone() {
        val dir = ruleBDir()
        val r0 = RuleBFillLedger.revision()
        assertEquals(0L, r0 and 1L)
        RuleBFillLedger.manualCloseRequest(dir, "a", null, "{\"status\":\"CLOSED\"}", 1L)
        val r1 = RuleBFillLedger.revision()
        assertTrue("a save advances the revision by a whole even step", r1 > r0 && (r1 and 1L) == 0L)
        val snap = RuleBFillLedger.terminalClosedSnapshot(dir)
        assertTrue(snap.readable); assertEquals(setOf("a"), snap.ids); assertEquals(r1, snap.revision)
        RuleBFillLedger.terminalClosedSnapshot(dir); RuleBFillLedger.pending(dir)
        assertEquals("reads never advance it", r1, RuleBFillLedger.revision())
    }

    // ============================================================ through the real bridge entry points
    @Test fun theBridgeCommandsAckWithTypedJson_andTheLegacySetterIsInsertOnly() {
        val app = RuntimeEnvironment.getApplication()
        val appPrefs = app.getSharedPreferences("market_radar", Context.MODE_PRIVATE); appPrefs.edit().clear().commit()
        val bridge = NativeBridge(app)
        try {
            val up = JSONObject(bridge.openTradeUpsert(trade("b1").toString()))
            assertTrue(up.getBoolean("ok")); assertEquals("APPLIED", up.getString("outcome")); assertEquals("b1", up.getString("id"))
            assertEquals("UNCHANGED", JSONObject(bridge.openTradeUpsert(trade("b1").toString())).getString("outcome"))
            assertEquals("REJECTED_INVALID", JSONObject(bridge.openTradeUpsert("garbage")).getString("outcome"))
            // a passive older-PWA snapshot: empty, then stale
            bridge.setOpenTrades("[]"); bridge.setOpenTrades(list(trade("stale")).toString())
            assertEquals(listOf("b1", "stale"), ids(bridge.getOpenTrades()))
            assertTrue(JSONObject(bridge.openTradeRemove("b1")).getBoolean("ok"))
            val refused = JSONObject(bridge.openTradeUpsert(trade("b1").toString()))
            assertFalse(refused.getBoolean("ok")); assertEquals("REFUSED_CLOSED", refused.getString("outcome"))
            assertTrue(JSONObject(bridge.openTradeRestore(trade("b1").toString())).getBoolean("ok"))
            assertEquals(listOf("stale", "b1"), ids(bridge.getOpenTrades()))
            assertTrue(bridge.recordClosedTrade(JSONObject().put("id", "b1").put("status", "CLOSED").toString()))
            assertEquals("the close record removed it from the open list in the same commit", listOf("stale"), ids(bridge.getOpenTrades()))
            assertEquals("REFUSED_DURABLE_CLOSE", JSONObject(bridge.openTradeRestore(trade("b1").toString())).getString("outcome"))
            bridge.setClosedTrades("[]")   // the same lock as recordClosedTrade; the pending journal is never cleared by it
            assertEquals("REFUSED_CLOSED", JSONObject(bridge.openTradeUpsert(trade("b1").toString())).getString("outcome"))
        } finally { appPrefs.edit().clear().commit() }
    }

    @Test fun theFacadeExposesTheCommands_andTheProductionBridgeIsWiredToTheStore() {
        val root = listOf(File("src/main/java/com/marketradar/app"), File("app/src/main/java/com/marketradar/app")).first { it.exists() }
        val facade = File(root, "MainActivity.kt").readText()
        for (n in listOf("openTradeUpsert", "openTradeRestore", "openTradeRemove")) {
            assertTrue("facade entry $n", facade.contains("$n: function("))
            assertTrue("bridge method $n", File(root, "NativeBridge.kt").readText().contains("fun $n("))
        }
    }

    @Test fun commandsAreSerialisedWithTheCloudApply_aLocalEntryDuringTheApplyIsNeverLost() {
        val inApply = CountDownLatch(1); val go = CountDownLatch(1); held += go
        OpenTradesStore.insideApplyHook = { inApply.countDown(); go.await(5, TimeUnit.SECONDS) }
        val g = OpenTradesStore.generation(); val r = AtomicReference<OpenTradesStore.Cloud?>()
        val a = Thread { r.set(OpenTradesStore.applyCloud(prefs, g, list(trade("cloud")))) }.apply { isDaemon = true; start() }
        assertTrue(inApply.await(5, TimeUnit.SECONDS))
        val ack = AtomicReference<OpenTradesStore.Ack?>()
        val b = Thread { ack.set(enter(prefs, "entered-during-apply")) }.apply { isDaemon = true; start() }
        Thread.sleep(200); assertNull("the entry is blocked while the cloud apply holds the critical section", ack.get())
        go.countDown(); a.join(10_000); b.join(10_000)
        assertEquals(OpenTradesStore.Cloud.APPLIED, r.get()); assertEquals(OpenTradesStore.Outcome.APPLIED, ack.get()?.outcome)
        assertEquals(listOf("cloud", "entered-during-apply"), open(prefs))
    }
    @Test fun staleServiceReconciliationRetriesWithoutDroppingAConcurrentlySavedClose() {
        enter(prefs, "pending")
        val exactPatch = JSONObject().put("status", "CLOSED").put("net_pnl", -123)
        val record = JSONObject().put("id", "pending").put("status", "CLOSED").put("pending_supabase_patch", exactPatch)
        val priorRemote = list(JSONObject().put("id", "old").put("status", "CLOSED"))
        var attempts = 0
        OpenTradesStore.beforeClosedReconcileApply = {
            if (attempts++ == 0) assertTrue(OpenTradesStore.recordClosed(prefs, record.toString()))
        }
        assertTrue(OpenTradesStore.reconcileClosedRemote(prefs, priorRemote.toString()))
        assertEquals(2, attempts)
        assertTrue(open(prefs).isEmpty())
        val pendingKey = ClosedTradeLedger.PENDING_CLOSED_TRADES_PREF
        val pending = JSONArray(prefs.getString(pendingKey, "[]"))
        assertEquals(1, pending.length())
        assertEquals(exactPatch.toString(), pending.getJSONObject(0).getJSONObject("pending_supabase_patch").toString())
        assertTrue(markers(prefs).contains("pending"))
        assertTrue(OpenTradesStore.reconcileClosedRemote(prefs,
            list(JSONObject().put("id", "pending").put("status", "CLOSED")).toString()))
        assertTrue(ids(prefs.getString(pendingKey, "[]")).isEmpty())
    }

}
