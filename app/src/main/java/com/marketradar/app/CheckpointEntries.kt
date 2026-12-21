package com.marketradar.app

import org.json.JSONObject

/** One confirmed or staged checkpoint. Callers consume rows without materializing its index. */
internal interface CheckpointEntries {
    fun entry(path: String): JSONObject?
    fun contains(path: String): Boolean = entry(path) != null
    fun checksum(path: String): String? = entry(path)?.optString("sha256")
    fun visit(action: (String, JSONObject) -> Unit)
    fun metadata(liveOnly: Boolean = false, archivesOnly: Boolean = false,
                 action: (String, String, Long) -> Unit)
    fun bucket(bucket: Int, action: (String, JSONObject) -> Unit)

    fun live(): CheckpointEntries {
        val source = this
        return object : CheckpointEntries by source {
            override fun entry(path: String) = if (CloudVault.isArchivePath(path)) null else source.entry(path)
            override fun contains(path: String) = !CloudVault.isArchivePath(path) && source.contains(path)
            override fun checksum(path: String) = if (CloudVault.isArchivePath(path)) null else source.checksum(path)
            override fun visit(action: (String, JSONObject) -> Unit) =
                source.visit { path, entry -> if (!CloudVault.isArchivePath(path)) action(path, entry) }
            override fun metadata(liveOnly: Boolean, archivesOnly: Boolean, action: (String, String, Long) -> Unit) {
                if (!archivesOnly) source.metadata(liveOnly = true, action = action)
            }
            override fun bucket(bucket: Int, action: (String, JSONObject) -> Unit) =
                source.bucket(bucket) { path, entry -> if (!CloudVault.isArchivePath(path)) action(path, entry) }
        }
    }
}

/** Bounded legacy tooling and fixtures which already own their JSON. */
internal class JsonCheckpointEntries(private val entries: JSONObject) : CheckpointEntries {
    private val buckets by lazy { entries.keys().asSequence().sorted().groupBy { CloudVault.shardGroup(it) } }
    override fun entry(path: String): JSONObject? = entries.optJSONObject(path)
    override fun contains(path: String): Boolean = entries.has(path)
    override fun visit(action: (String, JSONObject) -> Unit) {
        entries.keys().forEach { action(it, entries.getJSONObject(it)) }
    }
    override fun metadata(liveOnly: Boolean, archivesOnly: Boolean, action: (String, String, Long) -> Unit) {
        entries.keys().asSequence().sorted().forEach { path ->
            val archive = CloudVault.isArchivePath(path)
            if ((!liveOnly || !archive) && (!archivesOnly || archive)) {
                val entry = entries.getJSONObject(path)
                action(path, entry.optString("sha256"), entry.optLong("size"))
            }
        }
    }
    override fun bucket(bucket: Int, action: (String, JSONObject) -> Unit) {
        buckets[bucket]?.forEach { action(it, entries.getJSONObject(it)) }
    }
}
