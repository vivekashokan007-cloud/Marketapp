package com.marketradar.app

import android.Manifest
import android.content.ComponentCallbacks2
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.Rect
import android.graphics.Typeface
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.PixelCopy
import androidx.lifecycle.Lifecycle
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import java.io.File
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.app.DownloadManager
import android.net.Uri
import android.os.Environment
import android.view.Menu
import android.view.MenuItem
import android.view.ViewGroup.LayoutParams
import android.webkit.*
import android.widget.*
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.swiperefreshlayout.widget.SwipeRefreshLayout
import com.google.android.material.appbar.AppBarLayout
import com.google.android.material.appbar.MaterialToolbar
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.marketradar.app.util.LogBuffer
import okhttp3.*
import java.io.IOException
import org.json.JSONObject

class MainActivity : AppCompatActivity() {

    @Volatile private var evaluationRecoveryBusy=false
    private var evaluationRecoveryAction: String?=null
    @Volatile private var evaluationRecoverySnapshot: EvaluationRecoveryExport.Snapshot?=null
    @Volatile private var evaluationRecoveryUri: Uri?=null
    private val evaluationRecoveryAuth: androidx.activity.result.ActivityResultLauncher<Intent> = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.StartActivityForResult()
    ) { result ->
        val action=evaluationRecoveryAction
        evaluationRecoveryAction=null
        if(result.resultCode==android.app.Activity.RESULT_OK) {
            if(action=="export") evaluationRecoveryPicker.launch("MarketRadar_private_evidence_${System.currentTimeMillis()}.zip")
            else if(action=="clear") clearExportedEvaluationQuarantine()
        } else evaluationRecoveryBusy=false
    }
    private val evaluationRecoveryPicker: androidx.activity.result.ActivityResultLauncher<String> = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.CreateDocument("application/zip")
    ) { uri -> exportEvaluationEvidence(uri) }

    private fun recoveryIdle() {
        check(!MaintenancePriority.shouldYield()) { "MARKET_WORK_BUSY_RETRY_WHEN_IDLE" }
    }

    private fun authorizeEvaluationRecovery(action: String) {
        if(evaluationRecoveryBusy) return
        val keyguard=getSystemService(Context.KEYGUARD_SERVICE) as android.app.KeyguardManager
        if(!keyguard.isDeviceSecure) {
            Toast.makeText(this,"Set a device screen lock before exporting private evidence.",Toast.LENGTH_LONG).show()
            return
        }
        @Suppress("DEPRECATION")
        val intent=keyguard.createConfirmDeviceCredentialIntent("Private evidence recovery","Confirm device ownership")
        if(intent==null) return
        evaluationRecoveryBusy=true;evaluationRecoveryAction=action
        try { evaluationRecoveryAuth.launch(intent) }
        catch(e: Exception) { evaluationRecoveryBusy=false;evaluationRecoveryAction=null }
    }

    private fun showEvaluationRecovery() {
        MaterialAlertDialogBuilder(this)
            .setTitle("Evaluation evidence recovery")
            .setMessage("Export a private device archive and verify the saved bytes. It can contain evidence from multiple app accounts. Choose a private local folder; do not upload it as the current account's evidence. Pending checkpoints are never cleared here.")
            .setPositiveButton("Export and verify") { _,_ -> authorizeEvaluationRecovery("export") }
            .setNeutralButton("Close",null)
            .apply {
                if(evaluationRecoverySnapshot!=null && evaluationRecoveryUri!=null)
                    setNegativeButton("Clear exported quarantine") { _,_ ->
                        MaterialAlertDialogBuilder(this@MainActivity)
                            .setTitle("Clear verified quarantine?")
                            .setMessage("The saved archive will be read and checked again. Only unchanged quarantined items in that archive can be removed. All pending checkpoints remain.")
                            .setPositiveButton("Verify and clear") { _,_ -> authorizeEvaluationRecovery("clear") }
                            .setNegativeButton("Cancel",null).show()
                    }
            }.show()
    }

    private fun exportEvaluationEvidence(uri: Uri?) {
        if(uri==null) { evaluationRecoveryBusy=false;return }
        Thread({
            var snapshot: EvaluationRecoveryExport.Snapshot?=null
            val message=try {
                recoveryIdle()
                snapshot=EvaluationRecoveryExport.create(noBackupFilesDir,File(cacheDir,"evaluation-recovery"),::recoveryIdle)
                val saved=requireNotNull(snapshot)
                contentResolver.openOutputStream(uri,"wt")!!.use { out ->
                    saved.archive.inputStream().use { input ->
                        val b=ByteArray(64*1024)
                        while(true) {
                            recoveryIdle();val n=input.read(b);if(n<0) break
                            check(n>0);out.write(b,0,n)
                        }
                    }
                }
                contentResolver.openInputStream(uri)!!.use {
                    check(EvaluationRecoveryExport.verify(saved,it,::recoveryIdle)) { "EXPORT_READBACK_MISMATCH" }
                }
                evaluationRecoverySnapshot=saved;evaluationRecoveryUri=uri
                "Evidence archive saved and verified. No source evidence was removed."
            } catch(e: Exception) {
                "Export not verified: ${e.message?.take(100)}. Source evidence retained; do not use the partial file for cleanup."
            } finally {
                snapshot?.let { EvaluationRecoveryExport.releaseArchive(it) }
                evaluationRecoveryBusy=false
            }
            runOnUiThread { Toast.makeText(this,message,Toast.LENGTH_LONG).show() }
        },"evaluation-evidence-export").start()
    }

    private fun clearExportedEvaluationQuarantine() {
        val saved=evaluationRecoverySnapshot
        val uri=evaluationRecoveryUri
        if(saved==null || uri==null) { evaluationRecoveryBusy=false;return }
        Thread({
            val message=try {
                recoveryIdle()
                contentResolver.openInputStream(uri)!!.use {
                    check(EvaluationRecoveryExport.verify(saved,it,::recoveryIdle)) { "EXPORT_READBACK_MISMATCH" }
                }
                recoveryIdle()
                val count=EvaluationRecoveryExport.clearQuarantine(noBackupFilesDir,saved,saved.archiveHash,::recoveryIdle)
                evaluationRecoverySnapshot=null;evaluationRecoveryUri=null
                "Removed $count verified quarantine items. Pending checkpoints were retained."
            } catch(e: Exception) {
                "Cleanup incomplete: ${e.message?.take(100)}. Check the saved archive and cleanup log; pending checkpoints were retained."
            } finally { evaluationRecoveryBusy=false }
            runOnUiThread { Toast.makeText(this,message,Toast.LENGTH_LONG).show() }
        },"evaluation-evidence-cleanup").start()
    }

    // Stage 2 CI-2: SAF "create document" for the read-only research export.
    @Volatile private var researchExportIdentity: String? = null
    private val researchExportLauncher = registerForActivityResult(
        androidx.activity.result.contract.ActivityResultContracts.CreateDocument("application/zip")
    ) { uri -> onResearchExportUri(uri) }

    fun launchResearchExport(pwaIdentityJson: String?) {
        if (ResearchExport.running) return
        researchExportIdentity = pwaIdentityJson
        val name = "MarketRadar_research_m0_${ResearchCollector.sessionOf(System.currentTimeMillis())}_${System.currentTimeMillis()}.zip"
        try { researchExportLauncher.launch(name) } catch (t: Throwable) {
            deliverResearchExport(JSONObject().put("status", "FAILED_IO").put("stage", "picker").put("error", t.javaClass.simpleName))
        }
    }

    private fun researchBuildIdentity(): JSONObject {
        val id = JSONObject().put("app_id", BuildConfig.APPLICATION_ID).put("version_name", BuildConfig.VERSION_NAME)
            .put("version_code", BuildConfig.VERSION_CODE).put("brain_version_expected", BuildConfig.VERSION_NAME)
            .put("marketapp_source_head", BuildConfig.SOURCE_HEAD).put("build_type", BuildConfig.BUILD_TYPE)
        try {
            val pi = if (Build.VERSION.SDK_INT >= 28) packageManager.getPackageInfo(packageName, PackageManager.GET_SIGNING_CERTIFICATES)
                     else @Suppress("DEPRECATION") packageManager.getPackageInfo(packageName, PackageManager.GET_SIGNATURES)
            val sigs = if (Build.VERSION.SDK_INT >= 28) pi.signingInfo?.apkContentsSigners else @Suppress("DEPRECATION") pi.signatures
            id.put("signer_sha256", org.json.JSONArray((sigs ?: emptyArray()).map { M0Durable.sha256(it.toByteArray()) }))
        } catch (t: Throwable) { id.put("signer_sha256", "UNAVAILABLE:" + t.javaClass.simpleName) }
        val pwa = try { JSONObject(researchExportIdentity ?: "") } catch (_: Exception) { JSONObject().put("status", "NOT_PROVIDED") }
        return id.put("pwa", pwa)
    }

    private fun onResearchExportUri(uri: Uri?) {
        if (uri == null) { deliverResearchExport(JSONObject().put("status", "CANCELLED").put("partial_output", "NONE_WRITTEN").put("stage", "picker")); return }
        if (ResearchExport.running) return
        ResearchExport.running = true; ResearchExport.cancelRequested = false
        val identity = researchBuildIdentity()
        Thread({
            val r = try {
                ResearchExport.export(File(filesDir, ResearchCollector.DIR), File(cacheDir, "research_export_tmp"), identity,
                    System.currentTimeMillis(),
                    openSink = { contentResolver.openOutputStream(uri, "wt") ?: throw IOException("SINK_NULL") },
                    openReadback = { contentResolver.openInputStream(uri) ?: throw IOException("READBACK_NULL") })
            } catch (t: Throwable) { JSONObject().put("status", "FAILED_IO").put("error", t.javaClass.simpleName) }
            r.put("document", uri.toString())
            ResearchExport.lastResult = r
            ResearchExport.running = false
            deliverResearchExport(r)
        }, "m0-research-export").start()
    }

    private fun deliverResearchExport(r: JSONObject) {
        ResearchExport.lastResult = r
        runOnUiThread {
            try { webView.evaluateJavascript("window.m0OnResearchExportResult && window.m0OnResearchExportResult(" + JSONObject.quote(r.toString()) + ")", null) }
            catch (_: Throwable) {}
        }
    }

    companion object {
        private const val PREFS_NAME = "market_radar"
        private const val PREF_LAST_WEB_URL = "last_web_url"
    }

    private lateinit var webView: WebView
    private var mainFrameGateway: MainFrameNativeGateway?=null
    private fun installMainFrameGateway(view: WebView) {
        mainFrameGateway?.close()
        val gateway=MainFrameNativeGateway(view,NativeBridge(this))
        mainFrameGateway=gateway
        val installed=runCatching { gateway.install() }.getOrElse { gateway.close();false }
        if(!installed)
            Handler(Looper.getMainLooper()).post {
                Toast.makeText(this,"Update Android System WebView to use the protected app bridge.",Toast.LENGTH_LONG).show()
            }
    }
    private lateinit var swipeRefresh: SwipeRefreshLayout
    private lateinit var loadingOverlay: View
    private lateinit var errorView: View
    private lateinit var topProgressBar: ProgressBar

    private val APP_URL = "https://vivekashokan007-cloud.github.io/MarketVivi/"
    private val UPDATE_URL = "https://api.github.com/repos/vivekashokan007-cloud/Marketapp/releases/latest"
    private val PURPLE = Color.parseColor("#7B2FC4")
    private var lastNativeSyncElapsedMs = 0L
    private var isManualRefresh = false
    private var lastLoadFailedMainFrame = false
    private var webViewRendererGone = false
    private val client = OkHttpClient()
    /** b512: true only between onCreate's WebView setup and onDestroy; posted callbacks check it with instance identity. */
    @Volatile private var uiAlive = false
    /** b549: diagnostic-only visible-screen health probes and stall sampler for THIS instance's WebView (no automatic recovery). */
    private var uiHealth: UiHealthMonitor? = null
    private var stallWatchdog: UiStallWatchdog? = null
    private val stallTracker = StallTracker()
    @Volatile private var bridgeWindowUntilElapsed = 0L
    private var instanceSeq = 0
    private var createKind = LifecycleDiagnostics.CreateKind.FRESH_PROCESS_LAUNCH
    private var droppedUiCallbacks = 0
    /** b515: the current WebView document of THIS instance finished loading (reset on every onPageStarted). */
    private var pageFinishedThisInstance = false
    /** b553 W3: this instance's create id (LifecycleDiagnostics.newCreateId); also saved into the state Bundle. */
    private var createId = "none"
    private var pollReceiverRegistered = false
    private var restoreGeneration = RestoreWriteGate.activationGeneration
    /** b515 CANDIDATE-ONLY: non-null only when BuildConfig.PWA_CANDIDATE (candidate build type); null in debug/release. */
    @Volatile private var candidatePwa: CandidatePwaServer? = null
    /** b512 R2: retains a launch/onNewIntent tab until the PWA acknowledges it (Codex R1). */
    private val launchNav = LaunchNavigation(object : LaunchNavigation.Host {
        override fun evaluate(script: String, onResult: (String?) -> Unit) {
            postToLiveWebView("open_tab") { view -> view.evaluateJavascript(script) { r -> onResult(r) } }
        }
        override fun postDelayed(delayMs: Long, block: () -> Unit) {
            if (::webView.isInitialized) webView.postDelayed({ if (uiUsable()) block() }, delayMs)
        }
        override fun log(message: String) { LogBuffer.add('I', "MainActivity", "$message seq=$instanceSeq") }
    })

    /**
     * b512: every native->WebView callback goes through here. The target view is captured now and the block only runs
     * if this Activity is still alive AND that same view is still the current one, so a tick broadcast or update
     * response that lands after onDestroy (seen 21 Oct 10:00:49 and 10:25:52 IST) cannot touch a destroyed WebView.
     */
    fun deliverLegacyCloudWrite(id: String, json: String) {
        postToLiveWebView("legacy_cloud_write") { view ->
            view.evaluateJavascript("window.onLegacyCloudWriteResult && window.onLegacyCloudWriteResult(" +
                JSONObject.quote(id) + "," + JSONObject.quote(json) + ")", null)
        }
    }

    private fun postToLiveWebView(what: String, block: (WebView) -> Unit) {
        if (!::webView.isInitialized || !uiAlive) { dropUiCallback(what); return }
        val target = webView
        target.post {
            if (uiAlive && !isDestroyed && !webViewRendererGone && webView === target) block(target) else dropUiCallback(what)
        }
    }

    private fun dropUiCallback(what: String) {
        droppedUiCallbacks++
        if (droppedUiCallbacks <= 5) LogBuffer.add('I', "MainActivity",
            "UI_CALLBACK_DROPPED_DEAD_VIEW: what=$what seq=$instanceSeq count=$droppedUiCallbacks pid=${android.os.Process.myPid()}")
    }

    private fun uiUsable() = uiAlive && !isFinishing && !isDestroyed

    @Volatile private var isActivityResumed = false

    private val pollReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            if (intent?.action == CloudRecovery.ACTION_CHECKPOINT_ACTIVATED) {
                if (uiUsable()) reloadRestoredCheckpoint()
                return
            }
            val source = when (intent?.action) {
                PositionTickService.ACTION_POSITION_MARK_TICK -> "POSITION_MARK_TICK"
                PositionTickService.ACTION_PAPER_CLOSE_QUOTE_READY -> "PAPER_CLOSE_QUOTE_READY"
                else -> "POLL_TICK"
            }
            val recvMs = System.currentTimeMillis()
            val recvMonoMs = android.os.SystemClock.elapsedRealtime()
            val slot = intent?.getStringExtra(BnfDecisionDelivery.EXTRA_SLOT).orEmpty()
            val decisionId = intent?.getStringExtra(BnfDecisionDelivery.EXTRA_DECISION_ID).orEmpty()
            val cutoffMs = intent?.getLongExtra(BnfDecisionDelivery.EXTRA_CUTOFF_MS, 0L) ?: 0L
            val signalKind = intent?.getStringExtra(BnfDecisionDelivery.EXTRA_SIGNAL_KIND).orEmpty()
            val signalSentMonoMs = intent?.getLongExtra(BnfDecisionDelivery.EXTRA_SIGNAL_SENT_MONO_MS, 0L) ?: 0L
            val sigToRecvMs = if (signalSentMonoMs > 0L && recvMonoMs >= signalSentMonoMs) recvMonoMs - signalSentMonoMs else -1L
            val meta = "source=$source slot=$slot decision_id=$decisionId signal_kind=$signalKind cutoff_ms=$cutoffMs " +
                "recv_ms=$recvMs recv_mono_ms=$recvMonoMs sig_to_recv_ms=$sigToRecvMs " +
                "activity_seq=$instanceSeq ui_alive=$uiAlive is_resumed=$isActivityResumed"
            LogBuffer.add('I', "MainActivity", "BROADCAST_RECEIVED: $meta")
            if (!::webView.isInitialized) return

            val data = intent?.getStringExtra("data")

            postToLiveWebView("broadcast_$source") { webView ->
                val jsCallMonoMs = android.os.SystemClock.elapsedRealtime()
                if (data != null) {
                    // Legacy data-bearing tick path; current service ticks usually trigger native pull sync.
                    val escaped = data
                        .replace("\\", "\\\\")
                        .replace("'", "\\'")
                        .replace("\n", "")
                        .replace("\r", "")
                    LogBuffer.add('I', "MainActivity", "EVALUATE_JS_CALLED: has_data=true $meta js_call_mono_ms=$jsCallMonoMs")
                    webView.evaluateJavascript(
                        "(function(){ if(typeof syncFromNative==='function') syncFromNative('$escaped'); else console.warn('[APK] syncFromNative not found'); })()",
                        null
                    )
                    lastNativeSyncElapsedMs = android.os.SystemClock.elapsedRealtime()
                } else {
                    // Brain failed or no data, but still wake the UI to refresh poll badge
                    LogBuffer.add('I', "MainActivity", "EVALUATE_JS_CALLED: has_data=false $meta js_call_mono_ms=$jsCallMonoMs")
                    webView.evaluateJavascript(
                        "(function(){ if(typeof syncFromNative==='function') syncFromNative(null); })()",
                        null
                    )
                    lastNativeSyncElapsedMs = android.os.SystemClock.elapsedRealtime()
                }
            }
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        EvaluationRecoveryExport.sweepOnLaunch(File(cacheDir,"evaluation-recovery"))
        if (!CloudRecovery.canOpen(applicationContext)) {
            startActivity(Intent(this, CloudSetupActivity::class.java))
            finish()
            return
        }
        LifecycleDiagnostics.onActivityCreate(savedInstanceState != null, MarketRadarApp.PROCESS_START_UUID).let { (seq, kind) ->
            instanceSeq = seq; createKind = kind
        }
        createId = LifecycleDiagnostics.newCreateId()
        LogBuffer.add(
            'I',
            "MainActivity",
            "ACTIVITY_CREATE: restored=${savedInstanceState != null} kind=$createKind seq=$instanceSeq taskId=$taskId pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID} " +
                LifecycleDiagnostics.createIdentity(System.identityHashCode(this), createId,
                    savedInstanceState?.getString(LifecycleDiagnostics.SAVED_CREATE_ID), intent?.action, intent?.flags ?: 0,
                    intent?.hasExtra("openTab") == true, isTaskRoot)
        )
        // b515 CANDIDATE-ONLY: bundled, hash-verified PWA served on the production origin. Compile-time false in debug/release.
        if (BuildConfig.PWA_CANDIDATE) setUpCandidatePwa(savedInstanceState != null)
        // Request notification permission (Android 13+)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(
                    this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1001
                )
            }
        }

        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutParams = LayoutParams(MATCH_PARENT, MATCH_PARENT)
            fitsSystemWindows = true
            setBackgroundColor(Color.WHITE)
        }

        // ── 0. Material 3 Top Bar ─────────────────────────────────────────
        val appBarLayout = AppBarLayout(this).apply {
            layoutParams = LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT)
            elevation = 0f
            setBackgroundColor(Color.WHITE)
        }

        val toolbar = MaterialToolbar(this).apply {
            title = "Market Radar"
            setTitleTextColor(PURPLE)
            setBackgroundColor(Color.WHITE)
            
            // Add Settings Icon
            val settingsItem = menu.add(Menu.NONE, 1, Menu.NONE, "Settings")
            menu.add(Menu.NONE, 2, Menu.NONE, "Cloud backup / recovery")
            menu.add(Menu.NONE, 5, Menu.NONE, "Evaluation evidence recovery")
            menu.add(Menu.NONE, 3, Menu.NONE, "Capture screen diagnostics")   // b549: native, so it works when the page is white
            if (BuildConfig.PWA_CANDIDATE) menu.add(Menu.NONE, 4, Menu.NONE, "Synchronized shadow capture (research)")
            settingsItem.setIcon(android.R.drawable.ic_menu_preferences)
            settingsItem.setShowAsAction(MenuItem.SHOW_AS_ACTION_ALWAYS)
            
            setOnMenuItemClickListener { item ->
                if (item.itemId == 5) {
                    showEvaluationRecovery()
                    return@setOnMenuItemClickListener true
                }
                if (item.itemId == 4 && BuildConfig.PWA_CANDIDATE) {
                    showSynchronizedShadowCaptureDialog()
                    return@setOnMenuItemClickListener true
                }
                if (item.itemId == 3) {
                    // Capture-only: no reload, no overlay change. The 400 ms lets the dismissing menu finish before pixels are read.
                    uiHealth?.captureNow("menu", 400L) { r ->
                        if (uiAlive) Toast.makeText(this@MainActivity, "Screen diagnostics logged: $r", Toast.LENGTH_SHORT).show()
                    }
                    return@setOnMenuItemClickListener true
                }
                if (item.itemId == 2) {
                    startActivity(Intent(this@MainActivity, CloudSetupActivity::class.java)
                        .putExtra(CloudSetupActivity.EXTRA_MANUAL_OPEN, true))
                    return@setOnMenuItemClickListener true
                }
                if (item.itemId == 1) {
                    showVersionDialog()
                    true
                } else false
            }
        }
        if (BuildConfig.PWA_CANDIDATE) {   // b515 CANDIDATE-ONLY: the candidate visibly identifies itself
            toolbar.title = "Market Radar CANDIDATE b${BuildConfig.VERSION_CODE}"
            toolbar.subtitle = "native ${BuildConfig.SOURCE_HEAD.take(8)} · pwa ${BuildConfig.PWA_SOURCE_HEAD.take(8)}" +
                if (candidatePwa?.verified == true) "" else " · BUNDLE ERROR"
            toolbar.setSubtitleTextColor(PURPLE)
        }
        appBarLayout.addView(toolbar)
        container.addView(appBarLayout)

        // ── 1. WebView & Refresh — fills remaining space ──────────────────
        webView = WebView(this).apply {
            LogBuffer.add(
                'I',
                "MainActivity",
                "WEBVIEW_CREATE: hostPid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID} rendererPid=unavailable_public_api"
            )
            layoutParams = LayoutParams(MATCH_PARENT, MATCH_PARENT)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.databaseEnabled = true
            settings.cacheMode = WebSettings.LOAD_DEFAULT
            settings.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            settings.allowFileAccess = false
            settings.allowContentAccess = false
            settings.userAgentString = settings.userAgentString + " MarketRadarApp/2.1"
            settings.setSupportZoom(false)
            settings.loadWithOverviewMode = true
            settings.useWideViewPort = true

            // b549: installed BEFORE any page script (and before restoreState/loadUrl). Bounded counters only.
            val docStart = runCatching { WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT) }.getOrDefault(false)
            if (docStart) {
                runCatching { WebViewCompat.addDocumentStartJavaScript(this, UiHealthScripts.DOCUMENT_START, setOf(UiHealthScripts.ORIGIN)) }
                    .onFailure { LogBuffer.add('W', "MainActivity", "UI_HEALTH_DOCSTART_FAILED: ${it.javaClass.simpleName}") }
            }
            LogBuffer.add('I', "MainActivity", "UI_HEALTH_ENABLED: docStart=${if (docStart) "supported" else "unsupported"} api=${Build.VERSION.SDK_INT} seq=$instanceSeq")

            webViewClient = object : WebViewClient() {
                override fun shouldOverrideUrlLoading(
                    view: WebView?, request: WebResourceRequest?
                ) = request?.isForMainFrame != true || !TrustedPwaRoute.permits(request?.url?.toString())

                // b515 CANDIDATE-ONLY hook: candidatePwa is null outside the candidate build type, so debug/release
                // always take super (null = normal network loading), exactly as before this override existed.
                override fun shouldInterceptRequest(view: WebView?, request: WebResourceRequest?): WebResourceResponse? {
                    if (request?.isForMainFrame == true && !TrustedPwaRoute.permits(request.url.toString()))
                        return WebResourceResponse("text/plain", "UTF-8", java.io.ByteArrayInputStream(ByteArray(0)))
                    return candidatePwa?.intercept(request, instanceSeq, "$createKind") ?: super.shouldInterceptRequest(view, request)
                }

                override fun onPageStarted(view: WebView?, url: String?, favicon: android.graphics.Bitmap?) {
                    super.onPageStarted(view, url, favicon)
                    mainFrameGateway?.pageStarted(url)
                    if (!TrustedPwaRoute.permits(url)) {
                        view?.removeJavascriptInterface("AndroidBridge")
                        view?.stopLoading()
                        return
                    }
                    errorView.visibility = View.GONE
                    lastLoadFailedMainFrame = false
                    pageFinishedThisInstance = false
                    injectNativeBridge()
                    bridgeWindowUntilElapsed = android.os.SystemClock.elapsedRealtime() + 30_000L
                    uiHealth?.onPageStarted()
                }

                override fun onPageFinished(view: WebView?, url: String?) {
                    super.onPageFinished(view, url)
                    if (!TrustedPwaRoute.permits(url)) return
                    swipeRefresh.isRefreshing = false
                    hideSplashAfterDelay()
                    errorView.visibility = View.GONE
                    lastLoadFailedMainFrame = false
                    persistCurrentWebUrl(url)
                    injectNativeBridge()
                    pageFinishedThisInstance = true
                    launchNav.onPageFinished()
                    uiHealth?.onPageFinished()
                    LogBuffer.add('I', "MainActivity",
                        "BOOT_CARD_SYNC: phase=page_finished seq=$instanceSeq mono_ms=${android.os.SystemClock.elapsedRealtime()} create_kind=$createKind ui_alive=$uiAlive is_resumed=$isActivityResumed")

                    // Check if web app version changed since last load
                    view?.evaluateJavascript(
                        "(function() { var s = document.querySelector('script[src*=\"app.js\"]'); return s ? s.getAttribute('src') : ''; })()"
                    ) { result ->
                        val version = result.replace("\"", "").trim()
                        // b515 CANDIDATE-ONLY: the candidate never records or announces a web "update"; it logs identity instead.
                        if (BuildConfig.PWA_CANDIDATE) logCandidatePage(view, url, version)
                        else if (version.isNotEmpty()) checkVersionUpdate(version)
                    }
                }

                override fun onReceivedError(
                    view: WebView?, request: WebResourceRequest?, error: WebResourceError?
                ) {
                    super.onReceivedError(view, request, error)
                    if (request?.isForMainFrame == true) {
                        lastLoadFailedMainFrame = true
                        swipeRefresh.isRefreshing = false
                        loadingOverlay.visibility = View.GONE
                        errorView.visibility = View.VISIBLE
                    }
                }

                override fun onReceivedHttpError(
                    view: WebView?, request: WebResourceRequest?, errorResponse: WebResourceResponse?
                ) {
                    super.onReceivedHttpError(view, request, errorResponse)
                    if (request?.isForMainFrame == true && (errorResponse?.statusCode ?: 0) >= 500) {
                        lastLoadFailedMainFrame = true
                        loadingOverlay.visibility = View.GONE
                        errorView.visibility = View.VISIBLE
                    }
                }

                override fun onRenderProcessGone(
                    view: WebView?,
                    detail: RenderProcessGoneDetail?
                ): Boolean {
                    val didCrash = detail?.didCrash() ?: false
                    val priority = detail?.rendererPriorityAtExit() ?: -1
                    LogBuffer.add(
                        'E',
                        "MainActivity",
                        "WEBVIEW_RENDERER_GONE: didCrash=$didCrash priority=$priority activityFinishing=$isFinishing pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}"
                    )
                    persistCurrentWebUrl(view?.url)
                    mainFrameGateway?.close()
                    webViewRendererGone = true
                    uiAlive = false
                    launchNav.onUiLost()
                    LifecycleDiagnostics.markRendererRecovery()
                    view?.let { deadView ->
                        (deadView.parent as? ViewGroup)?.removeView(deadView)
                        deadView.destroy()
                    }
                    if (!isFinishing && !isDestroyed) {
                        recreate()
                    }
                    return true
                }
            }

            webChromeClient = object : WebChromeClient() {
                override fun onProgressChanged(view: WebView?, newProgress: Int) {
                    topProgressBar.progress = newProgress
                    topProgressBar.visibility = if (newProgress < 100) View.VISIBLE else View.GONE
                }

                override fun onConsoleMessage(consoleMessage: ConsoleMessage?): Boolean {
                    val msg = consoleMessage ?: return super.onConsoleMessage(consoleMessage)
                    val level = when (msg.messageLevel()) {
                        ConsoleMessage.MessageLevel.ERROR -> 'E'
                        ConsoleMessage.MessageLevel.WARNING -> 'W'
                        ConsoleMessage.MessageLevel.DEBUG -> 'D'
                        else -> 'I'
                    }
                    LogBuffer.add(
                        level,
                        "WebViewJS",
                        "${msg.sourceId()}:${msg.lineNumber()} ${msg.message()}"
                    )
                    return super.onConsoleMessage(consoleMessage)
                }

                override fun onJsAlert(
                    view: WebView?, url: String?, message: String?, result: JsResult?
                ): Boolean {
                    Toast.makeText(this@MainActivity, message, Toast.LENGTH_SHORT).show()
                    result?.confirm()
                    return true
                }

                override fun onJsConfirm(
                    view: WebView?, url: String?, message: String?, result: JsResult?
                ): Boolean {
                    MaterialAlertDialogBuilder(this@MainActivity)
                        .setMessage(message ?: "")
                        .setPositiveButton("OK") { _, _ -> result?.confirm() }
                        .setNegativeButton("Cancel") { _, _ -> result?.cancel() }
                        .setOnCancelListener { result?.cancel() }
                        .show()
                    return true
                }
            }

            installMainFrameGateway(this)

            // GAP 5: Handle downloads (Excel export)
            setDownloadListener { url, userAgent, contentDisposition, mimeType, contentLength ->
                try {
                    val request = DownloadManager.Request(Uri.parse(url)).apply {
                        setMimeType(mimeType)
                        addRequestHeader("User-Agent", userAgent)
                        setDescription("Downloading Market Radar Export...")
                        setTitle("MarketRadar_Export.xlsx")
                        setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                        setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, "MarketRadar_Export.xlsx")
                    }
                    val dm = getSystemService(DOWNLOAD_SERVICE) as DownloadManager
                    dm.enqueue(request)
                    Toast.makeText(this@MainActivity, "Downloading to Downloads folder...", Toast.LENGTH_SHORT).show()
                } catch (e: Exception) {
                    Toast.makeText(this@MainActivity, "Download failed: ${e.message}", Toast.LENGTH_LONG).show()
                }
            }
        }

        // ── 2. Thin top progress bar (like Chrome's loading bar) ───────────
        topProgressBar = ProgressBar(
            this, null, android.R.attr.progressBarStyleHorizontal
        ).apply {
            layoutParams = FrameLayout.LayoutParams(MATCH_PARENT, dp(3)).apply {
                gravity = Gravity.TOP
            }
            max = 100
            progressTintList = ColorStateList.valueOf(PURPLE)
            progressBackgroundTintList = ColorStateList.valueOf(Color.TRANSPARENT)
            visibility = View.GONE
        }

        // ── 3. Loading overlay (splash) ────────────────────────────────────
        loadingOverlay = LinearLayout(this).apply {
            layoutParams = FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT)
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.WHITE)

            // App name
            addView(TextView(this@MainActivity).apply {
                text = "Market Radar"
                textSize = 24f
                setTypeface(typeface, Typeface.BOLD)
                setTextColor(PURPLE)
                gravity = Gravity.CENTER
                layoutParams = LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply {
                    bottomMargin = dp(20)
                }
            })

            // Circular spinner
            addView(ProgressBar(this@MainActivity).apply {
                isIndeterminate = true
                indeterminateTintList = ColorStateList.valueOf(PURPLE)
                layoutParams = LinearLayout.LayoutParams(dp(48), dp(48)).apply {
                    gravity = Gravity.CENTER_HORIZONTAL
                    bottomMargin = dp(16)
                }
            })

            // Subtitle
            addView(TextView(this@MainActivity).apply {
                text = "Loading market data..."
                textSize = 14f
                setTextColor(Color.parseColor("#888888"))
                gravity = Gravity.CENTER
            })
        }

        // ── 4. Error view ──────────────────────────────────────────────────
        errorView = LinearLayout(this).apply {
            layoutParams = FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT)
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(Color.WHITE)
            setPadding(dp(32), 0, dp(32), 0)
            visibility = View.GONE

            addView(TextView(this@MainActivity).apply {
                text = "No internet connection"
                textSize = 18f
                setTypeface(typeface, Typeface.BOLD)
                setTextColor(Color.parseColor("#333333"))
                gravity = Gravity.CENTER
                layoutParams = LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply {
                    bottomMargin = dp(8)
                }
            })

            addView(TextView(this@MainActivity).apply {
                text = "Check your connection and try again"
                textSize = 14f
                setTextColor(Color.parseColor("#888888"))
                gravity = Gravity.CENTER
                layoutParams = LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply {
                    bottomMargin = dp(28)
                }
            })

            addView(Button(this@MainActivity).apply {
                text = "Retry"
                backgroundTintList = ColorStateList.valueOf(PURPLE)
                setTextColor(Color.WHITE)
                layoutParams = LinearLayout.LayoutParams(dp(160), WRAP_CONTENT).apply {
                    gravity = Gravity.CENTER_HORIZONTAL
                }
                setOnClickListener {
                    errorView.visibility = View.GONE
                    loadingOverlay.visibility = View.VISIBLE
                    webView.reload()
                }
            })
        }

        swipeRefresh = SwipeRefreshLayout(this).apply {
            layoutParams = FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT)
            setColorSchemeColors(PURPLE)
            setOnRefreshListener {
                isManualRefresh = true
                Toast.makeText(this@MainActivity,
                    if (BuildConfig.PWA_CANDIDATE) "Candidate: reloading bundled PWA" else "Checking for updates...", Toast.LENGTH_SHORT).show()
                webView.reload()
            }
            addView(webView)
        }

        container.addView(swipeRefresh)
        container.addView(topProgressBar)
        container.addView(loadingOverlay)
        container.addView(errorView)
        setContentView(container)
        createUiHealth()
        // post-b549 correction: warm the research-collector status snapshot off the UI thread (async, single-flight) so the PWA's first
        // read at boot is a cached read, not disk work on the bridge thread.
        runCatching { ResearchStatusCache.requestRefresh(File(filesDir, ResearchCollector.DIR)) }

        // b105: Copy ML model files from assets to internal storage on install/update
        // Python reads from filesDir — assets are read-only and not directly accessible
        val mlPrefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val currentVersionCode = BuildConfig.VERSION_CODE
        val lastMLCopyVersion = mlPrefs.getInt("ml_copy_version", -1)
        if (lastMLCopyVersion != currentVersionCode) {
            listOf("ml_model.json", "temporal_model.json", "backtest_trades.csv", "teacher_table_stage2a.json").forEach { filename ->
                try {
                    val dest = File(filesDir, filename)
                    
                    // MA7: backtest_trades.csv is static baseline data, always overwrite.
                    // ml_model.json and temporal_model.json are TRAINED state — preserve if they exist.
                    val shouldCopy = when (filename) {
                        "backtest_trades.csv", "teacher_table_stage2a.json" -> true  // always refresh measured baselines
                        else -> !dest.exists() || dest.length() == 0L  // only copy models if missing
                    }
                    
                    if (shouldCopy) {
                        assets.open(filename).use { input ->
                            dest.outputStream().use { output -> input.copyTo(output) }
                        }
                        android.util.Log.i("MainActivity", "ML: copied $filename (v$currentVersionCode)")
                    } else {
                        android.util.Log.i("MainActivity", "ML: preserved existing $filename (trained state)")
                    }
                } catch (e: Exception) {
                    android.util.Log.w("MainActivity", "ML: could not copy $filename: ${e.message}")
                }
            }
            mlPrefs.edit().putInt("ml_copy_version", currentVersionCode).apply()
        }

        // b105: Cancel any stale 11 PM alarm from previous APK (auto-schedule removed)
        MarketMLService.cancelNightlyTraining(this)

        // Restore WebView state on rotation/process restart, otherwise load fresh
        val webStateRestored = savedInstanceState != null &&
            savedInstanceState.getBoolean("trusted_pwa_web_state_v1", false) &&
            webView.restoreState(savedInstanceState) != null
        if (!webStateRestored) {
            webView.loadUrl(restoredWebUrl())
        }
        LogBuffer.add('I', "MainActivity", "WEBVIEW_STATE: createId=$createId restored=$webStateRestored url=${webView.url.orEmpty()}")

        // b512: on a re-creation from saved state the launch intent was already handled; re-applying its openTab
        // would override the screen the user was on. New intents still arrive through onNewIntent.
        if (savedInstanceState == null) handleIntent(intent)
        else LogBuffer.add('I', "MainActivity", "ACTIVITY_INTENT_NOT_REAPPLIED: kind=$createKind seq=$instanceSeq")

        // Refresh on both the five-minute Brain cycle and each accepted 60-second
        // P1 position mark. P1 does not make execution decisions; this only lets
        // the WebView render its verified Paper valuation without a five-minute lag.
        val filter = IntentFilter("com.marketradar.POLL_TICK").apply {
            addAction(PositionTickService.ACTION_POSITION_MARK_TICK)
            addAction(PositionTickService.ACTION_PAPER_CLOSE_QUOTE_READY)
            addAction(CloudRecovery.ACTION_CHECKPOINT_ACTIVATED)
        }
        // M1: in-app broadcasts only. All senders (MarketWatchService POLL_TICK,
        // PositionTickService mark/close-quote) are same-app, so NOT_EXPORTED still
        // receives them. Other apps can no longer inject `data` into the WebView.
        uiAlive = true
        launchNav.onUiReady()   // b512 R2: deliver a cold-launch openTab now that the view is live (retried until the PWA acks)
        if (!pollReceiverRegistered) {   // b515: exactly one receiver per Activity instance
            ContextCompat.registerReceiver(this, pollReceiver, filter, ContextCompat.RECEIVER_NOT_EXPORTED)
            pollReceiverRegistered = true
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) webView.goBack() else moveTaskToBack(true)
            }
        })
    }

    override fun onNewIntent(intent: Intent?) {
        super.onNewIntent(intent)
        handleIntent(intent)
    }

    private fun handleIntent(intent: Intent?) {
        val rawTab = intent?.getStringExtra("openTab")
        if (rawTab != null) {
            // MA14: only allow alphanumeric + underscore in tab names
            val safeTab = rawTab.filter { it.isLetterOrDigit() || it == '_' }
            if (safeTab.isNotEmpty() && safeTab == rawTab) {
                launchNav.request(safeTab, "intent")   // only the tab name is retained; never any trade/broker action
            } else {
                android.util.Log.w("MainActivity", "Rejected unsafe openTab: $rawTab")
            }
        }
    }

    private fun checkVersionUpdate(currentVersion: String) {
        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val lastVersion = prefs.getString("last_version", null)
        if (lastVersion == null) {
            // First install — store silently
            prefs.edit().putString("last_version", currentVersion).apply()
        } else if (lastVersion != currentVersion) {
            Toast.makeText(this, "✓ Updated to latest version", Toast.LENGTH_SHORT).show()
            prefs.edit().putString("last_version", currentVersion).apply()
        } else if (isManualRefresh) {
            Toast.makeText(this, "✓ Already up to date", Toast.LENGTH_SHORT).show()
        }
        isManualRefresh = false
    }

    /**
     * b515 CANDIDATE-ONLY: process-wide verification of the bundled bytes (once per process = cold boot), identity logged
     * for EVERY Activity instance (cold boot and restored/re-created state). Also routes service-worker fetches through
     * the same interceptor so a lingering worker cannot fetch live runtime bytes. Clears nothing.
     */
    private fun setUpCandidatePwa(restored: Boolean) {
        val server = CandidatePwaServer.obtain(this)
        candidatePwa = server
        val seq = instanceSeq
        val kind = "$createKind"
        server.identityLines(seq, kind, restored).forEach { LogBuffer.add(if (server.verified) 'I' else 'E', "MainActivity", it) }
        runCatching {
            ServiceWorkerController.getInstance().setServiceWorkerClient(object : ServiceWorkerClient() {
                override fun shouldInterceptRequest(request: WebResourceRequest): WebResourceResponse? =
                    server.intercept(request, seq, kind, "service_worker")
            })
        }.onFailure { LogBuffer.add('W', "MainActivity", "PWA_CANDIDATE_SW_CLIENT: unavailable ${it.javaClass.simpleName} seq=$seq") }
        if (!server.verified) Toast.makeText(this, "CANDIDATE bundle verification FAILED: see log", Toast.LENGTH_LONG).show()
    }

    /** b515 CANDIDATE-ONLY: what the finished page actually runs (script src, PWA identity, SW control). Log only; no prefs written. */
    private fun logCandidatePage(view: WebView?, url: String?, appJsSrc: String) {
        val seq = instanceSeq
        view?.evaluateJavascript(
            "(function(){try{var id=(typeof M0_PWA_IDENTITY!=='undefined')?JSON.stringify(M0_PWA_IDENTITY):'none';" +
                "var sw=(navigator.serviceWorker&&navigator.serviceWorker.controller)?'controlled':'none';return id+'|'+sw;}catch(e){return 'err|'+e;}})()"
        ) { r ->
            val v = r.orEmpty().trim('"').replace("\\\"", "\"")
            val sw = v.substringAfterLast('|', "unknown")
            LogBuffer.add(if (sw == "none") 'I' else 'E', "MainActivity",
                "PWA_CANDIDATE_PAGE: url=$url appJsSrc=$appJsSrc identity=${v.substringBeforeLast('|')} swController=$sw " +
                    "pwa=${BuildConfig.PWA_SOURCE_HEAD} seq=$seq kind=$createKind")
        }
        if (isManualRefresh) Toast.makeText(this, "Candidate: bundled PWA reloaded (update check disabled)", Toast.LENGTH_SHORT).show()
        isManualRefresh = false
    }

    private fun hideSplashAfterDelay() {
        loadingOverlay.visibility = View.GONE
    }

    private fun persistCurrentWebUrl(url: String?) {
        val safeUrl = url?.trim().orEmpty()
        if (TrustedPwaRoute.permits(safeUrl)) {
            getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
                .edit()
                .putString(PREF_LAST_WEB_URL, safeUrl)
                .apply()
        }
    }

    private fun restoredWebUrl(): String {
        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val savedUrl = prefs.getString(PREF_LAST_WEB_URL, null)?.trim().orEmpty()
        return if (TrustedPwaRoute.permits(savedUrl)) savedUrl else APP_URL
    }

    private fun heapNow(): String {
        val rt = Runtime.getRuntime()
        return BackgroundResume.heapSummary(rt.totalMemory() - rt.freeMemory(), rt.maxMemory())
    }

    private fun dp(value: Int) = TypedValue.applyDimension(
        TypedValue.COMPLEX_UNIT_DIP, value.toFloat(), resources.displayMetrics
    ).toInt()

    private fun injectNativeBridge() {
        if (!TrustedPwaRoute.permits(webView.url)) return
        val js = """
            (function() {
                if (window._nativeBridgeInjected) return;
                window._nativeBridgeInjected = true;
                window.NativeBridge = {
                    isNative: function() { return true; },
                    cloudStatus: function() { return AndroidBridge.cloudStatus(); },
                    legacyCloudWriteAsync: function(id, json) { return AndroidBridge.legacyCloudWriteAsync(id, json); },
                    cloudSaveWeb: function(j) { return AndroidBridge.cloudSaveWeb(j); },
                    cloudReadWeb: function() { return AndroidBridge.cloudReadWeb(); },
                    cloudRequestSync: function() { AndroidBridge.cloudRequestSync(); },
                    startMarketService: function() { AndroidBridge.startMarketService(); },
                    stopMarketService: function() { AndroidBridge.userStopMarketService(); },
                    sendNotification: function(title, body, type) { AndroidBridge.sendNotification(title, body, type); },
                    
                    getBnfPaperCard: function() { return AndroidBridge.getBnfPaperCard(); },
                    getBnfProjectionStatus: function() { return AndroidBridge.getBnfProjectionStatus(); },
                    getBnfPaperSettings: function() { return AndroidBridge.getBnfPaperSettings(); },
                    setBnfPaperSettings: function(json) { return AndroidBridge.setBnfPaperSettings(json); },
                    resetBnfPaperAccount: function(balance) { return AndroidBridge.resetBnfPaperAccount(balance); },
                    requestBnfPaperAdmission: function(decisionId, signature) { return AndroidBridge.requestBnfPaperAdmission(decisionId, signature); },
                    requestBnfPaperClose: function(planId) { return AndroidBridge.requestBnfPaperClose(planId); },
                    setBnfPaperSettlementValue: function(expiry, value, source) { return AndroidBridge.setBnfPaperSettlementValue(expiry, value, source); },
                    getBnfPaperSettlementResult: function(expiry) { return AndroidBridge.getBnfPaperSettlementResult(expiry); },

                    // Data Push
                    setApiToken: function(t) { return AndroidBridge.setApiToken(t); },
                    setOpenTrades: function(j) { AndroidBridge.setOpenTrades(j); },
                    openTradeUpsert: function(j) { return AndroidBridge.openTradeUpsert(j); },
                    openTradeRestore: function(j) { return AndroidBridge.openTradeRestore(j); },
                    openTradeRemove: function(id) { return AndroidBridge.openTradeRemove(String(id == null ? '' : id)); },
                    setBaseline: function(j) { AndroidBridge.setBaseline(j); },
                    setMorningInput: function(j) { return AndroidBridge.setMorningInput(j); },
                    setEveningClose: function(j) { return AndroidBridge.setEveningClose(j); },
                    setExpiries: function(bnf, nf) { AndroidBridge.setExpiries(bnf, nf); },
                    setContext: function(j) { AndroidBridge.setContext(j); },
                    setGlobalDirection: function(j) { AndroidBridge.setGlobalDirection(j); },
                    setTradeMode: function(mode) { AndroidBridge.setTradeMode(mode || "intraday"); },
                    setTradeModeDefault: function(mode) { AndroidBridge.setTradeModeDefault(mode || "intraday"); },
                    requestImmediatePoll: function() { AndroidBridge.requestImmediatePoll(); },
                    setClosedTrades: function(j) { AndroidBridge.setClosedTrades(j); },
                    recordClosedTrade: function(j) { return AndroidBridge.recordClosedTrade(j); },
                    
                    // Data Pull
                    getLatestPoll: function() { return AndroidBridge.getLatestPoll(); },
                    getPollHistory: function() { return AndroidBridge.getPollHistory(); },
                    getBrainResult: function() { return AndroidBridge.getBrainResult(); },
                    getServiceStatus: function() { return AndroidBridge.getServiceStatus(); },
                    getCandidates: function() { return AndroidBridge.getCandidates(); },
                    getSignalAccuracyStats: function() { return AndroidBridge.getSignalAccuracyStats(); },
                    getOpenTrades: function() { return AndroidBridge.getOpenTrades(); },
                    getOpenTradesState: function() { return AndroidBridge.getOpenTradesState(); },
                    getPositionMarkStates: function() { return AndroidBridge.getPositionMarkStates(); },
                    getValidatedPositionExtrema: function(tradeIds) { return AndroidBridge.getValidatedPositionExtrema(JSON.stringify(tradeIds || [])); },
                    requestPaperCloseQuote: function(tradeId) { return AndroidBridge.requestPaperCloseQuote(String(tradeId || '')); },
                    getPaperCloseQuote: function(requestId) { return AndroidBridge.getPaperCloseQuote(String(requestId || '')); },
                    getClosedTrades: function(limit) { return AndroidBridge.getClosedTrades(limit || 200); },
                    getPremiumHistory: function(days) { return AndroidBridge.getPremiumHistory(days || 5); },
                    getPremiumHistoryState: function() { return AndroidBridge.getPremiumHistoryState(); },
                    getMorningSnapshot: function(date) { return AndroidBridge.getMorningSnapshot(date || ""); },
                    getYesterdayHistory: function(days) { return AndroidBridge.getYesterdayHistory(days || 5); },
                    getChainSnapshot: function(date, session) { return AndroidBridge.getChainSnapshot(date || "", session || "2pm"); },
                    getBaseline: function() { return AndroidBridge.getBaseline(); },
                    getConfig: function(key) { return AndroidBridge.getConfig(key || ""); },
                    getAllConfig: function() { return AndroidBridge.getAllConfig(); },
                    getBnfChain: function() { return AndroidBridge.getBnfChain(); },
                    getNfChain: function() { return AndroidBridge.getNfChain(); },
                    getBnfBreadth: function() { return AndroidBridge.getBnfBreadth(); },
                    getNf50Breadth: function() { return AndroidBridge.getNf50Breadth(); },
                    getTradeMode: function() { return AndroidBridge.getTradeMode(); },
                    getTradeModeExplicit: function() { return AndroidBridge.getTradeModeExplicit(); },
                    getGlobalDirection: function() { return AndroidBridge.getGlobalDirection(); },
                    getOvernightInputState: function() { return AndroidBridge.getOvernightInputState(); },
                    getPaperBuyingResearchStatus: function() { return AndroidBridge.getPaperBuyingResearchStatus(); },
                    exportPaperBuyingResearchJournal: function() { return AndroidBridge.exportPaperBuyingResearchJournal(); },
                    getRecentSignals: function(limit) { return AndroidBridge.getRecentSignals(limit || 50); },
                    getMLDisplaySnapshot: function(key, limit) { return AndroidBridge.getMLDisplaySnapshot(key, limit); },
                    getMLDisplayState: function(key, limit) { return AndroidBridge.getMLDisplayState(key, limit); },
                    getMLDecisions: function(limit) { return AndroidBridge.getMLDecisions(limit || 50); },
                    getMLEvaluationOutcomes: function(limit) { return AndroidBridge.getMLEvaluationOutcomes(limit || 1000); },
                    getMLEvaluationLaneSummary: function(limit) { return AndroidBridge.getMLEvaluationLaneSummary(limit || 1000); },
                    getMLTeacherResearchReport: function() { return AndroidBridge.getMLTeacherResearchReport(); },
                    getMLBrainSnapshots: function(limit) { return AndroidBridge.getMLBrainSnapshots(limit || 200); },
                    getTeacherTruthConfig: function() { return AndroidBridge.getTeacherTruthConfig(); },
                    getExecutionInfraStatus: function() { return AndroidBridge.getExecutionInfraStatus(); },
                    resolveManualPaperLot: function(e, n) { return AndroidBridge.resolveManualPaperLot(e, n); },
                    requestManualPaperContracts: function(e) { return AndroidBridge.requestManualPaperContracts(e); },
                    getManualPaperContracts: function(e) { return AndroidBridge.getManualPaperContracts(e); },
                    computeLiveFriction: function(j) { return AndroidBridge.computeLiveFriction(j || "{}"); },
                    getOrderProxyUrl: function() { return AndroidBridge.getOrderProxyUrl(); },
                    getSandboxTokenReady: function() { return AndroidBridge.getSandboxTokenReady(); },
                    getNotificationTransportMode: function() { return AndroidBridge.getNotificationTransportMode(); },
                    getStage2AGuardMode: function() { return AndroidBridge.getStage2AGuardMode(); },
                    getCachedEvaluationJob: function() { return AndroidBridge.getCachedEvaluationJob(); },
                    getApprovedBranchProposals: function() { return AndroidBridge.getApprovedBranchProposals(); },
                    refreshApprovedBranchProposals: function() { return AndroidBridge.refreshApprovedBranchProposals(); },

                    // File export methods
                    saveExportFile: function(fileName, mimeType, base64Data) { return AndroidBridge.saveExportFile(fileName, mimeType, base64Data); },
                    beginExportFile: function(fileName, mimeType) { return AndroidBridge.beginExportFile(fileName, mimeType); },
                    appendExportFileChunk: function(sessionId, base64Chunk) { return AndroidBridge.appendExportFileChunk(sessionId, base64Chunk); },
                    finishExportFile: function(sessionId) { return AndroidBridge.finishExportFile(sessionId); },
                    
                    // ML Methods (b105)
                    isMLModelReady: function() { return AndroidBridge.isMLModelReady(); },
                    getMLModelStatus: function() { return AndroidBridge.getMLModelStatus(); },
                    dailyReviewRun: function(d, p, t) { return AndroidBridge.dailyReviewRun(String(d || ''), String(p || '[]'), String(t || '')); },
                    dailyReviewLatest: function(d) { return AndroidBridge.dailyReviewLatest(String(d || '')); },
                    exportSessionEvidence: function(d, v) { return AndroidBridge.exportSessionEvidence(String(d || ''), String(v || '')); },
                    setIndexSelector: function(s) { return AndroidBridge.setIndexSelector(String(s || 'BOTH')); },
                    getIndexSelector: function() { return AndroidBridge.getIndexSelector(); },
                    indexAuthorityChoose: function(i, d, c) { return AndroidBridge.indexAuthorityChoose(String(i || ''), String(d || ''), String(c || '')); },
                    singleLegAdmit: function(i) { return AndroidBridge.singleLegAdmit(String(i || '')); },
                    singleLegAdmitDisplayed: function(i, d, k) { return AndroidBridge.singleLegAdmitDisplayed(String(i || ''), String(d || ''), String(k || '')); },
                    singleLegAdmitStatus: function(r) { return AndroidBridge.singleLegAdmitStatus(String(r || '')); },
                    singleLegTraceAppend: function(j) {
                        if (typeof AndroidBridge.singleLegTraceAppend !== 'function') return JSON.stringify({ ok: false, status: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.singleLegTraceAppend(String(j || ''));
                    },
                    setSingleLegCapital: function(v) { return AndroidBridge.setSingleLegCapital(Number(v)); },
                    getSingleLegCapital: function() { return AndroidBridge.getSingleLegCapital(); },
                    singleLegRead: function() { return AndroidBridge.singleLegRead(); },
                    setSingleLegPaperEnabled: function(v) { return AndroidBridge.setSingleLegPaperEnabled(v === true); },
                    getSingleLegPaperEnabled: function() { return AndroidBridge.getSingleLegPaperEnabled(); },
                    // C1 capture pilot (candidate-only research evidence; native gates on BuildConfig.PWA_CANDIDATE).
                    getC1CapturePilotStatus: function() {
                        if (typeof AndroidBridge.getC1CapturePilotStatus !== 'function') return JSON.stringify({ available: false, reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getC1CapturePilotStatus();
                    },
                    getC1CapturePilotEnabled: function() {
                        if (typeof AndroidBridge.getC1CapturePilotEnabled !== 'function') return false;
                        return AndroidBridge.getC1CapturePilotEnabled() === true;
                    },
                    setC1CapturePilotEnabled: function(on) {
                        if (typeof AndroidBridge.setC1CapturePilotEnabled !== 'function') return JSON.stringify({ available: false, reason: 'NATIVE_METHOD_ABSENT' });
                        AndroidBridge.setC1CapturePilotEnabled(on === true);
                        if (typeof AndroidBridge.getC1CapturePilotStatus !== 'function') return JSON.stringify({ available: false, reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getC1CapturePilotStatus();
                    },
                    // close_open_capture (research, default OFF; native refuses the switch unless BuildConfig.PWA_CANDIDATE).
                    getCloseOpenCaptureStatus: function() {
                        if (typeof AndroidBridge.getCloseOpenCaptureStatus !== 'function') return JSON.stringify({ available: false, reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getCloseOpenCaptureStatus();
                    },
                    getCloseOpenCaptureState: function() {
                        if (typeof AndroidBridge.getCloseOpenCaptureState !== 'function') return JSON.stringify({ state: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getCloseOpenCaptureState();
                    },
                    setCloseOpenCapture: function(on) {
                        if (typeof AndroidBridge.setCloseOpenCapture !== 'function') return JSON.stringify({ ok: false, status: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.setCloseOpenCapture(on === true);
                    },
                    triggerMLOnlineUpdate: function(j) { AndroidBridge.triggerMLOnlineUpdate(j); },
                    triggerMLRetrain: function() { return AndroidBridge.triggerMLRetrain(); },
                    triggerDayEvaluation: function() { return AndroidBridge.triggerDayEvaluation(); },
                    triggerDayEvaluationForce: function() { return AndroidBridge.triggerDayEvaluationForce(); },
                    triggerEvaluationJob: function(j) { return AndroidBridge.triggerEvaluationJob(j); },
                    approveBranchProposal: function(rowId) { return AndroidBridge.approveBranchProposal(rowId); },
                    rejectBranchProposal: function(rowId) { return AndroidBridge.rejectBranchProposal(rowId); },
                    setExecutionSandboxEnabled: function(enabled) { return AndroidBridge.setExecutionSandboxEnabled(!!enabled); },
                    setSandboxToken: function(token) { return AndroidBridge.setSandboxToken(token || ""); },
                    runSandboxOrderDebugAction: function(j) { return AndroidBridge.runSandboxOrderDebugAction(j || "{}"); },
                    setOrderProxyUrl: function(url) { return AndroidBridge.setOrderProxyUrl(url || ""); },
                    setNotificationTransportMode: function(mode) { return AndroidBridge.setNotificationTransportMode(mode || "live"); },
                    setStage2AGuardMode: function(mode) { return AndroidBridge.setStage2AGuardMode(mode || "shadow"); },
                    reportJsCrash: function(payloadJson) { return AndroidBridge.reportJsCrash(payloadJson || "{}"); },
                    
                    // Diagnostic Methods (LV.1)
                    getLogBuffer: function(f) { return AndroidBridge.getLogBuffer(f); },
                    clearLogBuffer: function() { return AndroidBridge.clearLogBuffer(); },
                    getLogCaptureMode: function() { return AndroidBridge.getLogCaptureMode(); },

                    // Implied-EV v1.2 (b506, Codex option A): explicit forwarders for EVERY @JavascriptInterface ev*
                    // method on AndroidBridge. Arguments pass through unchanged and in order; return values unchanged.
                    // Native keeps all authority (Paper-only, Off/Observe, Active blocking, evRuleBAck fail-closed).
                    evGetMode: function() { return AndroidBridge.evGetMode(); },
                    evSetMode: function(mode) { return AndroidBridge.evSetMode(mode); },
                    evSetModeChecked: function(mode) { return AndroidBridge.evSetModeChecked(mode); },
                    evGetStatus: function() { return AndroidBridge.evGetStatus(); },
                    evPrepareAcceptance: function(sessionDate, decisionId) { return AndroidBridge.evPrepareAcceptance(sessionDate, decisionId); },
                    evGetAcceptance: function(requestId) { return AndroidBridge.evGetAcceptance(requestId); },
                    evConfirmAcceptance: function(decisionId, reservationId) { return AndroidBridge.evConfirmAcceptance(decisionId, reservationId); },
                    evCancelAcceptance: function(decisionId, reservationId) { return AndroidBridge.evCancelAcceptance(decisionId, reservationId); },
                    evMarkTradePersisted: function(decisionId, tradeId, tradeUid) { return AndroidBridge.evMarkTradePersisted(decisionId, tradeId, tradeUid); },
                    evAcceptanceRecovery: function() { return AndroidBridge.evAcceptanceRecovery(); },
                    evRuleBPending: function() { return AndroidBridge.evRuleBPending(); },
                    evRuleBJournal: function(tradeId, patchJson) { return AndroidBridge.evRuleBJournal(tradeId, patchJson); },
                    evRuleBRemoteFailed: function(tradeId, detail) { return AndroidBridge.evRuleBRemoteFailed(tradeId, detail); },
                    evRuleBAckState: function(tradeId, state) { return AndroidBridge.evRuleBAckState(tradeId, state); },
                    evRuleBAck: function(tradeId) { return AndroidBridge.evRuleBAck(tradeId); },
                    evNoteManualClose: function(tradeId, decisionId) { return AndroidBridge.evNoteManualClose(tradeId, decisionId); },
                    evManualCloseRequest: function(tradeId, decisionId, patchJson) { return AndroidBridge.evManualCloseRequest(tradeId, decisionId, patchJson); },
                    evManualIntentAbandon: function(tradeId) { return AndroidBridge.evManualIntentAbandon(tradeId); },
                    evManualCloseJournal: function(tradeId, patchJson) { return AndroidBridge.evManualCloseJournal(tradeId, patchJson); },
                    evManualCloseResult: function(tradeId, result) { return AndroidBridge.evManualCloseResult(tradeId, result); },
                    evAcceptanceReconciledClosed: function(decisionId) { return AndroidBridge.evAcceptanceReconciledClosed(decisionId); },
                    evAcceptanceQuarantine: function() { return AndroidBridge.evAcceptanceQuarantine(); },

                    // M0 full-day research collector (collection only). An APK whose AndroidBridge lacks the method
                    // returns an explicit unavailable state instead of throwing.
                    getResearchCollectorStatus: function() {
                        if (typeof AndroidBridge.getResearchCollectorStatus !== 'function') return JSON.stringify({ available: false, label: 'UNAVAILABLE', reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getResearchCollectorStatus();
                    },
                    setResearchCollectorEnabled: function(on) {
                        if (typeof AndroidBridge.setResearchCollectorEnabled !== 'function') return JSON.stringify({ available: false, label: 'UNAVAILABLE', reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.setResearchCollectorEnabled(on === true);
                    },
                    // Stage 2 CI-2: read-only research export (SAF picker) + result/cancel.
                    exportResearchEvidence: function(pwaIdentityJson) {
                        if (typeof AndroidBridge.exportResearchEvidence !== 'function') return JSON.stringify({ status: 'UNAVAILABLE', reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.exportResearchEvidence(typeof pwaIdentityJson === 'string' ? pwaIdentityJson : '');
                    },
                    exportBnfArchivedShadowSeal: function(filename, hash) {
                        if (typeof AndroidBridge.exportBnfArchivedShadowSeal !== 'function') return JSON.stringify({ok:false, reason:'NATIVE_METHOD_ABSENT'});
                        return AndroidBridge.exportBnfArchivedShadowSeal(String(filename || ''), String(hash || ''));
                    },
                    getResearchExportResult: function() {
                        if (typeof AndroidBridge.getResearchExportResult !== 'function') return JSON.stringify({ status: 'UNAVAILABLE', reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.getResearchExportResult();
                    },
                    cancelResearchExport: function() {
                        if (typeof AndroidBridge.cancelResearchExport !== 'function') return JSON.stringify({ status: 'UNAVAILABLE', reason: 'NATIVE_METHOD_ABSENT' });
                        return AndroidBridge.cancelResearchExport();
                    },
                    
                    init: function() { console.log('[BRIDGE] Native Android APK v2.1 (Chaquopy+ML+LV1) active'); }
                };
                NativeBridge.init();
                console.log('[BRIDGE] Native bridge injected');
                // 20 Nov 2026: tell the page the bridge is ready (single-leg pending-request recovery waits for it)
                try { if (typeof window.dispatchEvent === 'function' && typeof Event === 'function') window.dispatchEvent(new Event('mr-native-bridge-ready')); } catch (e) {}
            })();
        """.trimIndent()
        webView.evaluateJavascript(js, null)
    }

    /**
     * b549: visible-screen health monitor for THIS instance (see UiHealth.kt). Everything it does is bounded and every
     * callback is guarded by instance identity: a late answer cannot touch a destroyed or replaced WebView.
     */
    private fun createUiHealth() {
        val seq = instanceSeq
        val handler = Handler(Looper.getMainLooper())
        val target = webView
        fun live() = uiAlive && !isFinishing && !isDestroyed && !webViewRendererGone && webView === target
        val host = object : UiHealthMonitor.Host {
            override fun now() = android.os.SystemClock.elapsedRealtime()
            override fun postDelayed(delayMs: Long, block: () -> Unit) { handler.postDelayed({ if (live()) block() }, delayMs) }
            override fun evaluate(script: String, onResult: (String?) -> Unit) {
                if (!live()) return
                runCatching { target.evaluateJavascript(script) { r -> if (live()) onResult(r) } }
            }
            override fun capturePixels(region: Region?, onResult: (PixelStats?) -> Unit) = capturePixelStats(target, region, onResult)
            override fun visibleAndFocused() = live() && lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) &&
                hasWindowFocus() && target.isShown
            override fun pageFinished() = pageFinishedThisInstance
            override fun viewState() = "view=${target.width}x${target.height} shown=${target.isShown} attached=${target.isAttachedToWindow} " +
                "alpha=${target.alpha} focus=${hasWindowFocus()} prog=${target.progress} swipeRefreshing=${swipeRefresh.isRefreshing} " +
                "layer=${target.layerType} seq=$seq act=$createId kind=$createKind pid=${android.os.Process.myPid()}"
            override fun stallSummary() = stallTracker.summaryLine()
            override fun log(message: String) { LogBuffer.add('I', "MainActivity", message) }
        }
        uiHealth = UiHealthMonitor(host)
        stallWatchdog = UiStallWatchdog(stallTracker, { LogBuffer.add('W', "MainActivity", it) },
            active = { live() && lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) },
            bridgeWindow = { android.os.SystemClock.elapsedRealtime() < bridgeWindowUntilElapsed })
    }

    /**
     * Colour statistics of the real window pixels under the WebView (PixelCopy, downscaled to 48x80), or null. [region] is the
     * page's ACTIVE content area as fractions of the view, so header/navigation pixels cannot hide an empty content area;
     * null samples the whole view. Missing evidence stays null: the policy never reads it as "verified visible".
     */
    private fun capturePixelStats(target: WebView, region: Region?, onResult: (PixelStats?) -> Unit) {
        try {
            if (!target.isShown || target.width <= 0 || target.height <= 0 || !window.decorView.isAttachedToWindow) { onResult(null); return }
            val loc = IntArray(2); target.getLocationInWindow(loc)
            val r = region ?: Region(0f, 0f, 1f, 1f)
            val src = Rect(loc[0] + (r.left * target.width).toInt(), loc[1] + (r.top * target.height).toInt(),
                loc[0] + (r.right * target.width).toInt(), loc[1] + (r.bottom * target.height).toInt())
            if (src.width() < 8 || src.height() < 8) { onResult(null); return }
            val bmp = Bitmap.createBitmap(48, 80, Bitmap.Config.ARGB_8888)
            val t0 = android.os.SystemClock.elapsedRealtime()
            PixelCopy.request(window, src, bmp, { result ->
                val stats = if (result == PixelCopy.SUCCESS) {
                    val px = IntArray(bmp.width * bmp.height)
                    bmp.getPixels(px, 0, bmp.width, 0, 0, bmp.width, bmp.height)
                    PixelStats.from(px).copy(costMs = android.os.SystemClock.elapsedRealtime() - t0)
                } else null
                bmp.recycle()
                onResult(stats)
            }, Handler(Looper.getMainLooper()))
        } catch (_: Exception) { onResult(null) }
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        if (TrustedPwaRoute.permits(webView.url)) {
            webView.saveState(outState)
            outState.putBoolean("trusted_pwa_web_state_v1", true)
        }
        outState.putString(LifecycleDiagnostics.SAVED_CREATE_ID, createId)
        LogBuffer.add('I', "MainActivity", "ACTIVITY_SAVE_STATE: createId=$createId url=${webView.url.orEmpty()} pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}")
    }

    override fun onPause() {
        isActivityResumed = false
        super.onPause()
        if (!::webView.isInitialized) return
        persistCurrentWebUrl(webView.url)
        uiHealth?.onPaused()
        LogBuffer.add('I', "MainActivity", "ACTIVITY_PAUSE: createId=$createId url=${webView.url.orEmpty()} pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}")
        // b515: let the page persist tab/scroll/unsaved drafts NOW, while it is still live; onStop's
        // WebView.onPause()/pauseTimers() may defer the page's own visibilitychange handler past a background destroy.
        if (uiAlive && ::webView.isInitialized && !webViewRendererGone) {   // script is a no-op on a page without mrUiFlush
            val seq = instanceSeq
            runCatching {
                webView.evaluateJavascript(BackgroundResume.FLUSH_SCRIPT) { r ->
                    LogBuffer.add('I', "MainActivity", "UI_STATE_FLUSH: result=${r.orEmpty().replace("\"", "").take(16)} seq=$seq")
                }
            }
        }
    }

    private fun reloadRestoredCheckpoint(): Boolean {
        val recovered = RestoreWriteGate.activationGeneration
        if (restoreGeneration == recovered || !CloudRecovery.canOpen(applicationContext)) return false
        restoreGeneration = recovered
        installMainFrameGateway(webView)
        webView.loadUrl(restoredWebUrl())
        return true
    }

    override fun onResume() {
        super.onResume()
        isActivityResumed = true
        if (!::webView.isInitialized) return
        if (!CloudRecovery.canOpen(applicationContext)) {
            startActivity(Intent(this, CloudSetupActivity::class.java))
            finish()
            return
        }
        LogBuffer.add('I', "MainActivity", "ACTIVITY_RESUME: createId=$createId url=${webView.url.orEmpty()} pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}")
        webView.onResume() // resume if system paused it
        webView.resumeTimers()
        bridgeWindowUntilElapsed = android.os.SystemClock.elapsedRealtime() + 30_000L
        stallWatchdog?.start()
        uiHealth?.onResumed()
        if (reloadRestoredCheckpoint()) return
        
        // Sync native data with WebView on resume
        postToLiveWebView("resume_sync") { webView ->
            val neverLoaded = webView.url == null && webView.originalUrl == null
            val nowElapsed = android.os.SystemClock.elapsedRealtime()
            val action = BackgroundResume.resumeAction(lastLoadFailedMainFrame, neverLoaded, pageFinishedThisInstance,
                if (lastNativeSyncElapsedMs > 0) nowElapsed - lastNativeSyncElapsedMs else Long.MAX_VALUE)
            if (action != BackgroundResume.ResumeAction.SYNC) {
                LogBuffer.add('I', "MainActivity", "RESUME_SYNC: action=$action kind=$createKind seq=$instanceSeq")
            }
            if (action == BackgroundResume.ResumeAction.RELOAD) {
                lastLoadFailedMainFrame = false
                webView.loadUrl(restoredWebUrl())
                return@postToLiveWebView
            }
            // b515: a re-created WebView still loading its restored page boots and pulls native state itself.
            if (action != BackgroundResume.ResumeAction.SYNC) return@postToLiveWebView
            injectNativeBridge()
            LogBuffer.add('I', "MainActivity",
                "BOOT_CARD_SYNC: phase=resume_sync seq=$instanceSeq mono_ms=${android.os.SystemClock.elapsedRealtime()} create_kind=$createKind ui_alive=$uiAlive is_resumed=$isActivityResumed")
            val syncJs = """
                (function() {
                    if (window.syncFromNative && typeof window.syncFromNative === 'function') {
                        window.syncFromNative();
                        console.log('[SYNC] Triggered UI sync from native background data');
                    }
                })();
            """.trimIndent()
            webView.evaluateJavascript(syncJs, null)
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) uiHealth?.onFocused()
    }

    override fun onTrimMemory(level: Int) {
        super.onTrimMemory(level)
        LogBuffer.add('I', "MainActivity", "TRIM_MEMORY: level=$level pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}")
        if (level >= ComponentCallbacks2.TRIM_MEMORY_BACKGROUND) {
            // Keep the current session's writer state: the background poll appends to it, and
            // dropping it only forces a full JSONL re-read on the next poll. At COMPLETE the
            // process is being reclaimed, so nothing is worth keeping.
            EvaluationLocalCache.releaseMemory(
                if (level >= ComponentCallbacks2.TRIM_MEMORY_COMPLETE) null
                else MarketRadarApp.currentSessionDate()
            )
        }
        if (!::webView.isInitialized) return
        if (level >= ComponentCallbacks2.TRIM_MEMORY_MODERATE) {
            webView.clearCache(false)
            LogBuffer.add('I', "MainActivity", "TRIM_MEMORY_ACTION: level=$level cleared_webview_cache")
        }
    }

    override fun onStop() {
        LogBuffer.add(
            'I',
            "MainActivity",
            "ACTIVITY_STOP: createId=$createId changingConfig=$isChangingConfigurations finishing=$isFinishing seq=$instanceSeq ${heapNow()} pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}"
        )
        if (::webView.isInitialized) {
            webView.onPause()
            webView.pauseTimers()
            LogBuffer.add('I', "MainActivity", "WEBVIEW_PAUSED_ON_STOP")
        }
        stallWatchdog?.stop()
        super.onStop()
    }

    // Candidate-only, owner-bound and device-local. Never re-enable on install or restore.
    private fun showSynchronizedShadowCaptureDialog() {
        if (!BuildConfig.PWA_CANDIDATE || !uiUsable()) return
        val p = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val session = CloudSession(applicationContext)
        val owner = session.cachedOwnerId()
        val current = p.getString(BnfSynchronizedShadowCollector.OPT_IN_OWNER, null)
        val enabled = BnfSynchronizedShadowCollector.enabled(true, owner, current)
        val canEnable = owner != null && BnfSettingsOwner.markerOf(p) == owner
        val dialog = MaterialAlertDialogBuilder(this)
            .setTitle("Synchronized shadow capture")
            .setMessage(
                (if (enabled) "Enabled on this candidate device." else "Off on this candidate device.") +
                    "\n\nResearch only: request one bounded option/future quote batch per supported expiry after the normal decision capture. " +
                    "Record exact broker receipts and an unchanged-forward/IV shadow forecast where supported. " +
                    "Additional requests use broker quota and storage. Paper recommendations and manual Paper access are unchanged."
            )
            .setNeutralButton("Close", null)
            .setNegativeButton("Turn off") { _, _ ->
                val saved = p.edit().remove(BnfSynchronizedShadowCollector.OPT_IN_OWNER).commit()
                Toast.makeText(this, if (saved) "Shadow capture off" else "Could not save; reopen to verify", Toast.LENGTH_SHORT).show()
            }
        if (!enabled && canEnable) dialog.setPositiveButton("Enable research capture") { _, _ ->
            // Recheck at the explicit tap, not just when the dialog was opened.
            val saved = RestoreWriteGate.write(applicationContext, false) {
                if (session.cachedOwnerId() != owner || BnfSettingsOwner.markerOf(p) != owner) false
                else p.edit().putString(BnfSynchronizedShadowCollector.OPT_IN_OWNER, owner).commit()
            }
            Toast.makeText(this, if (saved) "Shadow capture enabled" else "Not enabled; verify app account/recovery", Toast.LENGTH_SHORT).show()
        }
        if (!canEnable && !enabled) dialog.setMessage("Off. Sign in to the app account and finish settings recovery before enabling research capture.")
        dialog.show()
    }

    private fun showVersionDialog() {
        MaterialAlertDialogBuilder(this)
            .setTitle("Market Radar")
            .setMessage("Build Version: ${BuildConfig.VERSION_NAME}\nEngine: v3 (Chaquopy)\nInfrastructure: Phase 4 (Unified)" +
                // PARENTHESISED deliberately: without the brackets the trailing concatenation
                // binds into the `else` branch, so the capture status would silently disappear on
                // a CANDIDATE build and appear only on debug/release.
                (if (BuildConfig.PWA_CANDIDATE) "\n\nCANDIDATE build (bundled PWA, not a release)\nnative ${BuildConfig.SOURCE_HEAD}\n" +
                    "pwa ${BuildConfig.PWA_SOURCE_HEAD}\nbundle ${if (candidatePwa?.verified == true) "verified" else "FAILED"}" else "") +
                premiumCaptureStatusText() + CloudRecovery.aboutSummary(this))
            .setNeutralButton("Check for Update") { _, _ -> 
                checkForUpdates(true)
            }
            // The premium-capture operator control, so capture can be turned on and off ON THE
            // DEVICE without any PWA change. It is a temporary DATA-COLLECTION switch: not a
            // trading mode, it does not touch the Paper/Real lock and it changes no authority.
            // Default OFF; the label always shows the current state before the action.
            .setNegativeButton(premiumCaptureButtonLabel()) { dialog, _ ->
                // requestEnabled, NOT setEnabled. setEnabled writes through the store and so
                // waits on the same root lock a blocked persistence write holds — on the UI
                // thread that can freeze the app and make Paper unusable. Worker submission being
                // non-blocking says nothing about this path. This returns at once with the
                // effective state already changed; the durable outcome shows up in the dialog's
                // status text as PENDING, PERSISTED or FAILED rather than being acknowledged here.
                val r = try {
                    val target = !PremiumCaptureControl.isEnabled(filesDir)
                    PremiumCaptureControl.requestEnabled(filesDir, target)
                } catch (t: Throwable) {
                    org.json.JSONObject().put("accepted", false)
                        .put("note", t.javaClass.simpleName)
                }
                Toast.makeText(
                    this,
                    if (r.optBoolean("accepted"))
                        "Premium capture ${if (r.optBoolean("effective_enabled")) "ON" else "OFF"}" +
                            " now (evidence collection only; not a trading mode). " +
                            r.optString("note") + " Saving: ${r.optString("persistence")}."
                    else "Premium capture unchanged: ${r.optString("note")}",
                    Toast.LENGTH_LONG,
                ).show()
                dialog.dismiss()
            }
            .setPositiveButton("OK") { dialog, _ -> dialog.dismiss() }
            .show()
    }

    /**
     * The capture operational state, rendered IN the dialog.
     *
     * The previous revision computed all of this and displayed none of it — the dialog showed only
     * build text and the ON/OFF button, while the handoff claimed the state was visible. An ON
     * button on its own cannot show that a full store has stopped collecting, that the worker is
     * refusing, or that the last toggle never reached disk.
     *
     * Reads [PremiumCaptureControl.statusFast], which touches no files and waits on no lock, so
     * opening this dialog cannot block behind a stuck capture write.
     */
    private fun premiumCaptureStatusText(): String = try {
        val s = PremiumCaptureControl.statusFast(filesDir)
        val w = s.optJSONObject("worker")
        val lr = s.optJSONObject("last_run")
        val p = s.optJSONObject("persistence")
        val remaining = s.optLong("evidence_bytes_remaining", -1L)
        buildString {
            append("\n\nCapture: ").append(s.optString("collection_state"))
            append(" (evidence only; not a trading mode)")
            // ONE headroom calculation, the same one admission uses, with both reserves
            // deducted. Unknown is displayed as unknown, never as a number.
            append("\nroom left: ").append(
                if (s.optBoolean("evidence_bytes_known") && remaining >= 0)
                    "${remaining / 1024} KiB" else "unknown (not measured yet)")
            if (w != null) {
                append("\nworker: running=").append(w.optBoolean("running"))
                    .append(" waiting=").append(w.optBoolean("waiting"))
                    .append(" done=").append(w.optLong("completed"))
                    .append(" refused=").append(w.optLong("refused_total"))
                val reason = w.optString("last_refusal_reason")
                if (reason.isNotEmpty() && reason != "null") append("\nlast refusal: ").append(reason)
            }
            // PER INDEX, from the worker's own bounded projection. The single `last_run`
            // snapshot below is whichever index finished last, so it is labelled as that rather
            // than presented as results for both.
            /*
             * The last IN-WINDOW result per index, not the last result.
             *
             * This read `last_by_index`, which is whatever finished most recently — so every
             * poll after 15:00 overwrote it with OUTSIDE_EXPERIMENT_WINDOW and the refusal that
             * explained the empty day was gone from the screen by the time anyone looked. On 13
             * November that is exactly what the operator saw.
             *
             * Each line carries its own IST session date, so a result retained from an earlier
             * day cannot be read as today's, and names which KIND of failure it was: a job the
             * worker rejected before any write (saturation, oversized payload) is a different
             * problem from a write that was attempted and refused by the store or the device.
             */
            val byIdx = w?.optJSONObject("last_in_window_by_index")
            val rejected = w?.optJSONObject("last_queue_rejection_by_index")
            val today = PremiumCapturePollAdapter
                .istSessionDateOrNull(System.currentTimeMillis()) ?: ""
            for (k in listOf("NF", "BNF")) {
                val e = byIdx?.optJSONObject(k)
                val q = rejected?.optJSONObject(k)
                if (e == null && q == null) continue
                append("\n").append(k).append(": ")
                if (e != null) {
                    val d = e.optString("session_date", "")
                    append(e.optString("status"))
                        .append(" written=").append(e.optInt("written", -1))
                        .append(" summary_durable=")
                        .append(e.optBoolean("summary_durably_recorded"))
                        .append(if (d.isEmpty()) " (date unknown)"
                                else if (d == today) " ($d, today)" else " ($d, NOT today)")
                    // the named cause, so the operator knows WHICH problem this is: an
                    // exhausted app budget, a full phone, or a file-system failure
                    val cause = e.optString("refusal_cause")
                    if (cause.isNotEmpty() && cause != "null")
                        append("\n  cause: ").append(cause)
                    val why = e.optString("detail")
                    if (why.isNotEmpty() && why != "null")
                        append("\n  ").append(if (why.length > 120) why.take(120) else why)
                } else {
                    append("no write was attempted in the window")
                }
                if (q != null) append("\n  queue rejected: ").append(q.optString("reason"))
                    .append(" (").append(q.optString("session_date")).append(")")
            }
            if (lr != null) {
                append("\nlatest run of any kind (").append(lr.optString("index")).append("): ")
                    .append(lr.optString("status"))
                    .append(" written=").append(lr.optInt("written", -1))
                    .append(" summary_durable=").append(lr.optBoolean("summary_durably_recorded"))
            }
            if (p != null) append("\ntoggle save: ").append(p.optString("state"))
                .append(" seq=").append(p.optLong("seq", -1L))
            append("\ncontrol: ").append(s.optString("control_init"))
                .append(" effective=").append(s.opt("effective_intent"))
                .append(" durable=").append(s.opt("durable_value"))
            append("\nin-flight work cannot be cancelled")
        }
    } catch (t: Throwable) {
        "\n\nCapture: status unavailable (${t.javaClass.simpleName})"
    }

    /** Shows the CURRENT capture state and the action, so the button cannot be misread. */
    private fun premiumCaptureButtonLabel(): String = try {
        if (PremiumCaptureControl.isEnabled(filesDir)) "Capture: ON \u2192 turn OFF"
        else "Capture: OFF \u2192 turn ON"
    } catch (t: Throwable) {
        "Capture: unavailable"
    }

    private fun checkForUpdates(isManual: Boolean) {
        if (BuildConfig.PWA_CANDIDATE) {   // b515 CANDIDATE-ONLY: never offer/apply the normal release update during testing
            LogBuffer.add('I', "MainActivity", "PWA_CANDIDATE_UPDATE_CHECK: suppressed manual=$isManual seq=$instanceSeq")
            if (isManual) Toast.makeText(this, "Candidate build: update check disabled during testing", Toast.LENGTH_SHORT).show()
            return
        }
        val request = Request.Builder().url(UPDATE_URL).build()
        client.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                if (isManual) {
                    runOnUiThread {
                        if (!uiUsable()) return@runOnUiThread
                        Toast.makeText(this@MainActivity, "Update check failed: ${e.message}", Toast.LENGTH_SHORT).show()
                    }
                }
            }

            

            override fun onResponse(call: Call, response: Response) {
                response.use {
                    if (!response.isSuccessful) return
                    val body = response.body?.string() ?: return
                    val json = JSONObject(body)
                    val cloudTag = json.optString("tag_name", "") // e.g., "v2.2.6"
                    val downloadUrl = json.optJSONArray("assets")?.optJSONObject(0)?.optString("browser_download_url")
                    val releaseNotes = json.optString("body", "")

                    val cloudVer = cloudTag.replace("v", "").trim()
                    val localVer = BuildConfig.VERSION_NAME

                    if (isNewer(localVer, cloudVer)) {
                        runOnUiThread {
                            if (!uiUsable()) return@runOnUiThread
                            showUpdateDialog(cloudTag, downloadUrl, releaseNotes)
                        }
                    } else if (isManual) {
                        runOnUiThread {
                            if (!uiUsable()) return@runOnUiThread
                            Toast.makeText(this@MainActivity, "You are on the latest version", Toast.LENGTH_SHORT).show()
                        }
                    }
                }
            }
        })
    }

    private fun isNewer(local: String, cloud: String): Boolean {
        return try {
            // MA10: Strip any non-numeric segments (like "v" or "-beta") to prevent toInt() crashes
            val l = local.replace(Regex("[^0-9.]"), "").split(".").filter { it.isNotEmpty() }.map { it.toInt() }
            val c = cloud.replace(Regex("[^0-9.]"), "").split(".").filter { it.isNotEmpty() }.map { it.toInt() }
            
            for (i in 0 until minOf(l.size, c.size)) {
                if (c[i] > l[i]) return true
                if (c[i] < l[i]) return false
            }
            c.size > l.size
        } catch (e: Exception) {
            // Fallback for cases where parsing might still fail (should be rare now)
            cloud > local
        }
    }

    private fun showUpdateDialog(version: String, url: String?, notes: String) {
        MaterialAlertDialogBuilder(this)
            .setTitle("Update Available: $version")
            .setMessage(if (notes.isNotEmpty()) notes else "A new version of Market Radar is available for download.")
            .setPositiveButton("Download & Install") { _, _ ->
                url?.let {
                    startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(it)))
                }
            }
            .setNegativeButton("Later", null)
            .show()
    }

    override fun onDestroy() {
        uiAlive = false
        uiHealth?.destroy(); uiHealth = null
        stallWatchdog?.stop(); stallWatchdog = null
        launchNav.destroy()
        val alwaysFinish = runCatching {
            android.provider.Settings.Global.getInt(contentResolver, android.provider.Settings.Global.ALWAYS_FINISH_ACTIVITIES, 0)
        }.getOrDefault(-1)
        val trimAgoS = if (LifecycleDiagnostics.lastTrimElapsedMs > 0)
            (android.os.SystemClock.elapsedRealtime() - LifecycleDiagnostics.lastTrimElapsedMs) / 1000 else -1
        val lowMem = runCatching {
            android.app.ActivityManager.MemoryInfo().also { (getSystemService(ACTIVITY_SERVICE) as android.app.ActivityManager).getMemoryInfo(it) }.lowMemory
        }.getOrNull()
        LogBuffer.add(
            'I',
            "MainActivity",
            "ACTIVITY_DESTROY: instance=${System.identityHashCode(this)} createId=$createId changingConfig=$isChangingConfigurations finishing=$isFinishing seq=$instanceSeq kind=$createKind " +
                "rendererGone=$webViewRendererGone alwaysFinish=$alwaysFinish lastTrim=${LifecycleDiagnostics.lastTrimLevel} " +
                "lastTrimAgoS=$trimAgoS lowMemory=$lowMem droppedUiCallbacks=$droppedUiCallbacks ${heapNow()} " +
                "pid=${android.os.Process.myPid()} startUuid=${MarketRadarApp.PROCESS_START_UUID}"
        )
        if (pollReceiverRegistered) { runCatching { unregisterReceiver(pollReceiver) }; pollReceiverRegistered = false }
        client.dispatcher.cancelAll() // pending update check must not call back into this instance
        mainFrameGateway?.close()
        if (::webView.isInitialized) {
            persistCurrentWebUrl(webView.url)
            if (!webViewRendererGone) {
                webView.stopLoading()
                webView.removeJavascriptInterface("AndroidBridge")
                (webView.parent as? ViewGroup)?.removeView(webView)
                webView.destroy()
            }
        }
        super.onDestroy()
    }
}

