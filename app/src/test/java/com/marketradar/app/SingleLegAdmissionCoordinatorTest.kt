package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

/** Codex R7 s2: paused-transport integration tests for the native single-leg admission path. */
class SingleLegAdmissionCoordinatorTest {
    private fun state(
        decisionId: String? = "idx1_a", key: String? = "NSE_FO|1", enabled: Boolean = true, paper: Boolean = true,
        selector: String = "BOTH", openTrades: String = "[]", capital: Double? = 250000.0, rev: Long = 1,
    ) = SingleLegAdmissionCoordinator.State("{}", "BNF", decisionId, key, "BUY_CE", 30, listOf("NSE_FO|1"),
        enabled, paper, selector, openTrades, capital, 10.0, rev)

    private class Rig(initial: SingleLegAdmissionCoordinator.State) {
        val st = AtomicReference(initial)
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val fetches = AtomicInteger(0)
        val admits = AtomicInteger(0)
        val lastProbe = AtomicReference<String?>(null)
        var admitResult: (SingleLegAdmissionCoordinator.Call) -> String? = { c ->
            lastProbe.set(c.probe.current())
            """{"status":"ADMITTED","position_id":"sl1_x","request_id":"${c.requestId}"}"""
        }
        var reconcileResult: (String) -> String? = { null }
        var cancelResult: (String) -> String? = { id -> """{"found":true,"status":"REJECTED","reason":"CANCELLED_BEFORE_COMMIT","fence":true,"request_id":"$id"}""" }
        val cancels = AtomicInteger(0)
        val wall = AtomicLong(1_000_000L)
        val transport = ManagedReadAdapters.Transport { _, _, _ ->
            fetches.incrementAndGet(); entered.countDown(); release.await(5, TimeUnit.SECONDS)
            ManagedReadAdapters.Response(200, """{"status":"success","data":{}}""")
        }
        var coord = SingleLegAdmissionCoordinator(
            readState = { st.get() }, transport = { transport },
            clocks = ManagedReadAdapters.Clocks({ wall.get() }, { wall.get() }),
            admit = { c -> admits.incrementAndGet(); admitResult(c) },
            reconcile = { reconcileResult(it) },
            cancel = { cancels.incrementAndGet(); cancelResult(it) },
            executor = Executors.newSingleThreadExecutor(),
            sleeper = { wall.addAndGet(it * 20); Thread.sleep(1) },
            legacyEntryOpen = { true } /* mechanics under test; production default refuses */)

        fun copyWith(c: SingleLegAdmissionCoordinator): Rig { coord = c; return this }

        fun await(id: String): JSONObject {
            val end = System.currentTimeMillis() + 5000
            while (System.currentTimeMillis() < end) {
                val j = JSONObject(coord.status(id))
                if (j.optBoolean("completed")) return j
                Thread.sleep(5)
            }
            throw AssertionError("not completed")
        }
    }

    private fun changedDuringFetch(change: (SingleLegAdmissionCoordinator.State) -> SingleLegAdmissionCoordinator.State,
                                   field: String) {
        val rig = Rig(state())
        val p = JSONObject(rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r1"))
        assertEquals("PENDING", p.getString("status"))               // non-blocking: returns before the fetch ends
        assertTrue(rig.entered.await(5, TimeUnit.SECONDS))
        assertEquals("PENDING", JSONObject(rig.coord.status("r1")).getString("status"))
        rig.st.set(change(rig.st.get()))                              // change while the transport is paused
        rig.release.countDown()
        val out = rig.await("r1")
        assertEquals("REJECTED", out.getString("status"))
        assertEquals("STATE_CHANGED_DURING_FETCH:$field", out.getString("reason"))
        assertEquals(0, rig.admits.get())                             // the old proposal never reaches commit
    }

    @Test fun toggleOffDuringFetch() = changedDuringFetch({ it.copy(enabled = false) }, "enabled")
    @Test fun modeChangedDuringFetch() = changedDuringFetch({ it.copy(paper = false) }, "mode")
    @Test fun selectorChangedDuringFetch() = changedDuringFetch({ it.copy(selector = "NF") }, "selector")
    @Test fun decisionChangedDuringFetch() = changedDuringFetch({ it.copy(decisionId = "idx1_b") }, "decision_id")
    @Test fun capitalChangedDuringFetch() = changedDuringFetch({ it.copy(capital = 1000.0, configRevision = 2) }, "capital")
    @Test fun openManagedExposureDuringFetch() =
        changedDuringFetch({ it.copy(openTrades = """[{"index_key":"BNF","status":"OPEN","managed_policy_id":"index_managed_v1"}]""") }, "open_trades")
    @Test fun configRevisionDuringFetch() = changedDuringFetch({ it.copy(configRevision = 9) }, "config_revision")

    @Test fun unchangedStateCommitsWithProbeAndDeadline() {
        val rig = Rig(state())
        val seen = AtomicReference<SingleLegAdmissionCoordinator.Call?>(null)
        val base = rig.admitResult
        rig.admitResult = { c -> seen.set(c); base(c) }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r2")
        rig.release.countDown()
        val out = rig.await("r2")
        assertEquals("ADMITTED", out.getString("status"))
        assertEquals(1, rig.fetches.get())                            // BUY: quote only, no margin call
        val c = seen.get()!!
        assertEquals("r2", c.requestId)
        assertEquals(1_000_000L + 15_000L, c.deadlineMs)
        val probe = JSONObject(rig.lastProbe.get())
        assertEquals("idx1_a", probe.getJSONObject("decisions").getJSONObject("BNF").getString("decision_id"))
        assertEquals(250000.0, probe.getDouble("capital"), 0.0)
        assertEquals(1L, probe.getLong("config_revision"))
    }

    @Test fun probeSeesCommitTimeState() {
        // state changes AFTER the native re-read but before Python's locked commit: the probe returns the new state
        val rig = Rig(state())
        rig.admitResult = { c -> rig.st.set(rig.st.get().copy(enabled = false)); rig.lastProbe.set(c.probe.current());
            """{"status":"REJECTED","reason":"SINGLE_LEG_PAPER_DISABLED_AT_ADMISSION"}""" }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r3"); rig.release.countDown()
        rig.await("r3")
        assertFalse(JSONObject(rig.lastProbe.get()).getBoolean("enabled"))
    }

    @Test fun timeoutIsReconciledByRequestId() {
        val rig = Rig(state())
        rig.admitResult = { null }                                    // PyTimeout
        val n = AtomicInteger(0)
        rig.reconcileResult = { id -> if (n.incrementAndGet() < 3) """{"found":false,"status":"NOT_RECORDED"}"""
            else """{"found":true,"status":"ADMITTED","position_id":"sl1_x","request_id":"$id"}""" }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r4"); rig.release.countDown()
        val out = rig.await("r4")
        assertEquals("ADMITTED", out.getString("status"))
        assertTrue(out.getBoolean("reconciled"))
    }

    @Test fun timeoutStaysUnconfirmedUntilDefinitiveThenAdmitted() {
        // Codex R8 regression 3/4: commit still in flight past deadline+grace -> PENDING/OUTCOME_UNCONFIRMED (never
        // a terminal NOT_ADMITTED); when the lock frees, the recorded ADMITTED is reported.
        val rig = Rig(state())
        rig.admitResult = { null }
        rig.reconcileResult = { """{"found":false,"status":"NOT_RECORDED"}""" }
        val busy = AtomicInteger(0)
        rig.cancelResult = { id -> if (busy.incrementAndGet() < 4) """{"found":false,"status":"OUTCOME_UNCONFIRMED","reason":"STORE_LOCK_BUSY"}"""
            else """{"found":true,"status":"ADMITTED","position_id":"sl1_x","request_id":"$id"}""" }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r5"); rig.release.countDown()
        val seen = mutableListOf<String>()
        val end = System.currentTimeMillis() + 5000
        var out: JSONObject? = null
        while (System.currentTimeMillis() < end) {
            val j = JSONObject(rig.coord.status("r5"))
            if (j.optBoolean("completed")) { out = j; break }
            seen.add(j.optString("phase")); Thread.sleep(2)
        }
        assertEquals("ADMITTED", out!!.getString("status"))
        assertTrue(seen.none { it.contains("NOT_ADMITTED") })
        assertTrue(seen.contains("OUTCOME_UNCONFIRMED") || busy.get() >= 4)
    }

    @Test fun timeoutFencedIsDefinitiveRejection() {
        val rig = Rig(state())
        rig.admitResult = { null }
        rig.reconcileResult = { """{"found":false,"status":"NOT_RECORDED"}""" }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r5b"); rig.release.countDown()
        val out = rig.await("r5b")
        assertEquals("CANCELLED_BEFORE_COMMIT", out.getString("reason"))
        assertTrue(out.getBoolean("fence"))
    }

    @Test fun restartUnknownRequestIsReconciledUnderLockNotGuessed() {
        // Codex R8 regression 5: a fresh coordinator (app restart) has no memory of the id.
        val rig = Rig(state())
        rig.cancelResult = { id -> """{"found":true,"status":"ADMITTED","position_id":"sl1_x","request_id":"$id"}""" }
        val a = JSONObject(rig.coord.status("old-1"))
        assertTrue(a.getBoolean("completed")); assertEquals("ADMITTED", a.getString("status"))
        rig.cancelResult = { """{"found":false,"status":"OUTCOME_UNCONFIRMED","reason":"STORE_LOCK_BUSY"}""" }
        val b = JSONObject(rig.coord.status("old-2"))
        assertFalse(b.optBoolean("completed")); assertEquals("OUTCOME_UNCONFIRMED", b.getString("phase"))
    }

    @Test fun inFlightStatusesAreNeverEvicted() {
        val rig = Rig(state())
        rig.admitResult = { null }
        rig.reconcileResult = { """{"found":false}""" }
        rig.cancelResult = { """{"found":false,"status":"OUTCOME_UNCONFIRMED"}""" }
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "keep"); rig.release.countDown()
        Thread.sleep(50)
        val other = Rig(state(enabled = false))
        repeat(60) { other.coord.submit("BNF", "idx1_a", "NSE_FO|1", "o$it") }
        val st = JSONObject(rig.coord.status("keep"))
        assertEquals("PENDING", st.getString("status"))
    }

    @Test fun gatesClosedMakeNoBrokerCall() {
        val rig = Rig(state(enabled = false))
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r6")
        rig.await("r6")
        assertEquals(0, rig.fetches.get())
        assertEquals(1, rig.admits.get())                             // Python still records the named reason
    }

    @Test fun noProposalAndMissingCapital() {
        val rig = Rig(state(decisionId = null)); rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "r7")
        assertEquals("NO_PROPOSAL", rig.await("r7").getString("reason"))
        val p = state(capital = null).probeJson()
        assertTrue(JSONObject(p).isNull("capital"))
        assertNull(state(capital = null).diff(state(capital = null)))
        assertEquals("NaN", JSONObject(state(capital = Double.NaN).probeJson()).getString("capital"))
    }

    // ---- Codex review 17 Nov 2026 (A1): the tap is bound to the DISPLAYED decision id + instrument key ----

    /** Executor that holds the worker until released, so state can change BEFORE the first native read. */
    private class GatedExecutor : java.util.concurrent.Executor {
        val queued = java.util.concurrent.LinkedBlockingQueue<Runnable>()
        override fun execute(r: Runnable) { queued.add(r) }
        fun runNext() { queued.poll(5, TimeUnit.SECONDS)!!.run() }
    }

    private fun gatedRig(initial: SingleLegAdmissionCoordinator.State): Pair<Rig, GatedExecutor> {
        val rig = Rig(initial)
        val gate = GatedExecutor()
        val coord = SingleLegAdmissionCoordinator(
            readState = { rig.st.get() }, transport = { rig.transport },
            clocks = ManagedReadAdapters.Clocks({ rig.wall.get() }, { rig.wall.get() }),
            admit = { c -> rig.admits.incrementAndGet(); rig.admitResult(c) },
            reconcile = { rig.reconcileResult(it) }, cancel = { rig.cancels.incrementAndGet(); rig.cancelResult(it) },
            executor = gate, sleeper = { rig.wall.addAndGet(it * 20); Thread.sleep(1) },
            legacyEntryOpen = { true })
        rig.release.countDown()
        return Pair(rig.copyWith(coord), gate)
    }

    private fun replacedBeforeFirstRead(change: (SingleLegAdmissionCoordinator.State) -> SingleLegAdmissionCoordinator.State,
                                        field: String) {
        val (rig, gate) = gatedRig(state())
        val p = JSONObject(rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "b1"))   // the user tapped what was displayed
        assertEquals("PENDING", p.getString("status"))
        rig.st.set(change(rig.st.get()))            // a poll publishes a replacement BEFORE the worker's first read
        gate.runNext()                              // worker starts now
        val out = rig.await("b1")
        assertEquals("REJECTED", out.getString("status"))
        assertEquals("DISPLAYED_PROPOSAL_CHANGED:$field", out.getString("reason"))
        assertTrue(out.getBoolean("requires_new_tap"))
        assertEquals("idx1_a", out.getJSONObject("displayed").getString("decision_id"))
        assertEquals("NSE_FO|1", out.getJSONObject("displayed").getString("instrument_key"))
        assertEquals(0, rig.fetches.get())          // no quote/margin fetch for the substituted proposal
        assertEquals(0, rig.admits.get())           // and nothing reaches commit
    }

    @Test fun replacementDecisionBeforeFirstReadIsRejected() =
        replacedBeforeFirstRead({ it.copy(decisionId = "idx1_b") }, "decision_id")
    @Test fun replacementInstrumentBeforeFirstReadIsRejected() =
        replacedBeforeFirstRead({ it.copy(instrumentKey = "NSE_FO|2", quoteNeeded = listOf("NSE_FO|2")) }, "instrument_key")
    @Test fun replacementBothBeforeFirstReadReportsDecisionFirst() =
        replacedBeforeFirstRead({ it.copy(decisionId = "idx1_b", instrumentKey = "NSE_FO|2") }, "decision_id")

    @Test fun displayedIdentityMatchingFirstReadProceedsWithExistingRevalidation() {
        val (rig, gate) = gatedRig(state())
        rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "b2")
        gate.runNext()
        assertEquals("ADMITTED", rig.await("b2").getString("status"))
        assertEquals(1, rig.fetches.get()); assertEquals(1, rig.admits.get())
        // and the existing after-fetch re-read still catches a change DURING the fetch
        changedDuringFetch({ it.copy(decisionId = "idx1_c") }, "decision_id")
    }

    @Test fun missingDisplayedIdentityIsRejectedWithoutQueueing() {
        val (rig, gate) = gatedRig(state())
        for ((d, k) in listOf(null to "NSE_FO|1", "idx1_a" to null, " " to "NSE_FO|1", "idx1_a" to "")) {
            val out = JSONObject(rig.coord.submit("BNF", d, k, "m-$d-$k"))
            assertEquals("REJECTED", out.getString("status"))
            assertEquals("DISPLAYED_IDENTITY_REQUIRED", out.getString("reason"))
            assertTrue(JSONObject(rig.coord.status("m-$d-$k")).getBoolean("completed"))
        }
        assertTrue(gate.queued.isEmpty())
        assertEquals(0, rig.fetches.get()); assertEquals(0, rig.admits.get())
    }

    // ---- A3: uncovered short single-leg proposals are never admitted from any card ----
    @Test fun uncoveredShortIsNotOfferedAndMakesNoBrokerCall() {
        for (a in listOf("SELL_PE", "SELL_CE")) {
            val (rig, gate) = gatedRig(state().copy(action = a))
            rig.coord.submit("BNF", "idx1_a", "NSE_FO|1", "s-$a")
            gate.runNext()
            val out = rig.await("s-$a")
            assertEquals("REJECTED", out.getString("status"))
            assertEquals("UNCOVERED_SHORT_NOT_OFFERED", out.getString("reason"))
            assertEquals(0, rig.fetches.get()); assertEquals(0, rig.admits.get())
        }
    }

    @Test fun unknownRequestFencesUnderLock() {
        val rig = Rig(state())
        val j = JSONObject(rig.coord.status("zzz"))
        assertEquals("CANCELLED_BEFORE_COMMIT", j.getString("reason"))
        assertEquals(1, rig.cancels.get())
    }

    @org.junit.Test fun productionDefaultRefusesEveryLegacyEntryBecauseTheBnfAuthorityOwnsIt() {
        val coord = SingleLegAdmissionCoordinator(
            readState = { error("must not even read state") }, transport = { null },
            clocks = ManagedReadAdapters.Clocks({ 0L }, { 0L }), admit = { error("must not admit") },
            reconcile = { null }, cancel = { null }, executor = Executor { error("must not enqueue") })
        val out = JSONObject(coord.submit("BNF", "decision-1", "NSE_FO|1"))
        assertEquals("REJECTED", out.getString("status"))
        assertEquals(BnfScope.LEGACY_ENTRY_REFUSAL, out.getString("reason"))
        assertEquals(BnfScope.ENTRY_AUTHORITY, out.getString("authority"))
        assertFalse(BnfScope.legacyEntryEnabled())
    }
}
