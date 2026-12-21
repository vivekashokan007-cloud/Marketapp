package com.marketradar.app

import com.marketradar.app.B503Harness.Companion.SESSION
import com.marketradar.app.B503Harness.Companion.pythonSnapshot
import com.marketradar.app.B503Harness.Companion.request
import com.marketradar.app.B503Harness.Companion.result
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Before
import org.junit.Test
import java.io.File
import java.util.concurrent.Executor

/**
 * b553 W0: Elephant is retired (Vivek). A poll with candidates must still persist all of its capture
 * evidence (snapshot, generated-candidate rows built from elephant_fact_pack, compact, legacy, local
 * cache) through the real CaptureCoordinator/CaptureEngine fan-out, and no code path may issue an
 * Elephant request. SYNTHETIC (fake Python, virtual clocks; production fan-out classes).
 */
class B553ElephantRetirementTest {
    private val pollTs = "${SESSION}T09:50:42+0530"
    @Before fun quietLogs() { GeneratedCandidateRows.logger = { _, _ -> } }

    private fun mainSources(): List<File> {
        val root = listOf(File("src/main"), File("app/src/main")).first { it.isDirectory }
        return root.walkTopDown().filter { it.isFile && (it.name.endsWith(".kt") || it.name.endsWith(".java")) }.toList()
    }

    @Test fun noProductionCodePathCanIssueAnElephantRequest() {
        val offenders = mainSources().filter { f -> val t = f.readText()
            // The host also serves the separate, user-initiated Oracle evaluator job (NativeBridge.oracleGet/oraclePost),
            // which is not Elephant and is out of scope; only the Elephant route and its machinery are forbidden.
            Regex("[\"/]elephant[\"/?]").containsMatchIn(t) || t.contains("launchElephantObserveOnly") ||
                t.contains("handoffElephantObserveOnly") || t.contains("elephantHandoffClient") || t.contains("elephantCircuitOpenUntilMs") }
        assertEquals("Elephant dispatch/client/cooldown must be gone: $offenders", emptyList<File>(), offenders)
    }

    @Test fun captureStageBesideTheRemovedCallIsIntact() {
        val mws = mainSources().single { it.name == "MarketWatchService.kt" }.readText()
        val stage = mws.substringAfter("val captureOutcome = capture.coordinator.submit(frozen, PY_SNAPSHOT_TIMEOUT_MS)")
            .substringBefore("// A1: Persist brain results back into ctxObj")
        assertTrue("snapshot submission still calls take_poll_snapshot", stage.contains("\"take_poll_snapshot\""))
        assertTrue("late/stuck capture still drains frozen evidence",
            stage.contains("if (captureOutcome != CaptureCoordinator.Outcome.DELIVERED_ON_TIME) launchCaptureDrains()"))
        assertTrue("ML_SNAPSHOT_CAPTURE outcome log kept", stage.contains("ML_SNAPSHOT_CAPTURE: outcome="))
        // The persisted snapshot context keeps its historical shape (brain.py: snapshot_context = dict(ctx)).
        assertTrue(mws.contains("ctxObj.put(\"elephantObserveOnly\", true)"))
    }

    @Test fun pollWithCandidatesStillPersistsEveryEvidenceChannelFromTheFactPack() {
        val h = B503Harness()
        val fin = ManualFinisher("fin", 2)
        val c = h.coordinator(worker = Executor { it.run() }, finisher = fin)
        val req = request(result = result("${SESSION}T09:50:00+0530", nf = 30, bnf = 30))
        assertNotNull("the fact pack is still frozen into the capture request", req.factPackJson)
        assertEquals(60, JSONObject(req.factPackJson!!).getJSONArray("candidates").length())
        assertEquals(CaptureCoordinator.Outcome.DELIVERED_ON_TIME, c.submit(req, 4_000L) { pythonSnapshot(pollTs) })
        assertEquals(1, fin.runAll())
        val inv = h.inventory()
        assertEquals(inv.toString(), 1, inv.getInt("snapshot_pending"))
        assertEquals(inv.toString(), 1, inv.getInt("generated_pending"))
        assertTrue(inv.toString(), inv.getInt("generated_rows") > 0)
        assertEquals(inv.toString(), 1, inv.getInt("compact_pending"))
        assertEquals(inv.toString(), 1, inv.getInt("legacy_pending"))
        assertEquals(inv.toString(), 1, inv.getInt("local_cache_entries"))
    }

    @Test fun historicalElephantSourcedFactPackRemainsReadable() {
        // Older records carry decision_source=ELEPHANT; they must still build generated-candidate rows.
        val fp = B503Harness.richFactPack("${SESSION}T09:50:00+0530", 2, 2)
        assertEquals("ELEPHANT", fp.optString("decision_source"))
        val rows = GeneratedCandidateRows.build(fp, JSONObject().put("poll_ts", pollTs).put("session_date", SESSION))
        assertTrue(rows.toString(), rows.length() > 0)
    }
}
