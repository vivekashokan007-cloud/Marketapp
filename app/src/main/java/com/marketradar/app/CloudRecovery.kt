package com.marketradar.app

import android.content.Context
import android.content.SharedPreferences
import android.os.FileObserver
import androidx.work.*
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.time.OffsetDateTime
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicBoolean
import com.marketradar.app.util.LogBuffer

/** Cloud backing for native files, typed preferences and PWA localStorage.
 * Local files remain the working cache/outbox; never delete unacknowledged work.
 * Startup hydration precedes every legacy worker/monitor. No network result is
 * represented as a verified checkpoint until both object and head readbacks pass.
 */
object CloudRecovery {
    private const val PREFS = "cloud_vault_v1"
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private val started = AtomicBoolean(false)
    @Volatile private var ready = false
    @Volatile private var leaseUntil = 0L
    @Volatile private var state = "APP_SIGN_IN_REQUIRED"
    @Volatile private var legacyStarted = false
    @Volatile private var webVerified = false
    @Volatile private var filesChecked = 0
    @Volatile private var filesTotal = 0
    private val mutations = AtomicLong()
    private var coldTrimEntries: JSONObject? = null
    private val observers = mutableMapOf<String, FileObserver>()
    private val preferenceListeners = mutableListOf<SharedPreferences.OnSharedPreferenceChangeListener>()
    // 27 Nov diagnostics: counts/bytes/durations only (see RecoveryDiagnostics).
    private val wakeups = RecoveryDiagnostics.Wakeups()
    private val signals = RecoveryDiagnostics.SignalCounter()
    private val changeTrace = RecoveryDiagnostics.ChangeTrace()
    private val storageWalk = RecoveryDiagnostics.Every(6 * 60 * 60 * 1000L)
    private val exportSnapshot = RecoveryDiagnostics.Every(60_000L)
    @Volatile private var lastStorageElapsed = 0L
    // The storage walk never runs on [executor] or under runPass's monitor: lease renewal (the 30 s
    // claim) and automatic monitoring can never wait behind it. One walk at a time, lowest priority.
    private val diagExecutor = Executors.newSingleThreadExecutor { r ->
        Thread(r, "cloud-recovery-diag").apply { isDaemon = true; priority = Thread.MIN_PRIORITY } }
    private val storageWalkRunning = AtomicBoolean(false)

    // R2 seams. Production values are the defaults; JVM tests substitute an in-memory remote and clocks.
    internal interface Remote : CloudVault.Remote {
        var renewLease: (() -> Unit)?
        fun uid(): String
        fun head(): JSONObject?
        fun rpc(name: String, body: JSONObject): JSONObject
    }
    internal var remoteFactory: (Context) -> Remote = { Transport(it) }
    internal var signedIn: (Context) -> Boolean = { CloudSession(it).signedIn() }
    internal var elapsed: () -> Long = { android.os.SystemClock.elapsedRealtime() }
    internal var wallClock: () -> Long = { System.currentTimeMillis() }
    /** True while the process is cached (no visible activity, no foreground service). */
    internal var background: () -> Boolean = {
        try {
            val info = android.app.ActivityManager.RunningAppProcessInfo()
            android.app.ActivityManager.getMyMemoryState(info)
            info.importance >= android.app.ActivityManager.RunningAppProcessInfo.IMPORTANCE_CACHED
        } catch (_: Throwable) { false }
    }
    internal var legacySideEffects = true
    /** JVM tests only: Robolectric's FileObserver shadow opens one inotify instance per directory and exhausts the
     * per-user limit across tests. With observers off, changes are still caught by the stat/SHA signatures. */
    internal var fileObservers = true
    private val skipLog = RecoveryDiagnostics.Every(10 * 60 * 1000L) // quiet passes: one stats line per 10 min
    @Volatile private var currentPass: RecoveryDiagnostics.PassStats? = null
    @Volatile private var lastPass: JSONObject? = null
    @Volatile private var lastStorage: JSONObject? = null
    // Set only by a FULL pass that ended VERIFIED_CHECKPOINT with no mutation; cleared on any failure.
    @Volatile private var verifiedBaseline: RecoveryPassGate.Baseline? = null
    private fun changed(source: String = "unknown") {
        signals.add(source)
        mutations.incrementAndGet()
        wakeups.mutationSignals.incrementAndGet()
        if (ready) state = "LOCAL_CHANGES_PENDING_UPLOAD"
    }
    /** Test seam: the same counter FileObserver events use. Does not invent a signature change. */
    internal fun deliverMutation(source: String = "files/test") { changed(source) }
    private fun observeFiles(c: Context) {
        observers.values.forEach { it.stopWatching() }
        observers.clear()
        if (!fileObservers) return
        c.filesDir.walkTopDown().onEnter { dir -> dir == c.filesDir ||
            CloudDataPolicy.portablePath(dir.relativeTo(c.filesDir).invariantSeparatorsPath) }
            .filter { it.isDirectory }.forEach { directory ->
                if (observers.containsKey(directory.absolutePath)) return@forEach
                val observer = object: FileObserver(directory.absolutePath,
                    FileObserver.CLOSE_WRITE or FileObserver.MOVED_TO or FileObserver.MOVED_FROM or FileObserver.DELETE or FileObserver.CREATE) {
                    override fun onEvent(event: Int, path: String?) {
                        if (path == null) return
                        val relative = File(directory, path).relativeTo(c.filesDir).invariantSeparatorsPath
                        if (CloudDataPolicy.portablePath(relative)) changed("files/" + RecoveryDiagnostics.safeName(relative.substringBefore('/')))
                    }
                }
                observers[directory.absolutePath] = observer
                observer.startWatching()
            }
    }
    private fun meta(c: Context) = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
    fun owner(c: Context): String = meta(c).getString("owner", "") ?: ""
    /** A normal in-place update must not wait for the entire file inventory/upload
     * before showing this phone's already verified Paper state. This is a UI gate
     * only: canMonitor still requires a fresh cloud lease and verified web state.
     * A new device or interrupted restore continues through CloudSetupActivity.
     */
    fun canOpen(c: Context): Boolean {
        if (File(c.noBackupFilesDir, "cloud_restore_pending").exists()) return false
        if (ready) return true
        val m = meta(c)
        return m.getBoolean("initialized", false) && owner(c).isNotBlank() &&
            m.getLong("revision", 0L) > 0L &&
            m.getString("verified_at", "").orEmpty().isNotBlank() &&
            CloudVault.validHash(m.getString("checkpoint_sha256", "").orEmpty())
    }
    fun openLocalPaperCache(c: Context): Boolean {
        if (File(c.noBackupFilesDir, "cloud_restore_pending").exists()) return false
        ready = true; leaseUntil = 0; webVerified = false
        state = "LOCAL_PAPER_CACHE_NOT_BACKED_UP"
        return true
    }
    fun canMonitor(): Boolean = ready && webVerified && leaseUntil > elapsed() + 5000
    fun status(c: Context): String = JSONObject().put("state", if (meta(c).getBoolean("web_capture_failed", false)) "WEB_STATE_CAPTURE_FAILED" else state).put("ready", ready)
        .put("monitor_ready", canMonitor()).put("verified_at", meta(c).getString("verified_at", ""))
        .put("revision", meta(c).getLong("revision", 0)).put("last_error", meta(c).getString("last_error", ""))
        .put("files_checked", filesChecked).put("files_total", filesTotal)
        .put("verified_files", meta(c).getInt("verified_files", 0)).put("verified_bytes", meta(c).getLong("verified_bytes", 0))
        .put("checkpoint_sha256", meta(c).getString("checkpoint_sha256", ""))
        .put("scope", "native files + preferences + PWA state; broker login stays on device")
        .put("web_state_captured", c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage"))
        .put("local_cache", true)
        .put("market_source_upload", c.getSharedPreferences("bnf_source_upload_status", Context.MODE_PRIVATE).let { p ->
            JSONObject().put("state", p.getString("state", "NOT_CHECKED"))
                .put("verified_rows", p.getInt("verified", 0)).put("pending_rows", p.getInt("pending", 0))
                .put("checked_at_ms", p.getLong("checked_at_ms", 0))
        })
        .put("diagnostics", JSONObject().put("last_pass", lastPass ?: JSONObject.NULL)
            .put("wakeups", wakeups.toJson()).put("cold_history", ColdHistory.diagnostics(c))
            .put("storage", lastStorage ?: JSONObject.NULL)).toString()

    fun start(context: Context) {
        // Never acquire runPass's monitor from an Activity. It can be held by
        // a long initial backup; repeated startup calls only need this gate.
        if (!started.compareAndSet(false, true)) return
        val c = context.applicationContext
        for (name in listOf("market_radar", "ev_v12_acceptance", "cloud_web_cache_v1")) {
            val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
                if (key == null || CloudDataPolicy.portablePreference(key)) changed("prefs/$name:" + RecoveryDiagnostics.safeName(key ?: "(cleared)"))
            }
            preferenceListeners.add(listener)
            c.getSharedPreferences(name, Context.MODE_PRIVATE).registerOnSharedPreferenceChangeListener(listener)
        }
        observeFiles(c)
        executor.scheduleWithFixedDelay({ runPass(c, "scheduled") }, 0, 30, TimeUnit.SECONDS)
        val work = PeriodicWorkRequestBuilder<CloudRecoveryWorker>(15, TimeUnit.MINUTES)
            .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build()).build()
        WorkManager.getInstance(c).enqueueUniquePeriodicWork("mr_cloud_recovery_v1", ExistingPeriodicWorkPolicy.KEEP, work)
    }
    fun request(c: Context) { executor.execute { runPass(c.applicationContext, "request") } }
    /** The PWA calls this synchronously after every localStorage mutation. Never takes a credential. */
    fun saveWeb(c: Context, raw: String): Boolean = try {
        require(raw.toByteArray().size <= 4 * 1024 * 1024) { "PWA_STATE_TOO_LARGE" }
        val clean = CloudDataPolicy.cleanStorage(JSONObject(raw)).toString()
        val prefs = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE)
        if (meta(c).getBoolean("web_capture_failed", false)) meta(c).edit().putBoolean("web_capture_failed", false).commit()
        if (prefs.getString("storage", null) == clean) true else {
            changed("web/saveWeb")
            require(prefs.edit().putString("storage", clean).commit()) { "WEB_CACHE_WRITE_FAILED" }
            true
        }
    } catch (_: Exception) {
        changed("web/saveWeb_failed"); webVerified = false
        meta(c).edit().putBoolean("web_capture_failed", true).commit()
        false
    }
    fun web(c: Context): String = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).getString("storage", "null") ?: "null"

    private class Transport(c: Context): Remote {
        override var renewLease: (() -> Unit)? = null
        private val cache = File(c.noBackupFilesDir, "cloud_manifest_cache")
        private val auth = CloudSession(c)
        private val authLock = Any()
        private var sessionCache: JSONObject? = null
        private fun currentSession(): JSONObject = synchronized(authLock) {
            val cached = sessionCache
            if (cached != null && cached.optLong("expires_at") > System.currentTimeMillis()/1000 + 120) cached
            else auth.session().also { sessionCache = it }
        }
        private val client = OkHttpClient.Builder().connectTimeout(20, TimeUnit.SECONDS).readTimeout(60, TimeUnit.SECONDS)
            .authenticator { _, response ->
                // One server-driven refresh covers clock skew without an authentication retry loop.
                if (response.priorResponse != null) null else synchronized(authLock) {
                    val current = currentSession().getString("access_token")
                    val token = if (response.request.header("Authorization") != "Bearer $current") current
                        else auth.refreshAccessToken().also { sessionCache = auth.session() }
                    response.request.newBuilder().header("Authorization", "Bearer $token").build()
                }
            }.build()
        private fun request(path: String): Request.Builder {
            val s = currentSession()
            return Request.Builder().url(BuildConfig.SUPABASE_URL + path).header("apikey", BuildConfig.SUPABASE_ANON_KEY)
                .header("Authorization", "Bearer " + s.getString("access_token"))
        }
        override fun uid(): String = currentSession().getJSONObject("user").getString("id")
        override fun head(): JSONObject? {
            val req = request("/rest/v1/mr_cloud_heads?select=*&owner_id=eq." + uid()).get().build()
            val bytes = execute(req, 64 * 1024)
            val rows = JSONArray(String(bytes, Charsets.UTF_8))
            return if (rows.length() == 0) null else rows.getJSONObject(0)
        }
        override fun rpc(name: String, body: JSONObject): JSONObject {
            val sent = elapsed()
            val response = JSONObject(String(execute(request("/rest/v1/rpc/$name")
                .post(body.toString().toRequestBody("application/json".toMediaType())).build(), 64 * 1024), Charsets.UTF_8))
            return response.put("_lease_deadline_elapsed", CloudLeaseClock.deadline(response, sent, elapsed()))
        }
        override fun put(hash: String, bytes: ByteArray) {
            renewLease?.invoke()
            require(CloudVault.validHash(hash))
            val req = request("/storage/v1/object/mr-private-state/${uid()}/$hash")
                .post(bytes.toRequestBody("application/octet-stream".toMediaType())).build()
            client.newCall(req).execute().use { r ->
                if (!r.isSuccessful) {
                    // Storage sometimes returns 400 with a 409 status in the JSON body.
                    val body = r.body?.string()?.take(4096).orEmpty()
                    val code = try { JSONObject(body).optString("statusCode") } catch (_: Exception) { "" }
                    require(r.code == 409 || code == "409") { "CLOUD_UPLOAD_HTTP_${r.code}" }
                }
            }
        }
        override fun get(hash: String): ByteArray {
            renewLease?.invoke()
            require(CloudVault.validHash(hash))
            if (cache.exists()) {
                val cached = cache.readBytes()
                if (CloudVault.hash(cached) == hash) return cached
            }
            val bytes = execute(request("/storage/v1/object/authenticated/mr-private-state/${uid()}/$hash").get().build(), CloudVault.MAX_MANIFEST)
            if (bytes.firstOrNull() == '{'.code.toByte() && CloudVault.hash(bytes) == hash) {
                val tmp = File(cache.parentFile, cache.name + ".tmp"); tmp.writeBytes(bytes); require(tmp.renameTo(cache))
            }
            return bytes
        }
        private fun execute(req: Request, max: Int): ByteArray = client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) {
                val errorBody = r.body?.string()?.take(4096).orEmpty()
                val reason = listOf("CLOUD_REVISION_CONFLICT", "OTHER_DEVICE_ACTIVE", "AUTH_REQUIRED").firstOrNull { errorBody.contains(it) }
                error(reason ?: "CLOUD_HTTP_${r.code}")
            }
            val out = java.io.ByteArrayOutputStream()
            r.body?.byteStream()?.use { input ->
                val buffer = ByteArray(8192)
                while (true) { val n = input.read(buffer); if (n < 0) break
                    require(out.size() + n <= max) { "CLOUD_RESPONSE_TOO_LARGE" }; out.write(buffer, 0, n) }
            }
            out.toByteArray()
        }
    }
    private fun preferenceFiles(c: Context): List<String> = File(c.applicationInfo.dataDir, "shared_prefs")
        .listFiles()?.map { it.name.removeSuffix(".xml") }?.filter {
            it.endsWith(".bak").not() && CloudDataPolicy.portablePreferenceFile(it)
        }?.distinct()?.sorted() ?: emptyList()
    private fun typedPreferences(c: Context, name: String): ByteArray {
        val values = JSONObject()
        c.getSharedPreferences(name, Context.MODE_PRIVATE).all.toSortedMap().forEach { (key, value) ->
            if (CloudDataPolicy.portablePreference(key)) {
                val type = when (value) { is String -> "string"; is Long -> "long"; is Int -> "int";
                    is Boolean -> "bool"; is Float -> "float"; is Set<*> -> "set"; else -> error("UNKNOWN_PREF_TYPE") }
                var v: Any? = if (value is Set<*>) JSONArray(value.sortedBy { it.toString() }) else value
                if (v is String) {
                    val parsed = try { org.json.JSONTokener(v).nextValue() } catch (_: Exception) { null }
                    if (parsed is JSONObject || parsed is JSONArray) v = CloudDataPolicy.clean(parsed).toString()
                }
                values.put(key, JSONObject().put("type", type).put("value", v))
            }
        }
        return values.toString().toByteArray()
    }
    private fun restorePreferences(c: Context, name: String, file: File) {
        require(name.matches(Regex("[A-Za-z0-9_.-]+")) && name != PREFS)
        val prefs = c.getSharedPreferences(name, Context.MODE_PRIVATE)
        val editor = prefs.edit()
        prefs.all.keys.filter { CloudDataPolicy.portablePreference(it) }.forEach { editor.remove(it) }
        val values = JSONObject(file.readText())
        values.keys().forEach { key ->
            if (!CloudDataPolicy.portablePreference(key)) return@forEach
            val v = values.getJSONObject(key)
            when (v.getString("type")) {
                "string" -> editor.putString(key, v.getString("value"))
                "long" -> editor.putLong(key, v.getLong("value"))
                "int" -> editor.putInt(key, v.getInt("value"))
                "bool" -> editor.putBoolean(key, v.getBoolean("value"))
                "float" -> editor.putFloat(key, v.getDouble("value").toFloat())
                "set" -> { val a = v.getJSONArray("value"); editor.putStringSet(key, (0 until a.length()).map { a.getString(it) }.toSet()) }
                else -> error("UNSUPPORTED_PREF_TYPE")
            }
        }
        if (name == "market_radar") editor.putBoolean("service_running", false).putString("execution_mode", "paper")
            .putBoolean("execution_sandbox_enabled", false)
        require(editor.commit()) { "PREFERENCE_RESTORE_FAILED" }
    }
    private data class Source(val path: String, val bytes: ByteArray? = null, val file: File? = null, val remoteEntry: JSONObject? = null) {
        fun stream() = bytes?.inputStream() ?: file?.inputStream() ?: error("REMOTE_HISTORY_HAS_NO_LOCAL_STREAM")
        fun fingerprint(stats: RecoveryDiagnostics.PassStats? = null): String {
            remoteEntry?.let { return it.getString("sha256") }
            try {
                val md = MessageDigest.getInstance("SHA-256")
                var read = 0L
                stream().use { input -> val b = ByteArray(32768); while (true) { val n = input.read(b); if (n < 0) break; md.update(b, 0, n); read += n } }
                stats?.bytesHashed?.addAndGet(read); stats?.filesHashed?.incrementAndGet()
                return md.digest().joinToString("") { "%02x".format(it) }
            } catch (e: Exception) {
                if (isVanished(e)) throw inventoryUnstable("hash", path, e)
                throw e
            }
        }
    }
    /** Test seams: run after the inventory *list* (before signature) or just before a walk. Cleared by [resetInventoryHooksForTest]. */
    @Volatile internal var testAfterInventoryList: ((List<File>) -> Unit)? = null
    @Volatile internal var testBeforeInventory: (() -> Unit)? = null
    internal const val INVENTORY_ATTEMPTS = 2
    internal fun resetInventoryHooksForTest() { testAfterInventoryList = null; testBeforeInventory = null }

    private fun isVanished(e: Throwable): Boolean =
        e is java.nio.file.NoSuchFileException || e is java.io.FileNotFoundException

    private fun inventoryUnstable(stage: String, relPath: String, error: Throwable): InventoryUnstableException {
        val parts = relPath.removePrefix("/").split('/')
        val store = when {
            parts.isEmpty() -> "files/(root)"
            parts[0] == "prefs" -> "prefs/" + RecoveryDiagnostics.safeName(parts.getOrElse(1) { "unknown" }.removeSuffix(".json"))
            parts[0] == "files" && parts.size == 1 -> "files/(root)"
            parts[0] == "files" -> "files/" + RecoveryDiagnostics.safeName(parts.getOrElse(1) { "(root)" })
            else -> "files/" + RecoveryDiagnostics.safeName(parts[0])
        }
        val leaf = RecoveryDiagnostics.nameClass(if (relPath.startsWith("files/") || relPath.startsWith("prefs/")) relPath else "files/$relPath")
            .substringAfterLast('/')
        return InventoryUnstableException(stage, store, leaf, error.javaClass.simpleName)
    }

    private fun inventory(c: Context): List<Source> {
        testBeforeInventory?.invoke()
        val root = c.filesDir
        val files = ArrayList<Source>()
        val listed = ArrayList<File>()
        fun walk(dir: File) {
            val children = dir.listFiles() ?: return
            for (child in children) {
                try {
                    val isDir = child.isDirectory
                    val isFile = child.isFile
                    if (!isDir && !isFile) {
                        if (!child.exists()) {
                            val path = try { child.relativeTo(root).invariantSeparatorsPath } catch (_: Exception) { child.name }
                            if (CloudDataPolicy.portablePath(path)) throw inventoryUnstable("inventory", "files/$path", java.nio.file.NoSuchFileException(child.path))
                        }
                        continue
                    }
                    if (isDir) {
                        val path = child.relativeTo(root).invariantSeparatorsPath
                        if (CloudDataPolicy.portablePath(path)) walk(child)
                    } else {
                        val path = child.relativeTo(root).invariantSeparatorsPath
                        if (!CloudDataPolicy.portablePath(path)) continue
                        require(CloudDataPolicy.ownedFile(root, child)) { "SYMLINK_NOT_BACKED_UP" }
                        files += Source("files/$path", file = child)
                        listed += child
                    }
                } catch (e: InventoryUnstableException) { throw e }
                catch (e: Exception) {
                    if (isVanished(e)) {
                        val path = try { child.relativeTo(root).invariantSeparatorsPath } catch (_: Exception) { child.name }
                        throw inventoryUnstable("inventory", "files/$path", e)
                    }
                    throw e
                }
            }
        }
        walk(root)
        testAfterInventoryList?.invoke(listed.toList())
        val cold = ColdHistory.remoteOnly(c)
        val livePaths = files.mapTo(hashSetOf()) { it.path }
        val virtual = cold.keys().asSequence().filter { path -> path !in livePaths }
            .map { path -> Source(path, remoteEntry = cold.getJSONObject(path)) }.toList()
        return (files + virtual + preferenceFiles(c).map { Source("prefs/$it.json", bytes = typedPreferences(c, it)) }).sortedBy { it.path }
    }
    private fun signature(sources: List<Source>): Map<String, String> = sources.associate { source ->
        source.path to try {
            source.remoteEntry?.let { "remote:" + it.getString("sha256") }
                ?: source.file?.let { RecoveryPassGate.fileSignature(it) } ?: RecoveryPassGate.bytesSignature(source.bytes!!)
        } catch (e: Exception) {
            if (isVanished(e)) throw inventoryUnstable("signature", source.path, e)
            throw e
        }
    }.toSortedMap()

    private fun recordUnstable(stats: RecoveryDiagnostics.PassStats, e: InventoryUnstableException) {
        stats.gateReason = "INVENTORY_UNSTABLE"
        stats.errorStage = e.stage
        stats.errorStore = e.store
        stats.errorFile = e.safeFile
        stats.errorClass = e.errorClass
    }

    /** One in-pass retry of inventory+signature. Returns null after a deferred unstable pass (no commit, no hash). */
    private fun collectStableInventory(c: Context, stats: RecoveryDiagnostics.PassStats, revision: Long, manifestSha: String): Pair<List<Source>, Map<String, String>>? {
        var last: InventoryUnstableException? = null
        repeat(INVENTORY_ATTEMPTS) {
            try {
                val sources = inventory(c)
                return sources to signature(sources)
            } catch (e: InventoryUnstableException) {
                last = e
                recordUnstable(stats, e)
            }
        }
        deferUnstable(c, stats, last!!, revision, manifestSha)
        return null
    }

    private fun deferUnstable(c: Context, stats: RecoveryDiagnostics.PassStats, e: InventoryUnstableException, revision: Long, manifestSha: String) {
        recordUnstable(stats, e)
        stats.mode = "DEFER"
        wakeups.pass("deferred")
        state = "INVENTORY_UNSTABLE"
        val detail = "INVENTORY_UNSTABLE/${e.stage}/${e.store}/${e.safeFile}/${e.errorClass}"
        meta(c).edit().putString("last_error", detail).apply()
        val history = budgetHistory(c)
        val prereq = RecoveryBudget.prereq("INVENTORY_UNSTABLE", revision, manifestSha)
        val decidePrereq = if (history?.lastPrereq?.startsWith("INVENTORY_UNSTABLE|") == true) history.lastPrereq else prereq
        val budget = RecoveryBudget.decide(RecoveryBudget.Input(
            correctnessReason = "INVENTORY_UNSTABLE",
            history = history, nowWallMs = wallClock(), background = background(),
            trigger = stats.trigger, prereq = decidePrereq))
        stats.budget = if (budget == RecoveryBudget.RUN) "INVENTORY_UNSTABLE" else budget
        stats.budgetPrereq = prereq
        // Refresh the persisted cooldown only when this attempt is allowed to count as a new expensive try.
        // Later ticks still inside the gap must not move last_full_end, or backoff would never elapse.
        if (budget == RecoveryBudget.RUN || history == null || history.lastFullEndWallMs <= 0L) {
            stats.expensiveWorkStarted = true
        }
    }
    private fun fingerprints(sources: List<Source>, heartbeat: () -> Unit = {}) =
        currentPass.let { stats -> sources.associate { heartbeat(); it.path to it.fingerprint(stats) }.toSortedMap() }
    private fun manifestFingerprints(manifest: JSONObject): Map<String, String> {
        val entries = manifest.getJSONObject("entries")
        return entries.keys().asSequence().associateWith { entries.getJSONObject(it).getString("sha256") }.toSortedMap()
    }
    private fun applyStage(c: Context, stage: File, manifest: JSONObject) {
        val entries = manifest.getJSONObject("entries")
        val obsolete = inventory(c).filter { !entries.has(it.path) && it.file != null }.map { it.file!! }
        CloudRestoreTransaction(c.filesDir, c.noBackupFilesDir).activate(stage, entries, obsolete,
            preferences = { name, file -> restorePreferences(c, name, file) })
    }
    @Synchronized fun runPass(c: Context, trigger: String = "worker") {
        val stats = RecoveryDiagnostics.PassStats(trigger) { elapsed() }
        currentPass = stats
        coldTrimEntries = null
        wakeups.pass(trigger)
        stats.signals = signals.drain()
        // Shared inventory guard: a pass (inventory -> hash_before -> upload -> hash_after -> commit)
        // never overlaps an evaluation gzip activation/removal, which needs the write side.
        val guard = EvaluationStore.inventoryGuard.readLock()
        guard.lock()
        try { runPassMeasured(c, stats) } finally {
            guard.unlock()
            coldTrimEntries?.let { ColdHistory.trim(c, it) }
            currentPass = null
            val total = stats.finish(state.replace(": ", "/").replace(Regex("[^A-Za-z0-9_/]"), "_").take(80).ifBlank { "UNKNOWN" })
            lastPass = stats.toJson(total)
            // Any pass that started hashing the inventory (success or failure) starts the cooldown,
            // so a failing/retrying pass is bounded exactly like a successful one. Non-portable prefs.
            if (stats.hashingStarted || stats.expensiveWorkStarted) runCatching {
                val m = meta(c)
                val endReason = if (stats.gateReason == "INVENTORY_UNSTABLE") "INVENTORY_UNSTABLE"
                else RecoveryBudget.correctnessReason(
                    ready = ready, canMonitor = canMonitor(),
                    restorePending = File(c.noBackupFilesDir, "cloud_restore_pending").exists(),
                    webCaptureFailed = m.getBoolean("web_capture_failed", false),
                    initialized = m.getBoolean("initialized", false),
                    revision = m.getLong("revision", 0L), localRevision = m.getLong("revision", 0L),
                    headManifestSha256 = m.getString("checkpoint_sha256", "").orEmpty(),
                    localManifestSha256 = m.getString("checkpoint_sha256", "").orEmpty())
                // Persist the *end-of-pass* token so a successful first backup records "OK"
                // (not NOT_INITIALIZED). The next pass compares this to the post-claim remote
                // revision/manifest: a still-failing flag keeps backoff, a remote change retries.
                // An inventory race records INVENTORY_UNSTABLE|rev|manifest so later ticks
                // stay on the cooldown instead of hashing again immediately.
                meta(c).edit().putLong(BUDGET_END, wallClock()).putLong(BUDGET_DURATION, total)
                    .putString(BUDGET_PREREQ, RecoveryBudget.prereq(endReason, m.getLong("revision", 0L),
                        m.getString("checkpoint_sha256", "").orEmpty())).apply()
            }
            if ((stats.mode != "SKIP" && stats.mode != "DEFER") || skipLog.due(elapsed()))
                runCatching { LogBuffer.add('I', "CloudRecovery", stats.logLine(total)) }
            if (storageWalk.due(elapsed())) requestStorageWalk(c)
            // R7: evaluation storage migration is no longer triggered from the recovery pass; it is
            // scheduled independently into the IST night window (EvaluationNightScheduler).
        }
    }
    private const val BUDGET_END = "budget_full_end_wall_ms"
    private const val BUDGET_DURATION = "budget_full_duration_ms"
    private const val BUDGET_PREREQ = "budget_last_prereq"
    private fun budgetHistory(c: Context): RecoveryBudget.History? = meta(c).let { m ->
        val end = m.getLong(BUDGET_END, 0L)
        if (end <= 0L) null else RecoveryBudget.History(end, m.getLong(BUDGET_DURATION, 0L),
            m.getString(BUDGET_PREREQ, "").orEmpty())
    }
    /** Queue one bounded storage walk on the low-priority diagnostics thread. Never blocks the caller. */
    internal fun requestStorageWalk(c: Context): Boolean {
        if (!storageWalkRunning.compareAndSet(false, true)) return false
        return try {
            diagExecutor.execute { try { logStorage(c) } catch (_: Throwable) { } finally { storageWalkRunning.set(false) } }
            true
        } catch (_: Throwable) { storageWalkRunning.set(false); false }
    }
    /** Read-only, bounded storage attribution for the 15.58 GB question. Relative top-level names only.
     * Bounds: <= MAX_WALK_ENTRIES entries and WALK_BUDGET_MS per root; unreadable entries counted. */
    private fun logStorage(c: Context) {
        val data = RecoveryDiagnostics.topLevelUsage(File(c.applicationInfo.dataDir), "data")
        val files = RecoveryDiagnostics.topLevelUsage(c.filesDir, "files")
        val noBackup = RecoveryDiagnostics.topLevelUsage(c.noBackupFilesDir, "no_backup")
        val outbox = RecoveryDiagnostics.rawOutbox(File(c.filesDir, BnfRawCapture.DIRECTORY), File(c.noBackupFilesDir, "bnf_table_ack_v1"))
        val evalFamilies = RecoveryDiagnostics.prefixUsage(
            File(c.filesDir, "day_evaluation"), "day_evaluation",
            listOf("snapshots_", "chain_filtered_v3_", "outcomes_", "teacher_research_"))
        val cacheFamilies = RecoveryDiagnostics.prefixUsage(
            File(c.filesDir, "evaluation_local_cache"), "evaluation_local_cache",
            listOf("brain_snapshots_", "brain_snapshot_summaries_", "brain_snapshot_trim_", "build3_ab_"))
        listOf(data.logLine(), files.logLine(), noBackup.logLine(), outbox.logLine(),
            evalFamilies.logLine(), cacheFamilies.logLine()).forEach { LogBuffer.add('I', "CloudRecovery", it) }
        lastStorage = JSONObject().put("data", data.toJson()).put("files", files.toJson())
            .put("no_backup", noBackup.toJson()).put("raw_outbox", outbox.toJson())
            .put("day_evaluation_families", evalFamilies.toJson())
            .put("evaluation_local_cache_families", cacheFamilies.toJson())
        lastStorageElapsed = elapsed()
    }
    /** Phone route (pinned PWA c5148011 and candidate dead1df share log-viewer.js byte-for-byte; Logs tab -> CSV/TXT export calls NativeBridge.getLogBuffer): at most once a
     * minute, appends one bounded RECOVERY_DIAG_SNAPSHOT line and, if the storage breakdown is missing or older than
     * 30 min, queues a fresh walk (its STORAGE_BREAKDOWN lines appear on the next refresh/export). Never blocks. */
    fun exportDiagnostics(c: Context) {
        val now = elapsed()
        if (!exportSnapshot.due(now)) return
        val m = meta(c)
        val snapshot = JSONObject().put("schema", "mr.recovery_diag.v1").put("state", state).put("ready", ready)
            .put("monitor_ready", canMonitor()).put("revision", m.getLong("revision", 0))
            .put("verified_files", m.getInt("verified_files", 0)).put("verified_bytes", m.getLong("verified_bytes", 0))
            .put("budget_last_full_ms", m.getLong(BUDGET_DURATION, 0)).put("budget_last_full_end_ms", m.getLong(BUDGET_END, 0))
            .put("last_pass", lastPass ?: JSONObject.NULL).put("wakeups", wakeups.toJson())
            .put("eval_storage", runCatching { EvaluationStorageMigrator.diagnostics(c) }.getOrNull() ?: JSONObject.NULL)
            .put("cold_history", ColdHistory.diagnostics(c))
            .put("storage", lastStorage ?: JSONObject.NULL)
        val text = snapshot.toString()
        LogBuffer.add('I', "CloudRecovery", "RECOVERY_DIAG_SNAPSHOT " +
            (if (text.length <= MAX_SNAPSHOT_CHARS) text else text.take(MAX_SNAPSHOT_CHARS) + "...TRUNCATED"))
        if (lastStorage == null || now - lastStorageElapsed > 30 * 60_000L) requestStorageWalk(c)
    }
    private const val MAX_SNAPSHOT_CHARS = 12_000
    /** One-glance status for the native About dialog. In-memory values only; touches no files. */
    fun aboutSummary(c: Context): String = try {
        val p = lastPass
        val m = meta(c)
        val files = lastStorage?.optJSONObject("files")
        buildString {
            append("\n\nRecovery: rev ").append(m.getLong("revision", 0)).append(" · ").append(state.take(40))
            append("\ncheckpoint: ").append(m.getInt("verified_files", 0)).append(" files / ")
                .append(m.getLong("verified_bytes", 0) / (1024 * 1024)).append(" MiB")
            if (p != null) append("\nlast pass: ").append(p.optString("mode")).append(" ")
                .append(p.optLong("total_ms") / 1000).append(" s, hashed ")
                .append(p.optLong("bytes_hashed") / (1024 * 1024)).append(" MiB, ").append(p.optString("budget").ifBlank { p.optString("gate_reason") }.take(32))
            if (files != null) append("\nfiles dir: ").append(files.optLong("bytes") / (1024 * 1024)).append(" MiB")
                .append(if (files.optBoolean("incomplete")) " (INCOMPLETE)" else "")
            else append("\nstorage breakdown: not measured yet (open Logs tab)")
        }
    } catch (_: Throwable) { "" }
    private fun runPassMeasured(c: Context, stats: RecoveryDiagnostics.PassStats) {
        val hadMonitorLease = canMonitor()
        try {
            stats.stage("claim")
            if (!signedIn(c)) { state = "APP_SIGN_IN_REQUIRED"; return }
            val transport = remoteFactory(c)
            val uid = transport.uid()
            val metadata = meta(c)
            require(owner(c).isBlank() || owner(c) == uid) { "DIFFERENT_APP_ACCOUNT" }
            val device = metadata.getString("device", null) ?: UUID.randomUUID().toString().also {
                require(metadata.edit().putString("device", it).putString("owner", uid).commit())
            }
            val vault = CloudVault(transport)
            var head = transport.head()
            var revision = head?.getLong("revision") ?: 0L
            var localRevision = metadata.getLong("revision", 0L)
            val remoteWriter = head?.optString("device_id")
            val hasCloud = head != null && !head.isNull("manifest_sha256")
            var oldManifest = if (hasCloud) vault.manifest(head!!.getString("manifest_sha256"), BuildConfig.VERSION_CODE) else null
            // A lost commit response must not become a false competing-device conflict.
            // This install's UUID is private local identity; only its own ambiguous commit can be rebased.
            if (hasCloud && remoteWriter == device && revision != localRevision && metadata.getBoolean("initialized", false)) {
                require(metadata.edit().putLong("revision", revision).commit())
                localRevision = revision
            }
            val claim = JSONObject().put("p_device", device).put("p_expected", revision)
            head = transport.rpc("mr_cloud_claim", claim)
            leaseUntil = head.getLong("_lease_deadline_elapsed")
            var lastRenewal = elapsed()
            val leaseRenewalLock = Any()
            transport.renewLease = { synchronized(leaseRenewalLock) {
                val now = elapsed()
                if (now - lastRenewal >= 30_000) {
                    val renewed = transport.rpc("mr_cloud_claim", JSONObject().put("p_device", device).put("p_expected", revision))
                    leaseUntil = renewed.getLong("_lease_deadline_elapsed")
                    lastRenewal = now
                }
            } }
            CloudArchive.bindAckRoot(c.noBackupFilesDir)
            val restorePendingFile = File(c.noBackupFilesDir, "cloud_restore_pending").exists()
            val initializedFlag = metadata.getBoolean("initialized", false)
            val restoreNeeded = !ready && oldManifest != null && (!initializedFlag || revision != localRevision || restorePendingFile)
            if (restoreNeeded) {
                val sourceManifest = oldManifest!!
                val restorePrereq = RecoveryBudget.prereq("RESTORE_PENDING", revision,
                    head?.optString("manifest_sha256").orEmpty())
                val restoreBudget = RecoveryBudget.decide(RecoveryBudget.Input(
                    correctnessReason = "RESTORE_PENDING", history = budgetHistory(c), nowWallMs = wallClock(),
                    background = background(), trigger = stats.trigger, prereq = restorePrereq))
                stats.budget = restoreBudget
                if (restoreBudget != RecoveryBudget.RUN) {
                    stats.mode = "DEFER"
                    state = "RESTORE_RETRY_BACKOFF"
                    wakeups.pass("deferred")
                } else {
                    stats.expensiveWorkStarted = true
                    stats.budgetPrereq = restorePrereq
                    state = "RESTORING_VERIFIED_CLOUD_STATE"
                    stats.stage("restore")
                    val current = fingerprints(inventory(c))
                    val recovering = File(c.noBackupFilesDir, "cloud_restore_pending").exists()
                    if (!recovering && !initializedFlag && inventory(c).any { it.path.startsWith("files/") } &&
                        current != manifestFingerprints(sourceManifest)) error("LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED")
                    if (!recovering && initializedFlag && revision != localRevision &&
                        metadata.getString("fingerprint", "") != fingerprintMap(current) && current != manifestFingerprints(sourceManifest)) {
                        error("LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED")
                    }
                    val stage = File(c.noBackupFilesDir, "cloud_restore_stage")
                    if (stage.exists()) stage.deleteRecursively()
                    vault.stage(sourceManifest, stage)
                    applyStage(c, stage, sourceManifest)
                    require(metadata.edit().putLong("revision", revision).putBoolean("initialized", true)
                        .putString("fingerprint", fingerprintMap(fingerprints(inventory(c)))).commit())
                }
            } else if (ready && revision != localRevision) error("CLOUD_REVISION_CONFLICT")
            // The existing install already has a verified checkpoint. After a
            // successful owner/device/revision claim, new local files may upload
            // in the background without withholding market polls until the full
            // inventory finishes. Fresh installs and incomplete restores do not
            // satisfy this admission. Monitoring still expires with the lease.
            val localWebCaptured = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage")
            if (CloudMonitorResume.eligible(
                    metadata.getBoolean("initialized", false), localRevision, revision,
                    device, remoteWriter, metadata.getString("checkpoint_sha256", "").orEmpty(),
                    head?.optString("manifest_sha256").orEmpty(),
                    oldManifest?.optJSONObject("entries")?.has("prefs/cloud_web_cache_v1.json") == true,
                    localWebCaptured, metadata.getBoolean("web_capture_failed", false),
                    File(c.noBackupFilesDir, "cloud_restore_pending").exists())) {
                ready = true
                webVerified = true
                if (canMonitor() && !legacyStarted && legacySideEffects) {
                    legacyStarted = true
                    PositionTickUploadRunner.onProcessStart(c, PositionTickDrainTrigger.APP_START)
                    DailyReviewScheduler.request(c, "verified_local_checkpoint")
                    CaptureRuntime.ensure(c)
                    CaptureRuntime.reconcile()
                }
                if (canMonitor() && !hadMonitorLease && legacySideEffects)
                    MarketOpenScheduler.maybeStartIngestionNow(c, "verified_local_checkpoint")
            }
            if (stats.mode == "DEFER" && state == "RESTORE_RETRY_BACKOFF") return
            // Resume an interrupted acknowledged prune from the confirmed head. This runs after
            // the claim (lease/ownership already checked) and never deletes a file that is not
            // in that manifest with a matching hash. Unreferenced pending/Paper files stay.
            if (oldManifest != null && metadata.getBoolean("initialized", false) &&
                revision == metadata.getLong("revision", 0L) &&
                !File(c.noBackupFilesDir, "cloud_restore_pending").exists()) {
                CloudArchive.pruneAcknowledged(c.filesDir, oldManifest.optJSONObject("entries") ?: JSONObject())
            }
            // Quiet-pass gate: evaluated only after the claim above has renewed the
            // lease and after restore/monitor-resume checks. SKIP never commits,
            // prunes, restores or deletes; anything uncertain runs the FULL pass.
            stats.stage("gate")
            // After a vanished/replaced inventory, later ticks inside the cooldown
            // renew the lease but must not walk or hash again (phone: two FULL walks
            // 3.5 s apart both died at gate with NoSuchFileException and no backoff).
            val priorBudget = budgetHistory(c)
            if (priorBudget != null && priorBudget.lastPrereq.startsWith("INVENTORY_UNSTABLE|")) {
                val earlyCorrectness = RecoveryBudget.correctnessReason(
                    ready = ready, canMonitor = canMonitor(),
                    restorePending = File(c.noBackupFilesDir, "cloud_restore_pending").exists(),
                    webCaptureFailed = metadata.getBoolean("web_capture_failed", false),
                    initialized = metadata.getBoolean("initialized", false),
                    revision = revision, localRevision = metadata.getLong("revision", 0L),
                    headManifestSha256 = head?.optString("manifest_sha256").orEmpty(),
                    localManifestSha256 = metadata.getString("checkpoint_sha256", "").orEmpty())
                if (!RecoveryBudget.isImmediateSafety(earlyCorrectness)) {
                    val earlyBudget = RecoveryBudget.decide(RecoveryBudget.Input(
                        correctnessReason = "INVENTORY_UNSTABLE",
                        history = priorBudget, nowWallMs = wallClock(), background = background(),
                        trigger = stats.trigger, prereq = priorBudget.lastPrereq))
                    if (earlyBudget != RecoveryBudget.RUN) {
                        stats.mode = "DEFER"
                        stats.gateReason = "INVENTORY_UNSTABLE"
                        stats.budget = earlyBudget
                        stats.budgetPrereq = priorBudget.lastPrereq
                        state = "INVENTORY_UNSTABLE"
                        wakeups.pass("deferred")
                        return
                    }
                }
            }
            val collected = collectStableInventory(c, stats, revision, head?.optString("manifest_sha256").orEmpty())
                ?: return
            val gateSources = collected.first
            val gateSignature = collected.second
            // Keep the real mutation count. A same-size rewrite that restores mtime keeps the
            // stat signature, so the FileObserver/deliverMutation signal must still force a
            // FULL pass. Acknowledged prune may therefore cost one extra safe pass when
            // observers fire; that is preferred to dropping an unrelated write.
            val gate = RecoveryPassGate.decide(verifiedBaseline, RecoveryPassGate.Observation(
                ready = ready, canMonitor = canMonitor(),
                restorePending = File(c.noBackupFilesDir, "cloud_restore_pending").exists(),
                webCaptureFailed = metadata.getBoolean("web_capture_failed", false),
                revision = revision, localRevision = metadata.getLong("revision", 0L),
                headManifestSha256 = head?.optString("manifest_sha256").orEmpty(),
                localManifestSha256 = metadata.getString("checkpoint_sha256", "").orEmpty(),
                mutation = mutations.get(), signature = gateSignature,
                nowElapsed = elapsed()))
            stats.gateReason = gate
            if (gate == RecoveryPassGate.SKIP) {
                coldTrimEntries = oldManifest?.optJSONObject("entries")
                stats.mode = "SKIP"
                wakeups.pass("skipped_unchanged")
                stats.portableFiles = gateSources.size.toLong()
                stats.portableBytes = gateSources.sumOf { it.file?.length() ?: it.bytes?.size?.toLong() ?: 0L }
                filesTotal = gateSources.size; filesChecked = gateSources.size
                return
            }
            // Bounded recovery work while changes keep arriving (RecoveryBudget). Evaluated after the claim,
            // so a deferred pass has renewed the lease and re-checked ownership/revision like any other.
            val correctness = RecoveryBudget.correctnessReason(ready = ready, canMonitor = canMonitor(),
                    restorePending = File(c.noBackupFilesDir, "cloud_restore_pending").exists(),
                    webCaptureFailed = metadata.getBoolean("web_capture_failed", false),
                    initialized = metadata.getBoolean("initialized", false),
                    revision = revision, localRevision = metadata.getLong("revision", 0L),
                    headManifestSha256 = head?.optString("manifest_sha256").orEmpty(),
                    localManifestSha256 = metadata.getString("checkpoint_sha256", "").orEmpty())
            val budgetPrereq = RecoveryBudget.prereq(correctness, revision,
                head?.optString("manifest_sha256").orEmpty())
            val budget = RecoveryBudget.decide(RecoveryBudget.Input(
                correctnessReason = correctness,
                history = budgetHistory(c), nowWallMs = wallClock(), background = background(),
                trigger = stats.trigger, prereq = budgetPrereq))
            stats.budget = budget
            stats.budgetPrereq = budgetPrereq
            if (budget != RecoveryBudget.RUN) {
                stats.mode = "DEFER"
                wakeups.pass("deferred")
                stats.portableFiles = gateSources.size.toLong()
                stats.portableBytes = gateSources.sumOf { it.file?.length() ?: it.bytes?.size?.toLong() ?: 0L }
                // Never claims a checkpoint it did not verify; local files stay as the durable pending copy.
                // A due scrub with no observed change keeps the existing label.
                if (gate != "SCRUB_DUE") state = "LOCAL_CHANGES_PENDING_UPLOAD"
                return
            }
            verifiedBaseline = null
            state = "CHECKING_PENDING_CACHE"
            stats.stage("inventory")
            observeFiles(c)
            val snapshotMutation = mutations.get()
            val stable = collectStableInventory(c, stats, revision, head?.optString("manifest_sha256").orEmpty())
                ?: return
            val sources = stable.first
            filesChecked = 0; filesTotal = sources.size
            val baselineSignature = stable.second // stat taken before hashing: later edits force FULL
            stats.portableFiles = sources.size.toLong()
            stats.portableBytes = sources.sumOf { it.file?.length() ?: it.bytes?.size?.toLong() ?: 0L }
            stats.stage("hash_before")
            stats.hashingStarted = true
            stats.expensiveWorkStarted = true
            val before = fingerprints(sources) { transport.renewLease?.invoke() }
            val sizes = sources.associate { it.path to (it.file?.length() ?: it.bytes?.size?.toLong() ?: 0L) }
            stats.dirty = RecoveryDiagnostics.dirty(before, oldManifest?.let { manifestFingerprints(it) } ?: emptyMap(), { sizes[it] ?: 0L })
            stats.writers = runCatching { changeTrace.observe(before, sources.filter { it.bytes != null }.associate { it.path to it.bytes!! }) }.getOrNull()
            stats.stage("upload")
            val entries = JSONObject()
            val oldEntries = oldManifest?.getJSONObject("entries") ?: JSONObject()
            val receiptCache = VerifiedRecoveryUploadCache(File(c.noBackupFilesDir, "cloud_verified_upload_cache_v1/$uid"))
            val completed = java.util.concurrent.atomic.AtomicInteger()
            val pool = Executors.newFixedThreadPool(6)
            val batchFailure = java.util.concurrent.atomic.AtomicReference<Exception>()
            try {
                state = "UPLOADING_RECOVERY_DATA"
                // Wait for all workers before publishing or failing this pass. Receipts from
                // successful workers survive a later failure or a process restart.
                val jobs = sources.map { source -> java.util.concurrent.Callable {
                    batchFailure.get()?.let { throw it }
                    try {
                    transport.renewLease?.invoke()
                    val expected = before.getValue(source.path)
                    val old = oldEntries.optJSONObject(source.path)
                    val entry = if (source.remoteEntry != null) source.remoteEntry
                        else if (old != null && old.optString("sha256") == expected) old.also { stats.filesReusedManifest.incrementAndGet() }
                        else { var uploaded = false
                            receiptCache.entry(expected) { uploaded = true; stats.filesUploaded.incrementAndGet(); vault.store(stats.countingStream(source.stream())) }
                                .also { if (!uploaded) stats.filesReusedReceipt.incrementAndGet() } }
                    require(entry.getString("sha256") == expected) { "CACHE_CHANGED_DURING_UPLOAD" }
                    synchronized(completed) { filesChecked = completed.incrementAndGet() }
                    source.path to entry
                    } catch (e: Exception) { batchFailure.compareAndSet(null, e); throw e }
                } }
                pool.invokeAll(jobs).forEach { future ->
                    val result = try { future.get() }
                        catch (e: java.util.concurrent.ExecutionException) { throw (e.cause as? Exception ?: e) }
                    val (path, entry) = result
                    entries.put(path, entry)
                }
            } finally { pool.shutdownNow() }
            stats.stage("hash_after")
            require(before == fingerprints(inventory(c)) { transport.renewLease?.invoke() }) { "CACHE_CHANGED_DURING_UPLOAD" }
            stats.stage("commit")
            val retained = CloudArchive.retainedRemoteEntries(oldEntries, entries)
            retained.keys().forEach { path -> entries.put(path, retained.getJSONObject(path)) }
            val publishedFp = before.toSortedMap().also { fp ->
                retained.keys().forEach { path -> fp[path] = retained.getJSONObject(path).getString("sha256") }
            }
            if (oldManifest == null || publishedFp != manifestFingerprints(oldManifest)) {
                state = "UPLOADING_CHECKPOINT"
                stats.commitAttempted = true
                val hash = vault.publishManifest(entries, BuildConfig.VERSION_CODE)
                transport.rpc("mr_cloud_claim", claim) // renew/check lease after a large initial upload
                head = transport.rpc("mr_cloud_commit", JSONObject(claim.toString()).put("p_manifest", hash))
                val check = transport.head() ?: error("HEAD_READBACK_MISSING")
                require(check.getString("manifest_sha256") == hash && check.getLong("revision") == revision + 1) { "HEAD_READBACK_MISMATCH" }
                revision = check.getLong("revision")
                stats.commitConfirmed = true
                CloudArchive.recordAcknowledgedEntries(entries)
            }
            coldTrimEntries = entries
            val checkTime = head!!.optString("committed_at")
            val verifiedBytes = entries.keys().asSequence().sumOf { entries.getJSONObject(it).getLong("size") }
            require(metadata.edit().putLong("revision", revision).putBoolean("initialized", true)
                .putString("fingerprint", fingerprintMap(before)).putString("verified_at", checkTime)
                .putInt("verified_files", entries.length()).putLong("verified_bytes", verifiedBytes)
                .putString("checkpoint_sha256", head.getString("manifest_sha256"))
                .putString("last_error", "").commit())
            leaseUntil = maxOf(leaseUntil, head.getLong("_lease_deadline_elapsed"))
            ready = true
            stats.stage("prune")
            CloudArchive.recordAcknowledgedEntries(entries)
            CloudArchive.pruneAcknowledged(c.filesDir, entries)
            val expectedCache = before.filterNot { (path, _) ->
                path.startsWith("files/${CloudArchive.DIRECTORY}/") && !File(c.filesDir, path.removePrefix("files/")).exists()
            }
            require(metadata.edit().putString("fingerprint", fingerprintMap(expectedCache)).commit())
            stats.stage("state_check")
            val webCaptured = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage")
            webVerified = webCaptured && !metadata.getBoolean("web_capture_failed", false) && before.containsKey("prefs/cloud_web_cache_v1.json")
            // R2: the label no longer re-reads the whole inventory a third time. `before` was SHA-256 verified
            // twice (before upload and after upload, unchanged); this check covers only the commit/prune window,
            // using the same stat signatures taken BEFORE hashing (preferences: SHA-256 of their bytes), minus
            // archive files prune just removed. It is a status label: it authorises no commit, upload or delete,
            // and any difference reports pending changes (the next FULL pass re-hashes everything).
            val expectedSignature = baselineSignature.filterKeys { path -> expectedCache.containsKey(path) }
            val postCommitStable = try {
                snapshotMutation == mutations.get() && expectedSignature == signature(inventory(c))
            } catch (_: InventoryUnstableException) { false }
            state = if (!webCaptured) "PWA_CAPTURE_REQUIRED" else if (postCommitStable)
                "VERIFIED_CHECKPOINT" else "LOCAL_CHANGES_PENDING_UPLOAD"
            if (webCaptured && snapshotMutation != mutations.get()) state = "LOCAL_CHANGES_PENDING_UPLOAD"
            verifiedBaseline = if (state == "VERIFIED_CHECKPOINT" && snapshotMutation == mutations.get())
                RecoveryPassGate.Baseline(snapshotMutation, expectedSignature, revision,
                    metadata.getString("checkpoint_sha256", "").orEmpty(), elapsed()) else null
            if (webCaptured && canMonitor() && !legacyStarted && legacySideEffects) {
                legacyStarted = true
                PositionTickUploadRunner.onProcessStart(c, PositionTickDrainTrigger.APP_START)
                DailyReviewScheduler.request(c, "cloud_recovered")
                CaptureRuntime.ensure(c)
                CaptureRuntime.reconcile()
            }
            if (webCaptured && canMonitor() && !hadMonitorLease && legacySideEffects) MarketOpenScheduler.maybeStartIngestionNow(c, "cloud_recovered")
        } catch (e: InventoryUnstableException) {
            // Hash/fingerprint or a late walk vanished a file after the gate. Never commit.
            recordUnstable(stats, e)
            stats.expensiveWorkStarted = true
            state = "INVENTORY_UNSTABLE"
            meta(c).edit().putString("last_error", "INVENTORY_UNSTABLE/${e.stage}/${e.store}/${e.safeFile}/${e.errorClass}").apply()
        } catch (e: Exception) {
            verifiedBaseline = null
            val detail = e.message.orEmpty().takeIf { it.matches(Regex("[A-Z0-9_]+")) } ?: e.javaClass.simpleName
            meta(c).edit().putString("last_error", detail).commit()
            state = "PENDING_OR_BLOCKED: $detail"
            if (detail.contains("CONFLICT") || detail.contains("OTHER_DEVICE") || detail.contains("RECONCILIATION")) {
                ready = false; leaseUntil = 0
            }
            // Existing verified cache may be inspected offline. Automatic monitoring remains lease-gated.
            if (!ready && meta(c).getBoolean("initialized", false) && !File(c.noBackupFilesDir, "cloud_restore_pending").exists() &&
                detail.startsWith("CLOUD_HTTP_").not() && e is java.io.IOException) ready = true
        }
    }
    private fun fingerprintMap(map: Map<String, String>) = CloudVault.hash(map.entries.joinToString("\n") { it.key + ":" + it.value }.toByteArray())
}

/** A listed portable file vanished or could not be statted before hashing. Not a commit-worthy inventory. */
internal class InventoryUnstableException(
    val stage: String,
    val store: String,
    val safeFile: String,
    val errorClass: String
) : Exception("INVENTORY_UNSTABLE")

class CloudRecoveryWorker(c: Context, p: WorkerParameters): Worker(c, p) {
    override fun doWork(): Result { CloudRecovery.runPass(applicationContext, "worker"); return if (CloudRecovery.canMonitor()) Result.success() else Result.retry() }
}
