package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

class BnfPositionStreamGateTest {
    private val a = "NSE_FO|1"
    private val b = "NSE_FO|2"
    private val t = 100_000L
    private val plan = BnfPositionStreamGate.Plan("p", 30,
        listOf(BnfPositionStreamGate.Leg(a, "LONG", 100.0)), 20.0,
        -300.0, 300.0, 20.0, 0.10, 0.10)
    private fun targets(p: BnfPositionStreamGate.Plan = plan, owner: String = "owner") =
        BnfPositionStreamGate.Targets(owner, p.legs.map { it.key }, listOf(p))
    private fun q(key: String = a, bid: Double = 115.0, ask: Double = 116.0,
                  ts: Long = t, receipt: Long = ts, gen: Long = 1,
                  bidQty: Long = 60, askQty: Long = 60) =
        BnfPositionStreamGate.Quote(key, bid, ask, bidQty, askQty, ts, receipt, gen, "hash")
    private fun gate(p: BnfPositionStreamGate.Plan = plan) = BnfPositionStreamGate().also {
        it.updateTargets(targets(p)); it.resetConnection(1)
    }

    @Test fun longBidAndCanonicalFeesTriggerOnlyHint() {
        val g = gate()
        val h = g.acceptFrame(1, t, listOf(q())).single()
        assertEquals("TARGET_HINT", h.reason)
        assertEquals(398.5, h.netRupees, 0.001)
        assertEquals("STREAM_HINT_NOT_EXECUTABLE_FILL", h.evidence().getString("basis"))
        assertTrue(g.acceptFrame(1, t+1000, listOf(q(ts=t+1000))).isEmpty())
        val stop = g.acceptFrame(1, t+6000, listOf(q(bid=90.0, ask=91.0, ts=t+6000))).single()
        assertEquals("STOP_HINT", stop.reason)
    }

    @Test fun invalidAndStaleBookCannotWakeButThinDepthCanRequestRest() {
        val g = gate()
        assertTrue(g.acceptFrame(1, t, listOf(q(bid=Double.NaN))).isEmpty())
        assertTrue(g.acceptFrame(1, t, listOf(q(bid=117.0, ask=116.0))).isEmpty())
        assertEquals("THIN_BOOK_HINT", g.acceptFrame(1, t, listOf(q(bidQty=29))).single().reason)
        assertTrue(g.acceptFrame(1, t+6000, listOf(q(receipt=t+6000))).isEmpty())
        assertTrue(g.acceptFrame(1, t, listOf(q(ts=t+2000, receipt=t))).isEmpty())
    }

    @Test fun spreadRequiresBothLegsSameGenerationAndFreshCoherentBooks() {
        val p = plan.copy(legs=listOf(plan.legs[0], BnfPositionStreamGate.Leg(b, "SHORT", 75.0)))
        val g = gate(p)
        assertTrue(g.acceptFrame(1, t, listOf(q())).isEmpty())
        assertTrue(g.acceptFrame(1, t+3000, listOf(q(b, 64.0, 65.0, ts=t+3000))).isEmpty())
        // The short is closed at ask, not bid.
        val h = g.acceptFrame(1, t+4000, listOf(q(ts=t+4000))).single()
        assertEquals(692.0, h.netRupees, 0.001)
        g.resetConnection(2)
        assertTrue(g.acceptFrame(1, t+6000, listOf(q(ts=t+6000))).isEmpty())
        assertTrue(g.acceptFrame(2, t+6000, listOf(q(ts=t+6000, gen=2))).isEmpty())
        assertEquals("THIN_BOOK_HINT", g.acceptFrame(2, t+6000, listOf(q(b, 64.0, 65.0, ts=t+6000, gen=2, askQty=29))).single().reason)
    }

    @Test fun ownerAndPlanChangeClearPreviousBookAndRemovedPlanNeverWakes() {
        val p = plan.copy(legs=listOf(plan.legs[0], BnfPositionStreamGate.Leg(b, "SHORT", 75.0)))
        val g = gate(p)
        g.acceptFrame(1,t,listOf(q()))
        g.updateTargets(targets(p,"different"))
        assertTrue(g.acceptFrame(1,t+500,listOf(q(b,64.0,65.0,ts=t+500))).isEmpty())
        g.updateTargets(BnfPositionStreamGate.Targets("different", emptyList(), emptyList()))
        assertTrue(g.acceptFrame(1,t+1000,listOf(q(ts=t+1000))).isEmpty())
    }

    @Test fun outOfOrderUpdateCannotReplaceNewerBook() {
        val g = gate()
        assertTrue(g.acceptFrame(1,t,listOf(q(bid=100.0, ask=101.0))).isEmpty())
        assertTrue(g.acceptFrame(1,t+100,listOf(q(ts=t-100,receipt=t+100))).isEmpty())
        assertEquals("TARGET_HINT",g.acceptFrame(1,t+200,listOf(q(ts=t+200))).single().reason)
    }
}
