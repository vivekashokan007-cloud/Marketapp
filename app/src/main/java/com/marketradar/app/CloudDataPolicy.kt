package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** Recovery data policy. Credentials and process/device leases are never portable. */
object CloudDataPolicy {
    /**
     * Rebuildable framework preference files. Each is owned by a library that recreates it, and
     * none holds app configuration:
     *  - `chaquopy`: Chaquopy's per-asset extraction hashes (`asset.<path>` -> hash). Its
     *    `AndroidPlatform.extractAsset` re-extracts whenever the extracted file is missing OR the
     *    hash differs, and `files/chaquopy/` itself has never been portable. Backing these hashes
     *    up only churned the checkpoint on every app update; restoring them onto another install
     *    reinstated foreign extraction state (and, for an older build's hashes, forced a needless
     *    8.8 MB re-extraction).
     *  - `WebViewChromiumPrefs`, `org.chromium.*`: WebView/Chromium internal state.
     *  - `AwOriginVisitLoggerPrefs`: the WebView (android_webview "Aw") origin-visit logger's
     *    bookkeeping, written by WebView on page loads; no app configuration (Codex R1, 1 Dec 2026).
     *  - `androidx.*`, `com.google.*`: WorkManager, ProfileInstaller, Play services (pre-existing).
     * Each entry is named individually: an unknown preference file stays portable (fail-safe for
     * app data); `CloudDataPolicyTest` checks every name the app itself opens stays portable.
     */
    internal val FRAMEWORK_PREFS = setOf("chaquopy", "WebViewChromiumPrefs", "AwOriginVisitLoggerPrefs")
    /**
     * Rebuildable framework files directly under filesDir. `profileInstalled` is androidx
     * ProfileInstaller's marker; it is rewritten after app updates and on b547 a 24-byte change to
     * it triggered a 5.43 GB hashing pass. Restoring it onto another install would only suppress
     * that install's own profile compilation. Older checkpoints that still list it are restored
     * WITHOUT it ([rebuildableFile]); nothing else about those manifests changes.
     */
    internal val FRAMEWORK_FILES = setOf("profileInstalled")
    fun rebuildableFile(relative: String): Boolean = relative in FRAMEWORK_FILES
    fun portablePreferenceFile(name: String): Boolean =
        name !in setOf("cloud_vault_v1", "lifecycle_diagnostics", "bnf_source_upload_status", "cold_history_status",
            DaytimeMaintenance.PREFS) &&
            name !in FRAMEWORK_PREFS &&
            !name.startsWith("androidx.") && !name.startsWith("com.google.") && !name.startsWith("org.chromium.")
    /** Android may expose the app root through /data/user/0 or another root alias.
     * Permit that root alias while rejecting symlinks introduced beneath it.
     */
    fun ownedFile(root: File, file: File): Boolean = try {
        val relative = file.relativeTo(root).invariantSeparatorsPath
        CloudVault.validPath(relative) && file.canonicalPath == File(root.canonicalFile, relative).absolutePath
    } catch (_: Exception) { false }
    private val secret = Regex("(^|[_-])(token|auth_token|access_token|refresh_token|password|secret|api_key|apikey|sandbox_token|authorization|cookie|bearer|device_key)([_-]|$)", RegexOption.IGNORE_CASE)
    fun secretKey(key: String) = secret.containsMatchIn(key) || key.startsWith("g1_") || key.startsWith("cloud_")
    fun portablePreference(key: String): Boolean = !secretKey(key) &&
        !key.contains("lease", true) && !key.contains("owner_pid", true) &&
        key !in setOf("service_running", "last_process_start_ms", "execution_sandbox_enabled", "execution_mode",
            "bnf_review_sync_shadow_owner", "next_market_open_ms", "last_web_url", "last_version", "pc2_ingest_registered_confirmed")
    fun portablePath(path: String): Boolean = CloudVault.validPath(path) &&
        path.split('/').none { secret.containsMatchIn(it) } &&
        path.substringBefore('/') !in setOf("chaquopy", "forensics", "cloud_vault_v1", "cloud_session_v1", "datastore", BnfRawCapture.DIRECTORY, BnfCandidateAuditArchive.DIRECTORY, "bnf_owners", "bnf_owner_switch_v1.json") &&
        !rebuildableFile(path) &&
        !path.endsWith(".lock") && !path.endsWith(".tmp") && !path.endsWith(".lck")
    fun clean(value: Any?): Any? = when(value) {
        is JSONObject -> JSONObject().also { out -> value.keys().forEach { key ->
            if (!secretKey(key)) out.put(key, clean(value.opt(key)))
        } }
        is JSONArray -> JSONArray().also { out -> for (i in 0 until value.length()) out.put(clean(value.opt(i))) }
        else -> value
    }
    fun cleanStorage(values: JSONObject): JSONObject = JSONObject().also { out ->
        values.keys().forEach { key ->
            if (!secretKey(key) && key != "sb-auth-token" && !key.startsWith("sb-")) {
                val text = values.getString(key)
                val parsed = try { org.json.JSONTokener(text).nextValue() } catch (_: Exception) { null }
                out.put(key, if (parsed is JSONObject || parsed is JSONArray) clean(parsed).toString() else text)
            }
        }
    }
}
