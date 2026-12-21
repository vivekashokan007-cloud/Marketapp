package com.marketradar.app

import android.app.Application
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class MLDisplayCacheTest {
    private var now = 100_000L
    private val jobs = ArrayList<Runnable>()
    private val originalRunner = MLDisplayCache.runner
    private val originalClock = MLDisplayCache.clock

    @Before fun setup() {
        MLDisplayCache.resetForTest()
        MLDisplayCache.clock = { now }
        MLDisplayCache.runner = { jobs.add(it) }
    }

    @After fun cleanup() {
        MLDisplayCache.resetForTest()
        MLDisplayCache.runner = originalRunner
        MLDisplayCache.clock = originalClock
    }

    @Test fun pendingRefreshNeverRunsLoaderOnBridgeAndIsSingleFlight() {
        var loads = 0
        repeat(500) {
            val state = JSONObject(MLDisplayCache.read("decisions", "today") { loads++; "[]" })
            assertEquals("UNKNOWN", state.getString("state"))
            assertTrue(state.getBoolean("refreshing"))
        }
        assertEquals(0, loads)
        assertEquals(1, jobs.size)
        jobs.removeAt(0).run()
        val ready = JSONObject(MLDisplayCache.read("decisions", "today") { error("unexpected refresh") })
        assertEquals("FRESH", ready.getString("state"))
        assertEquals(0, ready.getJSONArray("data").length())
    }

    @Test fun failedRefreshRetainsVerifiedDataAndRetriesWithoutCallingItFresh() {
        MLDisplayCache.read("outcomes", "today") { "[{\"id\":1}]" }
        jobs.removeAt(0).run()
        now += 90_001
        MLDisplayCache.read("outcomes", "today") { error("offline") }
        jobs.removeAt(0).run()
        val stale = JSONObject(MLDisplayCache.read("outcomes", "today") { error("too soon") })
        assertEquals("STALE", stale.getString("state"))
        assertEquals(1, stale.getJSONArray("data").getJSONObject(0).getInt("id"))
        assertEquals(0, jobs.size)
        now += 30_001
        MLDisplayCache.read("outcomes", "today") { "[]" }
        assertEquals(1, jobs.size)
    }

    @Test fun priorSessionCompletionCannotPopulateNewSession() {
        MLDisplayCache.read("lanes", "yesterday") { "{\"date\":\"yesterday\"}" }
        MLDisplayCache.read("lanes", "today") { "{\"date\":\"today\"}" }
        jobs.removeAt(0).run()
        val unknown = JSONObject(MLDisplayCache.read("lanes", "today") { error("duplicate") })
        assertEquals("UNKNOWN", unknown.getString("state"))
        jobs.removeAt(0).run()
        val ready = JSONObject(MLDisplayCache.read("lanes", "today") { error("duplicate") })
        assertEquals("today", ready.getJSONObject("data").getString("date"))
    }

    @Test fun actualCompatibilityGettersQueueAllExpensiveWork() {
        val bridge = NativeBridge(RuntimeEnvironment.getApplication())
        assertEquals("[]", bridge.getMLDecisions(120))
        assertEquals("[]", bridge.getMLEvaluationOutcomes(1000))
        assertEquals("{}", bridge.getMLEvaluationLaneSummary(1000))
        assertEquals("{}", bridge.getMLTeacherResearchReport())
        assertEquals("[]", bridge.getMLBrainSnapshots(5))
        assertEquals("{}", bridge.getMLModelStatus())
        assertEquals("[]", bridge.getApprovedBranchProposals())
        assertEquals("[]", bridge.refreshApprovedBranchProposals())
        assertEquals(7, jobs.size)
        repeat(100) { assertEquals("[]", bridge.getMLDecisions(120)) }
        assertEquals(7, jobs.size)
    }

    @Test fun failedDisplayDataNeverBecomesFreshEmptySuccess() {
        MLDisplayCache.read("decisions", "today") { "{\"error\":\"unavailable\"}" }
        jobs.removeAt(0).run()
        val failed = JSONObject(MLDisplayCache.read("decisions", "today") { "[]" })
        assertEquals("FAILED", failed.getString("state"))
        assertTrue(failed.isNull("data"))
    }
}
