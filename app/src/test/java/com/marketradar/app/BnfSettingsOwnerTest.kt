package com.marketradar.app

import android.content.SharedPreferences
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Owner binding at the REAL Save / Reset entry points (BnfSettingsOwner is what NativeBridge.setBnfPaperSettings / resetBnfPaperAccount call) and the
 * settings reconcile guard. The installed phone's own values are used: Paper account Rs 2,50,000 stated 8/12/2026 08:57:33 IST, rate 6.1081 % p.a.,
 * planned loss 50,000, worst-case loss 50,000, portfolio limit 100,000, auto-admit unchecked.
 */
class BnfSettingsOwnerTest {
    private val A = "11111111-1111-4111-8111-111111111111"
    private val B = "22222222-2222-4222-8222-222222222222"
    private val statedMs = java.time.ZonedDateTime.of(2026, 12, 8, 8, 57, 33, 0, java.time.ZoneId.of("Asia/Kolkata")).toInstant().toEpochMilli()
    private val key = BnfPaperAndroidWiring.PREF_SETTINGS

    /** In-memory SharedPreferences (commit() is applied atomically, as on Android). */
    private class MemPrefs(val map: MutableMap<String, Any?> = mutableMapOf()) : SharedPreferences {
        override fun getAll(): MutableMap<String, *> = map
        override fun getString(k: String, d: String?): String? = map[k] as String? ?: d
        override fun getStringSet(k: String, d: MutableSet<String>?): MutableSet<String>? = d
        override fun getInt(k: String, d: Int) = (map[k] as Int?) ?: d
        override fun getLong(k: String, d: Long) = (map[k] as Long?) ?: d
        override fun getFloat(k: String, d: Float) = (map[k] as Float?) ?: d
        override fun getBoolean(k: String, d: Boolean) = (map[k] as Boolean?) ?: d
        override fun contains(k: String) = map.containsKey(k)
        override fun registerOnSharedPreferenceChangeListener(l: SharedPreferences.OnSharedPreferenceChangeListener?) {}
        override fun unregisterOnSharedPreferenceChangeListener(l: SharedPreferences.OnSharedPreferenceChangeListener?) {}
        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private val puts = mutableMapOf<String, Any?>()
            private val removes = mutableSetOf<String>()
            private var clear = false
            override fun putString(k: String, v: String?) = apply { puts[k] = v; removes.remove(k) }
            override fun putStringSet(k: String, v: MutableSet<String>?) = apply { puts[k] = v }
            override fun putInt(k: String, v: Int) = apply { puts[k] = v }
            override fun putLong(k: String, v: Long) = apply { puts[k] = v }
            override fun putFloat(k: String, v: Float) = apply { puts[k] = v }
            override fun putBoolean(k: String, v: Boolean) = apply { puts[k] = v }
            override fun remove(k: String) = apply { removes.add(k); puts.remove(k) }
            override fun clear() = apply { clear = true }
            override fun commit(): Boolean { if (clear) map.clear(); removes.forEach { map.remove(it) }; puts.forEach { (k, v) -> if (v == null) map.remove(k) else map[k] = v }; return true }
            override fun apply() { commit() }
        }
    }

    private fun installed(): String = JSONObject()
        .put("rate", 0.061081).put("rate_provenance", "RBI 91-day T-bill cutoff yield dated 2026-12-02")
        .put("budgets", JSONObject().put("max_loss_budget_rupees", 50000).put("max_worst_case_loss_rupees", 50000).put("portfolio_max_loss_rupees", 100000))
        .put("paper_account", JSONObject().put("balance_rupees", 250000.0).put("as_of_ms", statedMs).put("source", BnfPaperSettings.ACCOUNT_SOURCE))
        .put("auto_admit_paper_entries", false).put(BnfPaperSettings.UPDATED_KEY, statedMs).toString()

    private fun phone() = MemPrefs(mutableMapOf(key to installed()))

    private fun assertInstalledValues(json: String?) {
        val o = JSONObject(json!!)
        assertEquals(0.061081, o.getDouble("rate"), 0.0)
        assertEquals(50000, o.getJSONObject("budgets").getInt("max_loss_budget_rupees"))
        assertEquals(50000, o.getJSONObject("budgets").getInt("max_worst_case_loss_rupees"))
        assertEquals(100000, o.getJSONObject("budgets").getInt("portfolio_max_loss_rupees"))
        assertEquals(250000.0, o.getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
        assertEquals("the ORIGINAL stated timestamp, never re-stamped", statedMs, o.getJSONObject("paper_account").getLong("as_of_ms"))
        assertFalse(o.getBoolean("auto_admit_paper_entries"))
    }

    @Test fun firstBindingOfTheInstalledPhoneAdoptsItsRecordUnchanged() {
        val p = phone()
        val before = p.getString(key, null)
        val r = BnfSettingsOwner.bind(p, A)
        assertEquals(BnfSettingsOwner.Bind.FirstBind(A), r)
        assertEquals("not a byte of the record changed", before, p.getString(key, null))
        assertInstalledValues(p.getString(key, null))
        assertEquals(A, BnfSettingsOwner.markerOf(p))
        assertTrue("nothing was archived or copied", p.map.keys.none { it.startsWith(key + "__") })
        assertEquals(BnfSettingsOwner.Bind.Unchanged, BnfSettingsOwner.bind(p, A))      // and a second bind is a no-op
    }

    @Test fun anOrdinarySaveAtFirstBindingKeepsTheAccountAndItsTimestamp() {
        val p = phone()
        val out = BnfSettingsOwner.save(p, A, """{"budgets":{"max_loss_budget_rupees":40000}}""", statedMs + 60_000)
        assertNotNull(out)
        val o = JSONObject(out!!)
        assertEquals(40000, o.getJSONObject("budgets").getInt("max_loss_budget_rupees"))
        assertEquals(250000.0, o.getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
        assertEquals(statedMs, o.getJSONObject("paper_account").getLong("as_of_ms"))
        assertEquals(A, BnfSettingsOwner.markerOf(p))
    }

    @Test fun anExplicitResetAtFirstBindingRestatesTheAccountAndKeepsThePreviousOne() {
        val p = phone()
        val out = BnfSettingsOwner.reset(p, A, 245000.0, statedMs + 120_000)
        val acct = JSONObject(out!!).getJSONObject("paper_account")
        assertEquals(245000.0, acct.getDouble("balance_rupees"), 0.0)
        assertEquals(250000.0, acct.getJSONObject("previous").getDouble("balance_rupees"), 0.0)
        assertEquals(A, BnfSettingsOwner.markerOf(p))
        assertNull("an invalid balance changes nothing", BnfSettingsOwner.reset(p, A, Double.NaN, 1))
    }

    @Test fun withNoSessionASaveIsKeptLocallyNothingIsBoundAndNothingMayBePushed() {
        val p = phone()
        val out = BnfSettingsOwner.save(p, null, """{"rate":0.062}""", statedMs + 1000)
        assertNotNull(out)
        assertEquals(0.062, JSONObject(out!!).getDouble("rate"), 0.0)
        assertNull("no marker was invented", BnfSettingsOwner.markerOf(p))
        assertEquals(BnfSettingsOwner.Bind.NoSession, BnfSettingsOwner.bind(p, null))
        assertFalse("with no marker the record may not be pushed under any account until it is bound", BnfSettingsOwner.mayPush(p, A))
        assertEquals(250000.0, JSONObject(p.getString(key, null)!!).getJSONObject("paper_account").getDouble("balance_rupees"), 0.0)
    }

    @Test fun accountAThenBNeverLetsOneAccountsLimitsLandInOrBeSentAsTheOther() {
        val p = phone()
        BnfSettingsOwner.bind(p, A)
        val aRecord = p.getString(key, null)!!
        // B signs in and saves BEFORE any poll has run (the exact window the review named)
        val bSaved = BnfSettingsOwner.save(p, B, """{"rate":0.07,"budgets":{"max_loss_budget_rupees":1000}}""", statedMs + 5000)
        assertNotNull(bSaved)
        assertEquals("A's record is archived intact under A's key", aRecord, p.getString(key + "__" + A, null))
        assertEquals(B, BnfSettingsOwner.markerOf(p))
        assertEquals("B starts blank: the installed account/limits are NOT B's", 0.07, JSONObject(p.getString(key, null)!!).getDouble("rate"), 0.0)
        assertNull(JSONObject(p.getString(key, null)!!).optJSONObject("paper_account"))
        assertFalse("A's record cannot be pushed while B is signed in", BnfSettingsOwner.mayPush(p, A))
        assertTrue(BnfSettingsOwner.mayPush(p, B))
        // the poll's owner binding then reports SWITCHED(A -> B): applying it a second time must NOT archive B's record over A's
        BnfPaperAndroidWiringSwitch.switch(p, A, B)
        assertEquals("A's archive is still A's, not overwritten by B's record", aRecord, p.getString(key + "__" + A, null))
        // A comes back: exactly A's record returns, B's is archived under B's key
        val bRecord = p.getString(key, null)
        assertEquals(BnfSettingsOwner.Bind.Switched(B, A), BnfSettingsOwner.bind(p, A))
        assertInstalledValues(p.getString(key, null))
        assertEquals(bRecord, p.getString(key + "__" + B, null))
    }

    @Test fun restartKeepsTheBindingAndTheRecord() {
        val p = phone()
        BnfSettingsOwner.bind(p, A)
        val restarted = MemPrefs(p.map)                       // same persisted values, a fresh object, as after a process restart
        assertEquals(A, BnfSettingsOwner.markerOf(restarted))
        assertEquals(BnfSettingsOwner.Bind.Unchanged, BnfSettingsOwner.bind(restarted, A))
        assertInstalledValues(restarted.getString(key, null))
    }

    @Test fun theHintFromThePythonBindingIsUsedOnlyWhenNoMarkerExists() {
        val p = phone()                                         // no marker (phone from before this release), Python says A -> B
        assertEquals(BnfSettingsOwner.Bind.Switched(A, B), BnfSettingsOwner.bind(p, B, hint = A))
        assertInstalledValues(p.getString(key + "__" + A, null))
    }

    // ---- first binding then reconcile: what is pushed under the signed-in owner, and that a later read-back of the same owner is a no-op
    @Test fun reconcileAfterFirstBindingPushesExactlyTheInstalledValuesAndAReadbackByTheSameOwnerIsANoOp() {
        val p = phone()
        BnfSettingsOwner.bind(p, A)
        val local = p.getString(key, null)
        val push = BnfPaperSettings.reconcile(local, null, 0L, statedMs + 10_000) as BnfPaperSettings.Reconcile.Push
        val payload = push.payload
        assertEquals(0.061081, payload.getDouble("rate"), 0.0)
        assertEquals(50000, payload.getJSONObject("budgets").getInt("max_loss_budget_rupees"))
        assertEquals(100000, payload.getJSONObject("budgets").getInt("portfolio_max_loss_rupees"))
        assertEquals(statedMs, payload.getJSONObject("paper_account").getLong("as_of_ms"))
        assertFalse(payload.getBoolean("auto_admit_paper_entries"))
        assertFalse(payload.has("remote_restore_override")); assertFalse(payload.getJSONObject("budgets").has("max_per_trade_capital_rupees"))
        assertEquals("the stamp it was pushed under is the record's own save time", statedMs, push.updatedMs)
        // the same owner reads it back: nothing to do
        assertEquals(BnfPaperSettings.Reconcile.NoOp, BnfPaperSettings.reconcile(local, payload, push.updatedMs, statedMs + 20_000))
    }
}

/** The same call BnfPaperAndroidWiring.switchOwnerSettings makes (kept here so this JVM test does not load the Android/Chaquopy wiring object). */
private object BnfPaperAndroidWiringSwitch {
    fun switch(prefs: SharedPreferences, from: String?, to: String) { BnfSettingsOwner.bind(prefs, to, hint = from) }
}
