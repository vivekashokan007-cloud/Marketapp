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
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadPoolExecutor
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
    internal const val ACTION_CHECKPOINT_ACTIVATED = "com.marketradar.CHECKPOINT_ACTIVATED"
    private val executor = Executors.newSingleThreadScheduledExecutor()
    private const val ARCHIVE_LOOKUP_MS = 8_000L
    private val archiveExecutor = ThreadPoolExecutor(0, 1, 30, TimeUnit.SECONDS,
        java.util.concurrent.ArrayBlockingQueue(2), { task -> Thread(task, "mr-archive-export").apply { isDaemon = true } })
    private val started = AtomicBoolean(false)
    @Volatile private var ready = false
    @Volatile private var leaseUntil = 0L
    @Volatile private var state = "APP_SIGN_IN_REQUIRED"
    @Volatile private var legacyStarted = false
    @Volatile private var webVerified = false
    @Volatile private var filesChecked = 0
    @Volatile private var filesTotal = 0
    private val mutations = AtomicLong()
    private var coldTrimEntries: CheckpointEntries? = null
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
        fun close() {}
        fun head(): JSONObject?
        fun rpc(name: String, body: JSONObject): JSONObject
    }
    internal var remoteFactory: (Context) -> Remote = { Transport(it) }
    internal var archiveRemoteFactory: (Context, Long) -> Remote = { c, deadline -> Transport(c, deadline) }
    internal fun readBnfPollArchive(c: Context, session: String): JSONArray {
        val deadline = elapsed() + ARCHIVE_LOOKUP_MS
        val lookup = archiveExecutor.submit(java.util.concurrent.Callable {
            loadBnfPollArchive(c.applicationContext, session, deadline)
        })
        return try {
            lookup.get(ARCHIVE_LOOKUP_MS, TimeUnit.MILLISECONDS)
        } finally {
            if (!lookup.isDone) lookup.cancel(true)
        }
    }

    /** Read verified archive snapshots without changing the local cache or cloud head. */
    private fun loadBnfPollArchive(c: Context, session: String, deadline: Long): JSONArray {
        require(java.time.LocalDate.parse(session).toString() == session) { "INVALID_SESSION" }
        val transport = archiveRemoteFactory(c, deadline)
        try {
            val uid = transport.uid()
            require(uid.isNotBlank() && owner(c) == uid && signedInOwner(c) == uid) { "OWNER_MISMATCH" }
            val head = transport.head() ?: error("HEAD_MISSING")
            val manifestHash = head.getString("manifest_sha256")
            val vault = CloudVault(transport)
            val selected = if (manifestIndexAccess.tryLock()) try {
                manifestCache?.takeIf {
                    it.hash == manifestHash && workspaceOwner == (File(c.noBackupFilesDir, "cloud_checkpoint_index") to uid)
                }?.let { BnfPollArchive.selectSession(it.entries, session) }
            } finally { manifestIndexAccess.unlock() } else null
            val out = if (selected != null) BnfPollArchive.readSnapshots(vault, selected, session)
                else BnfPollArchive.readFromManifest(vault, manifestHash, BuildConfig.VERSION_CODE, session, c.cacheDir)
            require(transport.uid() == uid && owner(c) == uid && signedInOwner(c) == uid &&
                transport.head()?.optString("manifest_sha256") == manifestHash) { "ARCHIVE_OWNER_OR_HEAD_CHANGED" }
            return out
        } finally { transport.close() }
    }
    /** Exact audit retrieval for a later review export. No cache mutation or publication. */
    internal fun readBnfCandidateAudit(c: Context, filename: String, hash: String): JSONObject =
        restoreBnfCandidateAudit(c,filename,hash).document

    internal fun restoreBnfCandidateAudit(c: Context, filename: String, hash: String): BnfCandidateAuditArchive.Restored {
        val path = BnfCandidateAuditArchive.archivePath(filename,hash)
        val deadline = elapsed() + ARCHIVE_LOOKUP_MS
        val lookup = archiveExecutor.submit(java.util.concurrent.Callable {
            val transport = archiveRemoteFactory(c.applicationContext,deadline)
            try {
                val uid = transport.uid()
                require(uid.isNotBlank() && owner(c)==uid && signedInOwner(c)==uid) { "OWNER_MISMATCH" }
                val head = transport.head() ?: error("HEAD_MISSING")
                val manifest = head.getString("manifest_sha256")
                val vault = CloudVault(transport)
                var entry: JSONObject? = null
                vault.scanArchive(manifest,BuildConfig.VERSION_CODE,path) { p,e ->
                    if (p==path) {
                        require(entry==null) { "DUPLICATE_AUDIT_ENTRY" }
                        entry=e
                    }
                }
                val result = BnfCandidateAuditArchive.restoreExact(vault,entry ?: error("AUDIT_NOT_IN_MANIFEST"),filename,uid)
                require(transport.uid()==uid && owner(c)==uid && signedInOwner(c)==uid &&
                    transport.head()?.optString("manifest_sha256")==manifest) { "ARCHIVE_OWNER_OR_HEAD_CHANGED" }
                result
            } finally { transport.close() }
        })
        return try { lookup.get(ARCHIVE_LOOKUP_MS,TimeUnit.MILLISECONDS) }
        finally { if (!lookup.isDone) lookup.cancel(true) }
    }
    internal var signedIn: (Context) -> Boolean = { CloudSession(it).signedIn() }
    internal var signedInOwner: (Context) -> String? = { CloudSession(it).cachedOwnerId() }
    internal var elapsed: () -> Long = { android.os.SystemClock.elapsedRealtime() }
    internal var wallClock: () -> Long = { System.currentTimeMillis() }
    /** This process's importance as Android reports it (getMyMemoryState); -1 when unavailable. Seam for tests. */
    internal var processImportance: () -> Int = {
        try {
            val info = android.app.ActivityManager.RunningAppProcessInfo()
            android.app.ActivityManager.getMyMemoryState(info)
            info.importance
        } catch (_: Throwable) { -1 }
    }
    /**
     * True when the OS treats this process as unimportant for its excessive-CPU check: no visible activity,
     * no foreground service, nothing perceptible. AOSP starts the unimportant clock (and resets the CPU
     * baseline) when the process state crosses to PROCESS_STATE_SERVICE or above, which reports as importance
     * IMPORTANCE_SERVICE (300) or higher (TOP_SLEEPING 325, CANT_SAVE_STATE 350, CACHED 400). The 4 Dec
     * kill at 08:28 carried dur=3,028 s across three WorkManager runs, so a recovery job did NOT make the process
     * important; whether it reports 300 or 400 during the job is not known, so both count as background here.
     * (b552 and the first draft used IMPORTANCE_CACHED only, which a job reporting 300 would have escaped.)
     */
    internal fun maintenanceBackground(importance: Int): Boolean =
        importance >= android.app.ActivityManager.RunningAppProcessInfo.IMPORTANCE_SERVICE
    internal var background: () -> Boolean = { maintenanceBackground(processImportance()) }
    internal var legacySideEffects = true
    /** JVM tests only: Robolectric's FileObserver shadow opens one inotify instance per directory and exhausts the
     * per-user limit across tests. With observers off, changes are still caught by the stat/SHA signatures. */
    internal var fileObservers = true
    private val skipLog = RecoveryDiagnostics.Every(10 * 60 * 1000L) // quiet passes: one stats line per 10 min
    @Volatile private var currentPass: RecoveryDiagnostics.PassStats? = null
    @Volatile private var lastPass: JSONObject? = null
    @Volatile private var lastStorage: JSONObject? = null
    /**
     * In-memory copy of the DURABLE verified baseline ([RecoveryBaseline]), for the head it was
     * resolved against. Survives restart through the file; this field only avoids re-reading it.
     * Cleared on failure, restore and conflict. (Name kept for the existing reflection-based tests.)
     */
    @Volatile private var verifiedBaseline: RecoveryBaseline.Snapshot? = null
    /** elapsed() of the last inventory walk, and the mutation count read just before it. */
    @Volatile private var lastWalkElapsed = 0L
    @Volatile private var walkedAtMutation = -1L
    /** The last generation left some changes un-uploaded (unstable during hash/upload). */
    @Volatile private var pendingDirty = false
    @Volatile private var recheckNeeded = false
    private val verifiedObjectCacheLock = Any()
    private val manifestIndexAccess = java.util.concurrent.locks.ReentrantLock()
    /**
     * Durable journal of exact paths observers reported as written ([ChangeJournal]); a journaled path is
     * re-hashed whatever its stat signature says, also after a restart. [pendingForced] holds paths reported
     * before the journal exists in this process (and the test seam's directory-level reports).
     */
    @Volatile private var journal: ChangeJournal? = null
    @Volatile private var journalDir: File? = null
    private val pendingForced = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
    /**
     * True while some observed path could not be made durable (Codex R1 finding R3). The path is forced
     * in memory for this process; the DURABLE baseline is deleted and not rewritten until every such path
     * is in the journal again, so a process that dies meanwhile restarts without a baseline and re-hashes
     * (it can never reuse a hash for a write it did not record).
     */
    @Volatile private var journalDegraded = false
    @Volatile private var journalFailures = 0L
    @Volatile private var rePersistBaseline = false
    private fun journalFor(c: Context): ChangeJournal =
        journal ?: synchronized(this) {
            journal ?: ChangeJournal(File(c.noBackupFilesDir, ChangeJournal.FILE)).also { journal = it; journalDir = c.noBackupFilesDir }
        }
    private fun recordChange(path: String) {
        val j = journal
        if (j == null) { pendingForced += path; return }
        if (!j.record(path)) journalFailed(path)
    }
    private fun journalFailed(path: String) {
        pendingForced += path
        journalFailures++
        val first = !journalDegraded
        journalDegraded = true
        pendingDirty = true
        // Stop the durable baseline from vouching for a write it does not know about. Deletion normally
        // still succeeds when writes fail (storage full); if it does not, storage itself is failing.
        val cleared = journalDir?.let { runCatching { RecoveryBaseline(it).clear() }.isSuccess } ?: false
        if (first) runCatching { LogBuffer.add('W', "CloudRecovery", "CHANGE_JOURNAL_WRITE_FAILED: class=" +
            RecoveryDiagnostics.nameClass(path) + " durable_baseline_cleared=$cleared") }
    }
    /** Durable baseline writes, suspended while the journal cannot record (see [journalDegraded]). */
    private fun persistPending(c: Context, s: RecoveryBaseline.Snapshot) { if (!journalDegraded) RecoveryBaseline(c.noBackupFilesDir).writePending(s) }
    private fun persistCurrent(c: Context, s: RecoveryBaseline.Snapshot) {
        if (journalDegraded) runCatching { RecoveryBaseline(c.noBackupFilesDir).clear() }
        else { RecoveryBaseline(c.noBackupFilesDir).writeCurrent(s); rePersistBaseline = false }
    }
    private fun persistPromote(c: Context) {
        if (journalDegraded) runCatching { RecoveryBaseline(c.noBackupFilesDir).clear() }
        else { RecoveryBaseline(c.noBackupFilesDir).promote(); rePersistBaseline = false }
    }
    /** True when the baseline in use was read from disk this process (racily-clean entries must be re-hashed once). */
    @Volatile private var baselineFromDisk = false
    /** Filesystem clock for racily-clean checks (file mtimes are filesystem time). Seam for tests. */
    @Volatile internal var fsClock: () -> Long = { System.currentTimeMillis() }
    @Volatile private var lastScrubElapsed = 0L
    private var observedDirs: Set<String> = emptySet()
    /** The read side of the inventory guard held by the current pass, released while parked. */
    @Volatile private var passGuard: java.util.concurrent.locks.Lock? = null
    /** Without a change signal, re-walk (stat only, no hashing) at most this often. */
    internal const val QUIET_WALK_INTERVAL_MS = 5 * 60_000L
    /** Integrity-audit slice size; a seam so a test can exercise multi-slice cycles on a small inventory. */
    @Volatile internal var auditSliceBytes: Long? = null

    /** Test seam: what a new process starts with (the durable baseline and cooldown live on disk). */
    internal fun resetProcessForTest() {
        observers.values.forEach { it.stopWatching() }; observers.clear(); observedDirs = emptySet()
        ready = false; webVerified = false; leaseUntil = 0L; verifiedBaseline = null
        state = "APP_SIGN_IN_REQUIRED"; legacyStarted = false
        lastWalkElapsed = 0L; walkedAtMutation = -1L; pendingDirty = false; recheckNeeded = false; pendingForced.clear(); lastScrubElapsed = 0L
        journal = null // the durable journal FILE survives, exactly as across a real restart
        closeManifestWorkspace()
        journalDegraded = false; journalFailures = 0L; baselineFromDisk = false; rePersistBaseline = false
    }
    private fun changed(source: String = "unknown") {
        signals.add(source)
        mutations.incrementAndGet()
        wakeups.mutationSignals.incrementAndGet()
        if (ready) state = "LOCAL_CHANGES_PENDING_UPLOAD"
    }
    /** Test seam: the same counter FileObserver events use. Does not invent a signature change. */
    internal fun deliverMutation(source: String = "files/test") {
        changed(source)
        if (source.startsWith("files/") || source.startsWith("prefs/")) recordChange(source.substringBefore(':'))
    }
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
                        if (CloudDataPolicy.portablePath(relative)) {
                            changed("files/" + RecoveryDiagnostics.safeName(relative.substringBefore('/')))
                            recordChange("files/$relative") // the exact path, durably (ChangeJournal)
                        }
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
        leaseUntil = 0L
        state = "LOCAL_PAPER_CACHE_NOT_BACKED_UP"
        return true
    }
    fun canMonitor(): Boolean = ready && webVerified && leaseUntil > elapsed() + 5000
    fun status(c: Context): String = JSONObject().put("state", if (meta(c).getBoolean("web_capture_failed", false)) "WEB_STATE_CAPTURE_FAILED" else state).put("ready", ready)
        .put("monitor_ready", canMonitor()).put("verified_at", meta(c).getString("verified_at", ""))
        .put("revision", meta(c).getLong("revision", 0)).put("last_error", meta(c).getString("last_error", ""))
        .put("files_checked", filesChecked).put("files_total", filesTotal)
        .put("verified_files", meta(c).getInt("verified_files", 0)).put("verified_bytes", meta(c).getLong("verified_bytes", 0))
        .apply {
            val metadata = meta(c)
            val archiveFiles = metadata.getInt("verified_archive_files", -1)
            val archiveBytes = metadata.getLong("verified_archive_bytes", -1)
            if (archiveFiles >= 0 && archiveBytes >= 0) {
                put("checkpoint_archive_files", archiveFiles).put("checkpoint_archive_bytes", archiveBytes)
                put("checkpoint_live_files", optInt("verified_files") - archiveFiles)
                put("checkpoint_live_bytes", optLong("verified_bytes") - archiveBytes)
            }
            val current = optString("state") == "VERIFIED_CHECKPOINT" && optString("last_error").isBlank() && webVerified &&
                !pendingDirty && !recheckNeeded && walkedAtMutation == mutations.get()
            put("pending_files", if (current) 0 else JSONObject.NULL)
            put("pending_bytes", if (current) 0 else JSONObject.NULL)
        }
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
            .put("integrity_audit", auditStatus(c))
            .put("change_journal", JSONObject().put("degraded", journalDegraded).put("write_failures", journalFailures)
                .put("unrecorded_in_memory", pendingForced.size))
            .put("storage", lastStorage ?: JSONObject.NULL)).toString()

    fun start(context: Context) {
        // Never acquire runPass's monitor from an Activity. It can be held by
        // a long initial backup; repeated startup calls only need this gate.
        if (!started.compareAndSet(false, true)) return
        val c = context.applicationContext
        journalFor(c) // before any observer or listener can report a path
        for (name in listOf("market_radar", "ev_v12_acceptance", "cloud_web_cache_v1")) {
            val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
                if (key == null || CloudDataPolicy.portablePreference(key)) {
                    changed("prefs/$name:" + RecoveryDiagnostics.safeName(key ?: "(cleared)"))
                    recordChange("prefs/$name.json") // serialise from memory even before the XML is flushed
                }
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
    fun saveWeb(c: Context, raw: String): Boolean = RestoreWriteGate.write(c, false) {
        saveWebState(c, raw)
    }

    private fun saveWebState(c: Context, raw: String): Boolean = try {
        require(raw.toByteArray().size <= 4 * 1024 * 1024) { "PWA_STATE_TOO_LARGE" }
        val clean = CloudDataPolicy.cleanStorage(JSONObject(raw)).toString()
        val prefs = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE)
        if (meta(c).getBoolean("web_capture_failed", false)) meta(c).edit().putBoolean("web_capture_failed", false).commit()
        if (prefs.getString("storage", null) == clean) true else {
            changed("web/saveWeb"); recordChange("prefs/cloud_web_cache_v1.json")
            require(prefs.edit().putString("storage", clean).commit()) { "WEB_CACHE_WRITE_FAILED" }
            true
        }
    } catch (_: Exception) {
        changed("web/saveWeb_failed"); webVerified = false
        meta(c).edit().putBoolean("web_capture_failed", true).commit()
        false
    }
    fun web(c: Context): String = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).getString("storage", "null") ?: "null"

    private class Transport(c: Context, private val readDeadline: Long? = null): Remote {
        override fun close() { client.connectionPool.evictAll(); client.dispatcher.executorService.shutdown() }
        override var renewLease: (() -> Unit)? = null
        private val cacheRoot = File(c.noBackupFilesDir, "cloud_verified_index_objects")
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
        override fun hasVerifiedObject(hash: String, size: Int): Boolean {
            renewLease?.invoke()
            require(CloudVault.validHash(hash))
            val req = request("/storage/v1/object/authenticated/mr-private-state/${uid()}/$hash").head().build()
            client.newCall(req).execute().use { r ->
                if (r.isSuccessful && r.header("Content-Length")?.toLongOrNull() != size.toLong()) {
                    // Some intermediaries omit or alter HEAD metadata. A full hash-checked read
                    // is the safe fallback and must succeed before the head can be committed.
                    val bytes = execute(request("/storage/v1/object/authenticated/mr-private-state/${uid()}/$hash")
                        .get().build(), CloudVault.MAX_MANIFEST)
                    require(bytes.size == size && CloudVault.hash(bytes) == hash) { "CLOUD_INDEX_CORRUPT" }
                    return true
                }
                return CloudVault.verifiedShardHeadPresent(r.code, r.header("Content-Length"), size)
            }
        }
        override fun get(hash: String): ByteArray {
            renewLease?.invoke()
            require(CloudVault.validHash(hash))
            val dir = File(cacheRoot, uid())
            val cached = File(dir, hash)
            val saved = try {
                if (cached.isFile && cached.length() <= CloudVault.MAX_MANIFEST) cached.readBytes() else null
            } catch (_: java.io.IOException) { null }
            if (saved != null && CloudVault.hash(saved) == hash) return saved
            val bytes = getFresh(hash)
            require(CloudVault.hash(bytes) == hash) { "CLOUD_INDEX_CORRUPT" }
            // Cache failures never invalidate an otherwise verified checkpoint.
            if (bytes.firstOrNull() == '{'.code.toByte()) synchronized(verifiedObjectCacheLock) {
                runCatching {
                    dir.mkdirs()
                    val temp = File.createTempFile("index-", ".tmp", dir)
                    try {
                        java.io.FileOutputStream(temp).use { it.write(bytes); it.fd.sync() }
                        require(temp.renameTo(cached))
                    } finally { temp.delete() }
                    val existing = dir.listFiles().orEmpty()
                    var total = existing.sumOf { it.length() }
                    if (total > 128L * 1024 * 1024) {
                        for (file in existing.sortedBy { it.lastModified() }) {
                            if (total <= 96L * 1024 * 1024) break
                            val size = file.length()
                            if (file != cached && file.delete()) total -= size
                        }
                    }
                }
            }
            return bytes
        }
        override fun getFresh(hash: String): ByteArray {
            renewLease?.invoke()
            require(CloudVault.validHash(hash))
            return execute(request("/storage/v1/object/authenticated/mr-private-state/${uid()}/$hash")
                .get().build(), CloudVault.MAX_MANIFEST)
        }
        private fun execute(req: Request, max: Int): ByteArray {
            val call = client.newCall(req)
            readDeadline?.let {
                val remaining = it - elapsed()
                require(remaining > 0 && !Thread.currentThread().isInterrupted) { "ARCHIVE_LOOKUP_TIMEOUT" }
                call.timeout().timeout(remaining, TimeUnit.MILLISECONDS)
            }
            return call.execute().use { r ->
                if (!r.isSuccessful) {
                    val errorBody = r.body?.string()?.take(4096).orEmpty()
                    val reason = listOf("CLOUD_REVISION_CONFLICT", "OTHER_DEVICE_ACTIVE", "AUTH_REQUIRED").firstOrNull { errorBody.contains(it) }
                    error(reason ?: "CLOUD_HTTP_${r.code}")
                }
                val out = java.io.ByteArrayOutputStream()
                r.body?.byteStream()?.use { input ->
                    val buffer = ByteArray(8192)
                    while (true) {
                        val n = input.read(buffer)
                        if (n < 0) break
                        require(out.size() + n <= max) { "CLOUD_RESPONSE_TOO_LARGE" }
                        out.write(buffer, 0, n)
                    }
                }
                out.toByteArray()
            }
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
        // A manifest written by an older build can still carry a framework preference file that is
        // now excluded (e.g. Chaquopy's asset-extraction hashes). It rebuilds itself; restoring it
        // would only reinstate another install's extraction state. Skip it, verified bytes and all.
        if (!CloudDataPolicy.portablePreferenceFile(name)) {
            runCatching { LogBuffer.add('I', "CloudRecovery", "RESTORE_SKIPPED_REBUILDABLE_PREFS: name=" + RecoveryDiagnostics.safeName(name)) }
            return
        }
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
    /**
     * One inventory path. Preferences are LAZY: their bytes (a typed, cleaned serialisation of the
     * in-memory SharedPreferences) are produced only when the path must actually be hashed or
     * uploaded. Their signature is the stat of the XML file Android persists them to, plus the
     * in-process change listener (journaled, see [ChangeJournal]); the phone carries 14.46 MB of shared_prefs,
     * and serialising all of it on every walk was most of the 10 s "gate" stage.
     */
    private class Source(val path: String, private val eagerBytes: ByteArray? = null, val file: File? = null,
                         val remoteEntry: JSONObject? = null, val prefXml: File? = null,
                         private val prefLoader: (() -> ByteArray)? = null) {
        @Volatile private var loaded: ByteArray? = null
        val isPreference: Boolean get() = prefLoader != null || (eagerBytes != null && path.startsWith("prefs/"))
        val bytesLoaded: Boolean get() = eagerBytes != null || loaded != null
        val bytes: ByteArray? get() = eagerBytes ?: prefLoader?.let { loader -> loaded ?: loader().also { loaded = it } }
        /** Size without forcing a preference serialisation (stats only). */
        fun sizeHint(): Long = file?.length() ?: eagerBytes?.size?.toLong() ?: loaded?.size?.toLong() ?: prefXml?.length() ?: 0L
        fun stream(): java.io.InputStream {
            if (file != null && testReadFault?.invoke(path) == true) throw java.io.IOException("TEST_READ_FAULT")
            return bytes?.inputStream() ?: file?.inputStream() ?: error("REMOTE_HISTORY_HAS_NO_LOCAL_STREAM")
        }
        /** [perBlock] runs after every [BoundedHash.BLOCK] bytes (the pass's priority checkpoint; may throw PassAbandoned). */
        fun fingerprint(stats: RecoveryDiagnostics.PassStats? = null, perBlock: () -> Unit = {}): String {
            remoteEntry?.let { return it.getString("sha256") }
            try {
                val md = MessageDigest.getInstance("SHA-256")
                var read = 0L
                var sinceBlock = 0L
                stream().use { input -> val b = ByteArray(32768)
                    while (true) {
                        val n = input.read(b); if (n < 0) break
                        md.update(b, 0, n); read += n; sinceBlock += n
                        if (sinceBlock >= BoundedHash.BLOCK) { sinceBlock = 0; perBlock() }
                    }
                }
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

    @Volatile private var lastInventoryDirs: Set<String> = emptySet()
    /** Re-register observers only when the walked directory set changed (a new dated folder). */
    private fun observeIfChanged(c: Context) {
        val dirs = lastInventoryDirs
        if (dirs != observedDirs) { observeFiles(c); observedDirs = dirs }
    }
    private fun inventory(c: Context, checkpoint: () -> Unit = {}): List<Source> {
        testBeforeInventory?.invoke()
        val root = c.filesDir
        val files = ArrayList<Source>()
        val listed = ArrayList<File>()
        val dirs = HashSet<String>()
        var visited = 0
        fun walk(dir: File) {
            checkpoint()
            val children = dir.listFiles() ?: return
            for (child in children) {
                if (visited++ % 128 == 0) checkpoint()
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
                        if (CloudDataPolicy.portablePath(path)) { dirs += path; walk(child) }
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
        checkpoint()
        lastInventoryDirs = dirs
        testAfterInventoryList?.invoke(listed.toList())
        val cold = ColdHistory.remoteOnly(c)
        val livePaths = files.mapTo(hashSetOf()) { it.path }
        val virtual = cold.keys().asSequence().filter { path -> path !in livePaths }
            .map { path -> Source(path, remoteEntry = cold.getJSONObject(path)) }.toList()
        val prefsDir = File(c.applicationInfo.dataDir, "shared_prefs")
        val prefs = preferenceFiles(c).map { name ->
            Source("prefs/$name.json", prefXml = File(prefsDir, "$name.xml"), prefLoader = { typedPreferences(c, name) })
        }
        return (files + virtual + prefs).sortedBy { it.path }
    }
    /** Stat signature of one source, never reading content. Preferences: the XML file's stat. */
    private fun sourceSignature(source: Source): String =
        source.remoteEntry?.let { RecoveryBaseline.REMOTE + it.getString("sha256") }
            ?: source.file?.let { RecoveryPassGate.fileSignature(it) }
            ?: source.prefXml?.let { "x:" + RecoveryPassGate.fileSignature(it) }
            ?: RecoveryPassGate.bytesSignature(source.bytes!!)
    private fun signature(sources: List<Source>, checkpoint: () -> Unit): Map<String, String> =
        sources.withIndex().associate { (index, source) ->
            if (index % 128 == 0) checkpoint()
            source.path to try {
                sourceSignature(source)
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
    private fun collectStableInventory(c: Context, stats: RecoveryDiagnostics.PassStats, revision: Long, manifestSha: String,
                                       checkpoint: () -> Unit): Pair<List<Source>, Map<String, String>>? {
        var last: InventoryUnstableException? = null
        repeat(INVENTORY_ATTEMPTS) {
            try {
                val sources = inventory(c, checkpoint)
                return sources to signature(sources, checkpoint)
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
        currentPass.let { stats -> sources.associate { heartbeat(); it.path to it.fingerprint(stats, heartbeat) }.toSortedMap() }
    /** An old checkpoint may still contain preferences and rebuildable files that have
     * since been excluded from the portable inventory. */
    private fun restoreMatches(local: Map<String, String>, activation: CheckpointEntries,
                               preserveArchives: Boolean): Boolean {
        var matched = true
        var count = 0
        activation.metadata(liveOnly = preserveArchives) { path, hash, _ ->
            val portable = when {
                path.startsWith("prefs/") -> CloudDataPolicy.portablePreferenceFile(path.removePrefix("prefs/").removeSuffix(".json"))
                path.startsWith("files/") -> !CloudDataPolicy.rebuildableFile(path.removePrefix("files/"))
                else -> true
            }
            if (portable) {
                count++
                if (local[path] != hash) matched = false
            }
        }
        val localCount = if (preserveArchives) local.keys.count { !CloudVault.isArchivePath(it) } else local.size
        return matched && count == localCount
    }
    private fun fileDigest(file: File): String {
        val digest = java.security.MessageDigest.getInstance("SHA-256")
        file.inputStream().use { input ->
            val buffer = ByteArray(32768)
            while (true) { val n = input.read(buffer); if (n < 0) break; digest.update(buffer, 0, n) }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    /** Durable local continuation is written only after every staging payload was verified.
     * It permits completing an interrupted activation without a network connection. */
    private data class CheckpointSummary(
        val totals: RecoveryManifestWorkspace.Totals,
        val verifiedWeb: Boolean
    ) {
        fun json(): JSONObject = JSONObject().put("files", totals.files).put("bytes", totals.bytes)
            .put("archive_files", totals.archiveFiles).put("archive_bytes", totals.archiveBytes)
            .put("verified_web", verifiedWeb)

        companion object {
            fun from(entries: RecoveryManifestWorkspace.Entries) = CheckpointSummary(
                entries.totals(), entries.contains("prefs/cloud_web_cache_v1.json")
            )

            fun parse(json: JSONObject) = CheckpointSummary(
                RecoveryManifestWorkspace.Totals(json.getInt("files"), json.getLong("bytes"),
                    json.getInt("archive_files"), json.getLong("archive_bytes")),
                json.getBoolean("verified_web")
            )
        }
    }

    private fun restorePlan(c: Context) = File(c.noBackupFilesDir, "cloud_restore_plan_v1.json")
    private fun pendingRestore(c: Context) = File(c.noBackupFilesDir, "cloud_restore_pending").exists()

    internal fun persistRestorePlan(c: Context, stage: File, entries: CheckpointEntries,
                                   head: JSONObject, owner: String, preserveArchives: Boolean,
                                   checkpointEntries: CheckpointEntries = entries) {
        val rows = File(stage, "activation.jsonl")
        var count = 0
        val tempRows = File(stage, "activation.jsonl.tmp")
        java.io.FileOutputStream(tempRows).use { out ->
            entries.visit { path, entry ->
                out.write((JSONArray().put(path).put(entry).toString() + "\n").toByteArray(Charsets.UTF_8))
                count++
            }
            out.fd.sync()
        }
        require(tempRows.renameTo(rows)) { "RESTORE_PLAN_PUBLISH_FAILED" }
        EvaluationStore.fsyncDir(stage)
        val totals = if (checkpointEntries is RecoveryManifestWorkspace.Entries) checkpointEntries.totals() else {
            var files = 0; var bytes = 0L; var archiveFiles = 0; var archiveBytes = 0L
            checkpointEntries.metadata { path, _, size ->
                files++; bytes = Math.addExact(bytes, size)
                if (CloudVault.isArchivePath(path)) { archiveFiles++; archiveBytes = Math.addExact(archiveBytes, size) }
            }
            RecoveryManifestWorkspace.Totals(files, bytes, archiveFiles, archiveBytes)
        }
        val summary = CheckpointSummary(totals, checkpointEntries.contains("prefs/cloud_web_cache_v1.json"))
        val proof = JSONObject().put("owner", owner).put("head", head).put("rows", count)
            .put("sha256", fileDigest(rows)).put("preserve_archives", preserveArchives)
            .put("stage", stage.name).put("checkpoint", summary.json())
        val target = restorePlan(c)
        val temp = File(c.noBackupFilesDir, "cloud_restore_plan_v1.tmp")
        java.io.FileOutputStream(temp).use { it.write(proof.toString().toByteArray()); it.fd.sync() }
        require(temp.renameTo(target)) { "RESTORE_PLAN_PUBLISH_FAILED" }
        EvaluationStore.fsyncDir(c.noBackupFilesDir)
    }

    private fun stageFromProof(c: Context, proof: JSONObject): File {
        val name = proof.optString("stage", "cloud_restore_stage")
        require(name == "cloud_restore_stage" || name.startsWith("cloud_restore_stage_") &&
            CloudVault.validHash(name.removePrefix("cloud_restore_stage_"))) { "RESTORE_PLAN_CORRUPT" }
        return File(c.noBackupFilesDir, name)
    }

    internal fun resumeVerifiedStage(c: Context, expectedHead: JSONObject? = null,
                                    usableSpace: () -> Long = { c.filesDir.usableSpace },
                                    heartbeat: () -> Unit = {}): Boolean {
        if (background() || !pendingRestore(c)) return false
        val plan = restorePlan(c)
        if (!plan.isFile) return false
        val proof = JSONObject(plan.readText())
        val head = proof.getJSONObject("head")
        if (expectedHead != null && (head.getLong("revision") != expectedHead.getLong("revision") ||
                head.getString("manifest_sha256") != expectedHead.optString("manifest_sha256"))) return false
        val sessionOwner = signedInOwner(c)
        require(sessionOwner == null || sessionOwner == owner(c)) { "RESTORE_OWNER_MISMATCH" }
        require(owner(c).isNotBlank() && proof.getString("owner") == owner(c)) { "RESTORE_OWNER_MISMATCH" }
        val stage = stageFromProof(c, proof)
        val rows = File(stage, "activation.jsonl")
        require(fileDigest(rows) == proof.getString("sha256")) { "RESTORE_PLAN_CORRUPT" }
        fun visitRows(action: (String, JSONObject) -> Unit) {
            var count = 0
            rows.bufferedReader().useLines { lines -> lines.forEach { line ->
                val row = JSONArray(line)
                require(row.length() == 2) { "RESTORE_PLAN_CORRUPT" }
                heartbeat()
                action(row.getString(0), row.getJSONObject(1)); count++
            } }
            require(count == proof.getInt("rows")) { "RESTORE_PLAN_CORRUPT" }
        }

        // Verify staged objects and space without allocating a new SQLite index on a full disk.
        var remaining = 0L
        visitRows { path, entry ->
            require(CloudVault.validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val file = File(stage, path)
            require(file.canonicalPath.startsWith(stage.canonicalPath + File.separator)) { "UNSAFE_RESTORE_PATH" }
            require(file.length() == entry.getLong("size") && fileDigest(file) == entry.getString("sha256")) { "STAGED_FILE_CHANGED" }
            val target = File(c.filesDir, path.removePrefix("files/"))
            val live = path.startsWith("files/")
            if (live) require(target.canonicalPath.startsWith(c.filesDir.canonicalPath + File.separator)) { "UNSAFE_RESTORE_PATH" }
            val installed = live && target.isFile && target.length() == entry.getLong("size") && fileDigest(target) == entry.getString("sha256")
            if (!installed) remaining = Math.addExact(remaining, entry.getLong("size"))
        }
        fun checkSpace() = require(remaining <= usableSpace() - RESTORE_COPY_MARGIN) { "RESTORE_NEEDS_MORE_CACHE_SPACE" }
        checkSpace()
        val indexDir = File(c.noBackupFilesDir, "cloud_restore_index")
        RecoveryManifestWorkspace.removeAbandoned(indexDir)
        RecoveryManifestWorkspace.open(indexDir).use { workspace ->
            val entries = workspace.first()
            entries.edit().use { edit ->
                visitRows(edit::put)
                edit.finish()
            }
            checkSpace()
            val preserveArchives = proof.getBoolean("preserve_archives")
            val summary = proof.optJSONObject("checkpoint")?.let(CheckpointSummary::parse)
                ?: CheckpointSummary.from(entries).takeUnless { preserveArchives }
            RestoreWriteGate.activate(c) {
                finishRestore(c, stage, entries, preserveArchives, head, summary, heartbeat)
            }
        }
        state = "LOCAL_PAPER_CACHE_NOT_BACKED_UP"
        return true
    }

    private const val RESTORE_COPY_MARGIN = 8L * 1024 * 1024

    private fun finishRestore(c: Context, stage: File, entries: CheckpointEntries, preserveArchives: Boolean,
                              head: JSONObject, summary: CheckpointSummary?, heartbeat: () -> Unit) {
        // The write gate covers the final inventory check through durable metadata publication.
        val obsolete = inventory(c).filter {
            it.file != null && !(preserveArchives && CloudVault.isArchivePath(it.path)) && !entries.contains(it.path)
        }.map { it.file!! }
        ready = false
        webVerified = false
        RestoreWriteGate.invalidateOpenViews()
        OpenTradesStore.onCheckpointActivation()
        CloudRestoreTransaction(c.filesDir, c.noBackupFilesDir).activate(stage, entries, obsolete,
            preferences = { name, file -> restorePreferences(c, name, file) }, heartbeat = heartbeat,
            committed = {
                RecoveryBaseline(c.noBackupFilesDir).clear()
                verifiedBaseline = null
                saveCheckpointMetadata(meta(c), head.getLong("revision"), head, summary,
                    fingerprintMap(fingerprints(inventory(c), heartbeat)))
            })
        ready = true
        restorePlan(c).delete()
        c.noBackupFilesDir.listFiles { file -> file.isDirectory && file.name.startsWith("cloud_restore_stage") }
            ?.forEach { it.deleteRecursively() }
        c.sendBroadcast(android.content.Intent(ACTION_CHECKPOINT_ACTIVATED).setPackage(c.packageName))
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
        passGuard = guard
        RestoreWriteGate.install(c)
        manifestIndexAccess.lock()
        try { runPassMeasured(c, stats) } finally {
            manifestIndexAccess.unlock()
            passGuard = null
            guard.unlock()
            // Bounded daytime cleanup slice (compression + verified cold eviction); spaced, capped and
            // yielding to polls. Runs after the guard is released. See DaytimeMaintenance.
            runCatching { DaytimeMaintenance.afterPass(c, coldTrimEntries) }
            coldTrimEntries = null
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
            if (stats.shouldLog { skipLog.due(elapsed()) })
                runCatching { LogBuffer.add('I', "CloudRecovery", stats.logLine(total)) }
            if (!background() && storageWalk.due(elapsed())) requestStorageWalk(c)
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
        if (background() || !storageWalkRunning.compareAndSet(false, true)) return false
        return try {
            diagExecutor.execute { try { logStorage(c) } catch (_: Throwable) { } finally { storageWalkRunning.set(false) } }
            true
        } catch (_: Throwable) { storageWalkRunning.set(false); false }
    }
    /** Test fixture barrier: the serial executor must finish all submitted walks, including log writes.
     * Not used in the production poll, recovery, export or UI path. */
    internal fun awaitStorageDiagnosticsForTest() {
        diagExecutor.submit(Runnable {}).get(60, TimeUnit.SECONDS)
        check(!storageWalkRunning.get()) { "diagnostic walk did not become idle" }
    }
    /** Recreate the diagnostics part of a new process before an isolated export test. */
    internal fun resetStorageDiagnosticsForTest() {
        awaitStorageDiagnosticsForTest()
        storageWalk.resetForTest(); exportSnapshot.resetForTest()
        lastStorage = null; lastStorageElapsed = 0L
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
        var activeTransport: Remote? = null
        var remoteHeadKnown = false
        try {
            stats.stage("claim")
            if (!signedIn(c)) {
                if (!resumeVerifiedStage(c)) state = if (pendingRestore(c)) "RESTORE_SIGN_IN_REQUIRED" else "APP_SIGN_IN_REQUIRED"
                return
            }
            // Keep at least 75 seconds of confirmed lease when skipping a 30-second
            // scheduled tick. Explicit requests and workers always perform a fresh
            // ownership check. Account changes and short leases fail through to claim.
            if (stats.trigger == "scheduled" && background() && canMonitor() &&
                leaseUntil - elapsed() > 75_000L && owner(c).isNotBlank() &&
                signedInOwner(c) == owner(c) &&
                !meta(c).getBoolean("web_capture_failed", false) &&
                !File(c.noBackupFilesDir, "cloud_restore_pending").exists() &&
                deferCachedMaintenance(c, stats)) return
            val transport = remoteFactory(c)
            activeTransport = transport
            val uid = transport.uid()
            val metadata = meta(c)
            require(owner(c).isBlank() || owner(c) == uid) { "DIFFERENT_APP_ACCOUNT" }
            val device = metadata.getString("device", null) ?: UUID.randomUUID().toString().also {
                require(metadata.edit().putString("device", it).putString("owner", uid).commit())
            }
            val vault = CloudVault(transport)
            var head = transport.head()
            remoteHeadKnown = true
            var revision = head?.getLong("revision") ?: 0L
            var localRevision = metadata.getLong("revision", 0L)
            val remoteWriter = head?.optString("device_id")
            val initialManifestHash = head?.takeUnless { it.isNull("manifest_sha256") }?.getString("manifest_sha256")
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
            // Fetching many authenticated shards can outlast a lease. Claim first so
            // the transport renews during hydration and a competing device fails early.
            if (background() && CloudMonitorResume.eligible(
                    metadata.getBoolean("initialized", false), localRevision, revision,
                    device, remoteWriter, metadata.getString("checkpoint_sha256", "").orEmpty(),
                    initialManifestHash.orEmpty(), metadata.getBoolean("verified_web_entry", false),
                    c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage"),
                    metadata.getBoolean("web_capture_failed", false),
                    File(c.noBackupFilesDir, "cloud_restore_pending").exists())) {
                ready = true
                webVerified = true
                if (!legacyStarted && legacySideEffects) {
                    legacyStarted = true
                    PositionTickUploadRunner.onProcessStart(c, PositionTickDrainTrigger.APP_START)
                    DailyReviewScheduler.request(c, "verified_local_checkpoint")
                    CaptureRuntime.ensure(c)
                    CaptureRuntime.reconcile()
                }
                if (!hadMonitorLease && legacySideEffects) MarketOpenScheduler.maybeStartIngestionNow(c, "verified_local_checkpoint")
                deferCachedMaintenance(c, stats)
                return
            }
            if (pendingRestore(c) && !background()) {
                val resumed = try {
                    resumeVerifiedStage(c, head) { transport.renewLease?.invoke() }
                } catch (e: Exception) {
                    // Repair an invalid stage from the authoritative head. Space or contention
                    // must stay visible without replacing an otherwise valid staged checkpoint.
                    if (e.message in setOf("RESTORE_NEEDS_MORE_CACHE_SPACE",
                            "RESTORE_OWNER_MISMATCH", "LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED") ||
                        e is android.database.sqlite.SQLiteFullException) throw e
                    false
                }
                if (resumed) return
            }
            val oldManifest = initialManifestHash?.let { cachedManifest(c, vault, uid, it) }
            // Rebase this install's ambiguous commit only after verifying its manifest.
            val proof = RecoveryBaseline(c.noBackupFilesDir)
            val ownCommit = initialManifestHash != null &&
                (proof.loadPending(uid, device)?.manifestSha256 == initialManifestHash ||
                 proof.load(uid, device)?.manifestSha256 == initialManifestHash)
            val adoptedCommit = oldManifest != null && ownCommit && revision == localRevision + 1 && metadata.getBoolean("initialized", false)
            if (adoptedCommit) {
                saveCheckpointMetadata(metadata, revision, head!!, CheckpointSummary.from(oldManifest!!.entries))
                localRevision = revision
            }
            CloudArchive.bindAckRoot(c.noBackupFilesDir)
            val restorePendingFile = File(c.noBackupFilesDir, "cloud_restore_pending").exists()
            val initializedFlag = metadata.getBoolean("initialized", false)
            require(!restorePendingFile || oldManifest != null) { "RESTORE_CHECKPOINT_MISSING" }
            val restoreNeeded = oldManifest != null &&
                (restorePendingFile || !ready && (!initializedFlag || revision != localRevision))
            if (restoreNeeded) {
                if (deferCachedMaintenance(c, stats)) {
                    state = "RESTORE_WAITING_FOR_ACTIVE_USE"
                    return
                }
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
                    val preserveArchives = sourceManifest.root.getInt("format") == CloudVault.SHARDED_FORMAT
                    val activation = if (preserveArchives) sourceManifest.entries.live() else sourceManifest.entries
                    val heartbeat = { transport.renewLease?.invoke(); Unit }
                    val beforeStaging = mutations.get()
                    val current = fingerprints(inventory(c, heartbeat), heartbeat)
                    val recovering = pendingRestore(c)
                    val needsComparison = !recovering && if (initializedFlag) {
                        revision != localRevision && metadata.getString("fingerprint", "") != fingerprintMap(current)
                    } else current.keys.any { it.startsWith("files/") }
                    if (needsComparison && !restoreMatches(current, activation, preserveArchives))
                        error("LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED")

                    // Keep the verified interrupted stage available if the newer download fails.
                    val priorPlan = runCatching { JSONObject(restorePlan(c).readText()) }.getOrNull()
                    val priorStage = priorPlan?.let { runCatching { stageFromProof(c, it) }.getOrNull() }
                    val stage = if (priorStage != null &&
                        priorPlan?.optJSONObject("head")?.optString("manifest_sha256") == initialManifestHash) priorStage
                        else File(c.noBackupFilesDir, "cloud_restore_stage_${initialManifestHash}")
                    c.noBackupFilesDir.listFiles { dir -> dir.isDirectory && dir.name.startsWith("cloud_restore_stage_") }
                        ?.filter { it != stage && it != priorStage }?.forEach { it.deleteRecursively() }
                    vault.stage(activation, stage, heartbeat)
                    heartbeat()
                    val latestHead = transport.head()
                    require(latestHead?.optString("manifest_sha256") == initialManifestHash &&
                        latestHead?.optLong("revision") == revision) { "CLOUD_REVISION_CONFLICT" }

                    val summary = CheckpointSummary.from(sourceManifest.entries)
                    RestoreWriteGate.activate(c) {
                        require(mutations.get() == beforeStaging &&
                            fingerprints(inventory(c, heartbeat), heartbeat) == current &&
                            mutations.get() == beforeStaging) { "LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED" }
                        persistRestorePlan(c, stage, activation, head!!, uid, preserveArchives, sourceManifest.entries)
                        var activationBytes = 0L
                        activation.metadata { _, _, size -> activationBytes = Math.addExact(activationBytes, size) }
                        require(activationBytes <= c.filesDir.usableSpace - RESTORE_COPY_MARGIN) { "RESTORE_NEEDS_MORE_CACHE_SPACE" }
                        finishRestore(c, stage, activation, preserveArchives, head!!, summary, heartbeat)
                        state = "RECHECK_DEFERRED"
                        recheckNeeded = true
                    }
                    localRevision = revision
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
                    oldManifest?.entries?.contains("prefs/cloud_web_cache_v1.json") == true,
                    localWebCaptured, metadata.getBoolean("web_capture_failed", false),
                    File(c.noBackupFilesDir, "cloud_restore_pending").exists())) {
                ready = true
                webVerified = true
                require(metadata.edit().putBoolean("verified_web_entry", true).commit())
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
            // The Dec 4 kills came from WorkManager inventory/commit bursts while cached.
            // Every trigger renews and checks ownership first. Routine maintenance resumes
            // when an Activity or the existing market foreground service makes us active.
            if (deferCachedMaintenance(c, stats)) return
            // Resume an interrupted acknowledged prune from the confirmed head. This runs after
            // the claim (lease/ownership already checked) and never deletes a file that is not
            // in that manifest with a matching hash. Unreferenced pending/Paper files stay.
            if (oldManifest != null && metadata.getBoolean("initialized", false) &&
                revision == metadata.getLong("revision", 0L) &&
                !File(c.noBackupFilesDir, "cloud_restore_pending").exists()) {
                coldTrimEntries = oldManifest.entries
                CloudArchive.pruneAcknowledged(c.filesDir, oldManifest.entries,
                    checkpoint = { !background() && !MaintenancePriority.shouldYield() },
                    heartbeat = { transport.renewLease?.invoke() }) // bounded; leftovers next pass
            }
            // Quiet-pass gate: evaluated only after the claim above has renewed the lease and after the
            // restore/monitor-resume checks. A SKIP or DEFER never commits, prunes, restores or deletes.
            //
            // 1 Dec 2026 storage/CPU corrections. Phone evidence (b546, 30 Nov): every FULL pass hashed
            // 5,445,056,894 bytes (the 2.7 GB inventory twice) to upload 0 bytes and commit nothing, and
            // DEFER passes spent 10-58 s walking the inventory before deciding to wait. Now:
            //  - every decision that needs no inventory is made BEFORE the walk: "nothing has signalled
            //    a change", the cooldown, and the priority window (polls/position checks first);
            //  - a pass walks the inventory (stat only) at most once;
            //  - only paths whose signature differs from the DURABLE baseline are hashed, each with its
            //    own before/after stability check, instead of the whole inventory before and after;
            //  - a path that changes while being hashed or uploaded stays pending for the next
            //    generation (previous checkpoint entry kept) instead of failing the whole commit, so
            //    continuous daytime writes no longer livelock the checkpoint;
            //  - integrity is re-proved by a resumable bounded audit ([RecoveryScrub]).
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
            val headManifest = head?.optString("manifest_sha256").orEmpty()
            val correctness = RecoveryBudget.correctnessReason(ready = ready, canMonitor = canMonitor(),
                restorePending = File(c.noBackupFilesDir, "cloud_restore_pending").exists(),
                webCaptureFailed = metadata.getBoolean("web_capture_failed", false),
                initialized = metadata.getBoolean("initialized", false),
                revision = revision, localRevision = metadata.getLong("revision", 0L),
                headManifestSha256 = headManifest,
                localManifestSha256 = metadata.getString("checkpoint_sha256", "").orEmpty())
            val baseline = resolveBaseline(c, uid, device, headManifest)
            val nowElapsed = elapsed()
            val walkDue = lastWalkElapsed == 0L || nowElapsed < lastWalkElapsed ||
                nowElapsed - lastWalkElapsed >= QUIET_WALK_INTERVAL_MS || recheckNeeded
            val j = journalFor(c)
            // Paths reported before the journal existed, or that failed to record: make them durable now.
            // Until every one is, the durable baseline stays suspended (journalDegraded).
            for (p in pendingForced.toList()) if (j.record(p)) pendingForced -= p
            if (journalDegraded && pendingForced.isEmpty()) {
                journalDegraded = false
                rePersistBaseline = true // the in-memory baseline is sound again; make it durable at the next pass end
                runCatching { LogBuffer.add('I', "CloudRecovery", "CHANGE_JOURNAL_RECOVERED: failures=$journalFailures") }
            }
            val memoryForced = pendingForced.toSet()
            val journalPending = j.hasPending()
            val signalled = mutations.get() != walkedAtMutation || journalPending || memoryForced.isNotEmpty()
            // A restart sentinel means a walk is required; it is not by itself proof of a write.
            val knownChange = journalPending || memoryForced.isNotEmpty() ||
                (walkedAtMutation >= 0L && mutations.get() != walkedAtMutation)
            // (1) Nothing has signalled a change since a walk matched the durable baseline: no walk.
            if (correctness == null && baseline != null && !signalled && !walkDue && !pendingDirty) {
                stats.gateReason = "SKIP_NO_CHANGE_SIGNAL"
                skipPass(stats, oldManifest, baseline)
                if (webVerified && metadata.getString("last_error", "").orEmpty().isBlank()) state = "VERIFIED_CHECKPOINT"
                maybeScrub(c, uid, transport, stats)
                return
            }
            // (2) Cooldown, decided BEFORE any inventory scan.
            val budgetPrereq = RecoveryBudget.prereq(correctness, revision, headManifest)
            val budget = RecoveryBudget.decide(RecoveryBudget.Input(
                correctnessReason = correctness,
                history = budgetHistory(c), nowWallMs = wallClock(), background = background(),
                trigger = stats.trigger, prereq = budgetPrereq))
            stats.budget = budget
            stats.budgetPrereq = budgetPrereq
            val waitReason = when { baseline == null -> "NO_VERIFIED_BASELINE"; correctness != null -> correctness
                signalled || pendingDirty -> "MUTATION_SIGNAL"; else -> "QUIET_WALK_DUE" }
            if (budget != RecoveryBudget.RUN && !adoptedCommit && !(correctness == null && baseline != null && !knownChange && !pendingDirty)) {
                stats.mode = "DEFER"
                stats.gateReason = waitReason
                wakeups.pass("deferred")
                // Never claims a checkpoint it did not verify; local files stay as the durable pending copy.
                // Not re-walked since this process started (or the quiet interval elapsed) also counts:
                // the inventory has not been re-verified, so it is reported as pending, not as verified.
                if (signalled || pendingDirty || baseline == null || walkDue)
                    state = if (knownChange || pendingDirty || state == "LOCAL_CHANGES_PENDING_UPLOAD") "LOCAL_CHANGES_PENDING_UPLOAD" else "RECHECK_DEFERRED"
                return
            }
            // (3) Polls and position checks first: expensive work starts only with headroom before the next poll.
            if (!RecoveryBudget.isImmediateSafety(correctness) && !MaintenancePriority.startAllowed()) {
                stats.mode = "DEFER"
                stats.gateReason = waitReason
                stats.budget = "DEFER_PRIORITY_WINDOW"
                wakeups.pass("deferred")
                if (signalled || pendingDirty || baseline == null || walkDue)
                    state = if (knownChange || pendingDirty || state == "LOCAL_CHANGES_PENDING_UPLOAD") "LOCAL_CHANGES_PENDING_UPLOAD" else "RECHECK_DEFERRED"
                return
            }
            // (4) One stat walk. No content is read here.
            // Start a journal generation only when a pass can actually process it. A deferred
            // tick must not defeat coalescing and repeatedly append the same path.
            val forced = j.snapshot()
            state = "CHECKING_PENDING_CACHE"
            stats.stage("inventory")
            // A walk that retries a still-failing prerequisite (web capture, not ready, ...) is an
            // attempt for backoff purposes even when nothing needs hashing, or it would repeat every tick.
            if (correctness != null) stats.expensiveWorkStarted = true
            val snapshotMutation = mutations.get()
            val inventoryUnit = MaintenancePriority.Unit("checkpoint_inventory")
            val stable = try {
                collectStableInventory(c, stats, revision, headManifest) {
                    transport.renewLease?.invoke()
                    if (!yieldPoint(inventoryUnit, transport)) throw PassAbandoned()
                }
            } finally { inventoryUnit.finish() }
            if (stable == null) return
            if (deferCachedMaintenance(c, stats)) return
            observeIfChanged(c)
            lastWalkElapsed = elapsed(); walkedAtMutation = snapshotMutation
            val sources = stable.first
            val walkSignature = stable.second // stat taken before any hashing: later edits are re-detected
            val walkFsTime = fsClock() // signatures were taken at or after this time (conservative hash time)
            val racyCheck = baselineFromDisk
            filesChecked = 0; filesTotal = sources.size
            stats.portableFiles = sources.size.toLong()
            stats.portableBytes = sources.sumOf { it.sizeHint() }
            // A journaled path (exact, or a directory reported by the test seam) is re-hashed even when its
            // signature matches: the observer saw a write the stat may not show.
            fun journaled(path: String) = forced.overflow || path in forced.paths || forced.paths.any { path.startsWith("$it/") } ||
                path in memoryForced || memoryForced.any { path.startsWith("$it/") }
            // After a restart, an entry hashed within RACY_MS of its file's mtime cannot prove that a same-size
            // write in the same mtime tick did not follow (e.g. its observer event died with the process).
            var racy = 0
            val changedPaths = sources.filter { s ->
                val base = baseline?.entries?.get(s.path)
                base == null || base.sig != walkSignature[s.path] || journaled(s.path) ||
                    (racyCheck && base.racy()).also { if (it) racy++ }
            }.mapTo(HashSet()) { it.path }
            stats.racyRehash = racy
            baselineFromDisk = false
            val removedPaths = baseline?.entries?.keys?.filter { it !in walkSignature } ?: emptyList()
            stats.gateReason = when {
                baseline == null -> "NO_VERIFIED_BASELINE"
                correctness != null -> correctness
                changedPaths.isEmpty() && removedPaths.isEmpty() -> RecoveryPassGate.SKIP
                walkSignature.keys != baseline.entries.keys -> "INVENTORY_CHANGED"
                else -> "CONTENT_SIGNATURE_CHANGED"
            }
            if (correctness == null && baseline != null && changedPaths.isEmpty() && removedPaths.isEmpty()) {
                // The walk matches the durable baseline exactly. Nothing to hash, upload or commit.
                pendingDirty = false
                recheckNeeded = false
                j.consume(forced)
                // Paths the journal could not record stay forced in memory (re-hashed each walk) until the
                // journal accepts them: that is the proof durable tracking works again.
                if (!journalDegraded) pendingForced.removeAll(memoryForced)
                skipPass(stats, oldManifest, baseline)
                val webCaptured = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage")
                require(metadata.edit().putString("last_error", "").commit())
                if (snapshotMutation == mutations.get())
                    state = if (!webCaptured) "PWA_CAPTURE_REQUIRED" else "VERIFIED_CHECKPOINT"
                else state = "LOCAL_CHANGES_PENDING_UPLOAD"
                maybeScrub(c, uid, transport, stats)
                return
            }
            if (changedPaths.isNotEmpty() || removedPaths.isNotEmpty()) pendingDirty = true
            verifiedBaseline = null
            // (5) Hash only what changed, each path with its own stability check.
            stats.stage("hash_before")
            val unit = MaintenancePriority.Unit("checkpoint")
            val sigAtHash = HashMap<String, String>(sources.size * 2)
            val hashedAt = HashMap<String, Long>(sources.size * 2)
            val before = java.util.TreeMap<String, String>()
            val unstable = HashSet<String>()
            for (source in sources) {
                val path = source.path
                val sig = walkSignature.getValue(path)
                val remote = source.remoteEntry
                if (remote != null) { before[path] = remote.getString("sha256"); sigAtHash[path] = sig; continue }
                val base = baseline?.entries?.get(path)
                if (path !in changedPaths && base != null) {
                    before[path] = base.sha256; sigAtHash[path] = sig; hashedAt[path] = base.hashedAtMs
                    stats.filesReusedBaseline.incrementAndGet()
                    continue
                }
                if (!yieldPoint(unit, transport)) { abandonPass(c, stats); return }
                stats.hashingStarted = true
                stats.expensiveWorkStarted = true
                // A park inside a large file releases the guard and keeps the lease; a write meanwhile moves the
                // signature, which the stability check below turns into "pending", never a wrong hash.
                val hashed = try { hashStable(source, sig, stats) { if (!yieldPoint(unit, transport)) throw PassAbandoned() } }
                    catch (_: PassAbandoned) { abandonPass(c, stats); return }
                if (hashed == null) { unstable += path; continue }
                before[path] = hashed.first; sigAtHash[path] = hashed.second; hashedAt[path] = walkFsTime
            }
            val sizes = sources.associate { it.path to it.sizeHint() }
            stats.dirty = RecoveryDiagnostics.checkpointDirty(before, oldManifest?.entries, { sizes[it] ?: 0L })
            stats.writers = runCatching { changeTrace.observe(before, sources.filter { it.isPreference && it.bytesLoaded }
                .associate { it.path to it.bytes!! }) }.getOrNull()
            // (6) Upload only what the previous checkpoint does not already hold, in bounded batches.
            stats.stage("upload")
            val oldEntries = oldManifest?.entries
            val draft = (oldEntries?.spare() ?: manifestWorkspace(c, uid).first()).edit()
            try {
                val receiptCache = VerifiedRecoveryUploadCache(File(c.noBackupFilesDir, "cloud_verified_upload_cache_v1/$uid"))
                val toUpload = ArrayList<Source>()
                for (source in sources) {
                    val path = source.path
                    if (path in unstable) continue
                    val expected = before.getValue(path)
                    val old = oldEntries?.entry(path)
                    when {
                        source.remoteEntry != null -> draft.put(path, source.remoteEntry)
                        old != null && old.optString("sha256") == expected -> {
                            draft.put(path, old); stats.filesReusedManifest.incrementAndGet()
                        }
                        else -> toUpload += source
                    }
                }
                filesChecked = sources.size - toUpload.size
                if (toUpload.isNotEmpty()) {
                    state = "UPLOADING_RECOVERY_DATA"
                    stats.expensiveWorkStarted = true
                    val pool = Executors.newFixedThreadPool(UPLOAD_THREADS)
                    try {
                        for (batch in toUpload.chunked(UPLOAD_THREADS)) {
                            if (!yieldPoint(unit, transport)) { abandonPass(c, stats); return }
                            val jobs = batch.map { source -> java.util.concurrent.Callable<Pair<String, JSONObject?>> {
                                transport.renewLease?.invoke()
                                val expected = before.getValue(source.path)
                                try {
                                    var uploaded = false
                                    val entry = receiptCache.entry(expected) {
                                        uploaded = true; stats.filesUploaded.incrementAndGet()
                                        vault.store(stats.countingStream(YieldingStream(source.stream()) {
                                            transport.renewLease?.invoke()
                                            if (background() || MaintenancePriority.shouldYield()) throw UploadYield()
                                        }))
                                    }
                                    if (!uploaded) stats.filesReusedReceipt.incrementAndGet()
                                    source.path to entry
                                } catch (e: Exception) {
                                    // The bytes changed or vanished between hashing and upload: this path
                                    // waits for a later generation. Network/auth failures still fail the pass.
                                    if (e.message == "CACHE_CHANGED_DURING_UPLOAD" || e is InventoryUnstableException || isVanished(e) || e is UploadYield)
                                        source.path to null else throw e
                                }
                            } }
                            pool.invokeAll(jobs).forEach { future ->
                                val (path, entry) = try { future.get() }
                                    catch (e: java.util.concurrent.ExecutionException) { throw (e.cause as? Exception ?: e) }
                                if (entry == null) unstable += path else draft.put(path, entry)
                                filesChecked++
                            }
                        }
                    } finally { pool.shutdownNow() }
                }
                // (7) Re-stat instead of re-hashing the whole inventory: every path whose content entered
                // this generation must still carry the signature it had when it was hashed. Uploaded bytes
                // were already proved equal to that hash by the vault (streamed digest == expected).
                stats.stage("hash_after")
                if (!yieldPoint(unit, transport)) { abandonPass(c, stats); return }
                for (source in sources) {
                    val path = source.path
                    if (path in unstable || source.remoteEntry != null || source.isPreference) continue
                    val now = try { sourceSignature(source) } catch (_: Exception) { null }
                    if (now != sigAtHash[path]) unstable += path
                }
                unit.finish()
                // Unstable paths keep their previous checkpoint entry (an older verified version) or, when
                // new, wait for the next pass. They are not recorded in the baseline, so they stay pending.
                for (path in unstable) {
                    draft.remove(path)
                    oldEntries?.entry(path)?.let { draft.put(path, it) }
                }
                stats.unstableFiles = unstable.size
                if (deferCachedMaintenance(c, stats)) return
                stats.stage("commit")
                oldEntries?.let(draft::retainArchives)
                draft.finish()
            } finally {
                draft.close()
            }
            val entries = draft.entries
            val candidate = HashMap<String, RecoveryBaseline.Entry>(sources.size * 2)
            entries.metadata { path, hash, size ->
                val signature = sigAtHash[path]
                if (signature != null && path !in unstable)
                    candidate[path] = RecoveryBaseline.Entry(signature, hash, size, hashedAt[path] ?: walkFsTime)
            }
            var publishedManifest = headManifest
            val previousFormat = oldManifest?.root?.optInt("format")
            val confirmedEntries = if (oldEntries == null || !entries.sameHashes(oldEntries)) {
                if (deferCachedMaintenance(c, stats)) return
                state = "UPLOADING_CHECKPOINT"
                stats.commitAttempted = true
                val publication = vault.publishRecoveryManifest(entries, BuildConfig.VERSION_CODE,
                    oldManifest?.root?.getInt("format")) {
                    transport.renewLease?.invoke()
                    if (background() || MaintenancePriority.shouldYield()) throw PassAbandoned()
                }
                val hash = publication.hash
                // CloudVault verifies the exact bytes of every uploaded shard and the root
                // before returning. Avoid hydrating a second full index during commit.
                // Two-phase: the candidate baseline for THIS manifest is durable before the commit, so a
                // lost commit response is resolved by the next pass from the head, never re-hashed blind.
                persistPending(c, RecoveryBaseline.Snapshot(uid, device, hash, candidate))
                if (deferCachedMaintenance(c, stats)) return
                transport.rpc("mr_cloud_claim", claim) // renew/check lease after a large initial upload
                head = transport.rpc("mr_cloud_commit", JSONObject(claim.toString()).put("p_manifest", hash))
                val check = transport.head() ?: error("HEAD_READBACK_MISSING")
                require(check.getString("manifest_sha256") == hash && check.getLong("revision") == revision + 1) { "HEAD_READBACK_MISMATCH" }
                revision = check.getLong("revision")
                stats.commitConfirmed = true
                if (previousFormat != null && previousFormat != publication.root.optInt("format"))
                    LogBuffer.add('I', "CloudRecovery", "CLOUD_FORMAT_MIGRATED from=$previousFormat to=" + publication.root.optInt("format") + " rev=$revision")
                persistPromote(c)
                publishedManifest = hash
                manifestCache = CachedManifest(hash, publication.root, entries)
                entries
            } else {
                persistCurrent(c, RecoveryBaseline.Snapshot(uid, device, headManifest, candidate))
                oldEntries
            }
            verifiedBaseline = RecoveryBaseline.Snapshot(uid, device, publishedManifest, candidate)
            coldTrimEntries = confirmedEntries
            val stableBefore = before.filterKeys { it !in unstable }
            val checkTime = head!!.optString("committed_at")
            val totals = confirmedEntries.totals()
            require(metadata.edit().putLong("revision", revision).putBoolean("initialized", true)
                .putString("fingerprint", fingerprintMap(stableBefore)).putString("verified_at", checkTime)
                .putInt("verified_files", totals.files).putLong("verified_bytes", totals.bytes)
                .putInt("verified_archive_files", totals.archiveFiles).putLong("verified_archive_bytes", totals.archiveBytes)
                .putString("checkpoint_sha256", head.getString("manifest_sha256"))
                .putBoolean("verified_web_entry", confirmedEntries.contains("prefs/cloud_web_cache_v1.json"))
                .putString("last_error", "").commit())
            leaseUntil = maxOf(leaseUntil, head.getLong("_lease_deadline_elapsed"))
            ready = true
            stats.stage("state_check")
            val webCaptured = c.getSharedPreferences("cloud_web_cache_v1", Context.MODE_PRIVATE).contains("storage")
            webVerified = webCaptured && !metadata.getBoolean("web_capture_failed", false) && confirmedEntries.contains("prefs/cloud_web_cache_v1.json")
            // No third inventory walk. The label is a status only and authorises nothing: a writer
            // signalled during the pass, or a path left unstable, reports pending, and the next pass
            // re-detects it from the signatures recorded above.
            pendingDirty = unstable.isNotEmpty()
            recheckNeeded = false
            // Every journaled path entered this generation or is now pending without a baseline entry
            // (so it is re-hashed anyway). Entries appended during this pass are kept.
            j.consume(forced)
            if (!journalDegraded) pendingForced.removeAll(memoryForced) // see the SKIP branch above
            val quiet = snapshotMutation == mutations.get() && unstable.isEmpty()
            state = if (!webCaptured) "PWA_CAPTURE_REQUIRED" else if (quiet) "VERIFIED_CHECKPOINT" else "LOCAL_CHANGES_PENDING_UPLOAD"
            if (webCaptured && canMonitor() && !legacyStarted && legacySideEffects) {
                legacyStarted = true
                PositionTickUploadRunner.onProcessStart(c, PositionTickDrainTrigger.APP_START)
                DailyReviewScheduler.request(c, "cloud_recovered")
                CaptureRuntime.ensure(c)
                CaptureRuntime.reconcile()
            }
            if (webCaptured && canMonitor() && !hadMonitorLease && legacySideEffects) MarketOpenScheduler.maybeStartIngestionNow(c, "cloud_recovered")
            stats.stage("prune")
            if (deferCachedMaintenance(c, stats)) return
            CloudArchive.pruneAcknowledged(c.filesDir, confirmedEntries, checkpoint = { !background() && !MaintenancePriority.shouldYield() },
                heartbeat = { transport.renewLease?.invoke() })
            // Pruned outbox entries remain in the confirmed manifest but are gone
            // locally: drop them from the baseline so the next walk does not see them as removed.
            val pruned = candidate.keys.filter { path ->
                path.startsWith("files/${CloudArchive.DIRECTORY}/") && !File(c.filesDir, path.removePrefix("files/")).exists()
            }.toSet()
            if (pruned.isNotEmpty()) {
                val kept = RecoveryBaseline.Snapshot(uid, device, publishedManifest, candidate - pruned)
                persistCurrent(c, kept)
                verifiedBaseline = kept
            }
            val expectedCache = stableBefore.filterKeys { it !in pruned }
            require(metadata.edit().putString("fingerprint", fingerprintMap(expectedCache)).commit())
            // Only this owner's freshly read-back manifest can authorize releasing a sealed session.
            runCatching {
                BnfPollArchive.maintain(c.filesDir, java.time.LocalDate.now(java.time.ZoneId.of("Asia/Kolkata")), confirmedEntries,
                    ownerStillVerified = {
                        owner(c) == uid && transport.uid() == uid &&
                            transport.head()?.optString("manifest_sha256") == publishedManifest
                    },
                    release = { session, today, hash ->
                        val deadline = System.currentTimeMillis() + 5_000L
                        PyTimeout.callWithTimeout("bnf_poll_archive.release", 5_000L) {
                            com.chaquo.python.Python.getInstance().getModule("bnf_poll_evidence_v1")
                                .callAttr("release_verified", c.filesDir.absolutePath, session, today, hash, deadline).toString()
                        } ?: "TIMEOUT"
                    })
            }.onFailure { LogBuffer.add('W', "CloudRecovery", "BNF_POLL_ARCHIVE_FAILED ${it.javaClass.simpleName}") }
            // Owner-bound research sidecars use the existing verified immutable archive.
            // Never allow this ancillary work to change a Paper decision or checkpoint result.
            runCatching {
                BnfCandidateAuditArchive.maintain(c.filesDir, uid, confirmedEntries,
                    ownerStillVerified = {
                        owner(c) == uid && signedInOwner(c) == uid && transport.uid() == uid &&
                            transport.head()?.optString("manifest_sha256") == publishedManifest
                    }, verifyArchived = { entry, name ->
                        BnfCandidateAuditArchive.restoreExact(CloudVault(transport), entry, name, uid)
                        true
                    }, shouldContinue = { !background() && !MaintenancePriority.shouldYield() })
            }.onFailure { LogBuffer.add('W', "CloudRecovery", "BNF_CANDIDATE_AUDIT_ARCHIVE_FAILED ${it.javaClass.simpleName}") }
            maybeScrub(c, uid, transport, stats)
        } catch (_: PassAbandoned) {
            abandonPass(c, stats)
        } catch (e: InventoryUnstableException) {
            // Hash/fingerprint or a late walk vanished a file after the gate. Never commit.
            pendingDirty = true
            recordUnstable(stats, e)
            stats.expensiveWorkStarted = true
            state = "INVENTORY_UNSTABLE"
            meta(c).edit().putString("last_error", "INVENTORY_UNSTABLE/${e.stage}/${e.store}/${e.safeFile}/${e.errorClass}").apply()
        } catch (e: Exception) {
            verifiedBaseline = null
            // Whatever this pass saw stays pending: the retry follows the cooldown, not the quiet re-walk.
            pendingDirty = true
            var failure = e
            if (e is java.io.IOException && !remoteHeadKnown && pendingRestore(c)) {
                try {
                    if (resumeVerifiedStage(c)) return
                } catch (stageFailure: Exception) {
                    failure = stageFailure
                }
            }
            val detail = if (failure is android.database.sqlite.SQLiteFullException) "CLOUD_INDEX_DISK_FULL" else
                failure.message.orEmpty().takeIf { it.matches(Regex("[A-Z0-9_]+")) } ?: failure.javaClass.simpleName
            if (e is android.database.sqlite.SQLiteException) closeManifestWorkspace()
            meta(c).edit().putString("last_error", detail).commit()
            state = "PENDING_OR_BLOCKED: $detail"
            if (detail.contains("CONFLICT") || detail.contains("OTHER_DEVICE") || detail.contains("RECONCILIATION")) {
                ready = false; leaseUntil = 0
            }
            // Existing verified cache may be inspected offline. Automatic monitoring remains lease-gated.
            if (!ready && meta(c).getBoolean("initialized", false) && !File(c.noBackupFilesDir, "cloud_restore_pending").exists() &&
                detail.startsWith("CLOUD_HTTP_").not() && e is java.io.IOException) ready = true
        } finally { activeTransport?.close() }
    }
    private fun saveCheckpointMetadata(metadata: android.content.SharedPreferences, revision: Long,
                                       head: JSONObject, summary: CheckpointSummary?, fingerprint: String? = null) {
        val editor = metadata.edit().putLong("revision", revision).putBoolean("initialized", true)
            .putString("checkpoint_sha256", head.getString("manifest_sha256"))
            .putString("verified_at", head.optString("committed_at"))
            .putString("last_error", "")
        if (fingerprint != null) editor.putString("fingerprint", fingerprint)
        if (summary != null) {
            val totals = summary.totals
            editor.putInt("verified_files", totals.files).putLong("verified_bytes", totals.bytes)
                .putInt("verified_archive_files", totals.archiveFiles).putLong("verified_archive_bytes", totals.archiveBytes)
                .putBoolean("verified_web_entry", summary.verifiedWeb)
        } else {
            // Older plan files contain live activation rows only.
            editor.remove("verified_files").remove("verified_bytes").remove("verified_archive_files")
                .remove("verified_archive_bytes").remove("verified_web_entry")
        }
        require(editor.commit())
    }

    private const val UPLOAD_THREADS = 3

    private data class CachedManifest(val hash: String, val root: JSONObject,
                                      val entries: RecoveryManifestWorkspace.Entries)
    private var manifestCache: CachedManifest? = null
    private var workspace: RecoveryManifestWorkspace? = null
    private var workspaceOwner: Pair<File, String>? = null

    private fun closeManifestWorkspace() {
        manifestCache = null
        workspace?.close()
        workspace = null
        workspaceOwner = null
    }

    private fun manifestWorkspace(c: Context, owner: String): RecoveryManifestWorkspace {
        val dir = File(c.noBackupFilesDir, "cloud_checkpoint_index")
        val identity = dir to owner
        workspace?.let { if (workspaceOwner == identity) return it }
        closeManifestWorkspace()
        RecoveryManifestWorkspace.removeAbandoned(dir)
        return RecoveryManifestWorkspace.open(dir).also {
            workspace = it
            workspaceOwner = identity
        }
    }

    private fun cachedManifest(c: Context, vault: CloudVault, owner: String, hash: String): CachedManifest {
        val work = manifestWorkspace(c, owner)
        val cached = manifestCache
        if (cached?.hash == hash) {
            vault.reuseVerifiedManifest(cached.root)
            return cached
        }
        val target = cached?.entries?.spare() ?: work.first()
        target.edit().use { edit ->
            val root = vault.readCheckpoint(hash, BuildConfig.VERSION_CODE) { path, entry -> edit.put(path, entry) }
            edit.finish()
            return CachedManifest(hash, root, target).also { manifestCache = it }
        }
    }

    /** The durable baseline valid for [headManifest] (memory first, then disk; pending promoted when the head proves it). */
    private fun resolveBaseline(c: Context, uid: String, device: String, headManifest: String): RecoveryBaseline.Snapshot? {
        verifiedBaseline?.let { if (it.owner == uid && it.device == device && it.manifestSha256 == headManifest) return it }
        val resolved = runCatching { RecoveryBaseline(c.noBackupFilesDir).resolve(uid, device, headManifest) }.getOrNull()
        verifiedBaseline = resolved
        baselineFromDisk = resolved != null
        return resolved
    }

    private fun skipPass(stats: RecoveryDiagnostics.PassStats, oldManifest: CachedManifest?, baseline: RecoveryBaseline.Snapshot) {
        coldTrimEntries = oldManifest?.entries
        if (rePersistBaseline && !journalDegraded) journalDir?.let { d ->
            if (runCatching { RecoveryBaseline(d).writeCurrent(baseline) }.isSuccess) rePersistBaseline = false
        }
        stats.mode = "SKIP"
        wakeups.pass("skipped_unchanged")
        stats.portableFiles = baseline.entries.size.toLong()
        stats.portableBytes = baseline.entries.values.sumOf { it.size }
        filesTotal = baseline.entries.size; filesChecked = filesTotal
    }

    /**
     * Priority checkpoint for the running pass. While parked the inventory guard is RELEASED (cold
     * history hydration for review/evaluation takes its write side) and the cloud lease keeps being
     * renewed, so `canMonitor()` never lapses because of maintenance. Returns false when the unit
     * must be abandoned; the caller then stops before committing anything.
     */
    private fun yieldPoint(unit: MaintenancePriority.Unit, transport: Remote): Boolean {
        if (background()) return false
        val guard = passGuard
        val outcome = unit.checkpoint(release = { guard?.unlock() }, reacquire = { guard?.lock() },
            heartbeat = {
                transport.renewLease?.invoke()
                if (background()) throw PassAbandoned()
            })
        return !background() && outcome !is MaintenancePriority.Abandon
    }

    private fun deferCachedMaintenance(c: Context, stats: RecoveryDiagnostics.PassStats): Boolean {
        if (!background()) return false
        if (!stats.commitConfirmed) stats.mode = "DEFER"
        stats.gateReason = "CACHED_PROCESS"
        stats.budget = "DEFER_UNTIL_ACTIVE_USE"
        // Keep the durable journal and baseline generation. A later full walk must still
        // reconcile missed events, deleted paths and racily-clean files after a restart.
        val dirty = journalFor(c).hasPending() || pendingForced.isNotEmpty() || journalDegraded || pendingDirty
        state = when {
            state.startsWith("PENDING_OR_BLOCKED") || state in setOf("INVENTORY_UNSTABLE", "PWA_CAPTURE_REQUIRED", "LOCAL_PAPER_CACHE_NOT_BACKED_UP") -> state
            dirty -> "LOCAL_CHANGES_PENDING_UPLOAD"
            state == "VERIFIED_CHECKPOINT" && currentPass?.commitConfirmed == true -> state
            else -> "RECHECK_DEFERRED"
        }
        if (state == "RECHECK_DEFERRED") recheckNeeded = true
        wakeups.pass("deferred")
        return true
    }

    private fun abandonPass(c: Context, stats: RecoveryDiagnostics.PassStats) {
        recheckNeeded = true
        if (deferCachedMaintenance(c, stats)) return
        stats.mode = "DEFER"
        stats.budget = "PARKED_TOO_LONG"
        verifiedBaseline = null
        state = "LOCAL_CHANGES_PENDING_UPLOAD"
        wakeups.pass("deferred")
    }

    /**
     * SHA-256 of one changed source whose signature is unchanged across the read, with one retry.
     * Returns (sha, signature-at-hash) or null when the path keeps changing or vanished; such a path
     * is simply pending for a later generation. Preferences hash and upload the SAME byte array, so
     * they cannot be torn between hash and upload.
     */
    /** Thrown from a block checkpoint when the parked pass must be abandoned; never an I/O error. */
    private class PassAbandoned : RuntimeException("PASS_ABANDONED")
    /** Thrown inside an upload stream when a poll or position check needs the device; the path stays pending. */
    private class UploadYield : java.io.IOException("UPLOAD_YIELD_PRIORITY")
    /** Between 1 MiB chunks of an upload: renew the lease (rate-limited) and give way to priority work. */
    private class YieldingStream(private val inner: java.io.InputStream, private val perBlock: () -> Unit) : java.io.InputStream() {
        private var since = 0L
        private fun account(n: Int) { if (n > 0) { since += n; if (since >= BoundedHash.BLOCK) { since = 0; perBlock() } } }
        override fun read(): Int = inner.read().also { if (it >= 0) account(1) }
        override fun read(b: ByteArray, off: Int, len: Int): Int = inner.read(b, off, len).also { account(it) }
        override fun close() = inner.close()
    }
    private fun hashStable(source: Source, walkSig: String, stats: RecoveryDiagnostics.PassStats,
                           perBlock: () -> Unit = {}): Pair<String, String>? {
        var sig = walkSig
        repeat(2) {
            val sha = try { source.fingerprint(stats, perBlock) } catch (_: InventoryUnstableException) { return null }
                catch (e: java.io.IOException) {
                    // Vanished, or unreadable (e.g. an I/O error the audit also reported): this path stays
                    // pending with its previous checkpoint entry; the rest of the generation proceeds.
                    if (!isVanished(e)) { stats.readErrors.incrementAndGet()
                        runCatching { LogBuffer.add('W', "CloudRecovery", "CHECKPOINT_READ_ERROR: class=" +
                            RecoveryDiagnostics.nameClass(source.path) + " error=" + e.javaClass.simpleName) } }
                    return null
                }
            if (source.isPreference) return sha to sig
            val after = try { sourceSignature(source) } catch (_: Exception) { return null }
            if (after == sig) return sha to sig
            sig = after
        }
        return null
    }

    /** Signature / hash of one baseline path without walking the inventory (integrity audit). */
    private fun localSignature(c: Context, path: String): String? = when {
        path.startsWith("files/") -> File(c.filesDir, path.removePrefix("files/")).takeIf { it.isFile }
            ?.let { RecoveryPassGate.fileSignature(it) }
        path.startsWith("prefs/") -> File(File(c.applicationInfo.dataDir, "shared_prefs"),
            path.removePrefix("prefs/").removeSuffix(".json") + ".xml").takeIf { it.isFile }
            ?.let { "x:" + RecoveryPassGate.fileSignature(it) }
        else -> null
    }
    /** Test seam: simulate an unreadable local file (EIO) for the given recovery path. Null in production. */
    @Volatile internal var testReadFault: ((String) -> Boolean)? = null
    private fun localOpen(c: Context, path: String): java.io.InputStream = when {
        testReadFault?.invoke(path) == true -> throw java.io.IOException("TEST_READ_FAULT")
        path.startsWith("files/") -> java.io.FileInputStream(File(c.filesDir, path.removePrefix("files/")))
        path.startsWith("prefs/") -> typedPreferences(c, path.removePrefix("prefs/").removeSuffix(".json")).inputStream()
        else -> error("AUDIT_PATH_UNSUPPORTED")
    }

    /** Measured audit state for the status page: age since the last clean cycle, progress, unresolved errors. */
    private fun auditStatus(c: Context): JSONObject = runCatching {
        val uid = owner(c).takeIf { it.isNotBlank() } ?: return@runCatching JSONObject().put("state", "NO_OWNER")
        val k = RecoveryScrub(c.noBackupFilesDir, uid).cursor()
        val now = wallClock()
        JSONObject().put("version", "recovery_scrub_v2_bounded_resumable")
            .put("audit_age_ms", k.auditAgeMs(now) ?: JSONObject.NULL)
            .put("clean_cycles", k.cyclesCompleted)
            .put("last_clean_cycle_end_wall_ms", k.lastCleanCycleEndWallMs)
            .put("sweep_bytes_verified", k.sweepBytesVerified)
            .put("sweep_started_wall_ms", k.sweepStartedWallMs)
            .put("unresolved_read_errors", k.errors.size).put("errors_overflowed", k.errorsOverflowed)
            .put("oldest_unresolved_error_wall_ms", k.errors.values.minOfOrNull { it.firstWallMs } ?: JSONObject.NULL)
            .put("mismatches_total", k.mismatches)
            .put("partial_in_progress", k.partial != null)
    }.getOrElse { JSONObject().put("state", "UNREADABLE") }

    /** At most one bounded integrity-audit slice per [RecoveryScrub.SLICE_INTERVAL_MS], only with priority headroom. */
    private fun maybeScrub(c: Context, uid: String, transport: Remote, stats: RecoveryDiagnostics.PassStats) {
        if (background()) return
        val base = verifiedBaseline ?: return
        val now = elapsed()
        if (lastScrubElapsed != 0L && now >= lastScrubElapsed && now - lastScrubElapsed < RecoveryScrub.SLICE_INTERVAL_MS) return
        if (!MaintenancePriority.startAllowed()) return
        lastScrubElapsed = now
        val unit = MaintenancePriority.Unit("integrity_audit")
        val r = try {
            RecoveryScrub(c.noBackupFilesDir, uid).slice(base.entries, wallClock, elapsed,
                currentSig = { localSignature(c, it) }, open = { localOpen(c, it) },
                checkpoint = { yieldPoint(unit, transport) },
                sliceBytes = auditSliceBytes ?: RecoveryScrub.sliceBytesFor(base.entries.values.sumOf { it.size }))
        } catch (_: Exception) { return }
        unit.finish()
        stats.scrub = "files=${r.filesVerified},bytes=${r.bytesVerified},read=${r.bytesRead},mismatch=${r.mismatched.size}," +
            "read_errors=${r.readErrors.size},unresolved=${r.unresolvedErrors},resolved=${r.resolvedErrors.size}," +
            "skipped=${r.skippedChanged},stop=${r.stoppedBy},sweepDone=${r.sweepCompleted},cycleDone=${r.cycleCompleted}," +
            "cycles=${r.cursor.cyclesCompleted},age_ms=${r.cursor.auditAgeMs(wallClock()) ?: -1}"
        if (r.readErrors.isNotEmpty()) runCatching {
            LogBuffer.add('W', "CloudRecovery", "INTEGRITY_AUDIT_READ_ERROR: files=${r.readErrors.size} unresolved=${r.unresolvedErrors} " +
                "classes=" + r.readErrors.take(5).joinToString(",") { RecoveryDiagnostics.nameClass(it) })
        }
        // A silent in-place rewrite, or bytes that could not be read: no longer verified. Drop those
        // paths from the baseline so the next pass re-hashes them (an unreadable path then stays
        // pending with its previous checkpoint entry). Nothing is deleted.
        val unverified = (r.mismatched + r.readErrors).toSet()
        if (unverified.isNotEmpty()) {
            val kept = base.copy(entries = base.entries - unverified)
            runCatching { persistCurrent(c, kept) }
            verifiedBaseline = kept
            pendingDirty = true
            state = "LOCAL_CHANGES_PENDING_UPLOAD"
            if (r.mismatched.isNotEmpty()) runCatching { LogBuffer.add('W', "CloudRecovery", "INTEGRITY_AUDIT_MISMATCH: files=${r.mismatched.size} " +
                "classes=" + r.mismatched.take(5).joinToString(",") { RecoveryDiagnostics.nameClass(it) }) }
        }
        if (r.cycleCompleted) runCatching {
            LogBuffer.add('I', "CloudRecovery", "INTEGRITY_AUDIT_CYCLE_CLEAN: ms=${r.cursor.lastCleanCycleEndWallMs - r.cursor.lastCleanCycleStartWallMs} " +
                "cycles=${r.cursor.cyclesCompleted} mismatches_total=${r.cursor.mismatches}")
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
    override fun doWork(): Result {
        // Phone-trial evidence (Codex review): the importance a WorkManager job really runs at decides whether the
        // cached-process deferral applies. One bounded line per job (nominally every 15 minutes).
        val importance = CloudRecovery.processImportance()
        runCatching { com.marketradar.app.util.LogBuffer.add('I', "CloudRecovery", "RECOVERY_WORKER_ENTRY: importance=$importance " +
            "maintenance_background=${CloudRecovery.maintenanceBackground(importance)} attempt=$runAttemptCount") }
        CloudRecovery.runPass(applicationContext, "worker"); return if (CloudRecovery.canMonitor()) Result.success() else Result.retry()
    }
}
