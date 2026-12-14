package com.marketradar.app

import java.io.File
import java.time.LocalDate
import android.database.sqlite.SQLiteConstraintException
import android.database.sqlite.SQLiteDatabase
import org.json.JSONObject
import org.json.JSONArray

/** Archive sealed poll sessions using the current owner's confirmed cloud manifest. */
object BnfPollArchive {
    private const val MAX_SESSION_SNAPSHOTS = 32

    private fun sessionPrefix(session: String): String {
        require(LocalDate.parse(session).toString() == session) { "INVALID_SESSION" }
        val source = "bnf_poll_evidence_v1/$session.json"
        return "files/${CloudArchive.DIRECTORY}/" + CloudVault.hash(source.toByteArray()).take(16) + "_"
    }

    internal fun needsCloudSegments(filesDir: File, session: String): Boolean {
        val active = File(filesDir, "bnf_poll_evidence_v1/$session.json")
        if (!active.isFile || active.length() > 512L * 1024) return false
        return try {
            val segments = JSONObject(active.readText()).optJSONArray("segments") ?: return false
            val prefix = sessionPrefix(session).substringAfterLast('/')
            (0 until segments.length()).any { index ->
                val hash = segments.getString(index)
                if (!CloudVault.validHash(hash)) return false
                val local = File(filesDir, "${CloudArchive.DIRECTORY}/$prefix$hash.bin")
                !local.isFile || local.length() > 512L * 1024 || EvaluationStore.sha256Plain(local) != hash
            }
        } catch (_: Exception) {
            // A concurrent rollover or prune can race this check.
            true
        }
    }

    /** Copy only the matching rows before releasing the confirmed-index lock. */
    internal fun selectSession(entries: CheckpointEntries, session: String): JSONObject {
        val prefix = sessionPrefix(session)
        val selected = JSONObject()
        entries.bucket(CloudVault.shardGroup(prefix)) { path, entry ->
            if (path.startsWith(prefix) && path.endsWith(".bin")) {
                require(selected.length() < MAX_SESSION_SNAPSHOTS) { "ARCHIVE_SNAPSHOT_LIMIT" }
                selected.put(path, entry)
            }
        }
        return selected
    }

    /** Validate the relevant index before reading any session payload. The temporary
     * index tracks uniqueness across shards without keeping unrelated paths in memory. */
    internal fun readFromManifest(vault: CloudVault, manifestHash: String, version: Int,
                                  session: String, cacheDir: File): JSONArray {
        val prefix = sessionPrefix(session)
        val matched = JSONObject()
        val index = File.createTempFile("mr-archive-", ".db", cacheDir)
        try {
            SQLiteDatabase.openOrCreateDatabase(index, null).use { db ->
                db.execSQL("CREATE TABLE paths (path TEXT PRIMARY KEY) WITHOUT ROWID")
                db.beginTransaction()
                try {
                    db.compileStatement("INSERT INTO paths VALUES (?)").use { insert ->
                        vault.scanArchive(manifestHash, version, prefix) { path, entry ->
                            insert.bindString(1, path)
                            try {
                                insert.executeInsert()
                            } catch (_: SQLiteConstraintException) {
                                throw IllegalArgumentException("UNSAFE_OR_DUPLICATE_RESTORE_PATH")
                            }
                            if (path.startsWith(prefix) && path.endsWith(".bin")) {
                                require(matched.length() < MAX_SESSION_SNAPSHOTS) { "ARCHIVE_SNAPSHOT_LIMIT" }
                                matched.put(path, entry)
                            }
                        }
                    }
                    db.setTransactionSuccessful()
                } finally {
                    db.endTransaction()
                }
            }
            return readSnapshots(vault, matched, session)
        } finally {
            SQLiteDatabase.deleteDatabase(index)
        }
    }

    fun readSnapshots(vault: CloudVault, entries: JSONObject, session: String): JSONArray {
        val prefix = sessionPrefix(session)
        val paths = entries.keys().asSequence().filter { it.startsWith(prefix) && it.endsWith(".bin") }.sorted().toList()
        require(paths.size <= MAX_SESSION_SNAPSHOTS) { "ARCHIVE_SNAPSHOT_LIMIT" }
        val out = JSONArray()
        for (path in paths) {
            val hash = path.removePrefix(prefix).removeSuffix(".bin")
            val entry = entries.getJSONObject(path)
            require(CloudVault.validHash(hash) && entry.getString("sha256") == hash && entry.getLong("size") <= 512L * 1024) { "ARCHIVE_ENTRY_INVALID" }
            val bytes = java.io.ByteArrayOutputStream()
            vault.restore(entry, bytes)
            val original = bytes.toString(Charsets.UTF_8.name())
            val snapshot = JSONObject(original)
            require(snapshot.optString("schema") == "bnf_poll_evidence_v1" && snapshot.optString("session") == session) { "ARCHIVE_IDENTITY_MISMATCH" }
            out.put(original)
        }
        return out
    }
    fun maintain(filesDir: File, today: LocalDate, entries: JSONObject, ownerStillVerified: () -> Boolean,
                 release: (String, String, String) -> String,
                 stage: (File) -> Boolean = { CloudArchive.preserveBeforeDiscard(it) }) {
        maintain(filesDir, today, JsonCheckpointEntries(entries), ownerStillVerified, release, stage)
    }

    internal fun maintain(filesDir: File, today: LocalDate, entries: CheckpointEntries, ownerStillVerified: () -> Boolean,
                          release: (String, String, String) -> String,
                          stage: (File) -> Boolean = { CloudArchive.preserveBeforeDiscard(it) }) {
        val dir = File(filesDir, "bnf_poll_evidence_v1")
        val sessions = dir.listFiles { file -> file.isFile && file.name.matches(Regex("[0-9]{4}-[0-9]{2}-[0-9]{2}\\.json")) }
            ?.sortedBy { it.name } ?: return
        for (file in sessions.take(4)) {
            val session = file.name.removeSuffix(".json")
            val date = runCatching { LocalDate.parse(session) }.getOrNull() ?: continue
            if (!date.isBefore(today) || !ownerStillVerified()) continue
            val hash = runCatching { EvaluationStore.sha256Plain(file) }.getOrNull() ?: continue
            val relative = "bnf_poll_evidence_v1/${file.name}"
            val archiveName = CloudVault.hash(relative.toByteArray()).take(16) + "_" + hash + ".bin"
            val archivePath = "files/${CloudArchive.DIRECTORY}/$archiveName"
            val archivedHash = entries.entry(archivePath)?.optString("sha256")
            if (!ownerStillVerified()) continue
            if (archivedHash == hash) release(session, today.toString(), hash) else stage(file)
        }
    }
}
