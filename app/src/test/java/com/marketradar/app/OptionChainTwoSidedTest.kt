package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** Forecast step 1 (PR #49 follow-up): the BNF parity forward uses only two-sided CE/PE books at strike K. */
class OptionChainTwoSidedTest {
    private fun md(bid: Any?, ask: Any?, bq: Any? = 30, aq: Any? = 30, ltp: Double = 101.0) = JSONObject().apply {
        put("ltp", ltp); bid?.let { put("bid_price", it) }; ask?.let { put("ask_price", it) }
        bq?.let { put("bid_qty", it) }; aq?.let { put("ask_qty", it) }
    }

    @Test fun twoSidedRequiresBothSidesAndQuantities() {
        assertTrue(OptionChainBrainFormatter.isTwoSided(md(100.0, 102.0)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(null, 102.0)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(0.0, 102.0)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(102.0, 102.0)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(100.0, 102.0, bq = 0)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(100.0, 102.0, aq = null)))
        assertFalse(OptionChainBrainFormatter.isTwoSided(null))
    }

    @Test fun midStillFallsBackToLtpSoParityMustCheckTwoSided() {
        // optionMid() is unchanged (other consumers rely on it); this documents why parity needs isTwoSided().
        assertEquals(101.0, OptionChainBrainFormatter.optionMid(md(null, 102.0)), 0.0)
        assertFalse(OptionChainBrainFormatter.isTwoSided(md(null, 102.0)))
    }
}
