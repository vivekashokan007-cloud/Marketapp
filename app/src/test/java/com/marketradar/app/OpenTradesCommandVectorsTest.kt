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

/**
 * Runs the shared command vectors (src/test/resources/open_trades/command_vectors.json) against the REAL [OpenTradesStore]. The
 * PWA test runs the same file against its JavaScript model of the native contract, so the model behind the PWA's startup / resume /
 * entry / close scenarios is pinned to this implementation.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class OpenTradesCommandVectorsTest {
    private lateinit var prefs: SharedPreferences
    private lateinit var filesDir: File

    @Before fun setUp() {
        prefs = RuntimeEnvironment.getApplication().getSharedPreferences("open_trades_vectors_test", Context.MODE_PRIVATE); prefs.edit().clear().commit()
        filesDir = Files.createTempDirectory("otvec").toFile()
        OpenTradesBootstrap.resetForTest()
    }
    @After fun tearDown() { OpenTradesBootstrap.resetForTest(); prefs.edit().clear().commit(); filesDir.deleteRecursively() }

    private fun row(id: String, pnl: Int = 0) = JSONObject().put("id", id).put("paper", true).put("status", "OPEN").put("current_pnl", pnl)
    private fun rowsOf(a: JSONArray?) = JSONArray().also { out -> if (a != null) for (i in 0 until a.length()) { val o = a.get(i); out.put(if (o is JSONObject) row(o.getString("id"), o.optInt("pnl", 0)) else row(o.toString())) } }
    private fun idRows(a: JSONArray?) = JSONArray().also { out -> if (a != null) for (i in 0 until a.length()) out.put(row(a.getString(i))) }

    @Test fun everyVectorHoldsOnTheRealStore() {
        val doc = JSONObject(javaClass.classLoader!!.getResourceAsStream("open_trades/command_vectors.json")!!.bufferedReader().readText())
        assertEquals("open_trade_command_vectors_v1", doc.getString("schema"))
        val cases = doc.getJSONArray("cases"); assertTrue(cases.length() >= 10)
        for (c in 0 until cases.length()) {
            val case = cases.getJSONObject(c); val name = case.getString("name")
            prefs.edit().clear().commit(); OpenTradesBootstrap.resetForTest(); filesDir.deleteRecursively(); filesDir.mkdirs()
            val ruleB = JSONObject()
            var captured: Long? = null
            val steps = case.getJSONArray("steps")
            for (i in 0 until steps.length()) {
                val st = steps.getJSONObject(i); val op = st.getString("op"); val at = "$name step ${i + 1} ($op)"
                val expect = st.optString("expect", "")
                val actual: String? = when (op) {
                    "upsert" -> OpenTradesStore.upsert(prefs, row(st.getString("id"), st.optInt("pnl", 0)).toString()).outcome.name
                    "upsertRaw" -> OpenTradesStore.upsert(prefs, st.getString("json")).outcome.name
                    "restore" -> OpenTradesStore.restore(prefs, row(st.getString("id"), st.optInt("pnl", 0)).toString()).outcome.name
                    "remove" -> OpenTradesStore.remove(prefs, st.getString("id")).outcome.name
                    "recordClosed" -> if (OpenTradesStore.recordClosed(prefs, JSONObject().put("id", st.getString("id")).put("status", "CLOSED").toString())) "APPLIED" else "FAILED"
                    "legacyWrite" -> OpenTradesStore.write(prefs, rowsOf(st.optJSONArray("rows")).toString()).name
                    "cloud" -> OpenTradesStore.bootstrapFromCloud(prefs) { idRows(st.optJSONArray("ids")) }.name
                    "cloudCapture" -> { captured = OpenTradesStore.generation(); null }
                    "cloudApply" -> OpenTradesStore.applyCloud(prefs, captured ?: OpenTradesStore.generation(), idRows(st.optJSONArray("ids"))).name
                    "mark" -> { OpenTradesStore.update(prefs) { cur -> JSONArray(cur).also { a -> for (k in 0 until a.length()) if (a.getJSONObject(k).getString("id") == st.getString("id")) a.getJSONObject(k).put("current_pnl", st.getInt("pnl")) }.toString() }; null }
                    "drop" -> { OpenTradesStore.update(prefs) { cur -> JSONArray().also { out -> val a = JSONArray(cur); for (k in 0 until a.length()) if (a.getJSONObject(k).getString("id") != st.getString("id")) out.put(a.get(k)) }.toString() }; null }
                    "ruleB" -> {
                        ruleB.put(st.getString("id"), JSONObject().put("trade_id", st.getString("id")).put("state", st.getString("state")))
                        val dir = EvExperiment.stateDir(filesDir); dir.mkdirs()
                        File(dir, "rule_b_ledger.json").writeText(JSONObject().put("schema", RuleBFillLedger.SCHEMA).put("trades", ruleB).toString())
                        OpenTradesStore.install(filesDir); null
                    }
                    else -> throw AssertionError("unknown op $op in vector $name")
                }
                if (expect.isNotEmpty()) assertEquals("vector $at", expect, actual)
            }
            val fin = case.getJSONObject("final")
            val open = JSONArray(prefs.getString("open_trades", "[]")).let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("id") } }
            val fo = fin.getJSONArray("open").let { a -> (0 until a.length()).map { a.getString(it) } }
            assertEquals("vector $name: final open list", fo, open)
            val markers = JSONObject(prefs.getString(OpenTradesStore.TOMBSTONE_KEY, "{}")).keys().asSequence().toSortedSet()
            val fm = fin.getJSONArray("markers").let { a -> (0 until a.length()).map { a.getString(it) } }.toSortedSet()
            assertEquals("vector $name: final markers", fm, markers)
            fin.optJSONObject("pnl")?.let { p ->
                val now = JSONArray(prefs.getString("open_trades", "[]"))
                for (k in p.keys()) { var v: Int? = null; for (j in 0 until now.length()) if (now.getJSONObject(j).getString("id") == k) v = now.getJSONObject(j).getInt("current_pnl"); assertEquals("vector $name: pnl of $k", p.getInt(k), v) }
            }
        }
        OpenTradesStore.resetForTest()
    }
}
