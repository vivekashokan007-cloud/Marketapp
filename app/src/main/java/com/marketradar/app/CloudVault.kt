package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.io.ByteArrayOutputStream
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
        // Bounds for the explicitly in-memory legacy API. Production visits one shard at a time.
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
        private val sha256Pattern = Regex("[a-f0-9]{64}")
        fun validHash(hash: String) = sha256Pattern.matches(hash)
        fun isArchivePath(path: String): Boolean = path.startsWith("files/${CloudArchive.DIRECTORY}/")
        private const val UNROUTED = -1
        private const val ARCHIVE_BUCKETS = 16
        private const val ARCHIVE_ROUTES = "archive_buckets"
        private fun archiveBucket(path: String): Int = if (isArchivePath(path))
            path.removePrefix("files/${CloudArchive.DIRECTORY}/").firstOrNull()?.digitToIntOrNull(16) ?: UNROUTED
        else UNROUTED
        internal const val LIVE_GROUPS = 16
        internal const val SHARD_GROUPS = LIVE_GROUPS + ARCHIVE_BUCKETS
        internal fun shardGroup(path: String): Int {
            val route = archiveBucket(path)
            if (route != UNROUTED) return LIVE_GROUPS + route
            val digest = MessageDigest.getInstance("SHA-256").digest(path.toByteArray(Charsets.UTF_8))
            return (digest[0].toInt() and 0xff) ushr 4
        }
        /** Metadata is only a presence check for a previously hash-verified immutable object. */
        fun verifiedShardHeadPresent(status: Int, contentLength: String?, expected: Int): Boolean {
            // Storage may hide a missing or inaccessible object behind 400. A false result
            // only asks the caller to upload and hash-verify it again; it never proves access.
            if (status == 400 || status == 404) return false
            if (status == 405 || status == 501) return false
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
    fun publishManifest(entries: JSONObject, version: Int): String =
        upload(legacyBytes(version, MAX_MANIFEST, JsonCheckpointEntries(entries)::visit))

    fun publishRecoveryManifest(entries: JSONObject, version: Int, currentFormat: Int?): String =
        publishRecoveryManifest(JsonCheckpointEntries(entries), version, currentFormat).hash

    internal data class PublishedCheckpoint(val hash: String, val root: JSONObject)

    /** A confirmed v2 head never implicitly reverts to v1. Legacy encoding stops once it
     * reaches the migration threshold, regardless of the device inventory. */
    internal fun publishRecoveryManifest(entries: CheckpointEntries, version: Int, currentFormat: Int?,
                                         checkpoint: () -> Unit = {}): PublishedCheckpoint {
        if (currentFormat != SHARDED_FORMAT) {
            val bytes = try {
                legacyBytes(version, SHARD_MIGRATION_BYTES - 1, entries::visit, checkpoint)
            } catch (_: LegacyLimit) { null }
            if (bytes != null) return PublishedCheckpoint(upload(bytes),
                JSONObject().put("format", FORMAT).put("version_code", version))
        }
        return writeSharded(entries, version, checkpoint)
    }

    /** Prepare a lossless legacy object only when the entire current index fits.
     * This does not move the cloud head or authorize a downgrade. */
    fun publishLegacyRollbackCandidate(currentHash: String, readerVersion: Int, targetVersion: Int): String {
        require(targetVersion in 1..readerVersion) { "INVALID_ROLLBACK_VERSION" }
        val seen = HashSet<String>()
        val bytes = legacyBytes(targetVersion, MAX_MANIFEST, { visitor ->
            readCheckpoint(currentHash, readerVersion) { path, entry ->
                require(seen.add(path)) { "UNSAFE_OR_DUPLICATE_RESTORE_PATH" }
                visitor(path, entry)
            }
        })
        return upload(bytes)
    }

    private class LegacyLimit : IllegalArgumentException("MANIFEST_LIMIT_NOT_BACKED_UP")

    private fun legacyBytes(version: Int, limit: Int, scan: ((String, JSONObject) -> Unit) -> Unit,
                            checkpoint: () -> Unit = {}): ByteArray {
        val out = ByteArrayOutputStream()
        out.write("""{"format":1,"version_code":$version,"entries":{""".toByteArray(Charsets.UTF_8))
        var count = 0
        scan { path, entry ->
            if (count % MAX_SHARD_ENTRIES == 0) checkpoint()
            require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val row = encodedEntry(path, entry)
            val separator = if (count == 0) 0 else 1
            if (row.size > limit - out.size() - separator - 2) throw LegacyLimit()
            if (count > 0) out.write(','.code)
            out.write(row)
            count++
        }
        out.write("}}".toByteArray(Charsets.UTF_8))
        return out.toByteArray()
    }

    fun publishShardedManifest(entries: JSONObject, version: Int): String =
        writeSharded(JsonCheckpointEntries(entries), version) {}.hash

    private fun encodedEntry(path: String, entry: JSONObject): ByteArray =
        (JSONObject.quote(path) + ":" + entry.toString()).toByteArray(Charsets.UTF_8)

    private fun writeSharded(entries: CheckpointEntries, version: Int, checkpoint: () -> Unit): PublishedCheckpoint {
        val shards = JSONArray()
        val routes = JSONArray()
        var count = 0
        val start = """{"entries":{""".toByteArray(Charsets.UTF_8)
        val end = "}}".toByteArray(Charsets.UTF_8)
        val workers = 3
        val pool = java.util.concurrent.Executors.newFixedThreadPool(workers)
        val jobs = java.util.ArrayDeque<Pair<String, java.util.concurrent.Future<*>>>()
        fun drainOne() {
            val (hash, job) = jobs.removeFirst()
            try { job.get() } catch (e: java.util.concurrent.ExecutionException) {
                throw (e.cause as? Exception ?: e)
            }
            verifiedIndexShards.add(hash)
        }
        try {
        for (group in 0 until SHARD_GROUPS) {
            val part = ByteArrayOutputStream()
            part.write(start)
            var rows = 0
            fun flush() {
                if (rows == 0) return
                require(shards.length() < MAX_SHARDS) { "MANIFEST_SHARD_LIMIT" }
                checkpoint()
                part.write(end)
                val bytes = part.toByteArray()
                val shardHash = hash(bytes)
                val known = shardHash in verifiedIndexShards
                jobs.add(shardHash to pool.submit {
                    if (!known || !remote.hasVerifiedObject(shardHash, bytes.size)) require(upload(bytes) == shardHash)
                })
                if (jobs.size >= workers) drainOne()
                shards.put(shardHash)
                val route = if (group < LIVE_GROUPS) UNROUTED else group - LIVE_GROUPS
                routes.put(JSONArray().put(route).put(rows))
                part.reset()
                part.write(start)
                rows = 0
            }
            entries.bucket(group) { path, entry ->
                require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
                val row = encodedEntry(path, entry)
                require(row.size <= MAX_MANIFEST - start.size - end.size) { "MANIFEST_SHARD_LIMIT" }
                if (rows == MAX_SHARD_ENTRIES || row.size > MAX_MANIFEST - part.size() - end.size - 1) flush()
                if (rows > 0) part.write(','.code)
                part.write(row)
                rows++
                count++
            }
            flush()
        }
        while (jobs.isNotEmpty()) { checkpoint(); drainOne() }
        } finally { pool.shutdownNow() }
        val root = JSONObject().put("format", SHARDED_FORMAT).put("version_code", version)
            .put("entry_count", count).put("shards", shards).put(ARCHIVE_ROUTES, routes)
        val bytes = root.toString().toByteArray(Charsets.UTF_8)
        require(bytes.size <= MAX_MANIFEST) { "MANIFEST_LIMIT_NOT_BACKED_UP" }
        checkpoint()
        return PublishedCheckpoint(upload(bytes), root)
    }

    /** Verify the exact current head, visiting one shard at a time. The disk table
     * rejects duplicate paths across shards before the caller can activate it. */
    internal fun readCheckpoint(h: String, version: Int, visit: (String, JSONObject) -> Unit): JSONObject {
        val root = manifestRoot(h, version, remote::get)
        if (root.getInt("format") == FORMAT) {
            val entries = root.getJSONObject("entries")
            entries.keys().forEach { path ->
                require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
                visit(path, entries.getJSONObject(path))
            }
            root.remove("entries")
        } else {
            visitShardedEntries(root, MAX_SHARDS * MAX_SHARD_ENTRIES, Long.MAX_VALUE, remote::get, visit = visit)
            reuseVerifiedManifest(root)
        }
        return root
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

    /** Validate all routes and shards before exposing any archive snapshots. */
    internal fun scanArchive(h: String, version: Int, prefix: String, visit: (String, JSONObject) -> Unit) {
        val root = manifestRoot(h, version, remote::getFresh)
        if (root.getInt("format") == FORMAT) {
            val entries = root.getJSONObject("entries")
            entries.keys().forEach { path ->
                require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
                visit(path, entries.getJSONObject(path))
            }
        } else {
            require(archiveBucket(prefix) != UNROUTED) { "INVALID_ARCHIVE_PREFIX" }
            val refs = root.getJSONArray("shards")
            require(refs.length() <= MAX_SHARDS) { "MANIFEST_SHARD_LIMIT" }
            val hashes = (0 until refs.length()).map(refs::getString)
            require(hashes.all(::validHash)) { "BAD_SHARD_HASH" }
            require(hashes.toSet().size == hashes.size) { "MANIFEST_DUPLICATE_SHARD" }
            // Bound downloads in flight. Parse and insert on this thread in manifest order.
            val workers = 3
            val pool = java.util.concurrent.Executors.newFixedThreadPool(workers)
            val jobs = java.util.ArrayDeque<java.util.concurrent.Future<ByteArray>>()
            var next = 0
            fun enqueue() {
                val hash = hashes[next++]
                jobs.addLast(pool.submit<ByteArray> { remote.get(hash) })
            }
            try {
                repeat(minOf(workers, hashes.size)) { enqueue() }
                visitShardedEntries(root, MAX_SHARDS * MAX_SHARD_ENTRIES, Long.MAX_VALUE, read = {
                    val bytes = try { jobs.removeFirst().get() } catch (e: java.util.concurrent.ExecutionException) {
                        throw (e.cause ?: e)
                    }
                    if (next < hashes.size) enqueue()
                    bytes
                }, visit = visit)
            } finally { pool.shutdownNow() }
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
                                    read: (String) -> ByteArray,
                                    visit: (String, JSONObject) -> Unit) {
        val refs = root.getJSONArray("shards")
        require(refs.length() <= MAX_SHARDS) { "MANIFEST_SHARD_LIMIT" }
        val expectedCount = root.getInt("entry_count")
        require(expectedCount in 0..minOf(maxEntries, refs.length() * MAX_SHARD_ENTRIES)) { "MANIFEST_ENTRY_LIMIT" }
        val routes = if (root.has(ARCHIVE_ROUTES)) root.getJSONArray(ARCHIVE_ROUTES) else null
        require(routes == null || routes.length() == refs.length()) { "MANIFEST_ARCHIVE_ROUTES_INVALID" }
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
        require(count == expectedCount && (routes == null || declaredCount == expectedCount)) {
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
    fun stage(manifest: JSONObject, directory: File) =
        stage(JsonCheckpointEntries(manifest.getJSONObject("entries")), directory)

    internal fun stage(entries: CheckpointEntries, directory: File, heartbeat: () -> Unit = {},
                       usableSpace: () -> Long = { directory.usableSpace }) {
        require(directory.isDirectory || directory.mkdirs()) { "STAGE_CREATE_FAILED" }
        var requiredBytes = 0L
        entries.metadata { _, _, size ->
            require(size >= 0) { "BAD_FILE_SIZE" }
            requiredBytes = Math.addExact(requiredBytes, size)
        }
        var stagedBytes = 0L
        entries.metadata { path, _, size ->
            require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val file = File(directory, path)
            require(file.canonicalPath.startsWith(directory.canonicalPath + File.separator)) { "UNSAFE_RESTORE_PATH" }
            if (file.isFile) stagedBytes = Math.addExact(stagedBytes, minOf(size, file.length()))
        }
        require(Math.addExact(requiredBytes, (requiredBytes - stagedBytes).coerceAtLeast(0L)) <= usableSpace() - 32L * 1024 * 1024) { "RESTORE_NEEDS_MORE_CACHE_SPACE" }
        val root = directory.canonicalPath + File.separator
        entries.visit { path, entry ->
            heartbeat()
            require(validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val target = File(directory, path)
            require(target.canonicalPath.startsWith(root))
            target.parentFile!!.mkdirs()
            val digest = MessageDigest.getInstance("SHA-256")
            val reusable = target.isFile && target.length() == entry.getLong("size") && run {
                target.inputStream().use { input ->
                    val buffer = ByteArray(32768)
                    while (true) { val n = input.read(buffer); if (n < 0) break; digest.update(buffer, 0, n) }
                }
                digest.digest().joinToString("") { "%02x".format(it) } == entry.getString("sha256")
            }
            if (!reusable) restore(entry, target.outputStream())
        }
    }
}
