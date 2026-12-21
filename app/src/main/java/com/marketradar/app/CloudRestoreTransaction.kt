package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest
import org.json.JSONObject

/** A crash during activation leaves the marker in place and the app gated.
 * Reapplying the same fully verified staging tree is idempotent. This class
 * deliberately has no trading, network or scheduling side effects.
 */
class CloudRestoreTransaction(private val files: File, private val privateRoot: File) {
    fun activate(stage: File, entries: JSONObject, obsolete: List<File>,
                 preferences: (String, File) -> Unit, installed: (String) -> Unit = {}, committed: () -> Unit = {}) {
        activate(stage, JsonCheckpointEntries(entries), obsolete, preferences, installed, committed)
    }

    internal fun activate(stage: File, entries: CheckpointEntries, obsolete: List<File>,
                          preferences: (String, File) -> Unit, installed: (String) -> Unit = {},
                          committed: () -> Unit = {}, heartbeat: () -> Unit = {}) {
        val marker = File(privateRoot, "cloud_restore_pending")
        FileOutputStream(marker).use { it.write(stage.absolutePath.toByteArray()); it.fd.sync() }
        EvaluationStore.fsyncDir(privateRoot)
        entries.visit { path, entry ->
            heartbeat()
            require(CloudVault.validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val input = File(stage, path)
            require(input.canonicalPath.startsWith(stage.canonicalPath + File.separator))
            require(input.length() == entry.getLong("size") && digest(input) == entry.getString("sha256")) { "STAGED_FILE_CHANGED" }
            when {
                // An older checkpoint may still list a rebuildable framework file (e.g. ProfileInstaller's
                // marker). It is verified above like every staged file, then left for its library to recreate.
                path.startsWith("files/") && CloudDataPolicy.rebuildableFile(path.removePrefix("files/")) -> return@visit
                path.startsWith("files/") -> {
                    val relative = path.removePrefix("files/")
                    require(CloudDataPolicy.portablePath(relative)) { "FORBIDDEN_RESTORE_FILE" }
                    val target = File(files, relative)
                    require(target.canonicalPath.startsWith(files.canonicalPath + File.separator))
                    target.parentFile!!.mkdirs()
                    if (target.isFile && target.length() == entry.getLong("size") && digest(target) == entry.getString("sha256")) {
                        installed(path)
                        return@visit
                    }
                    val tmp = File(target.parentFile, target.name + ".cloud.tmp")
                    FileOutputStream(tmp).use { out -> input.inputStream().use { it.copyTo(out) }; out.fd.sync() }
                    require(digest(tmp) == entry.getString("sha256")) { "RESTORE_COPY_MISMATCH" }
                    require(tmp.renameTo(target)) { "RESTORE_RENAME_FAILED" }
                    EvaluationStore.fsyncDir(target.parentFile!!)
                }
                path.startsWith("prefs/") && path.endsWith(".json") ->
                    preferences(path.removePrefix("prefs/").removeSuffix(".json"), input)
                else -> error("UNSUPPORTED_RESTORE_ENTRY")
            }
            installed(path)
        }
        obsolete.forEach { source ->
            require(source.canonicalPath.startsWith(files.canonicalPath + File.separator))
            val path = source.relativeTo(files).invariantSeparatorsPath
            if (!source.exists()) return@forEach
            val first = File(privateRoot, "cloud_restore_replaced/$path")
            val target = if (!first.exists()) first else File(
                privateRoot, "cloud_restore_replaced/${java.util.UUID.randomUUID()}/$path"
            )
            target.parentFile!!.mkdirs()
            require(source.renameTo(target)) { "OBSOLETE_CACHE_QUARANTINE_FAILED" }
            EvaluationStore.fsyncDir(source.parentFile!!)
            EvaluationStore.fsyncDir(target.parentFile!!)
        }
        committed()
        require(marker.delete()) { "RESTORE_MARKER_REMOVE_FAILED" }
        EvaluationStore.fsyncDir(privateRoot)
    }
    private fun digest(file: File): String = MessageDigest.getInstance("SHA-256").also { md ->
        file.inputStream().use { input -> val b = ByteArray(32768)
            while (true) { val n = input.read(b); if (n < 0) break; md.update(b,0,n) }
        }
    }.digest().joinToString("") { "%02x".format(it) }
}
