package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class BnfPaperSettingsTest {
    private val stored = """{"rate":0.065,"budgets":{"max_loss_budget_rupees":20000},"paper_account":{"balance_rupees":250000.0,"as_of_ms":1000,"source":"OWNER_CONFIGURED_PAPER_ACCOUNT"}}"""

    @Test fun ordinaryPartialSavePreservesBalanceAndAsOfExactly() {
        val incoming = """{"rate":0.07,"budgets":{"max_loss_budget_rupees":15000},"paper_account":{"balance_rupees":250000.0,"as_of_ms":3000,"source":"X"}}"""
        val out = JSONObject(BnfPaperSettings.merge(stored, incoming))
        assertEquals(1000L, out.getJSONObject("paper_account").getLong("as_of_ms"))
        assertEquals(250000.0, out.getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
        assertEquals(0.07, out.getDouble("rate"), 0.0)                       // the unrelated edit itself is saved
    }

    @Test fun anOrdinarySaveCannotChangeOrDropOrCreateTheAccount() {
        val changed = JSONObject(BnfPaperSettings.merge(stored, """{"paper_account":{"balance_rupees":1.0,"as_of_ms":9}}"""))
        assertEquals(250000.0, changed.getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
        val dropped = JSONObject(BnfPaperSettings.merge(stored, """{"rate":0.06}"""))
        assertEquals(1000L, dropped.getJSONObject("paper_account").getLong("as_of_ms"))
        val none = JSONObject(BnfPaperSettings.merge("{}", """{"paper_account":{"balance_rupees":5.0,"as_of_ms":1}}"""))
        assertFalse(none.has("paper_account"))                               // creation is only via the explicit reset
    }

    @Test fun resetStampsTheNativeClockKeepsThePreviousAccountAndOtherSettings() {
        val out = JSONObject(BnfPaperSettings.reset(stored, 245000.0, 5000L)!!)
        val a = out.getJSONObject("paper_account")
        assertEquals(245000.0, a.getDouble("balance_rupees"), 0.0)
        assertEquals(5000L, a.getLong("as_of_ms"))
        assertEquals(250000.0, a.getJSONObject("previous").getDouble("balance_rupees"), 0.0)
        assertEquals(1000L, a.getJSONObject("previous").getLong("as_of_ms"))
        assertEquals(0.065, out.getDouble("rate"), 0.0)
        val again = JSONObject(BnfPaperSettings.reset(out.toString(), 100.0, 6000L)!!).getJSONObject("paper_account")
        assertFalse(again.getJSONObject("previous").has("previous"))        // one level only, no unbounded chain
    }

    @Test fun resetRefusesNonFiniteNegativeOrClocklessInput() {
        assertNull(BnfPaperSettings.reset(stored, Double.NaN, 5000L))
        assertNull(BnfPaperSettings.reset(stored, Double.POSITIVE_INFINITY, 5000L))
        assertNull(BnfPaperSettings.reset(stored, -1.0, 5000L))
        assertNull(BnfPaperSettings.reset(stored, 10.0, 0L))
    }

    @Test fun resetCreatesAnAccountWhenNoneExistsAndSurvivesCorruptStoredJson() {
        val first = JSONObject(BnfPaperSettings.reset("{}", 100000.0, 7L)!!).getJSONObject("paper_account")
        assertFalse(first.has("previous"))
        assertEquals(7L, first.getLong("as_of_ms"))
        assertNotNull(BnfPaperSettings.reset("not json", 1.0, 7L))
    }
}
