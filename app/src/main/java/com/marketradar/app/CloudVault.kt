package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.InputStream
import java.io.OutputStream
import java.security.MessageDigest
import java.util.zip.GZIPInputStream
import java.util.zip.GZIPOutputStream

/** Immutable, account-private chunks; the server head is advanced only after readback.
 * Android-free so interrupted uploads, corruption and fresh-device restore can be tested.
 * A checkpoint is a recovery source, not an execution acknowledgement for a trade.
 */
class CloudVault(private val remote: Remote) {
    private val verifiedIndexShards = mutableSetOf<String>()
    interface Remote {
        fun put(hash: String, bytes: ByteArray)
        fun get(hash: String): ByteArray
        /** Read directly from the remote service, bypassing any local object cache. */
        fun getFresh(hash: String): ByteArray = get(hash)
        /** Recheck an immutable object previously verified against its hash. Default is a full
         * read; production can use an authenticated metadata request for the same owner. */
        fun hasVerifiedObject(hash: String, size: Int): Boolean {
            val bytes = get(hash)
            require(bytes.size == size && CloudVault.hash(bytes) == hash) { "CLOUD_INDEX_CORRUPT" }
            return true
        }
    }
    companion object {
        const val FORMAT = 1
        const val SHARDED_FORMAT = 2
        const val MAX_SHARD_ENTRIES = 512
        const val MAX_SHARDS = 4096
        // The v2 reader currently hydrates entries for legacy consumers. Bound total work
        // until those consumers are converted to streaming or lazy access.
        const val MAX_SHARDED_ENTRIES = 100_000
        const val MAX_SHARDED_BYTES = 32L * 1024 * 1024
        const val CHUNK = 1024 * 1024
        const val MAX_MANIFEST = 8 * 1024 * 1024
        const val SHARD_MIGRATION_BYTES = 6 * 1024 * 1024
        fun hash(bytes: ByteArray): String = MessageDigest.getInstance("SHA-256")
            .digest(bytes).joinToString("") { "%02x".format(it) }
        fun validPath(path: String): Boolean = path.isNotBlank() && path.length <= 1024 &&
            !path.startsWith("/") && !path.contains('\\') && !path.contains('\u0000') &&
            path.split('/').all { it.isNotEmpty() && it != "." && it != ".." }
        fun validHash(hash: String) = hash.matches(Regex("[a-f0-9]{64}"))
        fun isArchivePath(path: String): Boolean = path.startsWith("files/${CloudArchive.DIRECTORY}/")
        private const val UNROUTED = -1
        private const val ARCHIVE_BUCKETS = 16
        private const val ARCHIVE_ROUTES = "archive_buckets"
        private fun archiveBucket(path: String): Int = if (isArchivePath(path))
            path.removePrefix("files/${CloudArchive.DIRECTORY}/").firstOrNull()?.digitToIntOrNull(16) ?: UNROUTED
        else UNROUTED
        /** Metadata is only a presence check for a previously hash-verified immutable object. */
        fun verifiedShardHeadPresent(status: Int, contentLength: String?, expected: Int): Boolean {
            // Storage may hide a missing or inaccessible object behind 400. A false result
            // only asks the caller to upload and hash-verify it again; it never proves access.
            if (status == 400 || status == 404) return false
            require(status in 200..299) { "CLOUD_INDEX_HEAD_HTTP_$status" }
            require(contentLength?.toLongOrNull() == expected.toLong()) { "CLOUD_INDEX_SIZE_MISMATCH" }
            return true
        }
    }
    private fun upload(bytes: ByteArray): String {
        val h = hash(bytes)
        remote.put(h, bytes) // create-only; a duplicate must still pass hash readback
        require(hash(remote.getFresh(h)) == h) { "CLOUD_READBACK_MISMATCH" }
        return h
    }
    fun store(input: InputStream): JSONObject {
        val chunks = JSONArray()
        var total = 0L
        val digest = MessageDigest.getInstance("SHA-256")
        input.use { stream ->
            val buffer = ByteArray(CHUNK)
            while (true) {
                var n = 0
                while (n < buffer.size) {
                    val count = stream.read(buffer, n, buffer.size - n)
                    if (count < 0) break
                    require(count > 0) { "ZERO_LENGTH_READ" }
                    n += count
                }
                if (n == 0) break
                digest.update(buffer, 0, n); total += n
                val packed = java.io.ByteArrayOutputStream().also { output ->
                    GZIPOutputStream(output).use { it.write(buffer, 0, n) }
                }.toByteArray()
                chunks.put(JSONObject().put("hash", upload(packed)).put("size", n))
            }
        }
        return JSONObject().put("chunks", chunks).put("size", total)
            .put("sha256", digest.digest().joinToString("") { "%02x".format(it) })
    }
    /**
     * One chunk of [entry], proven exactly as [restore] proves it: the packed object's content address equals the
     * entry's chunk hash and it expands to exactly the chunk's declared size. b553: shared by [restore] and the
     * cold-history verification that spans slices (ColdHistoryStore), so both use the same proof.
     */
    fun fetchChunk(chunk: JSONObject): ByteArray {
        val h = chunk.getString("hash")
        require(validHash(h)) { "BAD_CHUNK_HASH" }
        val expected = chunk.getInt("size")
        require(expected in 1..CHUNK) { "BAD_CHUNK_SIZE" }
        val packed = remote.get(h)
        require(packed.size <= CHUNK + 4096 && hash(packed) == h) { "CHUNK_CORRUPT" }
        val raw = GZIPInputStream(packed.inputStream()).use { input ->
            val bounded = java.io.ByteArrayOutputStream()
            val buf = ByteArray(8192)
            while (bounded.size() <= expected) {
                val n = input.read(buf, 0, minOf(buf.size, expected + 1 - bounded.size()))
                if (n < 0) break
                if (n == 0) break
                bounded.write(buf, 0, n)
            }
            bounded.toByteArray()
        }
        require(raw.size == expected) { "EXPANSION_SIZE_MISMATCH" }
        return raw
    }
    fun restore(entry: JSONObject, output: OutputStream) {
        val digest = MessageDigest.getInstance("SHA-256")
        var total = 0L
        val chunks = entry.getJSONArray("chunks")
        output.use { target ->
            for (i in 0 until chunks.length()) {
                val raw = fetchChunk(chunks.getJSONObject(i))
                digest.update(raw); target.write(raw); total += raw.size
            }
        }
        require(total == entry.getLong("size")) { "FILE_SIZE_MISMATCH" }
        require(digest.digest().joinToString("") { "%02x".format(it) } == entry.getString("sha256")) { "FILE_CORRUPT" }
    }
    fun publishManifest(entries: JSONObject, version: Int): String {
        val manifest = JSONObject().put("format", FORMAT).put("version_code", version).put("entries", entries)
        val bytes = manifest.toString().toByteArray()
        require(bytes.size <= MAX_MANIFEST) { "MANIFEST_LIMIT_NOT_BACKED_UP" }
        return upload(bytes)
    }
    /** Preserve legacy output below the migration threshold, but never switch a v2 head
     * back implicitly. Publishing an object does not advance the server checkpoint. */
    fun publishRecoveryManifest(entries: JSONObject, version: Int, currentFormat: Int?): String {
        if (currentFormat == SHARDED_FORMAT) return publishShardedManifest(entries, version)
        val legacySize = JSONObject().put("format", FORMAT).put("version_code", version)
            .put("entries", entries).toString().toByteArray(Charsets.UTF_8).size
        return if (legacySize >= SHARD_MIGRATION_BYTES)
            publishShardedManifest(entries, version) else publishManifest(entries, version)
    }
    /** Prepare an exact-index legacy candidate only when it fits. This cannot establish
     * that an older app understands every file or preference schema. It does not move a
     * head or authorize a rollback. Oversized indexes fail closed. */
    fun publishLegacyRollbackCandidate(currentHash: String, readerVersion: Int, targetVersion: Int): String {
        require(targetVersion in 1..readerVersion) { "INVALID_ROLLBACK_VERSION" }
        val current = manifest(currentHash, readerVersion)
        return publishManifest(current.getJSONObject("entries"), targetVersion)
    }
    /** Build a v2 candidate without changing the head. The caller must verify every object
     * and explicitly commit the root only after migration and rollback checks have passed. */
    fun publishShardedManifest(entries: JSONObject, version: Int): String {
        val keys = entries.keys().asSequence().toList().sorted()
        require(keys.size <= MAX_SHARDED_ENTRIES) { "MANIFEST_ENTRY_LIMIT" }
        val shards = JSONArray()
        val routes = JSONArray()
        var totalBytes = 0L
        // Every archive snapshot for one session begins with the same source hash.
        val liveBuckets = Array(16) { mutableListOf<String>() }
        val archiveBuckets = Array(ARCHIVE_BUCKETS) { mutableListOf<String>() }
        val pathDigest = MessageDigest.getInstance("SHA-256")
        for (path in keys) {
            val archive = archiveBucket(path)
            if (archive == UNROUTED) {
                val bucket = (pathDigest.digest(path.toByteArray(Charsets.UTF_8))[0].toInt() and 0xff) ushr 4
                liveBuckets[bucket].add(path)
            } else archiveBuckets[archive].add(path)
        }
        fun writeShard(paths: List<String>, route: Int) {
            val part = JSONObject()
            for (path in paths) {
                require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
                part.put(path, entries.getJSONObject(path))
            }
            val bytes = JSONObject().put("entries", part).toString().toByteArray(Charsets.UTF_8)
            require(bytes.size <= MAX_MANIFEST) { "MANIFEST_SHARD_LIMIT" }
            totalBytes = Math.addExact(totalBytes, bytes.size.toLong())
            require(totalBytes <= MAX_SHARDED_BYTES) { "MANIFEST_TOTAL_LIMIT" }
            val shardHash = hash(bytes)
            // The input set is restricted to shards whose bytes were previously read and
            // verified from a confirmed immutable head in this process.
            if (shardHash !in verifiedIndexShards || !remote.hasVerifiedObject(shardHash, bytes.size)) {
                require(upload(bytes) == shardHash)
                verifiedIndexShards.add(shardHash)
            }
            shards.put(shardHash)
            routes.put(JSONArray().put(route).put(paths.size))
        }
        liveBuckets.forEach { bucket -> bucket.chunked(MAX_SHARD_ENTRIES).forEach { writeShard(it, UNROUTED) } }
        archiveBuckets.forEachIndexed { route, bucket -> bucket.chunked(MAX_SHARD_ENTRIES).forEach { writeShard(it, route) } }
        val root = JSONObject().put("format", SHARDED_FORMAT).put("version_code", version)
            .put("entry_count", keys.size).put("shards", shards).put(ARCHIVE_ROUTES, routes)
            .toString().toByteArray(Charsets.UTF_8)
        require(root.size <= MAX_MANIFEST) { "MANIFEST_LIMIT_NOT_BACKED_UP" }
        return upload(root)
    }
    fun manifest(h: String, version: Int): JSONObject {
        val root = manifestRoot(h, version)
        if (root.getInt("format") == FORMAT) {
            val entries = root.getJSONObject("entries")
            entries.keys().forEach { require(validPath(it)) { "UNSAFE_RESTORE_PATH" } }
            return root
        }
        val all = JSONObject()
        visitShardedEntries(root, MAX_SHARDED_ENTRIES, MAX_SHARDED_BYTES, remote::get) { path, entry ->
            require(!all.has(path)) { "UNSAFE_OR_DUPLICATE_RESTORE_PATH" }
            all.put(path, entry)
        }
        reuseVerifiedManifest(root)
        return root.put("entries", all)
    }

    /** Read only the requested archive bucket when the root routes shards by archive prefix.
     * Earlier checkpoints still require a full index scan. The visitor rejects duplicate paths. */
    internal fun scanArchive(h: String, version: Int, prefix: String, visit: (String, JSONObject) -> Unit) {
        val root = manifestRoot(h, version, remote::getFresh)
        if (root.getInt("format") == FORMAT) {
            val entries = root.getJSONObject("entries")
            entries.keys().forEach { path ->
                require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
                visit(path, entries.getJSONObject(path))
            }
        } else {
            val bucket = archiveBucket(prefix)
            require(bucket != UNROUTED) { "INVALID_ARCHIVE_PREFIX" }
            visitShardedEntries(root, MAX_SHARDS * MAX_SHARD_ENTRIES, Long.MAX_VALUE, remote::getFresh, bucket, visit)
        }
    }

    private fun manifestRoot(h: String, version: Int, read: (String) -> ByteArray = remote::get): JSONObject {
        require(validHash(h)) { "BAD_MANIFEST_HASH" }
        val bytes = read(h)
        require(bytes.size <= MAX_MANIFEST && hash(bytes) == h) { "MANIFEST_CORRUPT" }
        val manifest = JSONObject(String(bytes, Charsets.UTF_8))
        val format = manifest.getInt("format")
        require(format == FORMAT || format == SHARDED_FORMAT) { "UNSUPPORTED_CLOUD_FORMAT" }
        require(manifest.getInt("version_code") <= version) { "NEWER_APP_REQUIRED" }
        return manifest
    }

    private fun visitShardedEntries(root: JSONObject, maxEntries: Int, maxBytes: Long,
                                    read: (String) -> ByteArray, requestedBucket: Int? = null,
                                    visit: (String, JSONObject) -> Unit) {
        val refs = root.getJSONArray("shards")
        require(refs.length() <= MAX_SHARDS) { "MANIFEST_SHARD_LIMIT" }
        val expectedCount = root.getInt("entry_count")
        require(expectedCount in 0..minOf(maxEntries, refs.length() * MAX_SHARD_ENTRIES)) { "MANIFEST_ENTRY_LIMIT" }
        val routes = if (root.has(ARCHIVE_ROUTES)) root.getJSONArray(ARCHIVE_ROUTES) else null
        require(routes == null || routes.length() == refs.length()) { "MANIFEST_ARCHIVE_ROUTES_INVALID" }
        val selective = routes != null && requestedBucket != null
        val seenShards = HashSet<String>()
        var totalBytes = 0L
        var count = 0
        var declaredCount = 0
        for (i in 0 until refs.length()) {
            val shardHash = refs.getString(i)
            require(validHash(shardHash)) { "BAD_SHARD_HASH" }
            require(seenShards.add(shardHash)) { "MANIFEST_DUPLICATE_SHARD" }
            val route = routes?.getJSONArray(i)
            val bucket = route?.get(0)
            val size = route?.get(1)
            if (route != null) {
                require(route.length() == 2 && bucket is Int && bucket in UNROUTED until ARCHIVE_BUCKETS &&
                    size is Int && size in 1..MAX_SHARD_ENTRIES) { "MANIFEST_ARCHIVE_ROUTES_INVALID" }
                declaredCount += size
            }
            if (selective && bucket != requestedBucket) continue
            val shardBytes = read(shardHash)
            require(shardBytes.size <= MAX_MANIFEST && hash(shardBytes) == shardHash) { "MANIFEST_SHARD_CORRUPT" }
            totalBytes = Math.addExact(totalBytes, shardBytes.size.toLong())
            require(totalBytes <= maxBytes) { "MANIFEST_TOTAL_LIMIT" }
            val part = JSONObject(String(shardBytes, Charsets.UTF_8)).getJSONObject("entries")
            require(part.length() in 1..MAX_SHARD_ENTRIES) { "MANIFEST_SHARD_ENTRIES_INVALID" }
            require(route == null || part.length() == size) { "MANIFEST_COUNT_MISMATCH" }
            count += part.length()
            require(count <= expectedCount) { "MANIFEST_COUNT_MISMATCH" }
            part.keys().forEach { path ->
                require(validPath(path)) { "UNSAFE_OR_DUPLICATE_RESTORE_PATH" }
                require(route == null || bucket == archiveBucket(path)) { "MANIFEST_ARCHIVE_ROUTE_MISMATCH" }
                visit(path, part.getJSONObject(path))
            }
        }
        require((selective || count == expectedCount) && (routes == null || declaredCount == expectedCount)) {
            "MANIFEST_COUNT_MISMATCH"
        }
    }
    /** Only for the in-memory cache of a manifest already verified for this exact head. */
    internal fun reuseVerifiedManifest(manifest: JSONObject) {
        if (manifest.optInt("format") != SHARDED_FORMAT) return
        val refs = manifest.getJSONArray("shards")
        require(refs.length() <= MAX_SHARDS) { "MANIFEST_SHARD_LIMIT" }
        for (i in 0 until refs.length()) {
            val hash = refs.getString(i)
            require(validHash(hash)) { "BAD_SHARD_HASH" }
            verifiedIndexShards.add(hash)
        }
    }
    /** Keep archive references in the confirmed manifest. A v2 activation restores live files
     * only; archived objects remain available through the full hydrated manifest on demand. */
    fun activationManifest(manifest: JSONObject): JSONObject {
        if (manifest.getInt("format") != SHARDED_FORMAT) return manifest
        val live = JSONObject()
        val entries = manifest.getJSONObject("entries")
        entries.keys().forEach { path -> if (!isArchivePath(path)) live.put(path, entries.getJSONObject(path)) }
        return JSONObject().put("format", SHARDED_FORMAT).put("version_code", manifest.getInt("version_code"))
            .put("entries", live)
    }
    /** All objects are verified into staging before a caller may activate any of them. */
    fun stage(manifest: JSONObject, directory: File) {
        require(!directory.exists()) { "STAGE_ALREADY_EXISTS" }
        require(directory.mkdirs()) { "STAGE_CREATE_FAILED" }
        val entries = manifest.getJSONObject("entries")
        var requiredBytes = 0L
        entries.keys().forEach {
            val size = entries.getJSONObject(it).getLong("size")
            require(size >= 0) { "BAD_FILE_SIZE" }
            requiredBytes = Math.addExact(requiredBytes, size)
        }
        require(requiredBytes <= directory.usableSpace - 8L * 1024 * 1024) { "RESTORE_NEEDS_MORE_CACHE_SPACE" }
        entries.keys().forEach { path ->
            require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val target = File(directory, path)
            require(target.canonicalPath.startsWith(directory.canonicalPath + File.separator))
            target.parentFile!!.mkdirs()
            restore(entries.getJSONObject(path), target.outputStream())
        }
    }
}
