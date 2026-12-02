package com.marketradar.app

import org.json.JSONObject

/**
 * b549 (Codex "b548 phone acceptance failed", 2 Dec 2026): a visible-screen health check for the WebView.
 *
 * Why this exists. On 2 Dec the b548 candidate showed the native header over a completely white content area. The
 * log proved the page had booted (assets served 200, identity callback, "[ui-restore] ... tab=market"), so "the page
 * finished / the identity callback arrived" is NOT evidence that anything is visible. The exported log also ended
 * three minutes before the screenshot, so the white-screen moment itself was never captured. This class decides, from
 * several independent signals, whether the screen is actually healthy, and records enough to tell the causes apart:
 *   - DOM:      is the static shell laid out (tab bar height, text length)? (rules out "JS boot slow")
 *   - paint:    did the renderer report first-paint / first-contentful-paint?
 *   - frames:   does a requested animation frame ever run? (a globally paused timer/renderer never runs one)
 *   - pixels:   do the real window pixels under the WebView show anything but one flat colour? (compositor blank)
 *   - JS:       does the page answer a probe at all within a bound?
 *
 * Pure / Android-free: MainActivity supplies the [UiHealthMonitor.Host] (evaluateJavascript, PixelCopy, Handler).
 * No page data, credentials, trade or Paper state is ever read: the probe reads element sizes, text LENGTH and timing
 * counters only. Recovery never touches Paper/positions: it re-renders (soft) or reloads the page once after asking
 * the page to persist its own UI state (the same flush the Activity already sends at onPause).
 */
object UiHealthScripts {
    /** Origin the document-start script is allowed on. */
    const val ORIGIN = "https://vivekashokan007-cloud.github.io"

    /**
     * Installed with WebViewCompat.addDocumentStartJavaScript BEFORE any page script. Bounded state in
     * window.__mrHealth: paint timings, long-task count/max, error and rejection counters, the last three failed
     * resources (URL without query/fragment, at most 90 chars), and the last visibility state.
     */
    val DOCUMENT_START = """
        (function(){try{
          if(window.__mrHealth)return;
          var h=window.__mrHealth={v:1,lt:0,ltMax:0,err:0,rej:0,rf:[],vis:document.visibilityState,raf:0,rafReq:0};
          try{new PerformanceObserver(function(l){l.getEntries().forEach(function(e){h.lt++;if(e.duration>h.ltMax)h.ltMax=Math.round(e.duration);});}).observe({type:'longtask',buffered:true});}catch(e){}
          addEventListener('error',function(e){h.err++;var t=e&&e.target;var u=t&&(t.src||t.href);if(u){h.rf.push(String(u).replace(/[?#].*${'$'}/,'').slice(0,90));if(h.rf.length>3)h.rf.shift();}},true);
          addEventListener('unhandledrejection',function(){h.rej++;});
          document.addEventListener('visibilitychange',function(){h.vis=document.visibilityState;});
        }catch(e){}})();
    """.trimIndent()

    /**
     * Evaluated by the monitor. Returns one JSON string of numbers/short enums. It also schedules ONE
     * requestAnimationFrame; the NEXT probe reports whether that frame ever ran (raf >= 1 when rafReq >= 1).
     */
    val PROBE = """
        (function(){try{
          var t0=performance.now();var h=window.__mrHealth||{};var b=document.body;
          var act=document.querySelector('.tab-content.active');var bar=document.getElementById('tab-bar');
          var ar=act?act.getBoundingClientRect():null;var br=bar?bar.getBoundingClientRect():null;
          var prev=h.rafReq||0,fired=h.raf||0;h.rafReq=prev+1;
          try{requestAnimationFrame(function(){h.raf=(h.raf||0)+1;});}catch(e){}
          var p={};try{performance.getEntriesByType('paint').forEach(function(e){p[e.name]=Math.round(e.startTime);});}catch(e){}
          return JSON.stringify({rs:document.readyState,vis:document.visibilityState,bc:b?b.childElementCount:-1,
            tl:b?(b.innerText||'').length:-1,iw:innerWidth,ih:innerHeight,ah:ar?Math.round(ar.height):-1,
            th:br?Math.round(br.height):-1,fp:p['first-paint']===undefined?-1:p['first-paint'],
            fcp:p['first-contentful-paint']===undefined?-1:p['first-contentful-paint'],
            lt:h.lt||0,ltMax:h.ltMax||0,err:h.err||0,rej:h.rej||0,rf:h.rf||[],hs:window.__mrHealth?1:0,
            raf:fired,rafReq:prev,pt:Math.round(performance.now()),js:Math.round(performance.now()-t0)});
        }catch(e){return JSON.stringify({ex:String((e&&e.message)||e).slice(0,80)});}})()
    """.trimIndent()
}

/** One DOM/timing probe result. All numeric; [rf] holds at most three short resource paths. */
data class DomProbe(
    val readyState: String, val visibility: String, val bodyChildren: Int, val textLen: Int,
    val innerW: Int, val innerH: Int, val activeTabH: Int, val tabBarH: Int, val firstPaint: Int, val fcp: Int,
    val longTasks: Int, val longTaskMaxMs: Int, val errors: Int, val rejections: Int, val failedResources: List<String>,
    val docStartInstalled: Boolean, val rafFired: Int, val rafRequested: Int, val pageNowMs: Int, val probeJsMs: Int,
    val exception: String?
) {
    companion object {
        /** evaluateJavascript returns the JSON string JSON-encoded again ("\"{...}\""); tolerate both. Null if unusable. */
        fun parse(raw: String?): DomProbe? {
            if (raw.isNullOrBlank() || raw == "null") return null
            return try {
                var text = raw.trim()
                if (text.startsWith("\"")) text = org.json.JSONTokener(text).nextValue() as? String ?: return null
                val o = JSONObject(text)
                if (o.has("ex")) return DomProbe("", "", -1, -1, 0, 0, -1, -1, -1, -1, 0, 0, 0, 0, emptyList(), false, 0, 0, 0, 0, o.optString("ex"))
                val rf = ArrayList<String>()
                o.optJSONArray("rf")?.let { a -> for (i in 0 until minOf(a.length(), 3)) rf += a.optString(i).take(90) }
                DomProbe(o.optString("rs"), o.optString("vis"), o.optInt("bc", -1), o.optInt("tl", -1), o.optInt("iw"), o.optInt("ih"),
                    o.optInt("ah", -1), o.optInt("th", -1), o.optInt("fp", -1), o.optInt("fcp", -1), o.optInt("lt"), o.optInt("ltMax"),
                    o.optInt("err"), o.optInt("rej"), rf, o.optInt("hs") == 1, o.optInt("raf"), o.optInt("rafReq"), o.optInt("pt"),
                    o.optInt("js"), null)
            } catch (_: Exception) { null }
        }
    }
}

/** Colour statistics of a small downscaled copy of the window region under the WebView. */
data class PixelStats(val sampled: Int, val nonWhiteRatio: Double, val distinctBuckets: Int, val dominantRatio: Double) {
    companion object {
        /** [argb] are ARGB_8888 pixels. Buckets quantise each channel to 4 bits (4096 buckets). */
        fun from(argb: IntArray): PixelStats {
            if (argb.isEmpty()) return PixelStats(0, 0.0, 0, 1.0)
            val buckets = IntArray(4096)
            var nonWhite = 0
            for (p in argb) {
                val r = (p shr 16) and 0xff; val g = (p shr 8) and 0xff; val b = p and 0xff
                if (r < 244 || g < 244 || b < 244) nonWhite++
                buckets[((r shr 4) shl 8) or ((g shr 4) shl 4) or (b shr 4)]++
            }
            val distinct = buckets.count { it > 0 }
            return PixelStats(argb.size, nonWhite.toDouble() / argb.size, distinct, buckets.max().toDouble() / argb.size)
        }
    }
}

enum class UiVerdict(val bad: Boolean) {
    HEALTHY(false), LOADING(false), HIDDEN(false), UNKNOWN(false),
    /** The page did not answer a probe within the bound (renderer / JS thread stalled or gone). */
    JS_UNRESPONSIVE(true),
    /** The static shell has no laid-out content (tab bar / body empty): nothing for the user to see. */
    DOM_EMPTY(true),
    /** DOM exists but the renderer never reported a first paint. */
    NOT_PAINTED(true),
    /** A requested animation frame never ran although the page is visible: timers/rendering are paused. */
    NO_FRAMES(true),
    /** The renderer reports painted content but the real window pixels are one flat colour: compositor blank. */
    PAINTED_BLANK(true)
}

object UiHealthPolicy {
    const val MIN_TEXT_LEN = 20
    const val MIN_PIXELS = 400
    const val FLAT_RATIO = 0.995

    /**
     * [sinceRunStartMs] is the time since the current probe run started (page start / resume);
     * [pageFinished] is the native onPageFinished flag of THIS WebView instance.
     */
    fun classify(dom: DomProbe?, timedOut: Boolean, px: PixelStats?, sinceRunStartMs: Long, pageFinished: Boolean,
                 graceMs: Long = 45_000L): UiVerdict {
        val booting = !pageFinished && sinceRunStartMs < graceMs
        if (timedOut) return if (booting) UiVerdict.LOADING else UiVerdict.JS_UNRESPONSIVE
        val d = dom ?: return UiVerdict.UNKNOWN
        if (d.exception != null) return UiVerdict.UNKNOWN
        if (d.visibility != "visible") return UiVerdict.HIDDEN
        if ((d.readyState == "loading" || booting) && sinceRunStartMs < graceMs) return UiVerdict.LOADING
        if (d.bodyChildren <= 0 || d.tabBarH <= 0 || d.textLen < MIN_TEXT_LEN) return UiVerdict.DOM_EMPTY
        if (d.firstPaint < 0 && d.fcp < 0) return UiVerdict.NOT_PAINTED
        // Probe N schedules one animation frame; probe N+1 reports whether it ever ran.
        if (d.rafRequested >= 1 && d.rafFired < 1) return UiVerdict.NO_FRAMES
        if (px != null && px.sampled >= MIN_PIXELS && px.dominantRatio >= FLAT_RATIO) return UiVerdict.PAINTED_BLANK
        return UiVerdict.HEALTHY
    }
}

/**
 * Bounded recovery. A bad verdict must persist across [persistProbes] consecutive probes before anything happens;
 * the first action is SOFT (re-render: resume timers, relayout), the next is ONE reload; after that it stops and says
 * so. Every cap below is a hard bound, so no sequence of verdicts can produce an endless reload loop:
 *   - at most [maxSoftPerWindow] soft and [maxReloadsPerWindow] reloads per [windowMs];
 *   - at least [minSpacingMs] between actions;
 *   - at most [maxActionsPerProcess] actions in total (resets only with a new process).
 * A HEALTHY verdict clears the consecutive-bad count and restarts the escalation ladder.
 */
class RecoveryGovernor(
    private val windowMs: Long = 10 * 60_000L, private val maxSoftPerWindow: Int = 2,
    private val maxReloadsPerWindow: Int = 1, private val minSpacingMs: Long = 20_000L,
    private val persistProbes: Int = 2, private val maxActionsPerProcess: Int = 6
) {
    enum class Action { NONE, SOFT, RELOAD, EXHAUSTED }

    private var consecutiveBad = 0
    private var lastActionAt = Long.MIN_VALUE / 2
    private val softAt = ArrayDeque<Long>()
    private val reloadAt = ArrayDeque<Long>()
    private var total = 0
    private var exhaustedReportedAt = Long.MIN_VALUE / 2
    var lastBadVerdict: UiVerdict? = null; private set
    val totalActions: Int get() = total

    fun onVerdict(v: UiVerdict, nowMs: Long): Action {
        prune(nowMs)
        if (!v.bad) {
            if (v == UiVerdict.HEALTHY) { consecutiveBad = 0; softAt.clear() }   // a healthy screen restarts the ladder
            return Action.NONE
        }
        consecutiveBad++; lastBadVerdict = v
        if (consecutiveBad < persistProbes) return Action.NONE
        if (nowMs - lastActionAt < minSpacingMs) return Action.NONE
        val action = when {
            total >= maxActionsPerProcess -> Action.EXHAUSTED
            softAt.size < maxSoftPerWindow && reloadAt.isEmpty() -> Action.SOFT
            reloadAt.size < maxReloadsPerWindow -> Action.RELOAD
            else -> Action.EXHAUSTED
        }
        return when (action) {
            Action.SOFT -> { softAt.addLast(nowMs); lastActionAt = nowMs; total++; consecutiveBad = 0; Action.SOFT }
            Action.RELOAD -> { reloadAt.addLast(nowMs); lastActionAt = nowMs; total++; consecutiveBad = 0; Action.RELOAD }
            else -> if (nowMs - exhaustedReportedAt >= windowMs) { exhaustedReportedAt = nowMs; Action.EXHAUSTED } else Action.NONE
        }
    }

    private fun prune(nowMs: Long) {
        while (softAt.isNotEmpty() && nowMs - softAt.first() > windowMs) softAt.removeFirst()
        while (reloadAt.isNotEmpty() && nowMs - reloadAt.first() > windowMs) reloadAt.removeFirst()
    }
}

/**
 * Runs bounded health probes for the WebView of ONE Activity instance. Every callback re-checks [alive] and the
 * generation, so a probe that answers after onPause/onDestroy/a newer run is ignored and can never act on a dead or
 * replaced view. Stops probing after two consecutive HEALTHY probes (keeps the log short during ordinary use).
 */
class UiHealthMonitor(
    private val host: Host,
    private val governor: RecoveryGovernor = RecoveryGovernor(),
    private val probeDelaysMs: LongArray = longArrayOf(1_500L, 5_000L, 12_000L, 30_000L, 60_000L),
    private val probeTimeoutMs: Long = 4_000L,
    private val pixelTimeoutMs: Long = 2_000L
) {
    interface Host {
        fun now(): Long
        fun postDelayed(delayMs: Long, block: () -> Unit)
        fun evaluate(script: String, onResult: (String?) -> Unit)
        /** Downscaled pixels under the WebView, or null if unavailable. Must call back exactly once. */
        fun capturePixels(onResult: (PixelStats?) -> Unit)
        fun visibleAndFocused(): Boolean
        fun pageFinished(): Boolean
        /** Compact native view state for the log line (size, shown, attached, progress, ...). */
        fun viewState(): String
        fun stallSummary(): String = ""
        fun flushPageState(then: () -> Unit)
        fun softRecover()
        fun reload()
        fun log(message: String)
    }

    private var alive = true
    private var gen = 0
    private var runStartMs = 0L
    private var consecutiveHealthy = 0
    var lastVerdict: UiVerdict? = null; private set
    var probesLogged = 0; private set

    fun onPageStarted() = startRun("page_started")
    fun onPageFinished() = startRun("page_finished")
    fun onResumed() = startRun("resume")
    /** Cancels pending probes; late answers are ignored. */
    fun onPaused() { gen++ }
    fun destroy() { alive = false; gen++ }

    private fun startRun(reason: String) {
        if (!alive) return
        gen++
        val g = gen
        runStartMs = host.now(); consecutiveHealthy = 0
        schedule(0, g, reason)
    }

    private fun schedule(i: Int, g: Int, reason: String) {
        if (i >= probeDelaysMs.size) return
        val wait = probeDelaysMs[i] - (if (i > 0) probeDelaysMs[i - 1] else 0L)
        host.postDelayed(wait) { probe(i, g, reason) }
    }

    private fun probe(i: Int, g: Int, reason: String) {
        if (!alive || g != gen) return
        if (!host.visibleAndFocused()) { schedule(i + 1, g, reason); return }   // not on screen: nothing to judge yet
        val t0 = host.now()
        var answered = false
        host.postDelayed(probeTimeoutMs) {
            if (alive && g == gen && !answered) { answered = true; finish(i, g, reason, null, true, null, t0) }
        }
        host.evaluate(UiHealthScripts.PROBE) { raw ->
            if (!alive || g != gen || answered) return@evaluate
            answered = true
            val dom = DomProbe.parse(raw)
            var pixelDone = false
            host.postDelayed(pixelTimeoutMs) {
                if (alive && g == gen && !pixelDone) { pixelDone = true; finish(i, g, reason, dom, false, null, t0) }
            }
            host.capturePixels { px ->
                if (!alive || g != gen || pixelDone) return@capturePixels
                pixelDone = true
                finish(i, g, reason, dom, false, px, t0)
            }
        }
    }

    private fun finish(i: Int, g: Int, reason: String, dom: DomProbe?, timedOut: Boolean, px: PixelStats?, t0: Long) {
        if (!alive || g != gen) return
        val now = host.now()
        val verdict = UiHealthPolicy.classify(dom, timedOut, px, now - runStartMs, host.pageFinished())
        lastVerdict = verdict; probesLogged++
        host.log(line(i, reason, verdict, dom, timedOut, px, now - runStartMs, now - t0))
        val action = governor.onVerdict(verdict, now)
        when (action) {
            RecoveryGovernor.Action.SOFT -> { host.log("UI_RECOVERY: action=SOFT cause=$verdict total=${governor.totalActions}"); host.softRecover(); startRun("after_soft"); return }
            RecoveryGovernor.Action.RELOAD -> {
                host.log("UI_RECOVERY: action=RELOAD cause=$verdict total=${governor.totalActions}")
                // Restart probing ourselves: if the reload is a no-op nothing else would, and a real onPageStarted simply supersedes this run.
                host.flushPageState { if (alive) { host.reload(); startRun("after_reload") } }
                return
            }
            RecoveryGovernor.Action.EXHAUSTED -> host.log("UI_RECOVERY_EXHAUSTED: cause=${governor.lastBadVerdict} total=${governor.totalActions} (no further automatic action)")
            RecoveryGovernor.Action.NONE -> {}
        }
        if (verdict == UiVerdict.HEALTHY) { consecutiveHealthy++; if (consecutiveHealthy >= 2) return } else consecutiveHealthy = 0
        schedule(i + 1, g, reason)
    }

    private fun line(i: Int, reason: String, v: UiVerdict, d: DomProbe?, timedOut: Boolean, px: PixelStats?, sinceMs: Long, rttMs: Long): String {
        val dom = if (d == null) "dom=none" else if (d.exception != null) "dom=ex(${d.exception})" else
            "rs=${d.readyState} vis=${d.visibility} bc=${d.bodyChildren} tl=${d.textLen} tabbar=${d.tabBarH} active=${d.activeTabH} " +
                "inner=${d.innerW}x${d.innerH} fp=${d.firstPaint} fcp=${d.fcp} raf=${d.rafFired}/${d.rafRequested} " +
                "lt=${d.longTasks}/${d.longTaskMaxMs}ms err=${d.errors} rej=${d.rejections} hs=${if (d.docStartInstalled) 1 else 0} " +
                "pageNow=${d.pageNowMs}ms probeJs=${d.probeJsMs}ms" + (if (d.failedResources.isNotEmpty()) " failed=${d.failedResources.joinToString("|")}" else "")
        val pixel = if (px == null) "px=none" else "px=n${px.sampled}/nonwhite${"%.3f".format(px.nonWhiteRatio)}/colors${px.distinctBuckets}/dominant${"%.3f".format(px.dominantRatio)}"
        return "UI_HEALTH: verdict=$v reason=$reason probe=${i + 1} sinceStartMs=$sinceMs rttMs=$rttMs timedOut=$timedOut " +
            "$dom $pixel ${host.viewState()} ${host.stallSummary()}".trim()
    }
}
