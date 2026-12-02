package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/**
 * b549 regression for Codex's "b548 phone acceptance failed" (white content area under a live native header), revised
 * after Codex's b549 review (2 Dec 2026): the monitor is DIAGNOSTIC-ONLY. A fake looper and a fake page drive the REAL
 * UiHealthMonitor / UiHealthPolicy. What these prove: the verdict logic separates the failure classes, a delayed
 * identity callback or a historical frame is not mistaken for a healthy screen, shell paint is separated from application
 * render, missing pixel evidence is never read as "verified", a failure that appears long after a healthy boot is observed,
 * nothing can reload or alter the page, and no late callback can act on a dead or replaced view.
 * What they cannot prove: that a real WebView paints. That needs the device (see the measurement plan).
 */
class UiHealthTest {
    // ---------- fixtures ----------
    private fun dom(vis: String = "visible", rs: String = "complete", bc: Int = 6, tl: Int = 900, tabBar: Int = 48, active: Int = 600,
                    at: Int = 300, fp: Int = 120, fcp: Int = 140, ps: Boolean = true, raf: Int = 1, rafReq: Int = 0, pageNow: Int = 5000,
                    hs: Boolean = true) =
        DomProbe(rs, vis, bc, tl, 360, 700, active, tabBar, fp, fcp, 2, 80, 0, 0, emptyList(), hs, raf, rafReq, pageNow, 3, null,
            activeTextLen = at, activeTab = "tab-market", activeX = 0, activeY = 60, activeW = 360, elementCount = 900, paintSupported = ps)
    private val rich = PixelStats(3840, 0.40, 40, 0.55)
    private val flat = PixelStats(3840, 0.0, 1, 1.0, 0xFFFFFFFF.toInt())
    private fun v(d: DomProbe?, timedOut: Boolean = false, px: PixelStats? = rich, since: Long = 10_000, finished: Boolean = true,
                  prev: FrameBaseline? = null) = UiHealthPolicy.classify(d, timedOut, px, since, finished, prev)

    // ---------- policy: each failure class is told apart ----------
    @Test fun aRenderedScreenWithVerifiedPixelsIsHealthy() = assertEquals(UiVerdict.HEALTHY, v(dom()))

    @Test fun anEmptyShellIsDomEmptyNotHealthy() {
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(bc = 0)))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(tabBar = 0)))
        assertEquals(UiVerdict.DOM_EMPTY, v(dom(tl = 3)))
    }

    @Test fun domWithoutAnyPaintIsNotPainted_onlyWhenTheEngineReportsPaintTiming() {
        assertEquals(UiVerdict.NOT_PAINTED, v(dom(fp = -1, fcp = -1)))
        // Codex: unsupported Paint Timing is "no evidence", not "not painted"
        assertEquals(UiVerdict.HEALTHY, v(dom(fp = -1, fcp = -1, ps = false)))
    }

    /** Codex probe 2: header/navigation and body text survive while the ACTIVE content has no box. Must not be HEALTHY. */
    @Test fun aShellWithoutActiveContentIsShellOnly_notHealthy_evenWithHistoricalFrames() {
        assertEquals(UiVerdict.SHELL_ONLY, v(dom(active = 0, raf = 1, rafReq = 100)))
        assertEquals(UiVerdict.SHELL_ONLY, v(dom(active = -1)))          // no .tab-content.active at all
        assertEquals(UiVerdict.SHELL_ONLY, v(dom(at = 0)))               // box but no text of its own
        assertEquals(UiVerdict.SHELL_ONLY, v(dom(at = -1)))
        assertEquals(UiVerdict.HEALTHY, v(dom(at = UiHealthPolicy.MIN_ACTIVE_TEXT)))
    }

    /** Frame progress is judged BETWEEN probes: a frame that ran once long ago is not current progress. */
    @Test fun frameProgressIsJudgedBetweenProbes() {
        val prev = FrameBaseline(requestedIncludingOwn = 5, pageNowMs = 4_000)
        assertEquals("the requested frame ran", UiVerdict.HEALTHY, v(dom(raf = 5, pageNow = 9_000), prev = prev))
        assertEquals("fired count stuck below what was requested", UiVerdict.NO_FRAMES, v(dom(raf = 4, pageNow = 9_000), prev = prev))
        assertEquals("Codex probe: one historical frame, 100 requested", UiVerdict.NO_FRAMES,
            v(dom(raf = 1, rafReq = 100, pageNow = 9_000), prev = FrameBaseline(100, 4_000)))
        assertEquals("first probe of a run has nothing to compare", UiVerdict.HEALTHY, v(dom(raf = 0, pageNow = 9_000), prev = null))
        assertEquals("too soon after the previous probe", UiVerdict.HEALTHY, v(dom(raf = 4, pageNow = 4_500), prev = prev))
        assertEquals("document replaced: page clock restarted, counters restarted", UiVerdict.HEALTHY, v(dom(raf = 0, pageNow = 800), prev = prev))
    }

    /** Codex: missing PixelCopy evidence is NOT proof that visible content was verified. */
    @Test fun missingOrTooSmallPixelEvidenceIsNeverHealthy() {
        assertEquals(UiVerdict.DOM_OK_PIXELS_UNAVAILABLE, v(dom(), px = null))
        assertEquals(UiVerdict.DOM_OK_PIXELS_UNAVAILABLE, v(dom(), px = PixelStats(50, 0.0, 1, 1.0)))
        assertFalse(UiVerdict.DOM_OK_PIXELS_UNAVAILABLE.abnormal)
    }

    @Test fun domSaysContentButPixelsAreFlat_isPaintedBlank() {
        assertEquals(UiVerdict.PAINTED_BLANK, v(dom(), px = flat))
        assertEquals(UiVerdict.PAINTED_BLANK, v(dom(), px = PixelStats(3840, 1.0, 1, 0.999)))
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

    // ---------- the pixel region is the ACTIVE content, not the whole view ----------
    @Test fun theSampledRegionIsTheActiveContentClippedToTheViewport() {
        val r = UiHealthPolicy.contentRegion(dom(active = 700))!!    // box top 60, height 700 in a 700px viewport: clipped at the bottom
        assertEquals(0f, r.left, 0.001f); assertEquals(1f, r.right, 0.001f)
        assertEquals(60f / 700f, r.top, 0.001f); assertEquals(1f, r.bottom, 0.001f)
        assertNull("no active box", UiHealthPolicy.contentRegion(dom(active = 0)))
        assertNull("too small to sample alone", UiHealthPolicy.contentRegion(dom(active = 20)))
        assertNull("scrolled completely away", UiHealthPolicy.contentRegion(dom().copy(activeY = -900)))
    }

    // ---------- parsing ----------
    @Test fun probeJsonIsParsedFromTheDoubleEncodedBridgeResult() {
        val raw = "\"{\\\"rs\\\":\\\"complete\\\",\\\"vis\\\":\\\"visible\\\",\\\"bc\\\":7,\\\"tl\\\":812,\\\"iw\\\":360,\\\"ih\\\":700,\\\"ah\\\":512,\\\"ax\\\":0,\\\"ay\\\":60,\\\"aw\\\":360," +
            "\\\"at\\\":240,\\\"atab\\\":\\\"tab-market\\\",\\\"th\\\":44,\\\"el\\\":812,\\\"fp\\\":210,\\\"fcp\\\":230,\\\"ps\\\":1,\\\"lt\\\":3,\\\"ltMax\\\":180,\\\"err\\\":1,\\\"rej\\\":0," +
            "\\\"rf\\\":[\\\"https://cdn.example/x.js\\\"],\\\"hs\\\":1,\\\"raf\\\":2,\\\"rafReq\\\":2,\\\"pt\\\":9001,\\\"js\\\":4}\""
        val d = DomProbe.parse(raw)!!
        assertEquals("complete", d.readyState); assertEquals(812, d.textLen); assertEquals(44, d.tabBarH)
        assertEquals(230, d.fcp); assertEquals(180, d.longTaskMaxMs); assertEquals(listOf("https://cdn.example/x.js"), d.failedResources)
        assertEquals(240, d.activeTextLen); assertEquals("tab-market", d.activeTab); assertEquals(812, d.elementCount); assertTrue(d.paintSupported)
        assertEquals(UiVerdict.HEALTHY, v(d))
        assertNull(DomProbe.parse(null)); assertNull(DomProbe.parse("null")); assertNull(DomProbe.parse("not json"))
    }

    @Test fun pixelStatsSeeFlatAndRichImagesAndTheirDominantColour() {
        val white = IntArray(4000) { 0xFFFFFFFF.toInt() }
        val s = PixelStats.from(white)
        assertEquals(0.0, s.nonWhiteRatio, 0.0); assertEquals(1, s.distinctBuckets); assertEquals(1.0, s.dominantRatio, 0.0)
        assertEquals(0xFFFFFFFF.toInt(), s.dominantArgb)
        val ui = IntArray(4000) { if (it % 7 == 0) 0xFF7B2FC4.toInt() else if (it % 5 == 0) 0xFF202020.toInt() else 0xFFFFFFFF.toInt() }
        val r = PixelStats.from(ui)
        assertTrue(r.nonWhiteRatio > 0.3); assertTrue(r.distinctBuckets >= 3); assertTrue(r.dominantRatio < 0.9)
        assertEquals(0, PixelStats.from(IntArray(0)).sampled)
    }

    // ---------- the scripts: one shared installer, lazy fallback keeps persistent state ----------
    @Test fun theDocumentStartScriptAndTheProbeShareOneInstallerWhoseFallbackStateLivesOnWindow() {
        val start = UiHealthScripts.DOCUMENT_START; val probe = UiHealthScripts.PROBE
        assertTrue(start.contains("__mrInstall(false)")); assertTrue(probe.contains("__mrInstall(true)"))
        for (s in listOf(start, probe)) {
            assertTrue("state is kept on window, not a throwaway object", s.contains("window.__mrHealth={"))
            assertTrue(s.contains("if(window.__mrHealth)return window.__mrHealth"))
            assertTrue(s.contains("longtask")); assertTrue(s.contains("unhandledrejection"))
        }
        assertTrue("reports whether Paint Timing exists", probe.contains("supportedEntryTypes"))
        assertTrue("reports whether the state was installed lazily", probe.contains("hs:h.lazy?0:1"))
        assertFalse("never reads page values", probe.contains("localStorage") || probe.contains("value"))
    }

    // ---------- monitor: driven by a fake looper and page ----------
    private class Env {
        var now = 0L
        private val q = ArrayList<Pair<Long, () -> Unit>>()
        var visible = true; var finished = true
        var domAnswer: () -> String? = { null }
        var pixels: () -> PixelStats? = { null }
        val logs = ArrayList<String>()
        val regions = ArrayList<Region?>()
        var evalCalls = 0
        var deferEvaluate = false; val pendingEval = ArrayList<(String?) -> Unit>()
        var deferPixels = false; val pendingPixels = ArrayList<(PixelStats?) -> Unit>()
        /** Everything the monitor asked the host to do, in order, so "capture only" can be asserted. */
        val hostCalls = ArrayList<String>()
        val host = object : UiHealthMonitor.Host {
            override fun now() = now
            override fun postDelayed(delayMs: Long, block: () -> Unit) { q.add((now + delayMs) to block) }
            override fun evaluate(script: String, onResult: (String?) -> Unit) { hostCalls += "evaluate"; evalCalls++; if (deferEvaluate) pendingEval.add(onResult) else onResult(domAnswer()) }
            override fun capturePixels(region: Region?, onResult: (PixelStats?) -> Unit) { hostCalls += "pixels"; regions += region; if (deferPixels) pendingPixels.add(onResult) else onResult(pixels()) }
            override fun visibleAndFocused() = visible
            override fun pageFinished() = finished
            override fun viewState() = "view=360x700"
            override fun log(message: String) { hostCalls += "log"; logs += message }
        }
        fun advance(ms: Long) {
            val until = now + ms
            while (true) {
                val next = q.filter { it.first <= until }.minByOrNull { it.first } ?: break
                q.remove(next); now = maxOf(now, next.first); next.second()
            }
            now = until
        }
        /** The page as the probe reports it. raf progress is generated: each answer reports one more fired frame, unless stalled. */
        var rafFired = 0; var rafReq = 0; var stallFrames = false; var active = 600; var activeText = 300
        fun page(): String {
            val fired = rafFired; val req = rafReq
            if (!stallFrames) rafFired = req + 1 else rafFired = fired   // the frame requested by THIS probe runs only if frames flow
            rafReq = req + 1
            val o = JSONObject().put("rs", "complete").put("vis", "visible").put("bc", 6).put("tl", 900).put("iw", 360).put("ih", 700)
                .put("ah", active).put("ax", 0).put("ay", 60).put("aw", 360).put("at", activeText).put("atab", "tab-market").put("th", 48).put("el", 900)
                .put("fp", 100).put("fcp", 120).put("ps", 1).put("lt", 0).put("ltMax", 0).put("err", 0).put("rej", 0).put("hs", 1)
                .put("raf", fired).put("rafReq", req).put("pt", (now).toInt()).put("js", 2)
            return JSONObject.quote(o.toString())
        }
        fun emptyShell() = JSONObject.quote(JSONObject().put("rs", "complete").put("vis", "visible").put("bc", 0).put("tl", 0).put("iw", 360).put("ih", 700)
            .put("ah", -1).put("th", -1).put("fp", -1).put("fcp", -1).put("ps", 1).put("raf", 0).put("rafReq", 0).put("pt", (now).toInt()).put("js", 2).toString())
        fun verdicts() = logs.filter { it.startsWith("UI_HEALTH:") }.map { Regex("verdict=(\\w+)").find(it)!!.groupValues[1] }
    }

    private fun healthyEnv(): Env { val e = Env(); e.domAnswer = { e.page() }; e.pixels = { rich }; return e }

    @Test fun probingContinuesAtALowSteadyRateAfterAHealthyBoot_withBoundedLogging() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(10 * 60_000L)
        assertTrue("windowed probes then one per minute: ${e.evalCalls}", e.evalCalls in 10..16)
        assertTrue("healthy steady probes are logged as a sparse heartbeat, not every minute: ${e.verdicts().size}", e.verdicts().size in 5..8)
        assertTrue(e.verdicts().all { it == "HEALTHY" })
    }

    /** Codex finding 3: the observed screenshot was minutes AFTER a healthy boot. The failure window must still be observed. */
    @Test fun aScreenThatBlanksMinutesAfterAHealthyBootIsObservedInItsOwnWindow() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(4 * 60_000L)
        assertTrue(e.verdicts().all { it == "HEALTHY" })
        val before = e.logs.size
        e.pixels = { flat }                     // the compositor now shows one flat colour although the DOM is intact
        e.advance(90_000L)
        assertTrue("PAINTED_BLANK observed within a minute or two: ${e.verdicts()}", e.verdicts().takeLast(2).contains("PAINTED_BLANK"))
        assertTrue(e.logs.size > before)
        e.active = 0                            // then the active content collapses
        e.advance(90_000L)
        assertTrue(e.verdicts().contains("SHELL_ONLY"))
    }

    @Test fun aRendererThatStopsProducingFramesAfterEarlyHealthIsCaught_andProgressIsJudgedBetweenProbes() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(3 * 60_000L)
        assertTrue("frames flowing: no NO_FRAMES yet", e.verdicts().none { it == "NO_FRAMES" })
        e.stallFrames = true
        e.advance(3 * 60_000L)
        assertTrue("stall detected although frames ran earlier: ${e.verdicts()}", e.verdicts().contains("NO_FRAMES"))
        assertTrue("the line shows the frame evidence", e.logs.last { it.contains("NO_FRAMES") }.contains("frames="))
    }

    @Test fun pixelsAreSampledFromTheActiveContentRegion() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)
        val r = e.regions.first()
        assertNotNull(r); assertEquals(60f / 700f, r!!.top, 0.001f)
    }

    @Test fun unavailablePixelsAreLoggedAsUnverified_notHealthy() {
        val e = healthyEnv(); e.pixels = { null }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(30_000)
        assertTrue(e.verdicts().isNotEmpty()); assertTrue(e.verdicts().all { it == "DOM_OK_PIXELS_UNAVAILABLE" })
    }

    @Test fun aBlankScreenIsOnlyRecorded_neverActedOn_andRepeatsAreRateLimited() {
        val e = Env(); e.domAnswer = { e.emptyShell() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host)
        m.onPageFinished(); e.advance(24 * 3_600_000L)
        assertTrue("every probe reports DOM_EMPTY", e.verdicts().all { it == "DOM_EMPTY" })
        assertTrue("a day of a permanently blank screen stays bounded: ${e.logs.size}", e.logs.size < 250)
        assertTrue("host has no recovery surface: Host exposes no reload/soft/flush", UiHealthMonitor.Host::class.java.methods.none { it.name in setOf("reload", "softRecover", "flushPageState") })
    }

    @Test fun anUnansweredProbeIsJudgedUnresponsiveAfterItsTimeout() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        m.onPageFinished(); e.advance(30_000)
        assertTrue("timed-out probes log JS_UNRESPONSIVE: ${e.verdicts()}", e.verdicts().contains("JS_UNRESPONSIVE"))
    }

    @Test fun aProbeWhileTheScreenIsNotVisibleIsSkipped_andForgetsTheFrameBaseline() {
        val e = healthyEnv(); e.visible = false
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(300_000)
        assertEquals(0, e.evalCalls)
        e.visible = true; e.stallFrames = true; e.rafFired = 0; e.rafReq = 0
        e.advance(61_000)
        assertTrue("first probe after being off screen has no baseline, so no frame verdict", e.verdicts().none { it == "NO_FRAMES" })
    }

    @Test fun pausingCancelsPendingProbesAndALateAnswerIsIgnored() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)           // first probe has been sent and not answered
        assertEquals(1, e.evalCalls)
        m.onPaused()
        e.pendingEval.forEach { it(e.emptyShell()) }  // the answer arrives after the pause
        e.advance(300_000)
        assertEquals("no further probes after pause", 1, e.evalCalls)
        assertTrue(e.verdicts().isEmpty())
    }

    @Test fun destroyIsFinal_noProbeNoLog() {
        val e = Env(); e.domAnswer = { e.emptyShell() }; e.pixels = { flat }
        val m = UiHealthMonitor(e.host)
        m.onResumed(); m.destroy()
        e.advance(600_000)
        assertEquals(0, e.evalCalls); assertTrue(e.logs.isEmpty())
        m.onResumed(); m.onPageFinished(); m.onFocused(); m.captureNow("x"); e.advance(600_000)
        assertEquals("a destroyed monitor cannot be restarted or captured", 0, e.evalCalls)
    }

    @Test fun aNewRunSupersedesAnOlderOne() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onPageStarted(); e.advance(500); m.onPageFinished(); m.onResumed()
        e.advance(100_000)
        // one run's worth (five windowed probes) plus at most one steady probe, not three overlapping runs
        assertTrue("overlapping runs would triple this: ${e.evalCalls}", e.evalCalls in 5..7)
    }

    @Test fun focusRestartsAWindowOnlyWhenTheLastRunIsOld() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(1_000); m.onFocused(); e.advance(10_000)
        assertTrue("resume then focus within 30 s is one run: ${e.logs.filter { it.contains("reason=focus") }}", e.logs.none { it.contains("reason=focus") })
        e.advance(120_000); m.onFocused(); e.advance(2_000)
        assertTrue("an old run is re-windowed by focus", e.logs.any { it.contains("reason=focus") })
    }

    // ---------- explicit capture: capture-only, attached to the document and screen it was requested on ----------
    private fun captureLines(e: Env) = e.logs.filter { it.contains("reason=capture:") }

    /** Codex R1: old document's DOM plus the replacement document's flat pixels must never be logged as one observation. */
    @Test fun navigationBetweenTheDomAnswerAndThePixelsCancelsTheCapture_neverMixingTwoDocuments() {
        val e = healthyEnv(); e.deferPixels = true
        val m = UiHealthMonitor(e.host)
        var result: String? = null
        m.captureNow("menu") { result = it }
        assertEquals("DOM answered, pixels still pending", 1, e.pendingPixels.size)
        m.onPageStarted()                                   // the page navigates before the pixels arrive
        e.pendingPixels.single()(flat)                      // the NEW loading page's flat pixels arrive
        val line = captureLines(e).single()
        assertTrue(line, line.contains("verdict=CAPTURE_CANCELED") && line.contains("stage=pixels") && line.contains("cause=navigation"))
        assertTrue("no PAINTED_BLANK from mixed evidence", e.logs.none { it.contains("PAINTED_BLANK") })
        assertEquals("CAPTURE_CANCELED", result)
    }

    @Test fun navigationBeforeTheDomAnswerCancelsTheCapture() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        var result: String? = null
        m.captureNow("menu") { result = it }
        m.onPageStarted()
        e.pendingEval.last()(e.page().also { e.rafFired = 0 })   // the old document's answer arrives late
        val line = captureLines(e).single()
        assertTrue(line, line.contains("CAPTURE_CANCELED") && line.contains("stage=dom") && line.contains("cause=navigation"))
        assertEquals("no pixels were even requested for the stale document", 0, e.regions.size)
        assertEquals("CAPTURE_CANCELED", result)
    }

    @Test fun aLatePixelAnswerAfterPauseIsCanceledAndAfterDestroyIsSilent() {
        run {
            val e = healthyEnv(); e.deferPixels = true
            val m = UiHealthMonitor(e.host)
            m.captureNow("menu"); m.onPaused()
            e.pendingPixels.single()(flat)
            val line = captureLines(e).single()
            assertTrue(line, line.contains("CAPTURE_CANCELED") && line.contains("stage=pixels") && line.contains("cause=lifecycle"))
        }
        run {
            val e = healthyEnv(); e.deferPixels = true
            val m = UiHealthMonitor(e.host)
            m.captureNow("menu"); m.destroy()
            e.pendingPixels.single()(flat); e.advance(60_000)
            assertTrue("a destroyed monitor logs nothing", e.logs.isEmpty())
        }
    }

    @Test fun aTimeoutAfterNavigationIsAlsoCanceledNotClassified() {
        val e = Env(); e.deferEvaluate = true
        val m = UiHealthMonitor(e.host)
        m.captureNow("menu"); m.onPageStarted()
        e.advance(10_000)
        val line = captureLines(e).single()
        assertTrue(line, line.contains("CAPTURE_CANCELED") && line.contains("stage=dom"))
        assertFalse(line.contains("JS_UNRESPONSIVE"))
    }

    /** Codex R1: an unchanged view. The capture asks the host only to evaluate, sample pixels and log; it changes no run state. */
    @Test fun aManualCaptureIsCaptureOnly_andDoesNotDisturbTheRun() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)
        val callsBefore = e.hostCalls.size; val evalBefore = e.evalCalls
        var result: String? = null
        m.captureNow("menu") { result = it }
        val delta = e.hostCalls.drop(callsBefore)
        assertEquals(listOf("evaluate", "pixels", "log"), delta)
        assertEquals(evalBefore + 1, e.evalCalls)
        assertEquals("HEALTHY", result)
        assertTrue(captureLines(e).single().contains("reason=capture:menu"))
        e.advance(30_000)
        assertTrue("the run continues on its own schedule", e.evalCalls > evalBefore + 1)
    }

    @Test fun aManualCaptureCompletesNormallyWhenNothingChangesAndSettlesFirst() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.captureNow("menu", settleMs = 400)
        assertEquals("nothing is sampled before the menu has dismissed", 0, e.evalCalls)
        e.advance(399); assertEquals(0, e.evalCalls)
        e.advance(2); assertEquals(1, e.evalCalls)
        assertTrue(captureLines(e).single().contains("verdict=HEALTHY"))
    }

    @Test fun aNavigationDuringTheSettleDelayCancelsBeforeAnythingIsSampled() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.captureNow("menu", settleMs = 400); m.onPageStarted(); e.advance(3_000)
        assertTrue(captureLines(e).single().contains("stage=settle"))
        assertTrue("the replacement page's own run is unaffected", e.evalCalls >= 1 && e.logs.filter { it.startsWith("UI_HEALTH:") && !it.contains("reason=capture:") }.all { it.contains("verdict=HEALTHY") })
    }

    @Test fun captureWorksOnAWhitePageAndNeedsNoResponsivePage() {
        val e = Env(); e.deferEvaluate = true                // the page never answers
        val m = UiHealthMonitor(e.host)
        m.captureNow("menu"); e.advance(10_000)
        val line = captureLines(e).single()
        assertTrue(line, line.contains("verdict=JS_UNRESPONSIVE") && line.contains("timedOut=true"))
    }

    @Test fun captureNowWorksWhilePausedWhenRequestedAfterThePause() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000); m.onPaused()
        val before = e.evalCalls
        m.captureNow("menu"); e.advance(100)
        assertEquals(before + 1, e.evalCalls)
        assertTrue(captureLines(e).single().contains("verdict="))
        e.advance(300_000)
        assertEquals("the paused run stays cancelled", before + 1, e.evalCalls)
    }

    @Test fun theLogLineCarriesTheEvidenceNeededToTellTheCausesApart() {
        val e = healthyEnv()
        val m = UiHealthMonitor(e.host)
        m.onResumed(); e.advance(2_000)
        val line = e.logs.first { it.startsWith("UI_HEALTH:") }
        for (key in listOf("verdict=", "reason=resume", "rttMs=", "bc=", "tl=", "tabbar=", "active=600/300ch/tab-market", "el=900", "fp=", "fcp=", "ps=1",
            "frames=unavail", "doc=", "lt=", "px=n", "dominant", "rgb", "capMs", "view=360x700"))
            assertTrue("missing $key in: $line", line.contains(key))
        assertFalse("never logs credentials or page text", line.contains("token", ignoreCase = true))
    }

    // ---------- stall tracker ----------
    @Test fun aBlockedMainThreadIsReportedOnceWithItsStackAndEndsWhenItRuns() {
        val t = StallTracker()
        assertNull(t.onMainSample(1_000, null) { emptyList() })
        assertNull(t.onMainSample(1_250, 1_000) { fail("stack must not be read before the threshold"); emptyList() })
        val start = t.onMainSample(1_700, 1_000) { listOf("android.os.Binder.transact", "com.marketradar.app.NativeBridge.getBrainResult", "com.marketradar.app.MainActivity.onResume") }
        assertTrue(start!!.startsWith("MAIN_THREAD_BLOCKED")); assertTrue(start.contains("NativeBridge.getBrainResult"))
        assertNull("one line per episode", t.onMainSample(2_000, 1_000) { emptyList() })
        val end = t.onMainSample(3_100, null) { emptyList() }
        assertTrue(end!!.startsWith("MAIN_THREAD_UNBLOCKED")); assertTrue(end.contains("blockedMs>=2100"))
        assertEquals(1, t.mainBlockedEpisodes); assertEquals(2_100L, t.mainBlockedMaxMs)
    }

    /** Codex: a repeated method in stack samples is repeated occupancy, not proof of one blocked call; the wording says so. */
    @Test fun repeatedBridgeSamplesAreReportedAsRepeatedOccupancy_notAsOneBlockedCall() {
        val t = StallTracker()
        assertNull(t.onBridgeSample(0, "setApiToken")); assertNull(t.onBridgeSample(1_000, "setApiToken"))
        val rep = t.onBridgeSample(2_000, "setApiToken")!!
        assertTrue(rep, rep.startsWith("BRIDGE_REPEATED_SAMPLES: method=setApiToken")); assertTrue(rep.contains("samples=3")); assertTrue(rep.contains("not proof of one blocked call"))
        assertNull("once per run of samples", t.onBridgeSample(3_000, "setApiToken"))
        val end = t.onBridgeSample(4_000, null)!!
        assertTrue(end.startsWith("BRIDGE_REPEATED_SAMPLES_ENDED: method=setApiToken")); assertTrue(end.contains("samples=4"))
        assertEquals(1, t.bridgeRepeats)
        assertTrue("legacy wording is gone", !rep.contains("BRIDGE_CALL_LONG"))
    }

    @Test fun aSingleSampleOrAChangingMethodIsNeverReported() {
        val t = StallTracker()
        assertNull(t.onBridgeSample(0, "getOpenTrades")); assertNull(t.onBridgeSample(1_000, "getBrainResult"))
        assertNull(t.onBridgeSample(2_000, "getLatestPoll")); assertNull(t.onBridgeSample(3_000, null))
        assertEquals(0, t.bridgeRepeats)
    }

    @Test fun observationCostIsAccountedAndReportedNextToTheStalls() {
        val t = StallTracker()
        t.addCost(2_000_000, bridgeSampled = false); t.addCost(5_000_000, bridgeSampled = true); t.addCost(3_000_000, bridgeSampled = true)
        val s = t.summaryLine()
        assertTrue(s, s.contains("wd=3c/2s/10ms")); assertEquals(3L, t.cycles); assertEquals(2L, t.bridgeSamplesTaken)
    }

    @Test fun stallLoggingIsBounded() {
        val t = StallTracker(maxLines = 5)
        var logged = 0
        for (i in 0 until 100) {
            val base = i * 10_000L
            t.onMainSample(base + 700, base) { listOf("x") }?.let { logged++ }
            t.onMainSample(base + 800, null) { emptyList() }?.let { logged++ }
        }
        assertEquals(5, logged); assertTrue(t.suppressed > 0)
    }

    @Test fun stackSummaryNamesTheTopFrameAndAtMostFourAppFrames() {
        val frames = listOf("java.lang.Object.wait") + (1..8).map { "com.marketradar.app.C$it.m" } + "android.os.Looper.loop"
        val s = StallTracker.summarize(frames)
        assertTrue(s.startsWith("java.lang.Object.wait")); assertEquals(5, s.split(" <- ").size); assertEquals("unavailable", StallTracker.summarize(emptyList()))
    }

    // ---------- wiring (structural: the Activity really connects the pieces and installs the script early) ----------
    private fun source(name: String): String = listOf(java.io.File("src/main/java/com/marketradar/app/$name"), java.io.File("app/src/main/java/com/marketradar/app/$name"))
        .first { it.exists() }.readText()

    @Test fun mainActivityWiresTheMonitorAndInstallsTheDocumentStartScriptBeforeAnyLoad() {
        val src = source("MainActivity.kt")
        val docStart = src.indexOf("addDocumentStartJavaScript")
        val restore = src.indexOf("webView.restoreState(savedInstanceState)")
        assertTrue("script installed", docStart > 0); assertTrue("before the first load/restore", docStart < restore)
        for (hook in listOf("uiHealth?.onPageStarted()", "uiHealth?.onPageFinished()", "uiHealth?.onResumed()", "uiHealth?.onPaused()", "uiHealth?.destroy()",
            "uiHealth?.onFocused()", "uiHealth?.captureNow(\"menu\", 400L)", "createUiHealth()", "stallWatchdog?.stop()"))
            assertTrue("missing $hook", src.contains(hook))
        assertTrue("every host callback is guarded by instance identity", src.contains("webView === target"))
        assertTrue("pixels come from the real window", src.contains("PixelCopy.request(window"))
    }

    /** Codex R1: the manual capture is a NATIVE toolbar action (reachable with a white page), capture-only, and not tied to a reload. */
    @Test fun theManualCaptureIsANativeMenuActionThatNeitherReloadsNorTouchesOverlays() {
        val src = source("MainActivity.kt")
        assertTrue("native menu entry", src.contains("menu.add(Menu.NONE, 3, Menu.NONE, \"Capture screen diagnostics\")"))
        val handler = src.substring(src.indexOf("if (item.itemId == 3) {"), src.indexOf("if (item.itemId == 2) {"))
            .lines().filterNot { it.trimStart().startsWith("//") }.joinToString("\n")
        assertTrue(handler.contains("uiHealth?.captureNow(\"menu\", 400L)"))
        for (forbidden in listOf("reload", "loadUrl", "visibility", "loadingOverlay", "errorView", "evaluateJavascript", "webView"))
            assertFalse("menu capture handler must not touch $forbidden", handler.contains(forbidden))
        // the old pre-reload captures raced the reload and are gone
        assertFalse(src.contains("captureNow(\"pull_to_refresh\")")); assertFalse(src.contains("captureNow(\"retry\")"))
    }

    /** Codex review: diagnostic-only. Nothing in the health code may reload, re-render or flush the page. */
    @Test fun theHealthCodeIsDiagnosticOnly_noRecoveryActionsExist() {
        val health = source("UiHealth.kt").lines().filterNot { it.trimStart().startsWith("*") || it.trimStart().startsWith("/*") || it.trimStart().startsWith("//") }.joinToString("\n")
        for (forbidden in listOf("RecoveryGovernor", "softRecover", "flushPageState", "host.reload", ".reload()", "loadUrl", "resumeTimers", "UI_RECOVERY"))
            assertFalse("UiHealth.kt must not contain $forbidden", health.contains(forbidden))
        val activity = source("MainActivity.kt")
        val create = activity.substring(activity.indexOf("private fun createUiHealth()"), activity.indexOf("private fun capturePixelStats"))
        for (forbidden in listOf("reload()", "loadUrl", "resumeTimers", "onResume()", "softRecover", "flushPageState", "UI_RECOVERY"))
            assertFalse("createUiHealth must not contain $forbidden", create.contains(forbidden))
    }
}
