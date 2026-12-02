package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

/**
 * b549 regression for Codex's "b548 phone acceptance failed" (white content area under a live native header).
 * Behavioural: a fake looper and a fake page drive the REAL UiHealthMonitor / RecoveryGovernor / UiHealthPolicy.
 * What these prove: the verdict logic separates the failure classes, a delayed identity callback is not mistaken for
 * a healthy screen, recovery is bounded and cannot loop, and no late callback can act on a dead or replaced view.
 * What they cannot prove: that a real WebView paints. That needs the device (see the acceptance notes).
 */
class UiHealthTest {
    // ---------- fixtures ----------
    private fun dom(vis: String = "visible", rs: String = "complete", bc: Int = 6, tl: Int = 900, tabBar: Int = 48, active: Int = 600,
                    fp: Int = 120, fcp: Int = 140, raf: Int = 1, rafReq: Int = 1) =
        DomProbe(rs, vis, bc, tl, 360, 700, active, tabBar, fp, fcp, 2, 80, 0, 0, emptyList(), true, raf, rafReq, 5000, 3, null)
    private val rich = PixelStats(3840, 0.40, 40, 0.55)
    private val flat = PixelStats(3840, 0.0, 1, 1.0)
    private fun v(d: DomProbe?, timedOut: Boolean = false, px: PixelStats? = rich, since: Long = 10_000, finished: Boolean = true) =
        UiHealthPolicy.classify(d, timedOut, px, since, finished)

    // ---------- policy: each failure class is told apart ----------
    @Test fun aRenderedScreenIsHealthy() = assertEquals(UiVerdict.HEALTHY, v(dom()))

    @Test fun anEmptyShellIsDomEmptyNotHealthy() {
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(bc = 0)))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(tabBar = 0)))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(tl = 3)))
    }

    @Test fun domWithoutAnyPaintIsNotPainted() = assertEquals(UiVerdict.NOT_PAINTED, v(dom(fp = -1, fcp = -1)))

    @Test fun anAnimationFrameThatNeverRunsIsNoFrames() {
        // probe N asked for one frame; probe N+1 reports rafFired=0 although the page is visible
        assertEquals(UiVerdict.NO_FRAMES, v(dom(raf = 0, rafReq = 1)))
        assertEquals(UiVerdict.HEALTHY, v(dom(raf = 0, rafReq = 0)))   // very first probe: nothing requested yet
    }

    @Test fun reportedPaintWithFlatPixelsIsPaintedBlank_whateverTheColour() {
        assertEquals(UiVerdict.PAINTED_BLANK, v(dom(), px = flat))
        assertEquals(UiVerdict.PAINTED_BLANK, v(dom(), px = PixelStats(3840, 1.0, 1, 0.999)))   // flat dark theme
        assertEquals(UiVerdict.HEALTHY, v(dom(), px = null))   // pixels unavailable: never invent a failure
        assertEquals(UiVerdict.HEALTHY, v(dom(), px = PixelStats(50, 0.0, 1, 1.0)))   // too few samples to judge
    }

    @Test fun anUnansweredProbeIsUnresponsiveButNotWhileTheFirstLoadIsStillInGrace() {
        assertEquals(UiVerdict.JS_UNRESPONSIVE, v(null, timedOut = true, finished = true))
        assertEquals(UiVerdict.JS_UNRESPONSIVE, v(null, timedOut = true, finished = false, since = 60_000))
        assertEquals(UiVerdict.LOADING, v(null, timedOut = true, finished = false, since = 10_000))
    }

    @Test fun aHiddenPageOrAFailedProbeIsNeverJudged() {
        assertEquals(UiVerdict.HIDDEN, v(dom(vis = "hidden", bc = 0)))
        assertEquals(UiVerdict.UNKNOWN, v(null))
        assertEquals(UiVerdict.UNKNOWN, v(DomProbe.parse("\"{\\\"ex\\\":\\\"boom\\\"}\"")))
    }

    @Test fun aPageStillLoadingIsLoadingUntilTheGraceEnds_thenItIsJudged() {
        assertEquals(UiVerdict.LOADING, v(dom(rs = "loading", bc = 0, tl = 0), finished = false, since = 8_000))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(rs = "loading", bc = 0, tl = 0), finished = false, since = 50_000))
    }

    /** The b548 situation: the identity callback arrived (finished=true) but the screen is blank. */
    @Test fun aDelayedIdentityCallbackIsNotProofOfAHealthyScreen() {
        assertEquals(UiVerdict.PAINTED_BLANK, v(dom(), px = flat, finished = true))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(bc = 0), px = flat, finished = true))
    }

    // ---------- parsing ----------
    @Test fun probeJsonIsParsedFromTheDoubleEncodedBridgeResult() {
        val raw = "\"{\\\"rs\\\":\\\"complete\\\",\\\"vis\\\":\\\"visible\\\",\\\"bc\\\":7,\\\"tl\\\":812,\\\"iw\\\":360,\\\"ih\\\":700,\\\"ah\\\":512,\\\"th\\\":44," +
            "\\\"fp\\\":210,\\\"fcp\\\":230,\\\"lt\\\":3,\\\"ltMax\\\":180,\\\"err\\\":1,\\\"rej\\\":0,\\\"rf\\\":[\\\"https://cdn.example/x.js\\\"],\\\"hs\\\":1,\\\"raf\\\":2,\\\"rafReq\\\":2,\\\"pt\\\":9001,\\\"js\\\":4}\""
        val d = DomProbe.parse(raw)!!
        assertEquals("complete", d.readyState); assertEquals(812, d.textLen); assertEquals(44, d.tabBarH)
        assertEquals(230, d.fcp); assertEquals(180, d.longTaskMaxMs); assertEquals(listOf("https://cdn.example/x.js"), d.failedResources)
        assertEquals(UiVerdict.HEALTHY, v(d))
        assertNull(DomProbe.parse(null)); assertNull(DomProbe.parse("null")); assertNull(DomProbe.parse("not json"))
    }

    @Test fun pixelStatsSeeFlatAndRichImages() {
        val white = IntArray(4000) { 0xFFFFFFFF.toInt() }
        val s = PixelStats.from(white)
        assertEquals(0.0, s.nonWhiteRatio, 0.0); assertEquals(1, s.distinctBuckets); assertEquals(1.0, s.dominantRatio, 0.0)
        val ui = IntArray(4000) { if (it % 7 == 0) 0xFF7B2FC4.toInt() else if (it % 5 == 0) 0xFF202020.toInt() else 0xFFFFFFFF.toInt() }
        val r = PixelStats.from(ui)
        assertTrue(r.nonWhiteRatio > 0.3); assertTrue(r.distinctBuckets >= 3); assertTrue(r.dominantRatio < 0.9)
        assertEquals(0, PixelStats.from(IntArray(0)).sampled)
    }

    // ---------- governor: bounded, escalating, loop-proof ----------
    @Test fun nothingHappensUntilABadVerdictPersists() {
        val g = RecoveryGovernor()
        assertEquals(RecoveryGovernor.Action.NONE, g.onVerdict(UiVerdict.PAINTED_BLANK, 0))
        assertEquals(RecoveryGovernor.Action.NONE, g.onVerdict(UiVerdict.HEALTHY, 1_000))     // blip: counter reset
        assertEquals(RecoveryGovernor.Action.NONE, g.onVerdict(UiVerdict.PAINTED_BLANK, 2_000))
        assertEquals(RecoveryGovernor.Action.SOFT, g.onVerdict(UiVerdict.PAINTED_BLANK, 3_000))
    }

    @Test fun loadingHiddenAndUnknownNeverCountAsBad() {
        val g = RecoveryGovernor()
        repeat(20) { i ->
            for (x in listOf(UiVerdict.LOADING, UiVerdict.HIDDEN, UiVerdict.UNKNOWN))
                assertEquals(RecoveryGovernor.Action.NONE, g.onVerdict(x, i * 30_000L))
        }
        assertEquals(0, g.totalActions)
    }

    @Test fun theLadderIsSoftThenOneReloadThenItStops() {
        val g = RecoveryGovernor()
        var t = 0L
        fun bad(): RecoveryGovernor.Action { t += 25_000; g.onVerdict(UiVerdict.DOM_EMPTY, t); t += 1_000; return g.onVerdict(UiVerdict.DOM_EMPTY, t) }
        assertEquals(RecoveryGovernor.Action.SOFT, bad())
        assertEquals(RecoveryGovernor.Action.SOFT, bad())     // second soft allowed inside the window
        assertEquals(RecoveryGovernor.Action.RELOAD, bad())
        assertEquals(RecoveryGovernor.Action.EXHAUSTED, bad())
        assertEquals(RecoveryGovernor.Action.NONE, bad())     // exhausted is reported once per window, not repeated
        assertEquals(3, g.totalActions)
    }

    @Test fun actionsAreSpacedAndCappedPerProcess_noEndlessLoop() {
        val g = RecoveryGovernor(windowMs = 60_000, maxSoftPerWindow = 1, maxReloadsPerWindow = 1, minSpacingMs = 5_000, maxActionsPerProcess = 4)
        var acted = 0
        var t = 0L
        // a screen that stays broken for 24 simulated hours, probed every 5 seconds
        repeat(17_280) { t += 5_000; if (g.onVerdict(UiVerdict.PAINTED_BLANK, t).let { it == RecoveryGovernor.Action.SOFT || it == RecoveryGovernor.Action.RELOAD }) acted++ }
        assertEquals("process cap holds", 4, acted)
        assertEquals(4, g.totalActions)
    }

    @Test fun minimumSpacingBetweenActionsIsEnforced() {
        val g = RecoveryGovernor(minSpacingMs = 20_000)
        g.onVerdict(UiVerdict.DOM_EMPTY, 0); assertEquals(RecoveryGovernor.Action.SOFT, g.onVerdict(UiVerdict.DOM_EMPTY, 1_000))
        g.onVerdict(UiVerdict.DOM_EMPTY, 2_000)
        assertEquals("too soon after the last action", RecoveryGovernor.Action.NONE, g.onVerdict(UiVerdict.DOM_EMPTY, 10_000))
    }

    @Test fun aHealthyScreenRestartsTheLadder() {
        val g = RecoveryGovernor(maxSoftPerWindow = 1)
        g.onVerdict(UiVerdict.NO_FRAMES, 0); assertEquals(RecoveryGovernor.Action.SOFT, g.onVerdict(UiVerdict.NO_FRAMES, 1_000))
        g.onVerdict(UiVerdict.HEALTHY, 60_000)
        g.onVerdict(UiVerdict.NO_FRAMES, 90_000)
        assertEquals("soft is available again after a healthy screen", RecoveryGovernor.Action.SOFT, g.onVerdict(UiVerdict.NO_FRAMES, 91_000))
    }

    // ---------- monitor: driven by a fake looper and page ----------
    private class Env {
        var now = 0L
        private val q = ArrayList<Pair<Long, () -> Unit>>()
        var visible = true; var finished = true
        var domAnswer: () -> String? = { null }
        var pixels: () -> PixelStats? = { null }
        val logs = ArrayList<String>(); val actions = ArrayList<String>()
        var evalCalls = 0
        var deferEvaluate = false; val pendingEval = ArrayList<(String?) -> Unit>()
        val host = object : UiHealthMonitor.Host {
            override fun now() = now
            override fun postDelayed(delayMs: Long, block: () -> Unit) { q.add((now + delayMs) to block) }
            override fun evaluate(script: String, onResult: (String?) -> Unit) { evalCalls++; if (deferEvaluate) pendingEval.add(onResult) else onResult(domAnswer()) }
            override fun capturePixels(onResult: (PixelStats?) -> Unit) = onResult(pixels())
            override fun visibleAndFocused() = visible
            override fun pageFinished() = finished
            override fun viewState() = "view=360x700"
            override fun flushPageState(then: () -> Unit) { actions += "flush"; then() }
            override fun softRecover() { actions += "soft" }
            override fun reload() { actions += "reload" }
            override fun log(message: String) { logs += message }
        }
        fun advance(ms: Long) {
            val until = now + ms
            while (true) {
                val next = q.filter { it.first <= until }.minByOrNull { it.first } ?: break
                q.remove(next); now = maxOf(now, next.first); next.second()
            }
            now = until
        }
        fun healthyDom() = "\"{\\\"rs\\\":\\\"complete\\\",\\\"vis\\\":\\\"visible\\\",\\\"bc\\\":6,\\\"tl\\\":900,\\\"iw\\\":360,\\\"ih\\\":700,\\\"ah\\\":600,\\\"th\\\":48,\\\"fp\\\":100,\\\"fcp\\\":120,\\\"lt\\\":0,\\\"ltMax\\\":0,\\\"err\\\":0,\\\"rej\\\":0,\\\"rf\\\":[],\\\"hs\\\":1,\\\"raf\\\":1,\\\"rafReq\\\":1,\\\"pt\\\":3000,\\\"js\\\":2}\""
        fun emptyDom() = "\"{\\\"rs\\\":\\\"complete\\\",\\\"vis\\\":\\\"visible\\\",\\\"bc\\\":0,\\\"tl\\\":0,\\\"iw\\\":360,\\\"ih\\\":700,\\\"ah\\\":-1,\\\"th\\\":-1,\\\"fp\\\":-1,\\\"fcp\\\":-1,\\\"lt\\\":0,\\\"ltMax\\\":0,\\\"err\\\":0,\\\"rej\\\":0,\\\"rf\\\":[],\\\"hs\\\":1,\\\"raf\\\":0,\\\"rafReq\\\":1,\\\"pt\\\":3000,\\\"js\\\":2}\""
        fun verdicts() = logs.filter { it.startsWith("UI_HEALTH:") }.map { Regex("verdict=(\\w+)").find(it)!!.groupValues[1] }
    }

    @Test fun aHealthyScreenIsConfirmedTwiceThenProbingStops() {
        val e = Env(); e.domAnswer = { e.healthyDom() }; e.pixels = { rich }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(120_000)
        assertEquals(listOf("HEALTHY", "HEALTHY"), e.verdicts())
        assertEquals("no recovery on a healthy screen", emptyList<String>(), e.actions)
        assertEquals(2, e.evalCalls)
    }

    @Test fun aBlankScreenIsSoftRecoveredThenReloadedOnceThenLeftAlone() {
        val e = Env(); e.domAnswer = { e.emptyDom() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host)
        m.onPageFinished(); e.advance(10_000)
        assertEquals("first action is soft", listOf("soft"), e.actions)
        e.advance(300_000)   // the same blank screen keeps being reported; no reload loop may form
        assertTrue("at most soft, soft, flush+reload: ${e.actions}", e.actions.count { it == "reload" } <= 1)
        assertTrue(e.actions.count { it == "soft" } <= 2)
        e.advance(24 * 3_600_000L)
        assertEquals("a permanently blank screen causes a bounded number of actions", true, e.actions.size <= 5)
        assertTrue(e.logs.any { it.startsWith("UI_RECOVERY_EXHAUSTED") })
    }

    @Test fun reloadAsksThePageToPersistItsStateFirst() {
        val e = Env(); e.domAnswer = { e.emptyDom() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host, RecoveryGovernor(maxSoftPerWindow = 0, minSpacingMs = 1_000))
        m.onPageFinished(); e.advance(60_000)
        val i = e.actions.indexOf("reload")
        assertTrue("reload happened: ${e.actions}", i >= 1)
        assertEquals("flush immediately before reload", "flush", e.actions[i - 1])
    }

    @Test fun anUnansweredProbeIsJudgedUnresponsiveAfterItsTimeout() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        m.onPageFinished(); e.advance(30_000)
        assertTrue("timed-out probes log JS_UNRESPONSIVE: ${e.verdicts()}", e.verdicts().contains("JS_UNRESPONSIVE"))
    }

    @Test fun aProbeWhileTheScreenIsNotVisibleIsSkippedAndNeverActs() {
        val e = Env(); e.visible = false; e.domAnswer = { e.emptyDom() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(300_000)
        assertEquals(0, e.evalCalls); assertTrue(e.actions.isEmpty())
    }

    @Test fun pausingCancelsPendingProbesAndALateAnswerIsIgnored() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)           // first probe has been sent and not answered
        assertEquals(1, e.evalCalls)
        m.onPaused()
        e.pendingEval.forEach { it(e.emptyDom()) }  // the answer arrives after the pause
        e.advance(300_000)
        assertEquals("no further probes after pause", 1, e.evalCalls)
        assertTrue(e.verdicts().isEmpty()); assertTrue(e.actions.isEmpty())
    }

    @Test fun destroyIsFinal_noProbeNoActionNoLog() {
        val e = Env(); e.domAnswer = { e.emptyDom() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); m.destroy()
        e.advance(600_000)
        assertEquals(0, e.evalCalls); assertTrue(e.actions.isEmpty()); assertTrue(e.logs.isEmpty())
        m.onResumed(); m.onPageFinished(); e.advance(600_000)
        assertEquals("a destroyed monitor cannot be restarted", 0, e.evalCalls)
    }

    @Test fun aNewRunSupersedesAnOlderOne() {
        val e = Env(); e.domAnswer = { e.healthyDom() }; e.pixels = { rich }
        val m = UiHealthMonitor(e.host)
        m.onPageStarted(); e.advance(500); m.onPageFinished(); m.onResumed()
        e.advance(120_000)
        assertEquals("one run's worth of probes, not three", 2, e.evalCalls)
    }

    @Test fun theLogLineCarriesTheEvidenceNeededToTellTheCausesApart() {
        val e = Env(); e.domAnswer = { e.healthyDom() }; e.pixels = { rich }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)
        val line = e.logs.first { it.startsWith("UI_HEALTH:") }
        for (key in listOf("verdict=", "reason=resume", "rttMs=", "bc=", "tl=", "tabbar=", "fp=", "fcp=", "raf=1/1", "lt=", "px=n", "dominant", "view=360x700"))
            assertTrue("missing $key in: $line", line.contains(key))
        assertFalse("never logs credentials or page text", line.contains("token", ignoreCase = true))
    }

    // ---------- stall tracker ----------
    @Test fun aBlockedMainThreadIsReportedOnceWithItsStackAndEndsWhenItRuns() {
        val t = StallTracker()
        assertNull(t.onMainSample(1_000, null) { emptyList() })
        assertNull(t.onMainSample(1_250, 1_000) { fail("stack must not be read before the threshold"); emptyList() })
        val start = t.onMainSample(1_600, 1_000) { listOf("android.os.Binder.transact", "com.marketradar.app.NativeBridge.getBrainResult", "com.marketradar.app.MainActivity.onResume") }
        assertTrue(start!!.startsWith("MAIN_THREAD_BLOCKED")); assertTrue(start.contains("NativeBridge.getBrainResult"))
        assertNull("one line per episode", t.onMainSample(2_000, 1_000) { emptyList() })
        val end = t.onMainSample(3_100, null) { emptyList() }
        assertTrue(end!!.startsWith("MAIN_THREAD_UNBLOCKED")); assertTrue(end.contains("blockedMs>=2100"))
        assertEquals(1, t.mainBlockedEpisodes); assertEquals(2_100L, t.mainBlockedMaxMs)
    }

    @Test fun aLongBridgeCallIsReportedOnceAndItsCompletionRecorded() {
        val t = StallTracker()
        assertNull(t.onBridgeSample(0, "setApiToken")); assertNull(t.onBridgeSample(300, "setApiToken"))
        val long = t.onBridgeSample(800, "setApiToken")
        assertTrue(long!!.contains("BRIDGE_CALL_LONG: method=setApiToken"))
        assertNull(t.onBridgeSample(1_100, "setApiToken"))
        assertTrue(t.onBridgeSample(1_400, null)!!.startsWith("BRIDGE_CALL_DONE: method=setApiToken"))
        assertNull("short calls are never logged", t.onBridgeSample(1_500, "getOpenTrades").also { assertNull(t.onBridgeSample(1_600, null)) })
        assertEquals(1, t.bridgeLongCalls)
    }

    @Test fun stallLoggingIsBounded() {
        val t = StallTracker(maxLines = 5)
        var logged = 0
        for (i in 0 until 100) {
            val base = i * 10_000L
            t.onMainSample(base + 600, base) { listOf("x") }?.let { logged++ }
            t.onMainSample(base + 700, null) { emptyList() }?.let { logged++ }
        }
        assertEquals(5, logged); assertTrue(t.suppressed > 0)
    }

    @Test fun stackSummaryNamesTheTopFrameAndAtMostFourAppFrames() {
        val frames = listOf("java.lang.Object.wait") + (1..8).map { "com.marketradar.app.C$it.m" } + "android.os.Looper.loop"
        val s = StallTracker.summarize(frames)
        assertTrue(s.startsWith("java.lang.Object.wait")); assertEquals(5, s.split(" <- ").size); assertEquals("unavailable", StallTracker.summarize(emptyList()))
    }

    // ---------- wiring (structural: the Activity really connects the pieces and installs the script early) ----------
    @Test fun mainActivityWiresTheMonitorAndInstallsTheDocumentStartScriptBeforeAnyLoad() {
        val src = listOf(java.io.File("src/main/java/com/marketradar/app/MainActivity.kt"), java.io.File("app/src/main/java/com/marketradar/app/MainActivity.kt"))
            .first { it.exists() }.readText()
        val docStart = src.indexOf("addDocumentStartJavaScript")
        val restore = src.indexOf("webView.restoreState(savedInstanceState)")
        assertTrue("script installed", docStart > 0); assertTrue("before the first load/restore", docStart < restore)
        for (hook in listOf("uiHealth?.onPageStarted()", "uiHealth?.onPageFinished()", "uiHealth?.onResumed()", "uiHealth?.onPaused()", "uiHealth?.destroy()", "createUiHealth()", "stallWatchdog?.stop()"))
            assertTrue("missing $hook", src.contains(hook))
        assertTrue("every host callback is guarded by instance identity", src.contains("webView === target"))
        assertTrue("pixels come from the real window", src.contains("PixelCopy.request(window"))
    }
}
