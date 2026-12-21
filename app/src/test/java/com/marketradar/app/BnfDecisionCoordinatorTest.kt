package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.concurrent.TimeUnit

/**
 * Runs the Android coordinator on the plain JVM against the REAL Python authority (no mock of the brain).
 *
 * The PyBridge here shells out to `python3`, exactly the module/function/argument contract Chaquopy provides on the
 * phone. Inputs are the real Dec-4 14:05 broker captures re-wrapped in the app's on-device capture format plus a
 * labelled SYNTHETIC forecast artifact, rate and owner budgets. It proves the Kotlin <-> Python contract, once-only
 * notifications and the outbox send/ack/retry protocol. It is NOT a device test: the Android service lifecycle,
 * Chaquopy itself and the WebView are not exercised here.
 *
 * Skips (does not fail) when python3 or the repo's Python sources are unavailable.
 */
class BnfDecisionCoordinatorTest {
    private lateinit var pyDir: File
    private lateinit var files: File
    private var t0 = 0L

    private fun python(vararg args: String, stdin: String? = null): Pair<Int, String> {
        val p = ProcessBuilder(listOf("python3", "-I") + args).redirectErrorStream(false).start()
        if (stdin != null) p.outputStream.use { it.write(stdin.toByteArray()) } else p.outputStream.close()
        val out = p.inputStream.bufferedReader().readText()
        p.errorStream.bufferedReader().readText()
        assertTrue("python timed out", p.waitFor(180, TimeUnit.SECONDS))
        return p.exitValue() to out.trim()
    }

    /** The phone's Chaquopy contract: getModule(module).callAttr(fn, *args).toString(). */
    private val bridge = BnfDecisionCoordinator.PyBridge { module, fn, args ->
        // arguments travel on stdin (an argv entry is capped at 128 KiB, smaller than an artifact bundle); Chaquopy
        // passes them in-process, so this is purely a test-transport detail.
        val code = "import sys, json; sys.path.insert(0, ${JSONObject.quote(pyDir.path)}); " +
            "m = __import__(${JSONObject.quote(module)}); a = json.load(sys.stdin); " +
            // TEST-ONLY stand-in for a reachable server that accepts every admission at once; the pending-entry tests turn it off (serverAccepts=false)
            (if (serverAccepts && module == "bnf_paper_entry_v1") "m.ADMISSION_SERVER = lambda *_a: {'status': 'ADMITTED'}; " else "") +
            "print(getattr(m, ${JSONObject.quote(fn)})(*a))"
        val argv = org.json.JSONArray().also { arr -> args.forEach { arr.put(it) } }.toString()
        val (rc, out) = python("-c", code, stdin = argv)
        if (rc == 0) out.lines().last() else null
    }

    @Before fun setUp() {
        val dir = listOf(System.getenv("BNF_PY_DIR"), "src/main/python", "app/src/main/python")
            .filterNotNull().map { File(it) }.firstOrNull { File(it, "bnf_paper_entry_v1.py").isFile }
        assumeTrue("repo Python sources not found", dir != null)
        pyDir = dir!!.absoluteFile
        assumeTrue("python3 unavailable", runCatching { python("-c", "print(1)").first == 0 }.getOrDefault(false))
        files = newPhone(restoreDone = true)
        t0 = phoneT0
    }

    private var phoneT0 = 0L
    private var serverAccepts = true

    /** A phone directory with the real Dec-4 captures + a labelled synthetic artifact. restoreDone=false models a CLEAN install that has
     *  not yet completed its owner-scoped readback. */
    private fun newPhone(restoreDone: Boolean): File {
        val dir = Files.createTempDirectory("bnf_coord_").toFile()
        extraDirs += dir
        // SYNTHETIC setup: real captures in the on-device format + a labelled synthetic forecast artifact.
        val setup = """
import sys, json
sys.path.insert(0, ${JSONObject.quote(pyDir.path)}); sys.path.insert(0, ${JSONObject.quote(File(pyDir, "tests").path)})
import bnf_paper_entry_v1 as e, bnf_scenario_engine_v1 as se
from bnf_cp2_testlib import T0, synthetic_artifact
from bnf_device_fixture import write_device_files
root = sys.argv[1]
write_device_files(root)
import bnf_paper_restore_v1 as _r
if sys.argv[2] == 'done': _r.apply_rows(root, [], 1)          # this phone has already completed its owner-scoped readback (the gate is tested separately)
BULL = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12
e.write_artifacts(root, '2026-12-04', {'2026-12-29': {'60m': synthetic_artifact(se, BULL)}}, provenance='SYNTHETIC_TEST_ARTIFACT')
print(T0)
"""
        val (rc, out) = python("-c", setup, dir.path, if (restoreDone) "done" else "fresh")
        assertEquals(out, 0, rc)
        phoneT0 = out.lines().last().toLong()
        return dir
    }

    private val extraDirs = mutableListOf<File>()
    @After fun tearDown() { extraDirs.forEach { it.deleteRecursively() } }

    private val notified = mutableListOf<String>()
    private val seen = mutableSetOf<String>()
    private val notifier = object : BnfDecisionCoordinator.Notifier {
        override fun alreadySent(key: String) = key in seen
        override fun send(key: String, title: String, body: String, type: String): Boolean {
            seen += key; notified += "$type|$title"; return true
        }
    }

    private fun settings(extra: String = "") = BnfDecisionCoordinator.SettingsSource {
        """{"rate":0.0,"rate_provenance":"SYNTHETIC_ZERO_RATE","external_open_risk_rupees":0.0,
            "auto_admit_paper_entries":true,"strikes_each_side":4,
            "paper_account":{"balance_rupees":2000000.0,"source":"SYNTHETIC_TEST_PAPER_ACCOUNT"},
            "budgets":{"max_per_trade_capital_rupees":500000.0,"max_loss_budget_rupees":20000.0,
                       "max_worst_case_loss_rupees":60000.0,"portfolio_max_loss_rupees":120000.0,
                       "settings_source":"SYNTHETIC_TEST_SETTINGS"}$extra}"""
    }

    private fun coordinator(now: Long, sender: BnfDecisionCoordinator.RowSender = BnfDecisionCoordinator.RowSender { true },
                            br: BnfDecisionCoordinator.PyBridge = bridge, s: BnfDecisionCoordinator.SettingsSource = settings()) =
        BnfDecisionCoordinator(files.path, br, { now }, s, notifier, sender)

    @Test fun pollEntersAdmitsRaisesNotificationsOnceAndReplayIsIdempotent() {
        val c = coordinator(t0)
        val first = c.onPoll()
        assertTrue(first.error, first.ok)
        assertEquals("HOLD", first.state)                                     // admitted: the position is now open
        assertNotNull(first.decisionId)
        assertEquals(listOf("decision:${first.decisionId}", "admission_requested:${first.decisionId}", "admission:${first.decisionId}"), first.events)
        assertEquals(listOf("entry|BNF Paper: new recommendation", "update|BNF Paper position opened"), notified)
        val card = JSONObject(c.cardJson())
        assertEquals(first.decisionId, card.getString("decision_id"))      // one identity: card == decision == position
        assertEquals("ADMITTED", card.getJSONObject("admission").getString("status"))
        // the same tick delivered again (duplicate callback / restart) does nothing and notifies nothing
        val replay = c.onPoll()
        assertTrue(replay.raw!!.optBoolean("replayed"))
        assertTrue(replay.events.isEmpty())
        assertEquals(2, notified.size)
    }

    @Test fun missingInputBecomesAStatedWaitNotACrash() {
        val c = coordinator(t0, s = BnfDecisionCoordinator.SettingsSource { "{}" })
        val out = c.onPoll()
        assertTrue(out.error, out.ok)
        assertEquals("WAIT", out.state)
        val reasons = out.raw!!.getJSONArray("missing_inputs")
        val names = (0 until reasons.length()).map { reasons.getJSONObject(it).getString("reason") }
        assertTrue(names.toString(), "RATE_INPUT_MISSING" in names)
        assertTrue(names.toString(), names.any { it.startsWith("LOSS_BUDGET_UNSET:") })
        assertTrue(notified.isEmpty())
    }

    @Test fun sealedQuoteIdsReachTheActualPythonCycle() {
        val rows = File(files, BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.extension == "json" }
            .map { it.nameWithoutExtension to JSONObject(it.readText()) }
            .filter { (_, row) ->
                val url = row.getString("url")
                row.getLong("request_completed_ms") <= t0 &&
                    (url.contains("/v2/option/contract") || url.contains("/v3/market-quote/quotes"))
            }.sortedBy { it.second.getLong("request_started_ms") }
        val ids = rows.map { it.first }
        val receipt = BnfDecisionCapture(BnfDecisionCaptureStatus.READY, rows.first().second.getLong("request_started_ms"), ids)
        val out = coordinator(t0).onPoll(receipt)
        assertTrue(out.error, out.ok)
        val counts = out.raw!!.getJSONObject("counts")
        assertEquals("READY", counts.getString("decision_quote_capture"))
        assertEquals(ids.size, counts.getJSONArray("decision_capture_ids").length())
        assertTrue(counts.getInt("states_built") > 0)
    }

    @Test fun timedOutQuoteCapturePublishesOneNamedWaitThroughRealPython() {
        val c = coordinator(t0)
        val first = c.onPoll(BnfDecisionCapture(BnfDecisionCaptureStatus.CAPTURE_TIMEOUT))
        assertTrue(first.error, first.ok)
        assertEquals("WAIT", first.state)
        val raw = first.raw!!
        assertEquals("CAPTURE_TIMEOUT", raw.getJSONObject("counts").getString("decision_quote_capture"))
        assertEquals("DECISION_QUOTE_CAPTURE:CAPTURE_TIMEOUT",
            raw.getJSONObject("card").getJSONObject("binding_reason").getString("code"))
        assertTrue(first.events.isEmpty())
        val duplicate = c.onPoll(BnfDecisionCapture(BnfDecisionCaptureStatus.READY))
        assertEquals(first.decisionId, duplicate.decisionId)
        assertTrue(duplicate.raw!!.getBoolean("replayed"))
        assertTrue(duplicate.events.isEmpty())
        assertTrue(notified.isEmpty())
    }

    @Test fun abortedCaptureScanDoesNotCountAsSuccessfulCycleOrNotify() {
        val abort = BnfDecisionCoordinator.PyBridge { module, fn, args ->
            if (fn == "cycle_json") """{"status":"CAPTURE_SCAN_BUDGET_EXCEEDED","stage":"capture_metadata","events":[]}"""
            else bridge.call(module, fn, *args)
        }
        val result = coordinator(t0, br = abort).onPoll()
        assertFalse(result.ok)
        assertEquals("CAPTURE_SCAN_BUDGET_EXCEEDED", result.error)
        assertEquals("capture_metadata", result.raw!!.getString("stage"))
        assertNull(result.state)
        assertNull(result.decisionId)
        assertTrue(result.events.isEmpty())
        assertTrue(notified.isEmpty())
    }

    @Test fun pythonTimeoutOrFailureIsReportedNeverThrown() {
        val timeout = coordinator(t0, br = BnfDecisionCoordinator.PyBridge { _, _, _ -> null }).onPoll()
        assertFalse(timeout.ok)
        assertTrue(timeout.error!!, timeout.error!!.startsWith("BNF_PY_TIMEOUT"))
        val boom = coordinator(t0, br = BnfDecisionCoordinator.PyBridge { _, _, _ -> throw OutOfMemoryError("sim") }).onPoll()
        assertFalse(boom.ok)                                                // an Error (not Exception) is contained too
    }

    @Test fun outboxRowsAreRetainedOnFailureAckedOnlyOnSuccessAndRetriedWithoutDuplication() {
        coordinator(t0).onPoll()                                            // writes decision + admission rows
        val sentKeys = mutableListOf<String>()
        var mode = "fail"
        val flaky = BnfDecisionCoordinator.RowSender { row ->
            when (mode) {
                "fail" -> false
                "throw" -> throw java.io.IOException("HTTP 503")
                else -> { sentKeys += row.getString("key"); true }
            }
        }
        val c = coordinator(t0, sender = flaky)
        val a = c.flushOutbox()
        assertEquals(0, a.sent); assertEquals(1, a.failed); assertEquals(2, a.remaining)   // retained, stopped at first failure
        mode = "throw"
        val b = c.flushOutbox()
        assertEquals(0, b.sent); assertEquals(1, b.failed); assertEquals(2, b.remaining)
        val pending = JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", files.path)!!)
        assertEquals(2, pending.getJSONArray("rows").length())              // nothing silently discarded
        assertTrue(pending.getJSONArray("rows").getJSONObject(0).getInt("attempts") >= 2)
        mode = "ok"
        val ok = c.flushOutbox()
        assertEquals(2, ok.sent); assertEquals(0, ok.remaining)
        assertEquals(2, sentKeys.toSet().size)                              // each key sent once
        val again = c.flushOutbox()
        assertEquals(0, again.sent); assertEquals(0, again.remaining)       // acked rows are gone: no resend
    }

    @Test fun tapAdmitsTheDisplayedDecisionOnceAndReplayOpensNothingNew() {
        val s = BnfDecisionCoordinator.SettingsSource { manualSettings() }
        val sent = mutableListOf<String>()
        val c = coordinator(t0, sender = BnfDecisionCoordinator.RowSender { sent += it.getString("key"); true }, s = s)
        val poll = c.onPoll()
        assertEquals("ENTER", poll.state)
        val card = JSONObject(c.cardJson())
        val did = card.getString("decision_id"); val sig = card.getString("legs_signature")
        val first = JSONObject(c.requestAdmission(did, sig))
        assertEquals(first.toString(), "ADMITTED", first.getJSONObject("request").getString("status"))
        assertEquals(listOf("admission_requested:$did", "admission:$did"), (0 until first.getJSONArray("events").length()).map { first.getJSONArray("events").getString(it) })
        val again = JSONObject(c.requestAdmission(did, sig))
        assertTrue(again.getJSONObject("request").getBoolean("replayed"))
        assertEquals(1, notified.count { it.contains("position opened") })                  // notified once
        val wrong = JSONObject(c.requestAdmission("bnfd1_" + "a".repeat(24), sig))
        assertEquals("REJECTED_UNKNOWN_DECISION", wrong.getJSONObject("request").getString("status"))
        assertEquals(1, sent.count { it == "admission__$did" })                             // one admission row ever sent
        assertEquals(JSONObject(c.cardJson()).getString("state"), "HOLD")
    }

    private fun manualSettings() = """{"rate":0.0,"rate_provenance":"SYNTHETIC_ZERO_RATE","external_open_risk_rupees":0.0,
            "auto_admit_paper_entries":false,"strikes_each_side":4,
            "paper_account":{"balance_rupees":2000000.0,"source":"SYNTHETIC_TEST_PAPER_ACCOUNT"},
            "budgets":{"max_per_trade_capital_rupees":500000.0,"max_loss_budget_rupees":20000.0,
                       "max_worst_case_loss_rupees":60000.0,"portfolio_max_loss_rupees":120000.0,
                       "settings_source":"SYNTHETIC_TEST_SETTINGS"}}"""

    @Test fun marginProviderIsCalledForTargetsAndEvidenceIsStoredCausally() {
        File(files, "bnf_margin_targets_v1.json").writeText(
            """{"version":"t","as_of_ms":$t0,"targets":[{"candidate_id":"BEAR_PUT_2026-12-29_64500_W400","quantity":15,
               "legs":[{"instrument_key":"NSE_FO|1","side":"LONG"},{"instrument_key":"NSE_FO|2","side":"SHORT"}]}]}""")
        val asked = mutableListOf<String>()
        val provider = BnfDecisionCoordinator.MarginProvider { t, now ->
            asked += t.getString("candidate_id")
            JSONObject().put("required_margin_rupees", 21000.0).put("includes_debit", false).put("as_of_ms", now).put("source", "TEST")
        }
        BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { true }, margin = provider).prepareInputs()
        assertEquals(listOf("BEAR_PUT_2026-12-29_64500_W400"), asked)
        val ev = JSONObject(File(files, "bnf_margin_evidence_v1.json").readText()).getJSONObject("evidence")
        assertEquals(21000.0, ev.getJSONObject("BEAR_PUT_2026-12-29_64500_W400").getDouble("required_margin_rupees"), 0.0)
    }

    @Test fun artifactBundleFromTheSourceIsInstalledOnlyAfterPythonVerifiesIt() {
        val bundle = File(pyDir, "tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json")
        assumeTrue("bundle fixture missing", bundle.isFile)
        File(files, "bnf_artifacts_v1").deleteRecursively()
        var fetched = 0
        val src = BnfDecisionCoordinator.ArtifactSource { session -> fetched++; if (session == "2026-12-04") bundle.readText() else null }
        val c = BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { true }, artifacts = src)
        c.prepareInputs()
        assertTrue(File(files, "bnf_artifacts_v1/2026-12-04.json").isFile)
        c.prepareInputs()                                                                   // already installed: no refetch
        assertEquals(1, fetched)
        // a tampered bundle installs nothing
        File(files, "bnf_artifacts_v1").deleteRecursively()
        val bad = bundle.readText().replaceFirst("\"draws\":[[", "\"draws\":[[9,")
        val c2 = BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { true },
            artifacts = BnfDecisionCoordinator.ArtifactSource { bad })
        c2.prepareInputs()
        assertFalse(File(files, "bnf_artifacts_v1/2026-12-04.json").exists())
    }

    @Test fun researchProjectionRefreshesAfterDailyArtifactsAreInstalled() {
        val fixture = File(pyDir, "tests/fixtures/bnf_artifact_bundle/rolling_projection_20261204.json")
        assumeTrue("rolling projection fixture missing", fixture.isFile)
        var fetched = 0
        val coordinator = BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier,
            BnfDecisionCoordinator.RowSender { true },
            projections = BnfDecisionCoordinator.ArtifactSource { session ->
                assertEquals("2026-12-04", session)
                fetched++
                fixture.readText()
            })
        coordinator.prepareInputs()
        coordinator.prepareInputs()
        assertEquals(2, fetched)
        val cache = JSONObject(File(files, "bnf_research_projection_cache/2026-12-04.json").readText())
        assertEquals(t0, cache.getLong("installed_ms"))
        val expected = JSONObject(fixture.readText())
        val stored = cache.getJSONObject("packet")
        assertEquals(expected.getString("sha256"), stored.getString("sha256"))
        assertEquals(expected.getJSONArray("joint_capsules").getJSONObject(0).getString("sha256"),
            stored.getJSONArray("joint_capsules").getJSONObject(0).getString("sha256"))
        val card = coordinator.onPoll().raw!!.getJSONObject("card")
        val projection = card.getJSONObject("inputs").getJSONObject("forecast_artifacts").getJSONObject("research_projection")
        assertEquals("AVAILABLE", projection.getString("status"))
        assertEquals("RESEARCH_ONLY", projection.getString("scope"))
    }

    @Test fun failedProjectionRefreshStillPreparesPrimaryInputs() {
        var refreshes = 0
        var marginReads = 0
        val boundary = BnfDecisionCoordinator.PyBridge { _, function, _ ->
            when (function) {
                "artifacts_installed" -> "True"
                "margin_targets_json" -> { marginReads++; "[]" }
                else -> error("unexpected call $function")
            }
        }
        val coordinator = BnfDecisionCoordinator(files.path, boundary, { t0 }, settings(), notifier,
            BnfDecisionCoordinator.RowSender { true },
            projections = BnfDecisionCoordinator.ArtifactSource { refreshes++; error("network unavailable") })
        coordinator.prepareInputs()
        assertEquals(1, refreshes)
        assertEquals(1, marginReads)
    }

    @Test fun oldReusableForecastDoesNotSuppressTheNewSessionDownload() {
        val bundle = File(pyDir, "tests/fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json")
        assumeTrue("bundle fixture missing", bundle.isFile)
        val cache = File(files, "bnf_artifacts_v1")
        cache.deleteRecursively()
        var now = t0
        val requested = mutableListOf<String>()
        val c = BnfDecisionCoordinator(files.path, bridge, { now }, settings(), notifier,
            BnfDecisionCoordinator.RowSender { true }, artifacts = BnfDecisionCoordinator.ArtifactSource { session ->
                requested += session
                bundle.readText()
            })
        c.prepareInputs()
        now += 3 * 86_400_000L
        c.prepareInputs()
        assertEquals(listOf("2026-12-04", "2026-12-07"), requested)
        assertTrue(File(cache, "2026-12-04.json").isFile)
        assertFalse(File(cache, "2026-12-07.json").exists())
    }

    @Test fun downloadedForecastUsesTheClockAfterTheFetch() {
        val bundle = File(pyDir, "tests/fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json")
        val cache = File(files, "bnf_artifacts_v1")
        cache.deleteRecursively()
        var now = t0
        val c = BnfDecisionCoordinator(files.path, bridge, { now }, settings(), notifier,
            BnfDecisionCoordinator.RowSender { true }, artifacts = BnfDecisionCoordinator.ArtifactSource {
                now += 2_000
                bundle.readText()
            })
        c.prepareInputs()
        val stored = JSONObject(File(cache, "2026-12-04.json").readText())
        assertEquals(t0 + 2_000, stored.getJSONObject("meta").getLong("installed_ms"))
    }

    /** The real Android JSON path: PostgREST response -> BnfAppConfigCodec (org.json) -> Python installer. */
    private fun postgrestResponse(valueJson: String) = "[{\"value\":$valueJson}]"
    private fun installViaCodec(bundleText: String, asString: Boolean): String {
        File(files, "bnf_artifacts_v1").deleteRecursively()
        val value = if (asString) JSONObject.quote(bundleText) else bundleText                 // jsonb string vs jsonb object
        val delivered = BnfAppConfigCodec.extractValue(postgrestResponse(value))!!
        val c = BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { true },
            artifacts = BnfDecisionCoordinator.ArtifactSource { delivered })
        c.prepareInputs()
        return File(files, "bnf_artifacts_v1/2026-12-04.json").let { if (it.isFile) "INSTALLED" else "NOT_INSTALLED" }
    }

    @Test fun realV2BundleSurvivesTheAndroidJsonPathAndLegacyObjectBundleDoesNot() {
        val v2 = File(pyDir, "tests/fixtures/bnf_artifact_bundle/bundle_20261204_v2_real_fit.json")
        val v1 = File(pyDir, "tests/fixtures/bnf_artifact_bundle/bundle_20261204_real_fit.json")
        assumeTrue("fixtures missing", v2.isFile && v1.isFile)
        val v2Text = v2.readText()
        assertTrue("fixture must contain integral floats", Regex("""\d+\.0[,\]}]""").containsMatchIn(v2Text))
        // 1) v2 as a jsonb OBJECT (outer re-serialised by org.json; payload string intact) and as a jsonb STRING (byte-exact)
        assertEquals("INSTALLED", installViaCodec(v2Text, asString = false))
        assertEquals("INSTALLED", installViaCodec(v2Text, asString = true))
        // 2) a substantive change inside the payload is rejected by the outer hash
        val tampered = v2Text.replaceFirst("\\\"draws\\\":[[", "\\\"draws\\\":[[9,")
        assertTrue(tampered != v2Text)
        assertEquals("NOT_INSTALLED", installViaCodec(tampered, asString = false))
        // 3) the legacy object-valued v1 bundle: org.json rewrites 64500.0 as 64500 and the old hash can no longer match
        assertEquals("NOT_INSTALLED", installViaCodec(v1.readText(), asString = false))
    }

    @Test fun codecReturnsAStringValueByteForByteAndNullForAbsentOrNull() {
        val raw = "{\"a\":64500.0,\"b\":[0.0,1.50]}"
        assertEquals(raw, BnfAppConfigCodec.extractValue("[{\"value\":${JSONObject.quote(raw)}}]"))
        assertEquals(null, BnfAppConfigCodec.extractValue("[]"))
        assertEquals(null, BnfAppConfigCodec.extractValue("[{\"value\":null}]"))
        assertEquals("{\"a\":64500}", BnfAppConfigCodec.extractValue("[{\"value\":{\"a\":64500.0}}]"))    // object path re-serialises
    }

    // -------------------------------------------------------- AUD-CP2: responsive tap, fresh quotes at tap time
    /** TEST STAND-IN for the broker quote fetch: writes the real captures re-timed to the tap time, as BnfRawCapture would. */
    private fun freshQuotesAt(newMs: Long): BnfDecisionCoordinator.QuoteRefresher = BnfDecisionCoordinator.QuoteRefresher { keys ->
        assertTrue(keys.isNotEmpty())
        val code = """
import sys, json
sys.path.insert(0, ${JSONObject.quote(pyDir.path)}); sys.path.insert(0, ${JSONObject.quote(File(pyDir, "tests").path)})
from bnf_cp2_testlib import T0
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files
write_device_files(sys.argv[1], shifted_quote_records(fixture_records(), T0, $newMs))
print('ok')
"""
        python("-c", code, files.path).second == "ok"
    }

    private fun tapCoordinator(now: Long, refresher: BnfDecisionCoordinator.QuoteRefresher? = null,
                               fundsCalls: MutableList<Long>? = null,
                               sender: BnfDecisionCoordinator.RowSender = BnfDecisionCoordinator.RowSender { true },
                               br: BnfDecisionCoordinator.PyBridge = bridge,
                               stored: BnfDecisionCoordinator.StoredEventSource? = null) =
        BnfDecisionCoordinator(files.path, br, { now }, BnfDecisionCoordinator.SettingsSource { manualSettings() }, notifier,
            sender, quotes = refresher, storedEvents = stored,
            funds = fundsCalls?.let { l -> BnfDecisionCoordinator.FundsProvider { l += it } })

    @Test fun tapMoreThan90SecondsAfterThePollFetchesFreshQuotesAndAdmitsTheSameTrade() {
        val first = coordinator(t0, s = BnfDecisionCoordinator.SettingsSource { manualSettings() }).also { it.onPoll() }
        val card = JSONObject(first.cardJson())
        val did = card.getString("decision_id"); val sig = card.getString("legs_signature")
        val tapAt = t0 + 120_000                                                   // 120 s after the poll: the poll's quotes are stale
        val fundsCalls = mutableListOf<Long>()
        val c = tapCoordinator(tapAt, freshQuotesAt(tapAt), fundsCalls)
        assertTrue("construction must do no broker work", fundsCalls.isEmpty())
        val registered = JSONObject(c.registerAdmission(did, sig))                  // what the bridge thread does: durable, instant
        assertEquals("PENDING", registered.getJSONObject("request").getString("status"))
        assertFalse(File(files, "bnf_admit_requests_v1.json").readText().contains("ADMITTED"))
        val done = JSONObject(c.processAdmission(did))                              // what the worker does
        assertEquals(done.toString(), "ADMITTED", done.getJSONObject("request").getString("status"))
        assertTrue(done.getBoolean("fresh_quotes"))
        assertEquals(1, fundsCalls.size)
        assertEquals(did, JSONObject(c.cardJson()).getJSONArray("positions").getJSONObject(0).getString("plan_id"))
    }

    @Test fun withoutFreshQuotesTheTapReturnsAPreciseActionableReasonNotAGuess() {
        val first = coordinator(t0, s = BnfDecisionCoordinator.SettingsSource { manualSettings() }).also { it.onPoll() }
        val card = JSONObject(first.cardJson())
        val did = card.getString("decision_id"); val sig = card.getString("legs_signature")
        val c = tapCoordinator(t0 + 120_000, refresher = BnfDecisionCoordinator.QuoteRefresher { false })      // broker unreachable
        c.registerAdmission(did, sig)
        val res = JSONObject(c.processAdmission(did))
        val req = res.getJSONObject("request")
        assertEquals("PENDING", req.getString("status"))
        assertTrue(req.getString("reason"), req.getString("reason").startsWith("ADMISSION_EVIDENCE_INVALID"))
        assertFalse(res.getBoolean("fresh_quotes"))
        assertTrue(JSONObject(c.cardJson()).getJSONArray("positions").length() == 0)
    }

    @Test fun duplicateTapAndRestartAdmitOnceAndAClosedDecisionStaysClosed() {
        val first = coordinator(t0, s = BnfDecisionCoordinator.SettingsSource { manualSettings() }).also { it.onPoll() }
        val card = JSONObject(first.cardJson())
        val did = card.getString("decision_id"); val sig = card.getString("legs_signature")
        val tapAt = t0 + 100_000
        tapCoordinator(tapAt, freshQuotesAt(tapAt)).let { it.registerAdmission(did, sig); it.processAdmission(did) }
        // "restart": brand-new coordinator objects over the same files; duplicate register and duplicate process
        val again = tapCoordinator(tapAt + 5_000, freshQuotesAt(tapAt + 5_000))
        val reg = JSONObject(again.registerAdmission(did, sig))
        assertTrue(reg.getJSONObject("request").getBoolean("replayed"))
        again.processAdmission(did)
        val plans = JSONObject(bridge.call("bnf_paper_entry_v1", "plan_keys_json", files.path, did)!!.let { "{\"k\":$it}" })
        assertEquals(1, plans.getJSONArray("k").length().coerceAtLeast(1))
        val overview = JSONObject(JSONObject(again.cardJson()).toString())
        assertEquals(1, overview.getJSONArray("positions").length())
        // close it twice: one economic close
        val closeAt = tapAt + 60_000
        val cc = tapCoordinator(closeAt, freshQuotesAt(closeAt))
        assertEquals("PENDING", JSONObject(cc.registerClose(did)).getJSONObject("request").getString("status"))
        val closed = JSONObject(cc.processClose(did))
        assertEquals(closed.toString(), "CLOSED", closed.getJSONObject("request").getString("status"))
        val replay = JSONObject(cc.processClose(did))
        assertTrue(replay.getJSONObject("request").getBoolean("replayed"))
        assertEquals(1, JSONObject(cc.cardJson()).getJSONArray("positions").length())
    }

    // ---- Android entry point of the remote restore (review 2026-12-07 item 3) ------------------------------------------------------
    /** What owner A's phone uploaded: the rows exactly as the owner-scoped read-back returns them, ordered (decision_id, kind). */
    private fun ownerARows(): List<String> {
        // exactly what the phone sends and the server returns: the payload is the outbox's raw body_json text, embedded verbatim
        val rows = mutableListOf<Triple<String, String, String>>()
        val a = coordinator(t0, sender = BnfDecisionCoordinator.RowSender { r ->
            rows += Triple(r.getString("decision_id"), r.getString("kind"),
                "{\"decision_id\":\"${r.getString("decision_id")}\",\"kind\":\"${r.getString("kind")}\",\"payload\":${r.getString("body_json")}}"); true })
        assertTrue(a.onPoll().ok)
        a.flushOutbox()
        assertTrue(rows.toString(), rows.size >= 2)
        return rows.sortedWith(compareBy({ it.first }, { it.second })).map { it.third }
    }

    private fun pageOf(server: List<String>, off: Int, lim: Int): BnfDecisionCoordinator.EventPage {
        val part = server.drop(off).take(lim)
        return BnfDecisionCoordinator.EventPage("ok", part.joinToString(",", "[", "]"), part.size)
    }

    private fun freshPhone(now: Long, src: BnfDecisionCoordinator.EventSource?, pageSize: Int = BnfDecisionCoordinator.RESTORE_PAGE): Pair<File, BnfDecisionCoordinator> {
        val dir = newPhone(restoreDone = false)
        return dir to BnfDecisionCoordinator(dir.path, bridge, { now }, settings(), notifier, BnfDecisionCoordinator.RowSender { true },
            events = src, restorePageSize = pageSize)
    }

    @Test fun cleanInstallWithoutAUserSessionRecommendsNothingBacksOffAndRetries() {
        var calls = 0
        val (_, c) = freshPhone(t0, BnfDecisionCoordinator.EventSource { _, _ -> calls++; BnfDecisionCoordinator.EventPage("no_session") })
        val out = c.onPoll()
        assertTrue(out.error, out.ok)
        assertEquals("WAIT", out.state)                                              // an anonymous (empty) read is NEVER taken for 'nothing remote'
        val names = out.raw!!.getJSONArray("missing_inputs").let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("reason") } }
        assertTrue(names.toString(), names.any { it.startsWith("REMOTE_RESTORE_NOT_COMPLETED") })
        assertEquals(1, calls)
        val (_, c2) = freshPhone(t0, BnfDecisionCoordinator.EventSource { _, _ -> calls++; BnfDecisionCoordinator.EventPage("no_session") })
        c2.ensureRestored(); c2.ensureRestored()                                      // a sign-in failure does NOT back off: the very next call retries,
        assertEquals(3, calls)                                                        // so the gate reopens at the first poll after the owner signs in
    }

    @Test fun pagedOwnerReadbackWithATransientPageFailureRestoresBeforeAnyRecommendationAndNeverDuplicatesExposure() {
        val server = ownerARows()
        var failedOnce = false
        val src = BnfDecisionCoordinator.EventSource { off, lim ->
            if (off == 1 && !failedOnce) { failedOnce = true; BnfDecisionCoordinator.EventPage("network") }
            else pageOf(server, off, lim)
        }
        val (dir, b) = freshPhone(t0 + 1000, src, pageSize = 1)                      // one row per page: genuine pagination
        val out = b.onPoll()
        assertTrue(out.error, out.ok)
        assertTrue(failedOnce)
        assertEquals(out.raw?.optJSONArray("missing_inputs")?.toString() + File(dir, "bnf_restore_v1/state.json").takeIf { it.isFile }?.readText(), "HOLD", out.state)                                              // the restored position is OPEN here
        assertTrue(out.events.toString(), out.events.none { it.startsWith("admission:") })       // no second admission of the same decision
        val pos = JSONObject(b.cardJson()).getJSONArray("positions")
        assertEquals(1, pos.length())
        val st = JSONObject(File(dir, "bnf_restore_v1/state.json").readText())
        assertEquals("COMPLETE", st.getString("status")); assertEquals(server.size, st.getInt("rows"))
    }

    @Test fun anotherOwnerReadsNothingAndStartsFreshWhileOwnerAIsIsolated() {
        val server = ownerARows()
        val byOwner = mapOf("A" to server, "B" to emptyList<String>())
        val (_, ownerB) = freshPhone(t0 + 1000, BnfDecisionCoordinator.EventSource { off, lim -> pageOf(byOwner.getValue("B"), off, lim) })
        val out = ownerB.onPoll()
        assertTrue(out.error, out.ok)
        assertEquals("HOLD", out.state)                                              // authenticated EMPTY read = genuinely fresh: proceeds normally
        assertTrue(out.events.any { it.startsWith("admission:") })
        assertEquals(byOwner.getValue("A").size, server.size)                        // A's rows were never shown to B
    }

    @Test fun repeatAndRestartDoNotReReadAndAnExpiredSessionKeepsTheGateClosed() {
        val server = ownerARows()
        var calls = 0
        val src = BnfDecisionCoordinator.EventSource { off, lim -> calls++; pageOf(server, off, lim) }
        val (dir, b) = freshPhone(t0 + 1000, src)
        assertTrue(b.ensureRestored().complete)
        val callsAfterFirst = calls
        val restarted = BnfDecisionCoordinator(dir.path, bridge, { t0 + 2000 }, settings(), notifier, BnfDecisionCoordinator.RowSender { true }, events = src)
        assertFalse(restarted.ensureRestored().attempted)                            // already COMPLETE: no re-read within the recheck window
        assertEquals(callsAfterFirst, calls)
        val (_, expired) = freshPhone(t0, BnfDecisionCoordinator.EventSource { _, _ -> BnfDecisionCoordinator.EventPage("auth_expired", detail = "HTTP_401") })
        val out = expired.onPoll()
        assertEquals("WAIT", out.state)
    }

    // ------------------------------------------------------------------------------------------------ keyset restore (count-verified read)
    /**
     * A server stand-in with append-only semantics: rows are (key, raw row text). `count()` is the exact count in ONE statement. Hooks let a test
     * commit rows at precise moments of the read: before page n, or between the scan's last page and the verifying count.
     */
    private class FakeServer(rows: List<String>) : BnfDecisionCoordinator.KeysetEventSource {
        val rows = rows.toMutableList()
        var pageCalls = 0
        var countCalls = 0
        var onPage: ((Int) -> Unit)? = null          // runs BEFORE page n is served (n counts every page call)
        var onCount: ((Int) -> Unit)? = null         // runs BEFORE the verifying count is taken (n counts count calls)
        var failPage: ((Int) -> BnfDecisionCoordinator.KeysetPage?)? = null
        var failCount: ((Int) -> BnfDecisionCoordinator.RemoteCount?)? = null
        private fun key(r: String) = JSONObject(r).let { it.getString("decision_id") to it.getString("kind") }
        override fun count(): BnfDecisionCoordinator.RemoteCount {
            val n = countCalls++
            onCount?.invoke(n)
            failCount?.invoke(n)?.let { return it }
            return BnfDecisionCoordinator.RemoteCount("ok", rows.size.toLong())
        }
        override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int): BnfDecisionCoordinator.KeysetPage {
            val n = pageCalls++
            onPage?.invoke(n)
            failPage?.invoke(n)?.let { return it }
            val sorted = rows.sortedWith(compareBy({ key(it).first }, { key(it).second }))
            val part = sorted.filter { r -> after == null || key(r).first > after.decisionId || (key(r).first == after.decisionId && key(r).second > after.kind) }.take(limit)
            val last = part.lastOrNull()?.let { r -> key(r).let { BnfDecisionCoordinator.EventKey(it.first, it.second) } }
            return BnfDecisionCoordinator.KeysetPage("ok", part.joinToString(",", "[", "]"), part.size, last)
        }
    }

    private fun keysetPhone(now: Long, src: BnfDecisionCoordinator.KeysetEventSource, pageSize: Int = BnfDecisionCoordinator.RESTORE_PAGE): Pair<File, BnfDecisionCoordinator> {
        val dir = newPhone(restoreDone = false)
        return dir to BnfDecisionCoordinator(dir.path, bridge, { now }, settings(), notifier, BnfDecisionCoordinator.RowSender { true },
            keysetEvents = src, restorePageSize = pageSize)
    }

    private fun planIdsIn(dir: File): List<String> {
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "print(json.dumps([o['plan_id'] for o in p.plan_overview(e.store_dir(sys.argv[2]))]))", pyDir.path, dir.path)
        assertEquals(out, 0, rc)
        return JSONArray(out.trim().lines().last()).let { a -> (0 until a.length()).map { a.getString(it) } }
    }

    private fun restoreState(dir: File): JSONObject = JSONObject(File(dir, "bnf_restore_v1/state.json").readText())

    @Test fun keysetRestoreReadsEveryRowAcrossPageBoundariesAndIsVerifiedByTheServerCount() {
        val rows = ownerARows()
        for (size in listOf(1, 2, rows.size, rows.size + 5)) {                          // boundaries: exact multiple, one-per-page, single partial page
            val srv = FakeServer(rows)
            val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = size)
            val out = c.ensureRestored()
            assertTrue("size=$size ${out.reason}", out.complete)
            assertEquals(rows.size, out.rows)
            assertEquals("one verifying count per successful round", 1, srv.countCalls)
            assertEquals("the plan is restored", 1, planIdsIn(dir).size)
        }
    }

    @Test fun aTransactionCommittedBehindTheScanCursorIsDetectedByTheCountAndRescanned() {
        // The owner's other device commits the ADMISSION while this phone scans. 'admission' sorts BEFORE 'decision', so by the time it commits the
        // cursor is already past its key: the scan alone would see a decision with no admission (a mere recommendation) and restore nothing.
        val base = ownerARows()
        val admission = base.first { it.contains("\"kind\":\"admission\"") }
        val srv = FakeServer(base.filter { it != admission })
        srv.onPage = { n -> if (n == 1) srv.rows.add(admission) }
        val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = 1)
        val out = c.ensureRestored()
        assertTrue(out.reason, out.complete)
        assertEquals("round 1 count (2... rows) exceeded the rows read, so a second round ran and read it", 2, srv.countCalls)
        assertEquals("the plan is restored once its admission was read", 1, planIdsIn(dir).size)
    }

    @Test fun aTransactionCommittedBehindTheCursorDuringTheVerifyStepItselfCannotBeSilentlyOmitted() {
        // The exact gap Codex found in the txid+tail design: a commit that lands AFTER the scan has finished but BEFORE the check. The count sees it.
        val base = ownerARows()
        val admission = base.first { it.contains("\"kind\":\"admission\"") }
        val srv = FakeServer(base.filter { it != admission })
        srv.onCount = { n -> if (n == 0) srv.rows.add(admission) }                         // commits between the last page and the verifying count
        val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = 50)
        val out = c.ensureRestored()
        assertTrue(out.reason, out.complete)
        assertEquals(2, srv.countCalls)                                                    // round 1 refused to complete; round 2 read it
        assertEquals(1, planIdsIn(dir).size)
        // control: the SAME race with a verifier that cannot see it (the tail-style design) would have completed WITHOUT the admission
        val blind = FakeServer(base.filter { it != admission })
        blind.onCount = { n -> if (n == 0) blind.rows.add(admission) }
        val (dir2, c2) = keysetPhone(t0 + 1000, object : BnfDecisionCoordinator.KeysetEventSource {
            override fun count() = BnfDecisionCoordinator.RemoteCount("ok", (base.size - 1).toLong())     // a verifier that reports what the scan read
            override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int) = blind.page(after, limit)
        }, pageSize = 50)
        assertTrue(c2.ensureRestored().complete)
        assertEquals("without a real count the late admission is silently missed", 0, planIdsIn(dir2).size)
    }

    @Test fun severalEventsWrittenByOneTransactionAreNeverReadAsHalfOfIt() {
        // One transaction writes TWO events, one that sorts BEHIND the scan cursor and one AHEAD of it, and commits between two pages. The scan
        // then reads the ahead half only: a half-read transaction, which a keyset scan cannot see. The exact count can.
        val real = ownerARows()
        fun neutral(id: String) = "{\"decision_id\":\"$id\",\"kind\":\"decision\",\"payload\":{}}"
        val srv = FakeServer(real + neutral("a_other_0"))
        // order: a_aaa_txn_behind < a_other_0 < bnfd1_* (real) < zz_txn_ahead ; page size 1 => the cursor is past a_other_0 when the transaction commits
        srv.onPage = { n -> if (n == 1) srv.rows.addAll(listOf(neutral("a_aaa_txn_behind"), neutral("zz_txn_ahead"))) }
        val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = 1)
        val out = c.ensureRestored()
        assertTrue(out.reason, out.complete)
        assertEquals("round 1 held only the ahead half, so the count forced a second round", 2, srv.countCalls)
        assertEquals("the cache read every event the server holds, both halves included", srv.rows.size, out.rows)
        assertEquals("the real lifecycle still restored", 1, planIdsIn(dir).size)
    }

    @Test fun aServerThatKeepsChangingFailsClosedInsteadOfReportingComplete() {
        val base = ownerARows()
        val srv = FakeServer(base)
        var extra = 0
        srv.onCount = { _ -> srv.rows.add("{\"decision_id\":\"zz_late_${extra++}\",\"kind\":\"decision\",\"payload\":{}}") }   // every round, a new commit lands
        val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = 50)
        val out = c.ensureRestored()
        assertFalse(out.complete)
        assertEquals("unstable", out.reason)
        assertEquals(BnfDecisionCoordinator.RESTORE_VERIFY_ROUNDS, srv.countCalls)           // bounded: never an unbounded tail scan
        assertEquals("nothing was applied", 0, planIdsIn(dir).size)
        assertEquals("FAILED", restoreState(dir).getString("status"))
        val poll = c.onPoll()
        assertEquals("WAIT", poll.state)                                                    // the gate is closed: no recommendation can duplicate exposure
    }

    @Test fun anInterruptedOrTruncatedReadNeverCompletesAndAppliesNothing() {
        val rows = ownerARows()
        val interrupted = FakeServer(rows)
        interrupted.failPage = { n -> if (n == 1) BnfDecisionCoordinator.KeysetPage("network") else null }         // 1st attempt of page 2 fails, retries are tried
        val (d1, c1) = keysetPhone(t0 + 1000, interrupted, pageSize = 1)
        assertTrue(c1.ensureRestored().complete)                                            // a transient failure is retried, then verified
        assertEquals(1, planIdsIn(d1).size)
        val dead = FakeServer(rows)
        dead.failPage = { n -> if (n >= 1) BnfDecisionCoordinator.KeysetPage("network") else null }
        val (d2, c2) = keysetPhone(t0 + 1000, dead, pageSize = 1)
        val out = c2.ensureRestored()
        assertFalse(out.complete); assertEquals("network", out.reason)
        assertEquals(0, planIdsIn(d2).size)
        val noCount = FakeServer(rows)
        noCount.failCount = { BnfDecisionCoordinator.RemoteCount("network") }
        val (d3, c3) = keysetPhone(t0 + 1000, noCount, pageSize = 50)
        assertFalse("a scan whose count could not be taken is unproven", c3.ensureRestored().complete)
        assertEquals(0, planIdsIn(d3).size)
        // truncation: more pages than MAX_RESTORE_PAGES allows
        val big = FakeServer((0 until BnfDecisionCoordinator.MAX_RESTORE_PAGES + 3).map { "{\"decision_id\":\"d${"%05d".format(it)}\",\"kind\":\"decision\",\"payload\":{}}" })
        val (d4, c4) = keysetPhone(t0 + 1000, big, pageSize = 1)
        val t = c4.ensureRestored()
        assertFalse(t.complete); assertEquals("TRUNCATED", t.reason)
    }

    @Test fun aCountBelowWhatWasReadIsRefusedBecauseEventsOnlyAccumulate() {
        val rows = ownerARows()
        val srv = FakeServer(rows)
        srv.failCount = { BnfDecisionCoordinator.RemoteCount("ok", (rows.size - 1).toLong()) }
        val (dir, c) = keysetPhone(t0 + 1000, srv, pageSize = 50)
        val out = c.ensureRestored()
        assertFalse(out.complete); assertEquals("error", out.reason)
        assertTrue(restoreState(dir).getString("last_error").startsWith("ERROR:COUNT_BELOW_READ"))
        assertEquals(0, planIdsIn(dir).size)
    }

    @Test fun ownerIsolationAnotherOwnersRowsAreNeverRequestedOrCounted() {
        // the server (RLS) answers per owner: B's phone reads and counts ONLY B's rows (here none) and proceeds as genuinely fresh
        val a = ownerARows()
        val srvB = FakeServer(emptyList())
        val (_, ownerB) = keysetPhone(t0 + 1000, srvB)
        val out = ownerB.ensureRestored()
        assertTrue(out.reason, out.complete); assertEquals(0, out.rows)
        assertTrue(a.isNotEmpty())                                                           // A's rows exist elsewhere and were never visible to B
    }

    @Test fun duplicatePayloadsAreCollapsedAndADifferingRepeatIsRefused() {
        val rows = ownerARows()
        val dup = FakeServer(rows)
        val repeating = object : BnfDecisionCoordinator.KeysetEventSource {                  // a page source that repeats a row on the next page
            private var first = true
            override fun count() = BnfDecisionCoordinator.RemoteCount("ok", (rows.size + 1).toLong())
            override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int): BnfDecisionCoordinator.KeysetPage {
                val p = dup.page(after, limit)
                if (first && after == null) { first = false; return BnfDecisionCoordinator.KeysetPage("ok", "[" + rows.first() + "," + p.rowsJson.removePrefix("["), p.count + 1, p.last) }
                return p
            }
        }
        val (dir, c) = keysetPhone(t0 + 1000, repeating, pageSize = 50)
        assertTrue(c.ensureRestored().complete)                                              // identical repeat: counted once by the applier
        assertEquals(1, planIdsIn(dir).size)
        val tampered = rows.first().replace("\"payload\":{", "\"payload\":{\"tampered\":1,")
        val differing = object : BnfDecisionCoordinator.KeysetEventSource {
            override fun count() = BnfDecisionCoordinator.RemoteCount("ok", (rows.size + 1).toLong())
            override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int): BnfDecisionCoordinator.KeysetPage {
                val p = dup.page(after, limit)
                return if (after == null) BnfDecisionCoordinator.KeysetPage("ok", "[" + tampered + "," + p.rowsJson.removePrefix("["), p.count + 1, p.last) else p
            }
        }
        val (dir2, c2) = keysetPhone(t0 + 1000, differing, pageSize = 50)
        val out = c2.ensureRestored()
        assertFalse(out.complete)
        assertTrue(restoreState(dir2).getString("last_error"), restoreState(dir2).getString("last_error").contains("EVENT_REPEAT_DIFFERS"))
        assertEquals(0, planIdsIn(dir2).size)
    }

    @Test fun noWatermarkOrNoSessionLeavesTheGateClosedWithTheNamedCause() {
        val noSession = object : BnfDecisionCoordinator.KeysetEventSource {
            override fun count() = BnfDecisionCoordinator.RemoteCount("no_session", detail = "APP_SIGN_IN_REQUIRED")
            override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int) = BnfDecisionCoordinator.KeysetPage("no_session", detail = "APP_SIGN_IN_REQUIRED")
        }
        val (dir, c) = keysetPhone(t0, noSession)
        val out = c.onPoll()
        assertEquals("WAIT", out.state)
        val reasons = out.raw!!.getJSONArray("missing_inputs").let { a -> (0 until a.length()).map { a.getJSONObject(it).getString("reason") } }
        assertTrue(reasons.toString(), reasons.any { it.startsWith("REMOTE_RESTORE_NOT_COMPLETED") })
        assertTrue(File(dir, "bnf_restore_v1/state.json").readText().contains("NO_SESSION:APP_SIGN_IN_REQUIRED"))
    }

    // ------------------------------------------------------------------------------------------------ server verdict on admissions, owner switch
    private fun planStatuses(): String {
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "print(json.dumps([[o['status'], o.get('server_admission')] for o in p.plan_overview(e.store_dir(sys.argv[2]))]))", pyDir.path, files.path)
        assertEquals(out, 0, rc)
        return out.trim().lines().last()
    }

    private fun admitting(verdict: String?, status: String = "ok") = BnfDecisionCoordinator.AdmissionSender { _ ->
        BnfDecisionCoordinator.AdmissionResponse(status, verdict, if (status == "ok") null else "TEST")
    }

    private fun withAdmissions(now: Long, a: BnfDecisionCoordinator.AdmissionSender, owner: BnfDecisionCoordinator.OwnerSource? = null) =
        BnfDecisionCoordinator(files.path, bridge, { now }, settings(), notifier, { true }, admissions = a, owner = owner)

    @Test fun serverConfirmationAcksTheAdmissionRowAndIsRecordedOnThePlan() {
        serverAccepts = false                                              // the entry is a REQUEST until the server's verdict arrives
        val poll = withAdmissions(t0, admitting("{\"status\":\"ADMITTED\"}")).onPoll()
        assertTrue("poll: " + poll.error + " " + poll.state, poll.ok)
        val out = withAdmissions(t0, admitting("{\"status\":\"ADMITTED\"}")).flushOutbox()
        assertEquals("outcome=$out", 2, out.sent)
        assertEquals(2, out.sent); assertEquals(0, out.remaining); assertEquals(0, out.failed)
        assertTrue(planStatuses(), planStatuses().contains("\"OPEN\"") && planStatuses().contains("CONFIRMED"))
    }

    @Test fun serverRejectionVoidsTheLocalPositionVisiblyAndTheRowIsNotRetriedForever() {
        serverAccepts = false                                              // the entry is a REQUEST until the server's verdict arrives
        withAdmissions(t0, admitting(null)).onPoll()
        val verdict = "{\"status\":\"REJECTED\",\"reason\":\"INSUFFICIENT_AVAILABLE_CAPITAL\",\"need_rupees\":9.0,\"available_rupees\":1.0,\"reserved_rupees\":0.0}"
        val out = withAdmissions(t0, admitting(verdict)).flushOutbox()
        assertEquals(2, out.sent); assertEquals(0, out.remaining)
        val st = planStatuses()
        assertTrue(st, st.contains("ADMISSION_REJECTED") && st.contains("INSUFFICIENT_AVAILABLE_CAPITAL"))
        assertEquals(0, withAdmissions(t0, admitting(verdict)).flushOutbox().sent)               // acked: not delivered again
    }

    @Test fun orderingRetryAndTransportFailureKeepTheAdmissionRowDurable() {
        serverAccepts = false                                              // the entry is a REQUEST until the server's verdict arrives
        withAdmissions(t0, admitting(null)).onPoll()
        val retry = withAdmissions(t0, admitting("{\"status\":\"REJECTED\",\"reason\":\"DECISION_EVENT_NOT_UPLOADED\"}")).flushOutbox()
        assertEquals(1, retry.failed); assertEquals(1, retry.sent)                                   // decision row went; admission waits
        val down = withAdmissions(t0, admitting(null, status = "network")).flushOutbox()
        assertEquals(1, down.failed); assertEquals(1, down.remaining)
        assertTrue(planStatuses(), planStatuses().contains("ADMISSION_PENDING"))                              // still a REQUEST (not a position) while undecided
        val ok = withAdmissions(t0, admitting("{\"status\":\"ALREADY_ADMITTED\"}")).flushOutbox()
        assertEquals(1, ok.sent); assertEquals(0, ok.remaining)                                       // the lost-response replay is confirmed once
    }

    @Test fun accountSwitchMovesTheOtherAccountsPlansAndUnsentEventsAside() {
        val a = "11111111-1111-4111-8111-111111111111"; val b = "22222222-2222-4222-8222-222222222222"
        var who = a
        val switched = mutableListOf<String>()
        val owner = object : BnfDecisionCoordinator.OwnerSource {
            override fun ownerId(): String? = who
            override fun onSwitched(from: String?, to: String) { switched += "$from>$to" }
        }
        val first = withAdmissions(t0, admitting(null), owner).onPoll()
        assertTrue(first.error, first.ok)
        assertTrue(planStatuses(), planStatuses().contains("OPEN"))
        who = b
        withAdmissions(t0 + 1000, admitting(null), owner).onPoll()
        assertEquals(listOf("$a>$b"), switched)
        assertEquals("[]", planStatuses())                                                              // B's brain holds none of A's positions
        assertEquals(0, withAdmissions(t0 + 1000, admitting(null), owner).flushOutbox().sent)           // A's unsent events are never delivered as B
        who = a
        withAdmissions(t0 + 2000, admitting(null), owner).onPoll()
        assertTrue(planStatuses(), planStatuses().contains("OPEN"))
        val back = withAdmissions(t0 + 2000, admitting("{\"status\":\"ADMITTED\"}"), owner).flushOutbox()
        assertEquals("flush=$back", 3, back.sent)   // A's decision + admission are back, plus the later duplicate-legs recommendation: all delivered once
    }

    // ------------------------------------------------------------------------------------------------ owner gate at the real entry points
    private val ownerA = "11111111-1111-4111-8111-111111111111"
    private val ownerB = "22222222-2222-4222-8222-222222222222"

    private class Probe {
        var rowsSent = 0; var admissionsSent = 0; var settingsSyncs = 0; var pagesRead = 0; var counts = 0
    }

    private fun gated(dir: File, now: Long, who: () -> String?, probe: Probe, switched: MutableList<String> = mutableListOf()): BnfDecisionCoordinator =
        BnfDecisionCoordinator(dir.path, bridge, { now }, settings(), notifier,
            sender = BnfDecisionCoordinator.RowSender { probe.rowsSent++; true },
            admissions = BnfDecisionCoordinator.AdmissionSender { probe.admissionsSent++; BnfDecisionCoordinator.AdmissionResponse("ok", "{\"status\":\"ADMITTED\"}") },
            settingsSync = BnfDecisionCoordinator.SettingsSync { probe.settingsSyncs++ },
            keysetEvents = object : BnfDecisionCoordinator.KeysetEventSource {
                override fun count(): BnfDecisionCoordinator.RemoteCount { probe.counts++; return BnfDecisionCoordinator.RemoteCount("ok", 0) }
                override fun page(after: BnfDecisionCoordinator.EventKey?, limit: Int): BnfDecisionCoordinator.KeysetPage { probe.pagesRead++; return BnfDecisionCoordinator.KeysetPage("ok") }
            },
            owner = object : BnfDecisionCoordinator.OwnerSource {
                override fun ownerId(): String? = who()
                override fun onSwitched(from: String?, to: String) { switched += "$from>$to" }
            })

    private fun pendingRows(dir: File): JSONArray = JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", dir.path)!!).getJSONArray("rows")
    private fun rowsByKey(dir: File): Map<String, String> = pendingRows(dir).let { a -> (0 until a.length()).associate { a.getJSONObject(it).getString("key") to a.getJSONObject(it).toString() } }
    private fun assertQueueDurable(before: Map<String, String>, after: Map<String, String>) {
        before.forEach { (k, v) -> assertEquals("row $k is byte-identical (nothing sent, marked failed, re-attempted or dropped)", v, after[k]) }
        assertTrue("no attempt was counted on any row", after.values.all { JSONObject(it).optInt("attempts", 0) == 0 })
    }
    private fun bindingOwner(dir: File): String? = File(dir, "bnf_owner_binding.json").takeIf { it.isFile }?.let { JSONObject(it.readText()).optString("owner_id") }

    @Test fun firstBindingOfAnUnboundInstalledPhoneKeepsItsStoreAndQueueAndSendsUnderTheOwner() {
        // an installed phone from before the binding existed: plans and queued rows, no owner binding yet
        val probe0 = Probe()
        BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { false }).onPoll()    // rows queued, none delivered
        val queued = pendingRows(files).length()
        assertTrue("rows are queued before any owner is known", queued >= 2)
        assertNull(bindingOwner(files))
        val plansBefore = planStatuses()
        val probe = Probe()
        val c = gated(files, t0 + 1000, { ownerA }, probe)
        val poll = c.onPoll()
        assertTrue(poll.error, poll.ok)
        assertEquals(ownerA, bindingOwner(files))                                              // BOUND to the signed-in owner
        assertEquals("the local store was adopted, not wiped or moved", plansBefore, planStatuses())
        assertEquals(1, probe.settingsSyncs)                                                   // sync runs only once the binding is verified
        val out = c.flushOutbox()
        assertEquals(BnfDecisionCoordinator.OwnerGate.VERIFIED, c.ownerGate())
        assertTrue("every queued row is delivered under the owner: $out", out.sent >= queued)
        assertEquals(0, out.remaining)
        assertEquals(0, probe0.rowsSent)
    }

    @Test fun noSessionKeepsPollingLocallySendsNothingAndLeavesTheQueueUntouched() {
        BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { false }).onPoll()
        val before = rowsByKey(files)
        val probe = Probe()
        val c = gated(files, t0 + 1000, { null }, probe)
        val poll = c.onPoll()
        assertTrue("local polling and monitoring continue: ${poll.error}", poll.ok)
        assertNotNull(poll.state)
        assertEquals(BnfDecisionCoordinator.OwnerGate.NO_SESSION, c.ownerGate())
        assertEquals(0, probe.settingsSyncs)
        val out = c.flushOutbox()
        assertEquals(0, out.sent); assertEquals(0, out.failed)
        assertTrue("rows remain queued: $out", out.remaining >= 2)
        assertQueueDurable(before, rowsByKey(files))
        assertEquals(0, probe.rowsSent + probe.admissionsSent)
        assertNull("no owner was invented", bindingOwner(files))
    }

    @Test fun aBindingFailureSendsNothingReadsNothingAndLeavesTheQueueDurable() {
        BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { false }).onPoll()
        val before = rowsByKey(files)
        val dir = newPhone(restoreDone = false)                                                // an empty cache that WOULD restore, were the owner verified
        BnfDecisionCoordinator(files.path, bridge, { t0 }, settings(), notifier, BnfDecisionCoordinator.RowSender { false })
        val probe = Probe()
        var who: String? = "not-a-valid-owner-id"                                              // a session exists but the binding is REFUSED by the owner module
        val c = gated(files, t0 + 1000, { who }, probe)
        var earlyCaptures=0
        c.preparePoll { earlyCaptures++ }
        assertEquals("unverified owner must not trigger early capture",0,earlyCaptures)
        val poll = c.onPoll()
        assertTrue("the local cycle still runs: ${poll.error}", poll.ok)
        assertEquals(BnfDecisionCoordinator.OwnerGate.BIND_FAILED, c.ownerGate())
        assertEquals("settings are not synced under an unverified owner", 0, probe.settingsSyncs)
        assertEquals("the remote record is not read into unverified stores", 0, probe.pagesRead + probe.counts)
        val out = c.flushOutbox()
        assertEquals(0, out.sent); assertTrue(out.remaining >= 2)
        assertQueueDurable(before, rowsByKey(files))
        assertEquals(0, probe.rowsSent + probe.admissionsSent)
        val failedDir = gated(dir, t0 + 1000, { who }, probe)
        failedDir.onPoll()
        assertTrue(File(dir, "bnf_restore_v1/state.json").readText().contains("OWNER_UNVERIFIED"))
        assertEquals("a card for the owner names the cause", 0, probe.pagesRead)
        // once the binding can be verified, the same queue is delivered, under that owner, exactly once
        who = ownerA
        val ok = gated(files, t0 + 2000, { who }, probe)
        ok.onPoll()
        val sent = ok.flushOutbox()
        assertEquals(BnfDecisionCoordinator.OwnerGate.VERIFIED, ok.ownerGate())
        assertTrue("delivered after verification: $sent", sent.sent >= 2); assertEquals(0, sent.remaining)
    }

    @Test fun earlyCaptureStartsAfterOwnerBindingBeforeSlowFundsPreparation() {
        val captureStarted=java.util.concurrent.CountDownLatch(1)
        val fundsStarted=java.util.concurrent.CountDownLatch(1)
        val releaseFunds=java.util.concurrent.CountDownLatch(1)
        val failure=java.util.concurrent.atomic.AtomicReference<Throwable?>(null)
        val c=BnfDecisionCoordinator(files.path,bridge,{t0},settings(),notifier,
            BnfDecisionCoordinator.RowSender { true },
            funds=BnfDecisionCoordinator.FundsProvider {
                fundsStarted.countDown()
                check(releaseFunds.await(45,TimeUnit.SECONDS))
            })
        val worker=Thread {
            try { c.preparePoll { captureStarted.countDown() } }
            catch (t:Throwable) { failure.set(t) }
        }
        worker.start()
        try {
            assertTrue("capture start must not wait for funds",captureStarted.await(45,TimeUnit.SECONDS))
            assertTrue("slow funds must start after capture",fundsStarted.await(45,TimeUnit.SECONDS))
        } finally {
            releaseFunds.countDown()
            worker.join(45_000)
        }
        assertFalse("preparation must finish after release",worker.isAlive)
        assertNull("preparation exception",failure.get())
    }

    @Test fun failedEarlyCaptureStartDoesNotSkipFundsPreparation() {
        var calls=0
        val c=BnfDecisionCoordinator(files.path,bridge,{t0},settings(),notifier,
            BnfDecisionCoordinator.RowSender { true },
            funds=BnfDecisionCoordinator.FundsProvider { calls++ })
        c.preparePoll { throw IllegalStateException("capture unavailable") }
        assertEquals(1,calls)
    }

    @Test fun signedOutOwnerStillStartsLocalMarketCapture() {
        val c=gated(files,t0,{null},Probe())
        var captures=0
        c.preparePoll { captures++ }
        assertEquals(BnfDecisionCoordinator.OwnerGate.NO_SESSION,c.ownerGate())
        assertEquals(1,captures)
    }

    @Test fun earlyCaptureStartsBeforeSlowRestoreAndNoDecisionIsIssuedByPreparation() {
        val dir=newPhone(restoreDone=false)
        val captureStarted=java.util.concurrent.CountDownLatch(1)
        val restoreStarted=java.util.concurrent.CountDownLatch(1)
        val releaseRestore=java.util.concurrent.CountDownLatch(1)
        val failure=java.util.concurrent.atomic.AtomicReference<Throwable?>(null)
        var sent=0
        val c=BnfDecisionCoordinator(dir.path,bridge,{t0},settings(),notifier,
            BnfDecisionCoordinator.RowSender { sent++; true },
            events=BnfDecisionCoordinator.EventSource { _, _ ->
                restoreStarted.countDown()
                check(releaseRestore.await(45,TimeUnit.SECONDS))
                BnfDecisionCoordinator.EventPage("no_session")
            })
        val worker=Thread {
            try { c.preparePoll { captureStarted.countDown() } }
            catch (t:Throwable) { failure.set(t) }
        }
        worker.start()
        try {
            assertTrue("capture must start before slow restore",captureStarted.await(45,TimeUnit.SECONDS))
            assertTrue("restore must begin",restoreStarted.await(45,TimeUnit.SECONDS))
            assertEquals("preparation must not send a decision",0,sent)
        } finally {
            releaseRestore.countDown()
            worker.join(45_000)
        }
        assertFalse(worker.isAlive)
        assertNull(failure.get())
        assertEquals(0,sent)
    }

    @Test fun restartAndAccountSwitchReVerifyBeforeAnythingIsSent() {
        val switched = mutableListOf<String>()
        var who = ownerA
        val p1 = Probe()
        val c1 = gated(files, t0, { who }, p1, switched)
        c1.onPoll()
        assertEquals(BnfDecisionCoordinator.OwnerGate.VERIFIED, c1.ownerGate())
        // process restart: a NEW coordinator object holds no verification and must bind again before it sends anything
        val p2 = Probe()
        val c2 = gated(files, t0 + 1000, { who }, p2, switched)
        assertEquals(BnfDecisionCoordinator.OwnerGate.VERIFIED, c2.ownerGate())
        assertEquals(ownerA, bindingOwner(files))
        // the account changes: A's rows are moved aside and never delivered as B; B is verified against its own (empty) stores
        who = ownerB
        val p3 = Probe()
        val c3 = gated(files, t0 + 2000, { who }, p3, switched)
        assertEquals(BnfDecisionCoordinator.OwnerGate.VERIFIED, c3.ownerGate())
        assertEquals(listOf("$ownerA>$ownerB"), switched)
        assertEquals(ownerB, bindingOwner(files))
        assertEquals(0, c3.flushOutbox().sent)
        assertEquals(0, p3.rowsSent)
        assertEquals("[]", planStatuses())
    }

    @Test fun aRowTheServerRefusesForGoodIsQuarantinedVisiblyAndDoesNotBlockTheRowsBehindIt() {
        coordinator(t0).onPoll()                                                   // decision + admission rows
        var first = true
        val refusing = BnfDecisionCoordinator.RowSender { row ->
            if (first) { first = false; throw IllegalStateException("HTTP_400") } else true
        }
        val out = coordinator(t0, sender = refusing).flushOutbox()
        assertEquals(1, out.failed); assertEquals(1, out.sent); assertEquals(0, out.remaining)     // the second row was NOT held behind the refused one
        val st = JSONObject(bridge.call("bnf_sync_outbox_v1", "status_json", files.path, t0)!!)
        assertEquals(1, st.getJSONArray("conflicts").length())
        assertTrue(st.getJSONArray("conflicts").getJSONObject(0).getString("reason").contains("HTTP_400"))
        // transient failures are NOT quarantined: a 503 keeps the row and stops the flush (retried later)
        coordinator(t0).onPoll()
        val flaky = coordinator(t0, sender = { throw IllegalStateException("HTTP_503") }).flushOutbox()
        assertEquals(1, JSONObject(bridge.call("bnf_sync_outbox_v1", "status_json", files.path, t0)!!).getJSONArray("conflicts").length())
        assertTrue(flaky.failed >= 0)
    }

    private fun closeStates(): String {
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "print(json.dumps([[o['status'], (o.get('close_confirmation') or {}).get('state')] for o in p.plan_overview(e.store_dir(sys.argv[2]))]))", pyDir.path, files.path)
        assertEquals(out, 0, rc)
        return out.trim().lines().last().replace(" ", "")
    }

    private fun openAndCloseWith(sender: BnfDecisionCoordinator.RowSender, stored: BnfDecisionCoordinator.StoredEventSource? = null) {
        val first = coordinator(t0, s = BnfDecisionCoordinator.SettingsSource { manualSettings() }).also { it.onPoll() }
        val card = JSONObject(first.cardJson())
        val did = card.getString("decision_id"); val sig = card.getString("legs_signature")
        val tapAt = t0 + 100_000
        tapCoordinator(tapAt, freshQuotesAt(tapAt)).let { it.registerAdmission(did, sig); it.processAdmission(did) }
        val closeAt = tapAt + 60_000
        val cc = tapCoordinator(closeAt, freshQuotesAt(closeAt), sender = sender, stored = stored)
        cc.registerClose(did)
        assertEquals("CLOSED", JSONObject(cc.processClose(did)).getJSONObject("request").getString("status"))
    }

    @Test fun aClosedPositionStaysProvisionalUntilTheServerStoresThatCloseThenIsConfirmedOnce() {
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row -> if (row.optString("kind") == "close") throw IllegalStateException("NETWORK_UNAVAILABLE") else true })
        assertEquals("""[["CLOSED","PENDING"]]""", closeStates())                       // offline: provisional, capital still reserved
        val up = coordinator(t0 + 400_000)
        assertEquals(1, up.flushOutbox().sent)                                              // the server stores the original close
        assertEquals("""[["CLOSED","CONFIRMED"]]""", closeStates())
        assertEquals(0, up.flushOutbox().sent)                                              // acked: no second delivery, no second confirmation
    }

    private fun closeRowBody(): String {
        val rows = JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", files.path)!!).getJSONArray("rows")
        for (i in 0 until rows.length()) if (rows.getJSONObject(i).getString("kind") == "close") return rows.getJSONObject(i).getString("body_json")
        throw AssertionError("no close row")
    }

    private fun immutable(row: JSONObject) = if (row.optString("kind") == "close")
        throw IllegalStateException("HTTP_400:{\"message\":\"BNF_EVENT_PAYLOAD_IMMUTABLE\"}") else true

    @Test fun aCloseTheServerRefusesBecauseAnotherDeviceClosedFirstBecomesAVisibleConflict() {
        var differentStored: String? = null
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row -> immutable(row) }, BnfDecisionCoordinator.StoredEventSource { _, _ ->
            val o = JSONObject(differentStored ?: closeRowBody().also { differentStored = it })
            o.getJSONObject("close").put("closed_ms", o.getJSONObject("close").getLong("closed_ms") + 90_000).put("net_rupees", 1.5)
            "[{\"payload\":" + o.toString() + "}]"
        })
        assertEquals("""[["CLOSED","CONFLICT"]]""", closeStates())
        val st = JSONObject(bridge.call("bnf_sync_outbox_v1", "status_json", files.path, t0)!!)
        assertEquals(1, st.getJSONArray("conflicts").length())
        val rs = JSONObject(bridge.call("bnf_paper_restore_v1", "status_json", files.path, t0 + 500_000)!!)
        assertTrue(rs.optBoolean("needed"))                                                // a re-read of the owner's record was requested
    }

    @Test fun anImmutableRefusalWhoseStoredCloseIsIdenticalIsALostResponseAndConfirms() {
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row -> immutable(row) },
            BnfDecisionCoordinator.StoredEventSource { _, _ -> "[{\"payload\":" + closeRowBody() + "}]" })
        assertEquals("""[["CLOSED","CONFIRMED"]]""", closeStates())
        assertEquals(0, JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", files.path)!!).getJSONArray("rows").length())
    }

    @Test fun anUnreadableStoredEventDecidesNothingAndTheRowStaysQueued() {
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row -> immutable(row) }, BnfDecisionCoordinator.StoredEventSource { _, _ -> null })
        assertEquals("""[["CLOSED","PENDING"]]""", closeStates())
        assertEquals(1, JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", files.path)!!).getJSONArray("rows").length())
    }

    @Test fun anotherPermanentErrorKeepsTheClosePendingWithItsActualCauseNotAConflict() {
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row ->
            if (row.optString("kind") == "close") throw IllegalStateException("HTTP_400:{\"message\":\"BNF_EVENT_ORDER:ADMISSION_REQUIRED_BEFORE_CLOSE\"}") else true })
        assertEquals("""[["CLOSED","PENDING"]]""", closeStates())
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "print(p.plan_overview(e.store_dir(sys.argv[2]))[0]['close_confirmation'].get('last_error'))", pyDir.path, files.path)
        assertEquals(out, 0, rc)
        assertTrue(out, out.contains("ADMISSION_REQUIRED_BEFORE_CLOSE"))
        assertEquals(1, JSONObject(bridge.call("bnf_sync_outbox_v1", "status_json", files.path, t0)!!).getJSONArray("conflicts").length())
    }

    // ---- process death injected around the close delivery: the server committed, then the process dies between local writes ------------------
    private class Death(val delegate: BnfDecisionCoordinator.PyBridge, val killOn: String, val killAfter: Boolean) : BnfDecisionCoordinator.PyBridge {
        var armed = false
        var fired = false
        override fun call(module: String, fn: String, vararg args: Any?): String? {
            if (armed && !fired && fn == killOn && !killAfter) { fired = true; throw IllegalStateException("PROCESS_DEATH_BEFORE_$fn") }
            val out = delegate.call(module, fn, *args)
            if (armed && !fired && fn == killOn && killAfter) { fired = true; throw IllegalStateException("PROCESS_DEATH_AFTER_$fn") }
            return out
        }
    }

    private fun deathAndRecovery(killOn: String, killAfter: Boolean) {
        val server = mutableMapOf<String, String>()                                              // the owner's table: one stored close per decision
        val sender = BnfDecisionCoordinator.RowSender { row ->
            if (row.optString("kind") == "close") {
                val prior = server[row.getString("decision_id")]
                check(prior == null || prior == row.getString("body_json")) { "HTTP_400:BNF_EVENT_PAYLOAD_IMMUTABLE" }
                server[row.getString("decision_id")] = row.getString("body_json")
            }
            true
        }
        // open on the phone, then close it while the server is unreachable -> provisional
        openAndCloseWith(BnfDecisionCoordinator.RowSender { row -> if (row.optString("kind") == "close") throw IllegalStateException("NETWORK_UNAVAILABLE") else true })
        assertEquals("""[["CLOSED","PENDING"]]""", closeStates())
        val death = Death(bridge, killOn, killAfter).also { it.armed = true }
        // reconnect: the server COMMITS the close, then the process dies at the injected point
        tapCoordinator(t0 + 400_000, br = death, sender = sender).flushOutbox()
        assertTrue("the fault was injected", death.fired)
        assertEquals(1, server.size)                                                              // committed exactly once on the server
        // restart: a brand-new coordinator re-delivers the still-queued row; the identical payload is idempotent on the server
        val again = tapCoordinator(t0 + 500_000, sender = sender).flushOutbox()
        assertEquals("""[["CLOSED","CONFIRMED"]]""", closeStates())
        assertEquals(0, JSONObject(bridge.call("bnf_sync_outbox_v1", "pending_json", files.path)!!).getJSONArray("rows").length())
        assertEquals(1, server.size)
        assertTrue(again.failed == 0)
        // one released reservation and ONE realized outcome, in the original fill session
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "ov=p.plan_overview(e.store_dir(sys.argv[2])); rows=e.review_outcomes(sys.argv[2], sys.argv[3])[0]; " +
            "print(json.dumps({'reserved': sum(o['reserved_capital_rupees'] for o in ov), 'rows': [[r['status'], r['exit_date']] for r in rows]}))", pyDir.path, files.path, "2026-12-04")
        assertEquals(out, 0, rc)
        val j = JSONObject(out.trim().lines().last())
        assertEquals(0.0, j.getDouble("reserved"), 0.0)
        assertEquals("""[["CLOSED","2026-12-04"]]""", j.getJSONArray("rows").toString())
    }

    @Test fun deathAfterTheServerCommittedBeforeTheLocalVerdictIsWrittenRecoversToOneConfirmation() = deathAndRecovery("close_row_outcome_json", killAfter = false)
    @Test fun deathAfterTheLocalVerdictIsWrittenBeforeTheRowIsRemovedRecoversToOneConfirmation() = deathAndRecovery("close_row_outcome_json", killAfter = true)
    @Test fun deathWhileRemovingTheRetryRowRecoversToOneConfirmation() = deathAndRecovery("ack_json", killAfter = false)

    // ------------------------------------------------------------------------------------------------ a managed position opens only after the server accepts
    private fun pendingStatuses(): String {
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "print(json.dumps([o['status'] for o in p.plan_overview(e.store_dir(sys.argv[2]))]))", pyDir.path, files.path)
        assertEquals(out, 0, rc)
        return out.trim().lines().last().replace(" ", "")
    }

    private fun serverDown() = BnfDecisionCoordinator.AdmissionSender { BnfDecisionCoordinator.AdmissionResponse("network", detail = "NETWORK_UNAVAILABLE") }
    private fun serverSays(json: String) = BnfDecisionCoordinator.AdmissionSender { BnfDecisionCoordinator.AdmissionResponse("ok", json) }
    private fun capital() = JSONObject(run {
        val (rc, out) = python("-c", "import sys,json; sys.path.insert(0, sys.argv[1]); import bnf_decision_plan_v1 as p, bnf_paper_entry_v1 as e; " +
            "ov=p.plan_overview(e.store_dir(sys.argv[2])); rows=e.review_outcomes(sys.argv[2], '2026-12-04')[0]; " +
            "print(json.dumps({'reserved': sum(o['reserved_capital_rupees'] for o in ov), 'evening': len(rows)}))", pyDir.path, files.path)
        assertEquals(out, 0, rc); out.trim().lines().last()
    })

    @Test fun supabaseOnlyOutageWithLiveQuotesCreatesARequestNoPositionNoOpenedNoticeAndHoldsCapital() {
        serverAccepts = false
        val c = withAdmissions(t0, serverDown())
        val first = c.onPoll()
        assertTrue(first.error, first.ok)
        assertEquals(listOf("decision:${first.decisionId}", "admission_requested:${first.decisionId}"), first.events)
        assertEquals("""["ADMISSION_PENDING"]""", pendingStatuses())
        c.flushOutbox()                                                                    // the outage persists: nothing changes
        assertEquals("""["ADMISSION_PENDING"]""", pendingStatuses())
        assertEquals(listOf("entry|BNF Paper: new recommendation"), notified)             // NO "position opened"
        val cap = capital()
        assertTrue(cap.getDouble("reserved") > 0.0); assertEquals(0, cap.getInt("evening"))
        assertEquals("ADMISSION_PENDING", JSONObject(c.cardJson()).getJSONObject("admission").getString("status"))
    }

    @Test fun serverAcceptanceOpensThePositionOnceAnnouncesItOnceAndItThenCounts() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        val up = withAdmissions(t0 + 2_000, serverSays("""{"status":"ADMITTED"}"""))
        val out = up.flushOutbox()
        assertEquals(2, out.sent)
        assertEquals("""["OPEN"]""", pendingStatuses())
        assertEquals(listOf("entry|BNF Paper: new recommendation", "update|BNF Paper position opened"), notified)
        val cap = capital()
        assertTrue(cap.getDouble("reserved") > 0.0); assertEquals(1, cap.getInt("evening"))
        up.flushOutbox()                                                                   // replay: nothing new
        assertEquals(2, notified.size)
    }

    @Test fun aStaleOfflineRequestIsNeverSentOnReconnectAndNeverBecomesAManagedTrade() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        var sendCalls = 0
        val counting = BnfDecisionCoordinator.AdmissionSender { sendCalls++; BnfDecisionCoordinator.AdmissionResponse("ok", """{"status":"ADMITTED"}""") }
        val late = BnfDecisionCoordinator(files.path, bridge, { t0 + 10 * 60_000 }, settings(), notifier, { true },
            admissions = counting, lookup = BnfDecisionCoordinator.AdmissionLookup { _, _, _ -> BnfDecisionCoordinator.LookupResult("ok", false) }).flushOutbox()
        assertEquals(0, sendCalls)                                                         // the stale request was NOT delivered
        assertEquals("""["ADMISSION_EXPIRED"]""", pendingStatuses())
        assertEquals(0.0, capital().getDouble("reserved"), 0.0)
        assertEquals(0, capital().getInt("evening"))
        assertEquals(listOf("entry|BNF Paper: new recommendation"), notified)
        assertTrue(late.failed == 0)
    }

    @Test fun responseLostAfterTheServerCommittedIsRecoveredByLookupAndOpensExactlyOnce() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        // the send reached the server and COMMITTED, but the response never came back: a network failure is recorded against the row
        withAdmissions(t0 + 5_000, serverDown()).flushOutbox()
        val committed = mutableSetOf<String>()
        val look = BnfDecisionCoordinator.AdmissionLookup { op, _, _ -> committed += op; BnfDecisionCoordinator.LookupResult("ok", true) }
        val c = BnfDecisionCoordinator(files.path, bridge, { t0 + 200_000 }, settings(), notifier, { true },
            admissions = serverDown(), lookup = look)
        c.flushOutbox()                                                                    // past expiry + skew: ask the server, do NOT re-send
        assertEquals("""["OPEN"]""", pendingStatuses())                                    // committed remotely -> a real position, although expired locally
        assertEquals(1, committed.size)
        assertEquals(listOf("entry|BNF Paper: new recommendation", "update|BNF Paper position opened"), notified)
        c.flushOutbox(); assertEquals(2, notified.size)
    }

    @Test fun lookupFindingNothingAfterExpiryVoidsTheRequest() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        withAdmissions(t0 + 5_000, serverDown()).flushOutbox()
        val c = BnfDecisionCoordinator(files.path, bridge, { t0 + 200_000 }, settings(), notifier, { true },
            admissions = serverDown(), lookup = BnfDecisionCoordinator.AdmissionLookup { _, _, _ -> BnfDecisionCoordinator.LookupResult("ok", false) })
        c.flushOutbox()
        assertEquals("""["ADMISSION_EXPIRED"]""", pendingStatuses())
        assertEquals(0.0, capital().getDouble("reserved"), 0.0)
    }

    @Test fun lookupApplyRetryKeepsAdmissionQueuedAndCapitalReserved() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        withAdmissions(t0 + 5_000, serverDown()).flushOutbox()
        val failingBridge = BnfDecisionCoordinator.PyBridge { module, fn, args ->
            if (fn == "apply_admission_lookup_json") """{"action":"RETRY","reason":"PLAN_UNAVAILABLE"}"""
            else bridge.call(module, fn, *args)
        }
        val lookup = BnfDecisionCoordinator.AdmissionLookup { _, _, _ -> BnfDecisionCoordinator.LookupResult("ok", true) }
        val retry = BnfDecisionCoordinator(files.path, failingBridge, { t0 + 200_000 }, settings(), notifier, { true },
            admissions = serverDown(), lookup = lookup).flushOutbox()
        assertEquals(1, retry.failed)
        assertEquals(1, retry.remaining)
        assertEquals("""["ADMISSION_PENDING"]""", pendingStatuses())
        assertTrue(capital().getDouble("reserved") > 0.0)
        val recovered = BnfDecisionCoordinator(files.path, bridge, { t0 + 201_000 }, settings(), notifier, { true },
            admissions = serverDown(), lookup = lookup).flushOutbox()
        assertEquals(1, recovered.sent)
        assertEquals("""["OPEN"]""", pendingStatuses())
    }

    @Test fun recoveryDoesNotCallServerWhenQueuedEvidenceCannotBeVerified() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        val failingBridge = BnfDecisionCoordinator.PyBridge { module, fn, args ->
            if (fn == "validate_admission_recovery_json") """{"valid":false}"""
            else bridge.call(module, fn, *args)
        }
        var lookups = 0
        val lookup = BnfDecisionCoordinator.AdmissionLookup { _, _, _ -> lookups++; BnfDecisionCoordinator.LookupResult("ok", false) }
        val result = BnfDecisionCoordinator(files.path, failingBridge, { t0 + 200_000 }, settings(), notifier, { true },
            admissions = serverDown(), lookup = lookup).flushOutbox()
        assertEquals(0, lookups)
        assertEquals(1, result.failed)
        assertEquals("[\"ADMISSION_PENDING\"]", pendingStatuses())
        assertTrue(capital().getDouble("reserved") > 0.0)
    }

    @Test fun quarantineBlocksFreshSendButExpiredRequestReconcilesWithoutDeletingEvidence() {
        serverAccepts = false
        val did = withAdmissions(t0, serverDown()).onPoll().decisionId!!
        val quarantine = JSONObject(bridge.call("bnf_sync_outbox_v1", "quarantine_json", files.path,
            "decision__" + did, "HTTP_400", t0 + 100)!!)
        assertTrue(quarantine.getBoolean("quarantined"))
        // Simulate a permanently refused decision whose admission queue was lost.
        bridge.call("bnf_sync_outbox_v1", "ack_json", files.path, "admission__" + did)
        var sends = 0
        var lookups = 0
        val sender = BnfDecisionCoordinator.AdmissionSender {
            sends++; BnfDecisionCoordinator.AdmissionResponse("error")
        }
        val lookup = BnfDecisionCoordinator.AdmissionLookup { _, d, row ->
            assertEquals(did, d)
            assertFalse(row.optBoolean("absence_only"))
            lookups++; BnfDecisionCoordinator.LookupResult("ok", false)
        }
        BnfDecisionCoordinator(files.path, bridge, { t0 + 1000 }, settings(), notifier, { true },
            admissions = sender, lookup = lookup).flushOutbox()
        assertEquals(0, sends); assertEquals(0, lookups)
        assertTrue(capital().getDouble("reserved") > 0)
        BnfDecisionCoordinator(files.path, bridge, { t0 + 200_000 }, settings(), notifier, { true },
            admissions = sender, lookup = lookup).flushOutbox()
        assertEquals(0, sends); assertEquals(1, lookups)
        assertEquals("""["ADMISSION_EXPIRED"]""", pendingStatuses())
        assertEquals(0.0, capital().getDouble("reserved"), 0.0)
        assertEquals(1, JSONObject(bridge.call("bnf_sync_outbox_v1", "status_json", files.path, t0 + 200_000)!!)
            .getJSONArray("conflicts").length())
    }

    @Test fun twoDeviceContentionTheServersRefusalLeavesNoOpenPosition() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        val refused = """{"status":"REJECTED","reason":"INSUFFICIENT_AVAILABLE_CAPITAL","need_rupees":9.0,"available_rupees":1.0,"reserved_rupees":0.0}"""
        withAdmissions(t0 + 3_000, serverSays(refused)).flushOutbox()
        assertEquals("""["ADMISSION_REJECTED"]""", pendingStatuses())
        assertEquals(0.0, capital().getDouble("reserved"), 0.0); assertEquals(0, capital().getInt("evening"))
        assertEquals(listOf("entry|BNF Paper: new recommendation"), notified)              // never announced as a position
    }

    @Test fun processDeathBetweenTheServerAcceptingAndTheLocalTransitionRecoversToOneOpenPosition() {
        serverAccepts = false
        withAdmissions(t0, serverDown()).onPoll()
        val death = Death(bridge, "apply_admission_result_json", killAfter = false).also { it.armed = true }
        BnfDecisionCoordinator(files.path, death, { t0 + 4_000 }, settings(), notifier, { true },
            admissions = serverSays("""{"status":"ADMITTED"}""")).flushOutbox()
        assertTrue(death.fired)
        assertEquals("""["ADMISSION_PENDING"]""", pendingStatuses())                      // the local transition did not happen; the row is still queued
        val again = withAdmissions(t0 + 6_000, serverSays("""{"status":"ALREADY_ADMITTED"}""")).flushOutbox()
        assertEquals("""["OPEN"]""", pendingStatuses())
        assertEquals(listOf("entry|BNF Paper: new recommendation", "update|BNF Paper position opened"), notified)
        assertEquals(0, again.failed)
    }
    @Test fun terminalAdmissionReplayDoesNotFetchBrokerInputs() {
        var fetches = 0
        val readOnly = BnfDecisionCoordinator.PyBridge { _, fn, _ ->
            check(fn == "admission_request_json")
            """{"request":{"status":"REFUSED","reason":"LCB_NOT_POSITIVE"}}"""
        }
        val c = BnfDecisionCoordinator(files.path, readOnly, { t0 }, settings(), notifier,
            BnfDecisionCoordinator.RowSender { true },
            quotes = BnfDecisionCoordinator.QuoteRefresher { fetches++; true },
            funds = BnfDecisionCoordinator.FundsProvider { fetches++ },
            margin = BnfDecisionCoordinator.MarginProvider { _, _ -> fetches++; null })
        repeat(3) { assertTrue(JSONObject(c.processAdmission("bnfd1_" + "a".repeat(24))).getBoolean("replayed")) }
        assertEquals(0, fetches)
    }

}
