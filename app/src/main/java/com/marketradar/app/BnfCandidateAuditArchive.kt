package com.marketradar.app

import java.io.File
import java.io.ByteArrayOutputStream
import java.util.zip.GZIPInputStream
import org.json.JSONObject

/** The review audit is private owner data, not generic portable live state.
 * Stage via the existing immutable archive outbox; release only after the exact
 * owner/current manifest confirms the exact immutable path, hash and byte count.
 * Unbound/legacy or malformed sidecars remain local; never upload them.
 */
internal object BnfCandidateAuditArchive {
    const val DIRECTORY = "bnf_candidate_audit_v2_review"
    private const val MAX_PACKED = 256 * 1024
    private const val MAX_RAW = 4 * 1024 * 1024
    private const val MAX_FILES = 8
    private val fileName = Regex("([0-9]{1,16})_([a-f0-9]{64})\\.json\\.gz")
    private val ownerPattern = Regex("[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}")
    fun validRelative(relative: String): Boolean = relative.startsWith("$DIRECTORY/") &&
        fileName.matches(relative.removePrefix("$DIRECTORY/"))

    private fun identity(file: File, owner: String): Pair<String, Long>? = runCatching {
        val size = file.length()
        if (!file.isFile || size !in 1L..MAX_PACKED.toLong()) return null
        val packed = file.inputStream().use { input ->
            val out = ByteArrayOutputStream()
            val b = ByteArray(8192)
            while (true) {
                val n = input.read(b)
                if (n < 0) break
                if (out.size() + n > MAX_PACKED) return null
                out.write(b,0,n)
            }
            out.toByteArray()
        }
        if (packed.size.toLong() != size || decode(file.name,packed,owner)==null) return null
        CloudVault.hash(packed) to size
    }.getOrNull()

    private fun decode(name: String, packed: ByteArray, owner: String): JSONObject? = runCatching {
        val m = fileName.matchEntire(name) ?: return null
        if (packed.size !in 1..MAX_PACKED || CloudVault.hash(packed) != m.groupValues[2]) return null
        val out = ByteArrayOutputStream()
        GZIPInputStream(packed.inputStream()).use { zin ->
            val b = ByteArray(8192)
            while (true) {
                val n = zin.read(b)
                if (n < 0) break
                if (out.size() + n > MAX_RAW) return null
                out.write(b, 0, n)
            }
        }
        val d = JSONObject(out.toString(Charsets.UTF_8.name()))
        if (d.optString("schema") !in setOf("mr.candidate_audit.review.v2", "mr.bnf.synchronized_shadow.review.v2") ||
            d.optString("authority") != "NONE_RESEARCH_ONLY" ||
            d.optString("owner_id") != owner ||
            d.optLong("cutoff_ms", -1) != m.groupValues[1].toLong()) return null
        d
    }.getOrNull()

    fun archivePath(filename: String, hash: String): String {
        require(validRelative("$DIRECTORY/$filename") && CloudVault.validHash(hash) &&
            fileName.matchEntire(filename)!!.groupValues[2] == hash)
        val prefix = CloudVault.hash("$DIRECTORY/$filename".toByteArray(Charsets.UTF_8)).take(16)
        return "files/${CloudArchive.DIRECTORY}/${prefix}_$hash.bin"
    }

    /** Caller must use a current owner-verified manifest and re-check owner/head
     * after retrieval. Restore enforces the vault hash; the envelope enforces
     * owner, origin cutoff and content identity again. */
    data class Restored(val packed: ByteArray, val document: JSONObject)

    fun restoreExact(vault: CloudVault, entry: JSONObject, filename: String, owner: String): Restored {
        val m = fileName.matchEntire(filename) ?: error("AUDIT_NAME_INVALID")
        val size = entry.getLong("size")
        require(ownerPattern.matches(owner) && size in 1L..MAX_PACKED.toLong() &&
            entry.getString("sha256")==m.groupValues[2] && entry.getJSONArray("chunks").length()==1) { "AUDIT_ENTRY_INVALID" }
        // Prevent a forged oversized chunk from expanding before the envelope check.
        require(entry.getJSONArray("chunks").getJSONObject(0).getLong("size") == size)
        val bytes = ByteArrayOutputStream()
        vault.restore(entry,bytes)
        val packed = bytes.toByteArray()
        return Restored(packed, decode(filename,packed,owner) ?: error("AUDIT_OWNER_OR_IDENTITY_INVALID"))
    }

    fun readExact(vault: CloudVault, entry: JSONObject, filename: String, owner: String): JSONObject =
        restoreExact(vault,entry,filename,owner).document

    data class Result(val inspected: Int, val staged: Int, val released: Int)
    private var cursorScope: String? = null
    private var cursor: String? = null
    fun maintain(filesDir: File, owner: String, entries: CheckpointEntries,
                 ownerStillVerified: () -> Boolean,
                 stage: (File) -> Boolean = { CloudArchive.preserveReviewAudit(it) },
                 verifyArchived: (JSONObject, String) -> Boolean = { _, _ -> false },
                 shouldContinue: () -> Boolean = { true }): Result {
        if (!ownerPattern.matches(owner)) return Result(0,0,0)
        val root = File(filesDir, DIRECTORY)
        if (!root.isDirectory || !CloudDataPolicy.ownedFile(filesDir, root)) return Result(0,0,0)
        if (!ownerStillVerified()) return Result(0,0,0)
        // Stale/invalid evidence must not starve subsequent valid evidence. Inspect at most
        // eight bounded files per pass; invalid files remain explicit and local.
        val files = root.listFiles()?.filter { it.isFile && fileName.matches(it.name) }
            ?.sortedBy { it.name } ?: emptyList()
        val scope = filesDir.canonicalPath + "/" + owner
        if (cursorScope != scope) { cursorScope=scope; cursor=null }
        val start = cursor?.let { n -> files.indexOfFirst { it.name > n }.let { if (it < 0) 0 else it } } ?: 0
        var inspected=0; var staged=0; var released=0
        for (file in files.drop(start)+files.take(start)) {
            if (!shouldContinue() || inspected >= MAX_FILES) break
            inspected++
            cursor=file.name
            if (!CloudDataPolicy.ownedFile(filesDir,file)) continue
            val (hash,size) = identity(file,owner) ?: continue
            val e = entries.entry(archivePath(file.name,hash))
            if (!ownerStillVerified() || !shouldContinue()) break
            if (e != null && e.optString("sha256") == hash && e.optLong("size",-1) == size) {
                // Require actual compressed-object readback, not merely a manifest claim.
                // Any remote corruption, missing object, owner or head change retains local bytes.
                if (!runCatching { verifyArchived(e,file.name) }.getOrDefault(false)) continue
                if (identity(file,owner) == (hash to size) && ownerStillVerified() && shouldContinue() && file.delete())
                    released++
            } else if (stage(file)) staged++
        }
        return Result(inspected,staged,released)
    }
}
