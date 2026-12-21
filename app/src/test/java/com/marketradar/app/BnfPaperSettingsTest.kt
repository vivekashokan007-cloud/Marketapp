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

    // ---- removed per-trade cap + remote owner settings (review 2026-12-07 item 4) -----------------------------------------------------
    private val withCap = """{"rate":0.065,"budgets":{"max_per_trade_capital_rupees":25000,"max_loss_budget_rupees":20000},
        "paper_account":{"balance_rupees":250000.0,"as_of_ms":1000,"source":"OWNER_CONFIGURED_PAPER_ACCOUNT"},"order_proxy_url":"https://secret.example","auth_token":"T"}"""

    @Test fun theRemovedPerTradeCapIsStrippedFromEverySaveResetAndRemotePayload() {
        assertFalse(JSONObject(BnfPaperSettings.merge(stored, withCap, 5L)).getJSONObject("budgets").has("max_per_trade_capital_rupees"))
        val r = JSONObject(BnfPaperSettings.reset(withCap, 100.0, 9L)!!)
        assertFalse(r.getJSONObject("budgets").has("max_per_trade_capital_rupees"))
        assertEquals(20000, r.getJSONObject("budgets").getInt("max_loss_budget_rupees"))             // the owner's other limits are kept
        assertFalse(BnfPaperSettings.remotePayload(withCap).getJSONObject("budgets").has("max_per_trade_capital_rupees"))
    }

    @Test fun onlyWhitelistedKeysTravelToTheServerNeverTokensOrUrls() {
        val p = BnfPaperSettings.remotePayload(withCap)
        assertFalse(p.has("order_proxy_url")); assertFalse(p.has("auth_token"))
        assertTrue(p.has("paper_account") && p.has("budgets") && p.has("rate"))
        assertEquals(1000L, p.getJSONObject("paper_account").getLong("as_of_ms"))                    // the account's own as_of is preserved
    }

    @Test fun saveAndResetStampUpdatedMs() {
        assertEquals(77L, JSONObject(BnfPaperSettings.merge(stored, """{"rate":0.06}""", 77L)).getLong("updated_ms"))
        assertEquals(88L, JSONObject(BnfPaperSettings.reset(stored, 10.0, 88L)!!).getLong("updated_ms"))
    }

    @Test fun cleanInstallAdoptsTheOwnersRemoteSettingsAndAccountButNeverTheRemovedCap() {
        val remote = JSONObject("""{"rate":0.065,"budgets":{"max_per_trade_capital_rupees":25000,"max_loss_budget_rupees":20000},
            "paper_account":{"balance_rupees":245000.0,"as_of_ms":4242,"source":"OWNER_CONFIGURED_PAPER_ACCOUNT"}}""")
        val d = BnfPaperSettings.reconcile("{}", remote, 4000L, 9000L) as BnfPaperSettings.Reconcile.Adopt
        val o = JSONObject(d.json)
        assertEquals(245000.0, o.getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
        assertEquals(4242L, o.getJSONObject("paper_account").getLong("as_of_ms"))                    // restored with its ORIGINAL as_of
        assertFalse(o.getJSONObject("budgets").has("max_per_trade_capital_rupees"))                  // an old saved value cannot reinstate the cap
        assertEquals(4000L, o.getLong("updated_ms"))
        assertTrue(BnfPaperSettings.isBlank("{}") && BnfPaperSettings.isBlank("not json") && !BnfPaperSettings.isBlank(stored))
    }

    @Test fun latestSaveWinsAndALostRemoteReadNeverPushesOrAdopts() {
        val local = BnfPaperSettings.merge(stored, """{"rate":0.07,"budgets":{"max_loss_budget_rupees":15000}}""", 6000L)
        val older = JSONObject("""{"rate":0.01,"budgets":{"max_loss_budget_rupees":1}}""")
        assertTrue(BnfPaperSettings.reconcile(local, older, 5000L, 7000L) is BnfPaperSettings.Reconcile.Push)          // local newer -> push
        assertTrue(BnfPaperSettings.reconcile(local, older, 6000L, 7000L) is BnfPaperSettings.Reconcile.NoOp)          // equal -> nothing
        val newer = BnfPaperSettings.reconcile(local, JSONObject("""{"rate":0.09}"""), 8000L, 9000L)
        assertEquals(0.09, JSONObject((newer as BnfPaperSettings.Reconcile.Adopt).json).getDouble("rate"), 0.0)      // remote newer -> adopt
        val first = BnfPaperSettings.reconcile(stored, null, 0L, 9000L) as BnfPaperSettings.Reconcile.Push            // never synced -> push, stamped now
        assertEquals(9000L, first.updatedMs)
        assertTrue(BnfPaperSettings.reconcile("{}", null, 0L, 9000L) is BnfPaperSettings.Reconcile.NoOp)              // nothing anywhere
    }

    // The restore-gate override is a per-device safety switch: synced, one device's "start fresh" would disable the gate everywhere.
    @Test fun theRestoreOverrideNeverTravelsAndIsNeverAdoptedFromRemote() {
        assertFalse(BnfPaperSettings.REMOTE_KEYS.contains("remote_restore_override"))
        val local = """{"rate":0.065,"remote_restore_override":true,"updated_ms":5,"budgets":{"max_loss_budget_rupees":20000}}"""
        assertFalse(BnfPaperSettings.remotePayload(local).has("remote_restore_override"))
        // a remote record that happens to carry it (an older build synced it) is ignored on adoption; this device keeps what it holds
        val remote = JSONObject("""{"rate":0.061,"remote_restore_override":true,"budgets":{"max_loss_budget_rupees":50000}}""")
        val blank = BnfPaperSettings.reconcile("""{}""", remote, 9L, 10L) as BnfPaperSettings.Reconcile.Adopt
        assertFalse(JSONObject(blank.json).has("remote_restore_override"))
        val newer = BnfPaperSettings.reconcile(local, remote, 9L, 10L) as BnfPaperSettings.Reconcile.Adopt
        assertEquals(0.061, JSONObject(newer.json).getDouble("rate"), 0.0)
        assertTrue(JSONObject(newer.json).optBoolean("remote_restore_override"))      // local value untouched, remote's ignored
    }

    @Test fun rateReceiptIsIndependentOfSettingsAndAccountRevisions() {
        val initial = BnfPaperSettings.merge("{}", """{"rate":0.065,"rate_provenance":"dated source","rate_known_ms":1}""", 1000L)
        assertEquals(1000L, JSONObject(initial).getLong("rate_known_ms"))
        val later = BnfPaperSettings.merge(initial, """{"rate":0.065,"rate_provenance":"dated source","rate_known_ms":9999,"budgets":{"max_loss_budget_rupees":10}}""", 2000L)
        assertEquals(1000L, JSONObject(later).getLong("rate_known_ms"))
        assertEquals(2000L, JSONObject(later).getLong("updated_ms"))
        val reset = BnfPaperSettings.reset(later, 50000.0, 3000L)!!
        assertEquals(1000L, JSONObject(reset).getLong("rate_known_ms"))
        val changed = BnfPaperSettings.merge(reset, """{"rate":0.064,"rate_provenance":"new dated source"}""", 4000L)
        assertEquals(4000L, JSONObject(changed).getLong("rate_known_ms"))
        assertEquals(4000L, BnfPaperSettings.remotePayload(changed).getLong("rate_known_ms"))
    }

    @Test fun unrelatedLegacySaveCannotFabricateRateReceipt() {
        val legacy = """{"rate":0.065,"rate_provenance":"old dated source","updated_ms":40}"""
        val same = BnfPaperSettings.merge(legacy, legacy, 10000L)
        assertFalse(JSONObject(same).has("rate_known_ms"))
    }
}
