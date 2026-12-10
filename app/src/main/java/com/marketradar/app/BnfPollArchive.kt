package com.marketradar.app

import java.io.File
import java.time.LocalDate
import org.json.JSONObject
import org.json.JSONArray

/** Archive sealed poll sessions using the current owner's confirmed cloud manifest. */
object BnfPollArchive {
    fun readSnapshots(vault: CloudVault, entries: JSONObject, session: String): JSONArray {
        require(LocalDate.parse(session).toString() == session) { "INVALID_SESSION" }
        val source = "bnf_poll_evidence_v1/$session.json"
        val prefix = "files/${CloudArchive.DIRECTORY}/" + CloudVault.hash(source.toByteArray()).take(16) + "_"
        val paths = entries.keys().asSequence().filter { it.startsWith(prefix) && it.endsWith(".bin") }.sorted().toList()
        require(paths.size <= 32) { "ARCHIVE_SNAPSHOT_LIMIT" }
        val out = JSONArray()
        for (path in paths) {
            val hash = path.removePrefix(prefix).removeSuffix(".bin")
            val entry = entries.getJSONObject(path)
            require(CloudVault.validHash(hash) && entry.getString("sha256") == hash && entry.getLong("size") <= 512L * 1024) { "ARCHIVE_ENTRY_INVALID" }
            val bytes = java.io.ByteArrayOutputStream()
            vault.restore(entry, bytes)
            val snapshot = JSONObject(bytes.toString(Charsets.UTF_8.name()))
            require(snapshot.optString("schema") == "bnf_poll_evidence_v1" && snapshot.optString("session") == session) { "ARCHIVE_IDENTITY_MISMATCH" }
            out.put(snapshot)
        }
        return out
    }
    fun maintain(filesDir: File, today: LocalDate, entries: JSONObject, ownerStillVerified: () -> Boolean,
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
            val archivedHash = entries.optJSONObject(archivePath)?.optString("sha256")
            if (!ownerStillVerified()) continue
            if (archivedHash == hash) release(session, today.toString(), hash) else stage(file)
        }
    }
}
