package com.marketradar.app

import org.json.JSONObject

/**
 * b549 (Codex "b548 phone acceptance failed", 2 Dec 2026; revised after Codex's b549 review): a DIAGNOSTIC-ONLY
 * visible-screen health check for the WebView. It observes and logs. It never reloads, re-renders or otherwise acts on
 * the page: the first b549 draft carried an automatic recovery ladder, and the review showed that its budgets did not
 * span Activity recreation and that a deferred reload could outlive the lifecycle that requested it. With the root cause
 * unknown, an unproven generic recovery is a risk without a demonstrated benefit, so it was removed rather than patched.
 *
 * Why this exists. On 2 Dec the b548 candidate showed the native header over a completely white content area. The
 * log proved the page had booted (assets served 200, identity callback, "[ui-restore] ... tab=market"), so "the page
 * finished / the identity callback arrived" is NOT evidence that anything is visible. The exported log also ended
 * three minutes before the screenshot, so the white-screen moment itself was never captured. This class records, from
 * several independent signals, what the screen looks like and how it changes:
 *   - DOM:      is the static shell laid out (tab bar height, text length)?
 *   - app:      does the ACTIVE tab content have a box and text (shell paint is not application render)?
 *   - paint:    did the renderer report first-paint / first-contentful-paint (when the engine can say)?
 *   - frames:   did the animation frame requested by the PREVIOUS probe run since then? (progress between probes)
 *   - pixels:   do the real window pixels under the ACTIVE content area show anything but one flat colour?
 *   - JS:       does the page answer a probe at all within a bound?
 * Probing is windowed after each start/resume/focus and then continues at a low steady rate while the screen is on, so a
 * late blanking is observed in its own window; the user can also request one capture from a native menu item.
 *
 * Pure / Android-free: MainActivity supplies the [UiHealthMonitor.Host]. No page data, credentials, trade or Paper state is
 * read: the probe reads element sizes, text LENGTHS and timing counters only.
 */
object UiHealthScripts {
    /** Origin the document-start script is allowed on. */
    const val ORIGIN = "https://vivekashokan007-cloud.github.io"

    /**
     * Idempotent installer, shared by the document-start script and the probe (so the fallback is the SAME state, kept on
     * window, not a throwaway object). Bounded state in window.__mrHealth: long-task count/max, error and rejection
     * counters, the last three failed resources (URL without query/fragment, at most 90 chars), and the frame counters.
     * lazy=1 means it was installed by the first probe, so counters before that probe are not covered.
     */
    private val INSTALL = """
        function __mrInstall(lazy){
          if(window.__mrHealth)return window.__mrHealth;
          var h=window.__mrHealth={v:2,id:Math.random().toString(36).slice(2,8),lt:0,ltMax:0,err:0,rej:0,rf:[],raf:0,rafReq:0,lazy:lazy?1:0};
          try{new PerformanceObserver(function(l){l.getEntries().forEach(function(e){h.lt++;if(e.duration>h.ltMax)h.ltMax=Math.round(e.duration);});}).observe({type:'longtask',buffered:true});}catch(e){}
          addEventListener('error',function(e){h.err++;var t=e&&e.target;var u=t&&(t.src||t.href);if(u){h.rf.push(String(u).replace(/[?#].*${'$'}/,'').slice(0,90));if(h.rf.length>3)h.rf.shift();}},true);
          addEventListener('unhandledrejection',function(){h.rej++;});
          return h;
        }
    """

    /** Installed with WebViewCompat.addDocumentStartJavaScript BEFORE any page script. */
    val DOCUMENT_START = ("(function(){try{" + INSTALL + "__mrInstall(false);}catch(e){}})();").trimIndent()

    /**
     * Evaluated by the monitor. Returns one JSON string of numbers/short enums. It also schedules ONE
     * requestAnimationFrame; the NEXT probe reports the fired count, which the policy compares with what this probe
     * requested (progress BETWEEN probes, not "a frame ever ran").
     */
    val PROBE = ("(function(){try{" + INSTALL + """
          var t0=performance.now();var h=__mrInstall(true);var b=document.body;
          var act=document.querySelector('.tab-content.active');var bar=document.getElementById('tab-bar');
          var ar=act?act.getBoundingClientRect():null;var br=bar?bar.getBoundingClientRect():null;
          var prev=h.rafReq||0,fired=h.raf||0;h.rafReq=prev+1;
          try{requestAnimationFrame(function(){h.raf=(h.raf||0)+1;});}catch(e){}
          var p={};try{performance.getEntriesByType('paint').forEach(function(e){p[e.name]=Math.round(e.startTime);});}catch(e){}
          var ps=0;try{ps=(PerformanceObserver.supportedEntryTypes||[]).indexOf('paint')>=0?1:0;}catch(e){}
          return JSON.stringify({rs:document.readyState,vis:document.visibilityState,bc:b?b.childElementCount:-1,
            tl:b?(b.innerText||'').length:-1,iw:innerWidth,ih:innerHeight,
            ah:ar?Math.round(ar.height):-1,ax:ar?Math.round(ar.left):0,ay:ar?Math.round(ar.top):0,aw:ar?Math.round(ar.width):0,
            at:act?(act.innerText||'').length:-1,atab:act?String(act.id||'').slice(0,20):'',
            th:br?Math.round(br.height):-1,el:document.getElementsByTagName('*').length,
            fp:p['first-paint']===undefined?-1:p['first-paint'],
            fcp:p['first-contentful-paint']===undefined?-1:p['first-contentful-paint'],ps:ps,
            lt:h.lt||0,ltMax:h.ltMax||0,err:h.err||0,rej:h.rej||0,rf:h.rf||[],hs:h.lazy?0:1,
            raf:fired,rafReq:prev,doc:h.id||'',pt:Math.round(performance.now()),js:Math.round(performance.now()-t0)});
        }catch(e){return JSON.stringify({ex:String((e&&e.message)||e).slice(0,80)});}})()
    """).trimIndent()
}

/** One DOM/timing probe result. All numeric or short enums; [failedResources] holds at most three short resource paths. */
data class DomProbe(
    val readyState: String, val visibility: String, val bodyChildren: Int, val textLen: Int,
    val innerW: Int, val innerH: Int, val activeTabH: Int, val tabBarH: Int, val firstPaint: Int, val fcp: Int,
    val longTasks: Int, val longTaskMaxMs: Int, val errors: Int, val rejections: Int, val failedResources: List<String>,
    /** true: the document-start script was in place before the page's own scripts; false: the probe installed the state lazily. */
    val docStartInstalled: Boolean, val rafFired: Int, val rafRequested: Int, val pageNowMs: Int, val probeJsMs: Int,
    val exception: String?,
    val activeTextLen: Int = -1, val activeTab: String = "", val activeX: Int = 0, val activeY: Int = 0, val activeW: Int = 0,
    val elementCount: Int = -1,
    /** Whether the engine reports Paint Timing at all; without it "no first paint" is not evidence of anything. */
    val paintSupported: Boolean = true,
    /** Random per-document id from the page: two log lines with different ids describe different documents. */
    val docId: String = ""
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
                    o.optInt("js"), null,
                    activeTextLen = o.optInt("at", -1), activeTab = o.optString("atab").take(20), activeX = o.optInt("ax"),
                    activeY = o.optInt("ay"), activeW = o.optInt("aw"), elementCount = o.optInt("el", -1),
                    paintSupported = o.optInt("ps", 1) == 1, docId = o.optString("doc").take(12))
            } catch (_: Exception) { null }
        }
    }
}

/** A rectangle as fractions (0..1) of the WebView, so the native side maps it without knowing CSS pixels. */
data class Region(val left: Float, val top: Float, val right: Float, val bottom: Float)

/** Colour statistics of a small downscaled copy of the window region under the WebView. */
data class PixelStats(val sampled: Int, val nonWhiteRatio: Double, val distinctBuckets: Int, val dominantRatio: Double,
                      /** Centre colour (opaque ARGB) of the most common 4-bit-per-channel bucket. */
                      val dominantArgb: Int = 0, /** Native cost of the capture and statistics, for the monitor-cost account. */
                      val costMs: Long = 0L) {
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
            var top = 0
            for (i in buckets.indices) if (buckets[i] > buckets[top]) top = i
            val dom = (0xFF shl 24) or ((((top shr 8) and 0xf) * 17) shl 16) or ((((top shr 4) and 0xf) * 17) shl 8) or ((top and 0xf) * 17)
            return PixelStats(argb.size, nonWhite.toDouble() / argb.size, distinct, buckets[top].toDouble() / argb.size, dom)
        }
    }
}

/** What the previous scheduled probe of the same run left behind, so frame progress is judged BETWEEN probes. */
data class FrameBaseline(
    /** Frames requested up to and including the previous probe's own request: the next probe must report at least this many fired. */
    val requestedIncludingOwn: Int,
    /** The page's own clock at the previous probe; a smaller value now means the document was replaced (counters restarted). */
    val pageNowMs: Int
)

enum class UiVerdict(val abnormal: Boolean) {
    HEALTHY(false), LOADING(false), HIDDEN(false), UNKNOWN(false),
    /** The DOM looks fine but no pixel evidence exists: NOT verified visible. Never reported as HEALTHY. */
    DOM_OK_PIXELS_UNAVAILABLE(false),
    /** The page did not answer a probe within the bound (renderer / JS thread stalled or gone). */
    JS_UNRESPONSIVE(true),
    /** The static shell has no laid-out content (tab bar / body empty): nothing for the user to see. */
    DOM_EMPTY(true),
    /** DOM exists, the engine reports Paint Timing, and it never reported a first paint. */
    NOT_PAINTED(true),
    /** The animation frame requested by the previous probe did not run although the page is visible: rendering is stalled. */
    NO_FRAMES(true),
    /** Tab bar and body text exist (shell), but the active tab content has no box or no text: the application did not render. */
    SHELL_ONLY(true),
    /** DOM says the active content has text, but the real pixels of that area are one flat colour: compositor blank. */
    PAINTED_BLANK(true)
}

object UiHealthPolicy {
    const val MIN_TEXT_LEN = 20
    const val MIN_ACTIVE_TEXT = 10
    const val MIN_PIXELS = 400
    const val FLAT_RATIO = 0.995
    /** A frame requested by the previous probe is only expected after this much page time. */
    const val MIN_FRAME_GAP_MS = 1_000
    /** Smallest active-content area (CSS px per side) worth sampling on its own. */
    const val MIN_REGION_PX = 40

    /**
     * [sinceRunStartMs] is the time since the current probe run started (page start / resume);
     * [pageFinished] is the native onPageFinished flag of THIS WebView instance;
     * [prev] is the previous scheduled probe's frame baseline from the same run, or null (no frame judgement possible).
     */
    fun classify(dom: DomProbe?, timedOut: Boolean, px: PixelStats?, sinceRunStartMs: Long, pageFinished: Boolean,
                 prev: FrameBaseline? = null, graceMs: Long = 45_000L): UiVerdict {
        val booting = !pageFinished && sinceRunStartMs < graceMs
        if (timedOut) return if (booting) UiVerdict.LOADING else UiVerdict.JS_UNRESPONSIVE
        val d = dom ?: return UiVerdict.UNKNOWN
        if (d.exception != null) return UiVerdict.UNKNOWN
        if (d.visibility != "visible") return UiVerdict.HIDDEN
        if ((d.readyState == "loading" || booting) && sinceRunStartMs < graceMs) return UiVerdict.LOADING
        if (d.bodyChildren <= 0 || d.tabBarH <= 0 || d.textLen < MIN_TEXT_LEN) return UiVerdict.DOM_EMPTY
        // Missing Paint Timing support is "no evidence", not "not painted".
        if (d.paintSupported && d.firstPaint < 0 && d.fcp < 0) return UiVerdict.NOT_PAINTED
        // Progress between probes: the frame the previous probe requested must have run by now.
        if (prev != null && d.pageNowMs >= prev.pageNowMs && d.pageNowMs - prev.pageNowMs >= MIN_FRAME_GAP_MS &&
            d.rafFired < prev.requestedIncludingOwn) return UiVerdict.NO_FRAMES
        // Shell paint is not application render: the active tab must have a box and some text of its own.
        if (d.activeTabH <= 0 || d.activeTextLen < MIN_ACTIVE_TEXT) return UiVerdict.SHELL_ONLY
        // Missing pixel evidence is NOT proof that visible content was verified.
        if (px == null || px.sampled < MIN_PIXELS) return UiVerdict.DOM_OK_PIXELS_UNAVAILABLE
        if (px.dominantRatio >= FLAT_RATIO) return UiVerdict.PAINTED_BLANK
        return UiVerdict.HEALTHY
    }

    /** The active content area clipped to the viewport as fractions, or null when it is absent or too small to sample. */
    fun contentRegion(d: DomProbe): Region? {
        if (d.innerW <= 0 || d.innerH <= 0 || d.activeTabH <= 0 || d.activeW <= 0) return null
        val x0 = maxOf(d.activeX, 0); val x1 = minOf(d.activeX + d.activeW, d.innerW)
        val y0 = maxOf(d.activeY, 0); val y1 = minOf(d.activeY + d.activeTabH, d.innerH)
        if (x1 - x0 < MIN_REGION_PX || y1 - y0 < MIN_REGION_PX) return null
        return Region(x0.toFloat() / d.innerW, y0.toFloat() / d.innerH, x1.toFloat() / d.innerW, y1.toFloat() / d.innerH)
    }
}

/**
 * Runs bounded health probes for the WebView of ONE Activity instance and ONLY records what it sees. Every callback
 * re-checks [alive] and the generation, so a probe that answers after onPause/onDestroy/a newer run is ignored.
 *
 * Cadence: [probeDelaysMs] after every page start / resume / focus, then one probe every [steadyIntervalMs] for as long as
 * the screen is on, so a screen that blanks minutes after a healthy boot is observed in its own window. Logging is bounded:
 * every probe of the first window, every verdict change, every abnormal verdict for its first five repeats and every tenth
 * after that, and a heartbeat line every [heartbeatEvery] steady probes.
 *
 * [captureNow] is the explicit, capture-only native observation (a toolbar menu item, so it works when the page is white): it
 * neither reloads nor changes any view, and it is attached to the document and screen it was requested on (see its doc).
 */
class UiHealthMonitor(
    private val host: Host,
    private val probeDelaysMs: LongArray = longArrayOf(1_500L, 5_000L, 12_000L, 30_000L, 60_000L),
    private val steadyIntervalMs: Long = 60_000L,
    private val probeTimeoutMs: Long = 4_000L,
    private val pixelTimeoutMs: Long = 2_000L,
    private val heartbeatEvery: Int = 10,
    private val focusRerunSpacingMs: Long = 30_000L
) {
    interface Host {
        fun now(): Long
        fun postDelayed(delayMs: Long, block: () -> Unit)
        fun evaluate(script: String, onResult: (String?) -> Unit)
        /** Downscaled pixels of [region] (null: the whole view), or null if unavailable. Must call back exactly once. */
        fun capturePixels(region: Region?, onResult: (PixelStats?) -> Unit)
        fun visibleAndFocused(): Boolean
        fun pageFinished(): Boolean
        /** Compact native view state for the log line (size, shown, attached, progress, ...). */
        fun viewState(): String
        fun stallSummary(): String = ""
        fun log(message: String)
    }

    private var alive = true
    private var gen = 0
    /** Document generation: bumped by every main-frame page start. A capture is attached to the one it was requested in. */
    private var navGen = 0
    /** Lifecycle generation: bumped by pause. A capture does not outlive the screen it was requested on. */
    private var lifeGen = 0
    private var runStartMs = Long.MIN_VALUE / 2
    private var baseline: FrameBaseline? = null
    private var lastLogged: UiVerdict? = null
    private var sameInARow = 0
    private var steadyCount = 0
    var lastVerdict: UiVerdict? = null; private set
    var probesLogged = 0; private set
    var probesSent = 0; private set

    fun onPageStarted() { navGen++; startRun("page_started") }
    fun onPageFinished() = startRun("page_finished")
    fun onResumed() = startRun("resume")
    /** Window focus regained: re-run only if the last run is old enough (resume already starts one). */
    fun onFocused() { if (alive && host.now() - runStartMs >= focusRerunSpacingMs) startRun("focus") }
    /** Cancels pending probes; late answers are ignored. */
    fun onPaused() { gen++; lifeGen++; baseline = null }
    fun destroy() { alive = false; gen++; lifeGen++; navGen++; baseline = null }

    private fun startRun(reason: String) {
        if (!alive) return
        gen++
        val g = gen
        runStartMs = host.now(); baseline = null; steadyCount = 0
        schedule(0, g, reason)
    }

    private fun schedule(i: Int, g: Int, reason: String) {
        val wait = if (i < probeDelaysMs.size) probeDelaysMs[i] - (if (i > 0) probeDelaysMs[i - 1] else 0L) else steadyIntervalMs
        host.postDelayed(wait) { scheduled(i, g, reason) }
    }

    private fun scheduled(i: Int, g: Int, reason: String) {
        if (!alive || g != gen) return
        if (!host.visibleAndFocused()) { baseline = null; schedule(i + 1, g, reason); return }   // not on screen: nothing to judge
        runProbe({ alive && g == gen }) { dom, timedOut, px, t0 ->
            val now = host.now()
            val prev = baseline
            val verdict = UiHealthPolicy.classify(dom, timedOut, px, now - runStartMs, host.pageFinished(), prev)
            baseline = if (dom != null && dom.exception == null && !timedOut) FrameBaseline(dom.rafRequested + 1, dom.pageNowMs) else null
            lastVerdict = verdict
            record(verdict, i < probeDelaysMs.size, line(i + 1, reason, verdict, dom, timedOut, px, now - runStartMs, now - t0, prev))
            schedule(i + 1, g, reason)
        }
    }

    /**
     * One explicit, capture-only observation requested by the user from a NATIVE control (it must work when the page is white).
     * It never reloads, never touches an overlay and never alters the page or the run. It is attached to the document and
     * the lifecycle it was requested in, from the request through the DOM answer and the pixels: if a page start or a pause
     * intervenes at any stage it logs `CAPTURE_CANCELED` (with the stage and cause) instead of combining evidence from two
     * documents. [settleMs] lets a dismissing menu or dialog finish before the pixels are read. [onDone] receives the verdict
     * name or `CAPTURE_CANCELED`, for a native acknowledgement.
     */
    fun captureNow(reason: String, settleMs: Long = 0L, onDone: (String) -> Unit = {}) {
        if (!alive) return
        val nav = navGen; val life = lifeGen
        fun current() = nav == navGen && life == lifeGen
        fun canceled(stage: String) {
            val cause = if (nav != navGen) "navigation" else "lifecycle"
            probesLogged++
            host.log("UI_HEALTH: verdict=CAPTURE_CANCELED reason=capture:$reason stage=$stage cause=$cause (no verdict: evidence would span two documents or screens) ${host.viewState()}")
            onDone("CAPTURE_CANCELED")
        }
        val start = {
            if (alive) {
                if (!current()) canceled("settle") else runProbe({ alive }, ::current, ::canceled) { dom, timedOut, px, t0 ->
                    val now = host.now()
                    val verdict = UiHealthPolicy.classify(dom, timedOut, px, now - runStartMs, host.pageFinished(), null, graceMs = 0L)
                    lastVerdict = verdict
                    probesLogged++
                    host.log(line(0, "capture:$reason", verdict, dom, timedOut, px, now - runStartMs, now - t0, null))
                    onDone(verdict.name)
                }
            }
        }
        if (settleMs > 0L) host.postDelayed(settleMs) { start() } else start()
    }

    /**
     * [valid]: false silently drops the answer (destroyed / superseded scheduled run). [current] and [canceled] are for a
     * capture: after each asynchronous stage (DOM answer, timeout, pixel answer) a no-longer-current capture reports the stage
     * it was cancelled at and stops, so the DOM of one document is never classified together with the pixels of another.
     */
    private fun runProbe(valid: () -> Boolean, current: () -> Boolean = { true }, canceled: ((String) -> Unit)? = null,
                         done: (DomProbe?, Boolean, PixelStats?, Long) -> Unit) {
        probesSent++
        val t0 = host.now()
        var answered = false
        host.postDelayed(probeTimeoutMs) {
            if (valid() && !answered) {
                answered = true
                if (!current()) canceled?.invoke("dom") else done(null, true, null, t0)
            }
        }
        host.evaluate(UiHealthScripts.PROBE) { raw ->
            if (!valid() || answered) return@evaluate
            answered = true
            if (!current()) { canceled?.invoke("dom"); return@evaluate }
            val dom = DomProbe.parse(raw)
            if (dom == null || dom.exception != null || dom.visibility != "visible") { done(dom, false, null, t0); return@evaluate }
            var pixelDone = false
            host.postDelayed(pixelTimeoutMs) {
                if (valid() && !pixelDone) {
                    pixelDone = true
                    if (!current()) canceled?.invoke("pixels") else done(dom, false, null, t0)
                }
            }
            host.capturePixels(UiHealthPolicy.contentRegion(dom)) { px ->
                if (!valid() || pixelDone) return@capturePixels
                pixelDone = true
                if (!current()) canceled?.invoke("pixels") else done(dom, false, px, t0)
            }
        }
    }

    private fun record(verdict: UiVerdict, early: Boolean, text: String) {
        sameInARow = if (verdict == lastLogged) sameInARow + 1 else 1
        val transition = verdict != lastLogged
        lastLogged = verdict
        if (!early) steadyCount++
        val log = early || transition || (verdict.abnormal && (sameInARow <= 5 || sameInARow % 10 == 0)) ||
            (!verdict.abnormal && steadyCount % heartbeatEvery == 0)
        if (log) { probesLogged++; host.log(text) }
    }

    private fun line(n: Int, reason: String, v: UiVerdict, d: DomProbe?, timedOut: Boolean, px: PixelStats?, sinceMs: Long, rttMs: Long,
                     prev: FrameBaseline?): String {
        val dom = if (d == null) "dom=none" else if (d.exception != null) "dom=ex(${d.exception})" else
            "rs=${d.readyState} vis=${d.visibility} bc=${d.bodyChildren} tl=${d.textLen} tabbar=${d.tabBarH} " +
                "active=${d.activeTabH}/${d.activeTextLen}ch/${d.activeTab} el=${d.elementCount} inner=${d.innerW}x${d.innerH} " +
                "fp=${d.firstPaint} fcp=${d.fcp} ps=${if (d.paintSupported) 1 else 0} " +
                "frames=" + (if (prev == null) "unavail" else "${d.rafFired}/${prev.requestedIncludingOwn}") + " " +
                "lt=${d.longTasks}/${d.longTaskMaxMs}ms err=${d.errors} rej=${d.rejections} hs=${if (d.docStartInstalled) 1 else 0} " +
                "doc=${d.docId} pageNow=${d.pageNowMs}ms probeJs=${d.probeJsMs}ms" + (if (d.failedResources.isNotEmpty()) " failed=${d.failedResources.joinToString("|")}" else "")
        val pixel = if (px == null) "px=none" else "px=n${px.sampled}/nonwhite${"%.3f".format(px.nonWhiteRatio)}/colors${px.distinctBuckets}/" +
            "dominant${"%.3f".format(px.dominantRatio)}/rgb${"%06X".format(px.dominantArgb and 0xFFFFFF)}/capMs${px.costMs}"
        return "UI_HEALTH: verdict=$v reason=$reason probe=$n sinceStartMs=$sinceMs rttMs=$rttMs timedOut=$timedOut " +
            "$dom $pixel ${host.viewState()} ${host.stallSummary()}".trim()
    }
}
