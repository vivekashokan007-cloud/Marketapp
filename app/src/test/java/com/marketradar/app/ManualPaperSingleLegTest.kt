package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

class ManualPaperSingleLegTest {
    private fun leg(type: String) = PositionLeg("NSE_FO|123", "LONG", CloseSide.SELL_TO_CLOSE, type, 64000.0)

    @Test fun longCallHasOneLegAndNoInventedProfitCeiling() {
        val legs = listOf(leg("CE"))
        assertEquals(1, expectedLegCount("LONG_CE"))
        assertEquals(STRUCTURE_ROLES_OK, validateStructure("LONG_CE", legs).status)
        val bounds = expectedStructuralBounds("LONG_CE", legs, 100.0, false, 60.0)!!
        assertNull(bounds.maxProfit)
        assertEquals(6000.0, bounds.maxLoss, 0.0)
        assertFalse(violatesStructuralBounds(100000.0, bounds.maxProfit, bounds.maxLoss))
        assertTrue(violatesStructuralBounds(-10000.0, bounds.maxProfit, bounds.maxLoss))
    }

    @Test fun singleLongCloseUsesBidAndNeverAcceptsAnIncompleteBook() {
        for (option in listOf("CE", "PE")) {
            val strategy = "LONG_$option"
            val legs = listOf(leg(option))
            fun value(quote: LegQuote) = valuePositionTick(strategy, legs,
                mapOf("NSE_FO|123" to quote), false, 100.0, null, 6000.0, 60.0)
            val accepted = value(LegQuote(120.0, 125.0, 124.0))
            assertTrue(accepted.valuationAccepted)
            assertEquals(120.0, accepted.executableMark!!, 0.0)
            assertEquals(1200.0, accepted.currentPnl!!, 0.0)
            for (quote in listOf(LegQuote(null, 125.0, 124.0),
                LegQuote(120.0, null, 124.0), LegQuote(126.0, 125.0, 124.0))) {
                assertFalse(value(quote).valuationAccepted)
                assertNull(value(quote).currentPnl)
            }
        }
    }

    @Test fun longPutHasStrikeBoundAndWrongRolesAreRefused() {
        val legs = listOf(leg("PE"))
        val bounds = expectedStructuralBounds("LONG_PE", legs, 100.0, false, 30.0)!!
        assertEquals(1917000.0, bounds.maxProfit!!, 0.0)
        assertEquals(3000.0, bounds.maxLoss, 0.0)
        assertNotEquals(STRUCTURE_ROLES_OK, validateStructure("LONG_CE", legs).status)
        assertNotEquals(STRUCTURE_ROLES_OK, validateStructure("LONG_PE", legs + leg("PE")).status)
        assertNull(expectedStructuralBounds("LONG_PE", legs, 100.0, true, 30.0))
    }
    @Test fun ownerExitAlertsUseExecutablePremiumWithCreditAndDebitDirections() {
        assertEquals("SHADOW_MANUAL_STOP", manualPaperExitAlert(80.0, 100.0, 80.0, 140.0, false))
        assertEquals("SHADOW_MANUAL_TARGET", manualPaperExitAlert(140.0, 100.0, 80.0, 140.0, false))
        assertEquals("SHADOW_MANUAL_STOP", manualPaperExitAlert(140.0, 100.0, 140.0, 80.0, true))
        assertEquals("SHADOW_MANUAL_TARGET", manualPaperExitAlert(80.0, 100.0, 140.0, 80.0, true))
        assertEquals("HOLD", manualPaperExitAlert(100.0, 100.0, 140.0, 80.0, true))
        assertEquals("SHADOW_DEGRADED", manualPaperExitAlert(null, 100.0, 140.0, 80.0, true))
        assertEquals("SHADOW_DEGRADED", manualPaperExitAlert(85.0, 100.0, 80.0, 140.0, true))
    }
}
