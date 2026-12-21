package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.InputStream
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.LinkOption
import java.nio.file.attribute.BasicFileAttributes
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicBoolean
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

/** Device-owner forensic export, not an account upload or cloud acknowledgement.
 * Called only from native UI after device credential confirmation. */
internal object EvaluationRecoveryExport {
    const val QUEUE = "evaluation_evidence_pending_v1"
    const val QUARANTINE = QUEUE + "_quarantine_v1"
    private const val MAX_FILES = 8192
    private const val MAX_BYTES = 512L * 1024 * 1024
    // The Android manifest uses ONE process. Activity recreation does not
    // end an export worker's lifetime. Register leases before a temp ZIP
    // becomes visible, and hold them through the external document copy.
    private val archiveLock = Any()
    private val activeArchives = mutableSetOf<java.nio.file.Path>()
    private val launchSweepStarted = AtomicBoolean(false)
    private val tempName = Regex("evaluation-recovery-[0-9]+[.]zip")
    private const val MAX_SWEEP_ENTRIES = 128
    data class Entry(val path: String, val size: Long, val hash: String, val directory: Boolean = false)
    data class Snapshot(val archive: File, val entries: List<Entry>, val manifestHash: String,
                        val archiveHash: String, val archiveBytes: Long)

    private fun archiveKey(f: File) = f.canonicalFile.toPath()

    /** Only disposable files in this dedicated cache directory. No age
     * inference, recursive deletion, links, queue or quarantine access.
     * Retain all live leases, including a worker copying outside the evidence lock. */
    fun sweepOrphans(cache: File, yieldCheck: () -> Unit = {}): Int = synchronized(archiveLock) {
        yieldCheck()
        if (!Files.isDirectory(cache.toPath(), LinkOption.NOFOLLOW_LINKS)) return@synchronized 0
        var removed = 0
        Files.newDirectoryStream(cache.toPath()).use { stream ->
            for ((i, p) in stream.withIndex()) {
                if (i >= MAX_SWEEP_ENTRIES) break
                yieldCheck()
                if (!tempName.matches(p.fileName.toString()) ||
                    !Files.isRegularFile(p, LinkOption.NOFOLLOW_LINKS) ||
                    archiveKey(p.toFile()) in activeArchives) continue
                if (runCatching { Files.deleteIfExists(p) }.getOrDefault(false)) removed++
            }
        }
        removed
    }

    fun sweepOnLaunch(cache: File) {
        if (!launchSweepStarted.compareAndSet(false, true)) return
        Thread({
            runCatching {
                sweepOrphans(cache) { check(!MaintenancePriority.shouldYield()) }
            }
        }, "evaluation-recovery-cache-sweep").start()
    }

    private fun reserveArchive(cache: File): File = synchronized(archiveLock) {
        require(cache.isDirectory || cache.mkdirs())
        require(Files.isDirectory(cache.toPath(), LinkOption.NOFOLLOW_LINKS))
        File.createTempFile("evaluation-recovery-", ".zip", cache).also {
            check(activeArchives.add(archiveKey(it)))
        }
    }

    private fun releaseArchive(archive: File) {
        synchronized(archiveLock) {
            if (activeArchives.remove(archiveKey(archive))) runCatching { archive.delete() }
        }
    }

    // The immutable Snapshot metadata remains useful for SAF readback/cleanup,
    // even after its transient private ZIP has been released.
    fun releaseArchive(snapshot: Snapshot) { releaseArchive(snapshot.archive) }

    private fun file(root: File, path: String): File {
        require(path.split('/').none { it.isEmpty() || it == "." || it == ".." })
        require(path.substringBefore('/') in setOf(QUEUE,QUARANTINE))
        val f = File(root,path)
        require(CloudDataPolicy.ownedFile(root,f))
        var p: File? = f
        while(p != null && p != root) {
            require(!Files.isSymbolicLink(p.toPath()))
            p = p.parentFile
        }
        require(p == root)
        return f
    }

    private fun attrs(f: File): BasicFileAttributes {
        val a = Files.readAttributes(f.toPath(),BasicFileAttributes::class.java,LinkOption.NOFOLLOW_LINKS)
        require(a.isRegularFile)
        return a
    }

    private fun digest(input: InputStream, max: Long, yieldCheck: () -> Unit = {}): Pair<String,Long> {
        val d=MessageDigest.getInstance("SHA-256")
        val bytes=ByteArray(64*1024)
        var size=0L
        while(true) {
            yieldCheck()
            val n=input.read(bytes)
            if(n<0) break
            require(n>0 && size+n<=max) { "EXPORT_BYTE_LIMIT" }
            d.update(bytes,0,n);size+=n
        }
        return d.digest().joinToString("") { "%02x".format(it) } to size
    }

    private fun inventory(root: File, yieldCheck: () -> Unit): List<Entry> {
        val out=mutableListOf<Entry>()
        var total=0L
        var visited=0
        for(name in listOf(QUEUE,QUARANTINE)) {
            val base=File(root,name)
            if(!base.exists() && !Files.isSymbolicLink(base.toPath())) continue
            val stack=java.util.ArrayDeque<File>();stack.add(base)
            while(stack.isNotEmpty()) {
                yieldCheck()
                val next=stack.removeLast()
                require(++visited<=MAX_FILES*2) { "EXPORT_ENTRY_LIMIT" }
                val path=next.relativeTo(root).invariantSeparatorsPath
                file(root,path)
                val a=Files.readAttributes(next.toPath(),BasicFileAttributes::class.java,LinkOption.NOFOLLOW_LINKS)
                if(a.isDirectory) {
                    if(path!=name) {
                        require(out.size<MAX_FILES)
                        out.add(Entry(path,0,CloudVault.hash(ByteArray(0)),true))
                    }
                    Files.newDirectoryStream(next.toPath()).use { entries ->
                        for(e in entries) {
                            require(stack.size+visited<MAX_FILES*2) { "EXPORT_ENTRY_LIMIT" }
                            stack.add(e.toFile())
                        }
                    }
                } else {
                    require(a.isRegularFile && out.size<MAX_FILES && a.size()<=MAX_BYTES-total)
                    val (hash,size)=next.inputStream().use { digest(it,MAX_BYTES-total,yieldCheck) }
                    val after=attrs(next)
                    require(size==a.size() && a.size()==after.size() && a.lastModifiedTime()==after.lastModifiedTime()) { "EXPORT_SOURCE_CHANGED" }
                    out.add(Entry(path,size,hash));total+=size
                }
            }
        }
        return out.sortedBy { it.path }
    }

    fun create(root: File, cache: File, yieldCheck: () -> Unit = {}): Snapshot = synchronized(EvaluationRunEvidence) {
        val entries=inventory(root,yieldCheck)
        val manifest=JSONObject().put("schema","mr.evaluation_evidence.native_recovery.v1")
            .put("authority","DEVICE_FORENSICS_NOT_ACCOUNT_OWNERSHIP")
            .put("files",JSONArray(entries.map { JSONObject().put("path",it.path).put("size",it.size).put("sha256",it.hash).put("directory",it.directory) }))
        val text=EvaluationRunLedger.canonicalJson(manifest).toByteArray(Charsets.UTF_8)
        sweepOrphans(cache, yieldCheck)
        val archive=reserveArchive(cache)
        try {
            FileOutputStream(archive).use { raw ->
                val zip=ZipOutputStream(raw)
                try {
                    zip.putNextEntry(ZipEntry("manifest.json"));zip.write(text);zip.closeEntry()
                    for(e in entries) {
                        val f=file(root,e.path)
                        zip.putNextEntry(ZipEntry(e.path + if(e.directory) "/" else ""))
                        if(e.directory) { zip.closeEntry();continue }
                        val md=MessageDigest.getInstance("SHA-256")
                        var n=0L
                        f.inputStream().use { input ->
                            val b=ByteArray(64*1024)
                            while(true) {
                                yieldCheck();val len=input.read(b);if(len<0) break
                                require(len>0 && n+len<=e.size) { "EXPORT_SOURCE_CHANGED" }
                                zip.write(b,0,len);md.update(b,0,len);n+=len
                            }
                        }
                        require(n==e.size && md.digest().joinToString("") { "%02x".format(it) }==e.hash) { "EXPORT_SOURCE_CHANGED" }
                        zip.closeEntry()
                    }
                    zip.finish();zip.flush();raw.fd.sync()
                } finally { zip.close() }
            }
            require(entries==inventory(root,yieldCheck)) { "EXPORT_SOURCE_CHANGED" }
            val (hash,size)=archive.inputStream().use { digest(it,MAX_BYTES+4*1024*1024,yieldCheck) }
            Snapshot(archive,entries,CloudVault.hash(text),hash,size)
        } catch(t: Throwable) { releaseArchive(archive);throw t }
    }

    fun verify(snapshot: Snapshot, readback: InputStream, yieldCheck: () -> Unit = {}): Boolean {
        val (hash,size)=digest(readback,snapshot.archiveBytes,yieldCheck)
        return hash==snapshot.archiveHash && size==snapshot.archiveBytes
    }

    /** UI must authenticate again and verify external document bytes immediately
     * before calling. All pending files are preserved, including foreign owners. */
    fun clearQuarantine(root: File, snapshot: Snapshot, verifiedArchiveHash: String,
                        yieldCheck: () -> Unit = {}): Int = synchronized(EvaluationRunEvidence) {
        require(verifiedArchiveHash==snapshot.archiveHash)
        val selected=snapshot.entries.filter { it.path.substringBefore('/')==QUARANTINE }
        require(selected==inventory(root,yieldCheck).filter { it.path.substringBefore('/')==QUARANTINE }) { "EXPORT_SOURCE_CHANGED" }
        var removed=0
        val log=File(root,"evaluation_recovery_cleanup_v1.jsonl")
        require(!Files.isSymbolicLink(log.toPath()))
        FileOutputStream(log,true).use { out ->
            for(e in selected.sortedWith(compareBy<Entry> { it.directory }.thenByDescending { it.path.length })) {
                yieldCheck()
                val f=file(root,e.path)
                if(!e.directory) {
                    val (hash,size)=f.inputStream().use { digest(it,e.size,yieldCheck) }
                    require(hash==e.hash && size==e.size) { "EXPORT_SOURCE_CHANGED" }
                } else require(Files.isDirectory(f.toPath(),LinkOption.NOFOLLOW_LINKS))
                val receipt=JSONObject().put("action","DEVICE_OWNER_CONFIRMED_QUARANTINE_REMOVAL_INTENT")
                    .put("manifest_sha256",snapshot.manifestHash).put("archive_sha256",snapshot.archiveHash)
                    .put("path",e.path).put("original_sha256",e.hash).put("bytes",e.size).put("directory",e.directory)
                out.write((receipt.toString()+"\n").toByteArray(Charsets.UTF_8));out.fd.sync()
                require(f.delete()) { "QUARANTINE_REMOVE_FAILED" };removed++
                receipt.put("action","QUARANTINE_REMOVAL_COMPLETED")
                out.write((receipt.toString()+"\n").toByteArray(Charsets.UTF_8));out.fd.sync()
            }
        }
        removed
    }
}
