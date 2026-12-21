package com.marketradar.app

import java.io.BufferedReader
import java.io.EOFException
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.InputStreamReader
import java.io.RandomAccessFile
import java.nio.channels.FileChannel
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.nio.file.StandardOpenOption
import java.nio.file.attribute.BasicFileAttributes
import java.security.MessageDigest
import java.time.LocalDate
import java.util.Properties
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import java.util.concurrent.locks.ReentrantReadWriteLock
import java.util.zip.CRC32
import java.util.zip.GZIPOutputStream
import java.util.zip.Inflater

/**
 * R6 day_evaluation storage contract (Android-free so a plain low-heap JVM can run it).
 *
 * ONE generation rule:
 *  - A plain `<family>_<date>.json` is ALWAYS authoritative while it exists.
 *  - `<plain>.gz` is authoritative only when the plain is absent, and the only
 *    code that may make the plain absent is [Migrator] ACTIVATE, after a
 *    journaled, sliced, fully verified compression, under the per-date lock,
 *    with zero pins, the in-process write epoch unchanged, the source stat
 *    signature unchanged and the cloud-inventory guard held exclusively.
 *  - mtime never decides authority.
 *
 * Writers call [beginWrite] (via withWrite): under the same per-date lock it
 * abandons any in-flight migration for that date, deletes superseded gz beside
 * a plain, and restores a gz-only member to plain (exact verified decompress ->
 * complete temp -> fsync -> atomic move) before the caller's own `.exists()`
 * gates, Python loaders, counters and writers run. So every legacy consumer keeps
 * working on plain files and nothing can regrow a stale duplicate.
 *
 * Exact-file operations ([sha256Plain], [sha256Gzip], [openGzipExact]) never
 * resolve a sibling; only [authoritative] / [openAuthoritativeReader] do the
 * logical plain-first choice.
 */
object EvaluationStore {
    const val JOURNAL_SCHEMA = "marketradar.eval_gzip_journal.v2"
    const val TMP_SUFFIX = ".gz.r6.tmp"          // ends ".tmp": CloudDataPolicy excludes it
    const val RESTORE_SUFFIX = ".r6restore.tmp"   // ends ".tmp": CloudDataPolicy excludes it
    const val JOURNAL_SUFFIX = ".journal"
    const val CHUNK = 64 * 1024

    /** Families the migrator may compress (teacher_research is small and stays plain-only). */
    val MIGRATABLE = Regex("^(snapshots|chain_filtered_v3|outcomes)_(\\d{4}-\\d{2}-\\d{2})\\.json$")
    /** All four day_evaluation families (consumer map / diagnostics). */
    val FAMILY_PLAIN = Regex("^(snapshots|chain_filtered_v3|outcomes|teacher_research)_(\\d{4}-\\d{2}-\\d{2})\\.json$")
    val MIGRATABLE_FAMILIES = listOf("snapshots", "chain_filtered_v3", "outcomes")
    private val TMP_NAME = Regex("^(snapshots|chain_filtered_v3|outcomes)_(\\d{4}-\\d{2}-\\d{2})\\.json(\\.gz\\.r6\\.tmp|\\.r6restore\\.tmp)$")
    private val DATE = Regex("^\\d{4}-\\d{2}-\\d{2}$")

    // ---------------------------------------------------------------- file ops (fault-injectable)
    interface FileOps {
        fun atomicMove(from: File, to: File)
        fun delete(f: File): Boolean
        fun usableSpace(dir: File): Long
        /** Called before each compressed-slice write; may throw to simulate ENOSPC. */
        fun beforeWrite(target: File, bytes: Long) {}
    }

    object RealFileOps : FileOps {
        override fun atomicMove(from: File, to: File) {
            // ATOMIC_MOVE only: there is deliberately NO copy fallback.
            Files.move(from.toPath(), to.toPath(), StandardCopyOption.ATOMIC_MOVE)
        }
        override fun delete(f: File): Boolean = f.delete()
        override fun usableSpace(dir: File): Long = dir.usableSpace
    }

    @Volatile var ops: FileOps = RealFileOps

    // ---------------------------------------------------------------- coordination
    private class DateState {
        // Fair: a writer queued in beginWrite() is never starved by migrator slices (which use tryLock(0, ms)).
        val lock = ReentrantLock(true)
        fun tryNow(): Boolean = lock.tryLock(0, TimeUnit.MILLISECONDS)
        var pins = 0
        var epoch = 0L
    }
    private val states = ConcurrentHashMap<String, DateState>()
    private fun state(date: String) = states.computeIfAbsent(date) { DateState() }

    /** CloudRecovery holds the read side for a whole pass; migrator activation needs the write side (tryLock only). */
    val inventoryGuard = ReentrantReadWriteLock()

    fun pins(date: String): Int = state(date).let { s -> s.lock.lock(); try { s.pins } finally { s.lock.unlock() } }
    fun epoch(date: String): Long = state(date).let { s -> s.lock.lock(); try { s.epoch } finally { s.lock.unlock() } }

    internal fun resetForTest() {
        states.clear()
        ops = RealFileOps
        Migrator.resetForTest()
    }

    fun dateOf(name: String): String? = FAMILY_PLAIN.matchEntire(name)?.groupValues?.get(2)

    fun isDate(date: String): Boolean = DATE.matches(date)

    fun requireDate(date: String) { require(DATE.matches(date)) { "bad evaluation date" } }

    /**
     * Writer entry: pin + bump epoch after making the plain generation the only
     * representation for every migratable family of [date].
     */
    fun beginWrite(dir: File, journalDir: File, date: String, log: (String) -> Unit = {}) {
        requireDate(date)
        val s = state(date)
        s.lock.lock()
        try {
            abandonJournalsForDate(dir, journalDir, date, log)
            for (fam in MIGRATABLE_FAMILIES) {
                val plain = File(dir, "${fam}_$date.json")
                val gz = File(dir, plain.name + ".gz")
                if (plain.exists() && gz.exists()) {
                    if (!ops.delete(gz) && gz.exists()) throw IOException("EVAL_STORAGE_SUPERSEDE_FAILED: ${gz.name}")
                    log("EVAL_STORAGE_SUPERSEDED: file=${gz.name} reason=plain_authoritative")
                } else if (!plain.exists() && gz.exists()) {
                    restoreToPlain(gz, plain, log)
                }
            }
            s.pins += 1
            s.epoch += 1
        } finally {
            s.lock.unlock()
        }
    }

    fun endWrite(date: String) {
        val s = state(date)
        s.lock.lock()
        try {
            if (s.pins > 0) s.pins -= 1
            s.epoch += 1
        } finally { s.lock.unlock() }
    }

    inline fun <T> withWrite(dir: File, journalDir: File, date: String, noinline log: (String) -> Unit = {}, block: () -> T): T {
        beginWrite(dir, journalDir, date, log)
        try { return block() } finally { endWrite(date) }
    }

    fun beginRead(date: String) {
        requireDate(date)
        val s = state(date); s.lock.lock(); try { s.pins += 1 } finally { s.lock.unlock() }
    }

    /** Cold-cache activation: no reader/writer may acquire a pin between the final check and eviction. */
    internal fun <T> withIdleDate(date: String, block: () -> T): T? {
        requireDate(date)
        val s = state(date)
        if (!s.tryNow()) return null
        try { return if (s.pins == 0) block() else null } finally { s.lock.unlock() }
    }

    fun endRead(date: String) {
        val s = state(date); s.lock.lock(); try { if (s.pins > 0) s.pins -= 1 } finally { s.lock.unlock() }
    }

    inline fun <T> withRead(date: String, block: () -> T): T {
        beginRead(date)
        try { return block() } finally { endRead(date) }
    }

    /** Logical choice for a plain path: plain if present, else gz if present, else null. Never mtime. */
    fun authoritative(plain: File): File? {
        if (plain.isFile) return plain
        val gz = File(plain.parentFile, plain.name + ".gz")
        return if (gz.isFile) gz else null
    }

    /** Opens the authoritative representation of [plain] as UTF-8 text, or null if neither exists. */
    fun openAuthoritativeReader(plain: File): BufferedReader? {
        val f = authoritative(plain) ?: return null
        val raw: InputStream = if (f.name.endsWith(".gz")) openGzipExact(f) else FileInputStream(f)
        return BufferedReader(InputStreamReader(raw, Charsets.UTF_8), CHUNK)
    }

    /** Uncompressed length of the authoritative representation (stat for plain, streamed for gz). */
    fun authoritativeLength(plain: File): Long {
        val f = authoritative(plain) ?: return 0L
        if (!f.name.endsWith(".gz")) return f.length()
        var n = 0L
        openGzipExact(f).use { input -> val buf = ByteArray(CHUNK); while (true) { val r = input.read(buf); if (r < 0) break; n += r } }
        return n
    }

    // ---------------------------------------------------------------- exact-file integrity ops
    fun openGzipExact(gz: File): InputStream = GzipMemberInputStream(FileInputStream(gz))

    fun sha256Plain(f: File): String = FileInputStream(f).use { sha256Of(it).first }
    fun sha256Gzip(gz: File): String = openGzipExact(gz).use { sha256Of(it).first }
    fun lengthGzip(gz: File): Long = openGzipExact(gz).use { sha256Of(it).second }

    private fun sha256Of(input: InputStream): Pair<String, Long> {
        val md = MessageDigest.getInstance("SHA-256")
        val buf = ByteArray(CHUNK)
        var n = 0L
        while (true) { val r = input.read(buf); if (r < 0) break; md.update(buf, 0, r); n += r }
        return hex(md.digest()) to n
    }

    internal fun hex(b: ByteArray): String = b.joinToString("") { "%02x".format(it) }

    fun statSignature(f: File): String? {
        if (!f.isFile) return null
        return try {
            val a = Files.readAttributes(f.toPath(), BasicFileAttributes::class.java)
            "${a.size()}|${a.lastModifiedTime().toMillis()}|${a.fileKey() ?: "-"}"
        } catch (_: IOException) { null }
    }

    internal fun fsyncDir(dir: File) {
        try { FileChannel.open(dir.toPath(), StandardOpenOption.READ).use { it.force(true) } } catch (_: Exception) { }
    }

    /** gz-only -> plain: exact decompress to a complete temp, fsync, verify, atomic move, then drop gz. */
    internal fun restoreToPlain(gz: File, plain: File, log: (String) -> Unit) {
        val tmp = File(plain.parentFile, plain.name + RESTORE_SUFFIX)
        ops.delete(tmp)
        val md = MessageDigest.getInstance("SHA-256")
        var n = 0L
        try {
            openGzipExact(gz).use { input ->
                FileOutputStream(tmp).use { out ->
                    val buf = ByteArray(CHUNK)
                    while (true) {
                        val r = input.read(buf); if (r < 0) break
                        md.update(buf, 0, r); out.write(buf, 0, r); n += r
                    }
                    out.flush(); out.fd.sync()
                }
            }
            val want = hex(md.digest())
            if (tmp.length() != n || sha256Plain(tmp) != want) throw IOException("restore verify mismatch")
            if (plain.exists()) throw IOException("plain appeared during restore")
            ops.atomicMove(tmp, plain)
            fsyncDir(plain.parentFile)
        } catch (t: Throwable) {
            ops.delete(tmp)
            log("EVAL_STORAGE_RESTORE_FAILED: file=${gz.name} error=${t.javaClass.simpleName}")
            throw IOException("EVAL_STORAGE_RESTORE_FAILED: ${gz.name}", t)
        }
        if (!ops.delete(gz) && gz.exists()) {
            // Plain is now authoritative; the stale gz is superseded and retried later.
            log("EVAL_STORAGE_RESTORE_GZ_DELETE_DEFERRED: file=${gz.name}")
        }
        log("EVAL_STORAGE_RESTORED: file=${plain.name} bytes=$n")
    }

    private fun abandonJournalsForDate(dir: File, journalDir: File, date: String, log: (String) -> Unit) {
        for (fam in MIGRATABLE_FAMILIES) {
            val base = "${fam}_$date.json"
            val j = File(journalDir, base + JOURNAL_SUFFIX)
            if (!j.exists()) { ops.delete(File(dir, base + TMP_SUFFIX)); continue }
            val plain = File(dir, base)
            val gz = File(dir, "$base.gz")
            val p = Journal.load(j, base)
            if (p != null && p.state == Journal.ACTIVATED && !plain.exists() && gz.exists()) {
                // Plain already removed: gz is the authoritative generation; the restore below handles it.
            } else if (p != null && p.state == Journal.ACTIVATED && plain.exists() && gz.exists()) {
                ops.delete(gz) // plain authoritative; activated copy superseded
            }
            ops.delete(File(dir, base + TMP_SUFFIX))
            ops.delete(j)
            log("EVAL_STORAGE_MIGRATION_ABANDONED: file=$base reason=writer")
        }
    }

    // ---------------------------------------------------------------- journal
    internal class Journal(val basename: String) {
        companion object {
            const val COMPRESSING = "COMPRESSING"
            const val VERIFYING = "VERIFYING"
            const val VERIFIED = "VERIFIED"
            const val ACTIVATED = "ACTIVATED"
            private val STATES = setOf(COMPRESSING, VERIFYING, VERIFIED, ACTIVATED)

            /** Strict: schema, basename regex, file name == basename + suffix, numeric fields, consistent slices. */
            fun load(f: File, expectedBase: String): Journal? {
                if (!MIGRATABLE.matches(expectedBase) || f.name != expectedBase + JOURNAL_SUFFIX) return null
                return try {
                    val p = Properties()
                    FileInputStream(f).use { p.load(it) }
                    if (p.getProperty("schema") != JOURNAL_SCHEMA) return null
                    if (p.getProperty("basename") != expectedBase) return null
                    val st = p.getProperty("state") ?: return null
                    if (st !in STATES) return null
                    val j = Journal(expectedBase)
                    j.state = st
                    j.srcSignature = p.getProperty("src_signature") ?: return null
                    j.srcSize = p.getProperty("src_size")?.toLong() ?: return null
                    j.sliceBytes = p.getProperty("slice_bytes")?.toInt() ?: return null
                    j.nextVerify = p.getProperty("next_verify")?.toInt() ?: return null
                    val count = p.getProperty("slice_count")?.toInt() ?: return null
                    if (j.srcSize <= 0 || j.sliceBytes <= 0 || count < 0 || count > 1_000_000) return null
                    for (i in 0 until count) {
                        val parts = (p.getProperty("slice_$i") ?: return null).split(",")
                        if (parts.size != 3 || !Regex("^[0-9a-f]{64}$").matches(parts[2])) return null
                        val sl = parts[0].toLong(); val cl = parts[1].toLong()
                        if (sl <= 0 || cl <= 0) return null
                        j.slices += Slice(sl, cl, parts[2])
                    }
                    if (j.srcDone() > j.srcSize) return null
                    if (j.nextVerify < 0 || j.nextVerify > j.slices.size) return null
                    if (st != COMPRESSING && j.srcDone() != j.srcSize) return null
                    j.totalSha = p.getProperty("total_sha256") ?: ""
                    j.verifyStalls = p.getProperty("verify_stalls")?.toIntOrNull() ?: 0
                    j
                } catch (_: Exception) { null }
            }
        }
        data class Slice(val srcLen: Long, val compLen: Long, val sha: String)
        var state = COMPRESSING
        var srcSignature = ""
        var srcSize = 0L
        var sliceBytes = 0
        var nextVerify = 0
        var totalSha = ""
        var verifyStalls = 0
        val slices = mutableListOf<Slice>()
        fun srcDone() = slices.sumOf { it.srcLen }
        fun compDone() = slices.sumOf { it.compLen }

        fun save(f: File) {
            val p = Properties()
            p.setProperty("schema", JOURNAL_SCHEMA)
            p.setProperty("basename", basename)
            p.setProperty("state", state)
            p.setProperty("src_signature", srcSignature)
            p.setProperty("src_size", srcSize.toString())
            p.setProperty("uncompressed_length", srcSize.toString())
            p.setProperty("slice_bytes", sliceBytes.toString())
            p.setProperty("next_verify", nextVerify.toString())
            p.setProperty("slice_count", slices.size.toString())
            slices.forEachIndexed { i, s -> p.setProperty("slice_$i", "${s.srcLen},${s.compLen},${s.sha}") }
            p.setProperty("total_sha256", totalSha)
            p.setProperty("verify_stalls", verifyStalls.toString())
            val tmp = File(f.parentFile, f.name + ".tmp")
            FileOutputStream(tmp).use { out -> p.store(out, null); out.flush(); out.fd.sync() }
            Files.move(tmp.toPath(), f.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
            fsyncDir(f.parentFile)
        }

        /** Hash over the ordered slice hashes + total length: the generation's uncompressed identity. */
        fun computeTotal(): String {
            val md = MessageDigest.getInstance("SHA-256")
            md.update("len=$srcSize\n".toByteArray())
            slices.forEach { md.update("${it.srcLen}:${it.sha}\n".toByteArray()) }
            return hex(md.digest())
        }
    }

    // ---------------------------------------------------------------- migrator
    /**
     * Cooperative stop point, checked every <= 64 KiB in every streaming phase, before each slice
     * and before activation/removal. [pause] returns a reason (e.g. "WINDOW" when the IST night
     * window has closed, "STOPPED" when the OS stopped the worker) and wins over the budget:
     * a pause keeps the last durable member and never shrinks slices or counts as a stall.
     */
    class Deadline(private val clock: () -> Long, private val endAt: Long, private val pause: () -> String? = { null }) {
        @Volatile var pausedBy: String? = null
            private set
        fun pauseNow(): String? = pausedBy ?: pause()?.also { pausedBy = it }
        fun expired(): Boolean = pauseNow() != null || clock() >= endAt
    }
    class DeadlineHit : RuntimeException("deadline")

    /** Test-only crash points; production leaves this null. */
    internal interface Hooks {
        fun at(point: String, basename: String) {}
    }

    data class Report(
        val outcome: String,
        val basename: String = "",
        val phase: String = "",
        val bytesCompressedIn: Long = 0,
        val bytesCompressedOut: Long = 0,
        val bytesVerified: Long = 0,
        val slicesDone: Int = 0,
        val sliceTotalEstimate: Int = 0,
        val migrated: Int = 0,
        val abandoned: Int = 0,
        val errors: Int = 0,
        val deadlineHits: Int = 0,
        val pauses: Int = 0,
        val pausedBy: String = "",
        val bytesSaved: Long = 0,
        val pendingEligible: Int = 0,
        val elapsedMs: Long = 0,
        val reason: String = ""
    )

    data class Config(
        val sliceBytes: Int = 4 * 1024 * 1024,
        val minSliceBytes: Int = 256 * 1024,
        val budgetMs: Long = 8_000L,
        val coolOffMs: Long = 48L * 3600_000L,
        val minAgeDays: Long = 7,
        val maxJournalsPerRun: Int = 4,
        val lowDiskReserveBytes: Long = 64L * 1024 * 1024
    )

    object Migrator {
        private val startedEpoch = ConcurrentHashMap<String, Long>()
        @Volatile internal var hooks: Hooks? = null
        internal fun resetForTest() { startedEpoch.clear(); hooks = null }
        private fun hook(p: String, b: String) { hooks?.at(p, b) }

        /**
         * One bounded run: repair/continue at most one journal (or start one migration),
         * never past the cooperative deadline, which is checked every 64 KiB inside
         * every streaming phase. Returns what happened; never throws for IO faults.
         */
        fun runOnce(
            dir: File,
            journalDir: File,
            todayIst: String,
            isActive: (String) -> Boolean,
            clock: () -> Long = System::currentTimeMillis,
            wallClockMs: () -> Long = System::currentTimeMillis,
            cfg: Config = Config(),
            log: (String) -> Unit = {},
            pause: () -> String? = { null }
        ): Report {
            val start = clock()
            val dl = Deadline(clock, start + cfg.budgetMs, pause)
            val acc = Acc()
            // Single flight: at most one migrator transaction in this process at a time.
            if (!runLock.tryLock()) return acc.report("DEFER_BUSY", start, clock, reason = "migrator_running")
            try {
                if (dl.pauseNow() != null) return acc.report(acc.stopped(dl), start, clock)
                if (!dir.isDirectory) return acc.report("NO_DIR", start, clock)
                journalDir.mkdirs()
                // 1) Journals first (bounded, strict validation, idempotent).
                val journals = (journalDir.listFiles() ?: emptyArray())
                    .filter { it.isFile && it.name.endsWith(JOURNAL_SUFFIX) }
                    .sortedBy { it.name }
                var handled = 0
                for (jf in journals) {
                    if (handled >= cfg.maxJournalsPerRun) break
                    if (dl.expired()) return acc.report(acc.stopped(dl), start, clock)
                    handled++
                    val base = jf.name.removeSuffix(JOURNAL_SUFFIX)
                    val j = if (MIGRATABLE.matches(base)) Journal.load(jf, base) else null
                    if (j == null) {
                        ops.delete(jf)
                        acc.abandoned++
                        log("EVAL_STORAGE_JOURNAL_DISCARDED: reason=malformed")
                        continue
                    }
                    val r = drive(dir, jf, j, todayIst, isActive, dl, cfg, acc, log)
                    if (r != null) return acc.report(r, start, clock, j.basename)
                }
                // 2) Orphans: temps never authoritative; gz beside plain is superseded.
                if (dl.pauseNow() != null) return acc.report(acc.stopped(dl), start, clock)
                cleanupOrphans(dir, journalDir, isActive, log, acc)
                // 3) Start the oldest eligible plain.
                val eligible = candidates(dir, journalDir, todayIst, isActive, wallClockMs(), cfg)
                acc.pending = eligible.size
                val next = eligible.firstOrNull() ?: return acc.report("IDLE", start, clock)
                if (dl.expired()) return acc.report(acc.stopped(dl), start, clock)
                val usable = ops.usableSpace(dir)
                if (usable < cfg.lowDiskReserveBytes + cfg.sliceBytes) return acc.report("DEFER_LOW_DISK", start, clock, next.name)
                val j = Journal(next.name)
                val jf = File(journalDir, next.name + JOURNAL_SUFFIX)
                val ds = state(dateOf(next.name)!!)
                if (!ds.tryNow()) return acc.report("DEFER_BUSY", start, clock, next.name)
                try {
                    // Generation baseline captured atomically w.r.t. writers (same lock as beginWrite).
                    if (ds.pins > 0 || isActive(dateOf(next.name)!!)) return acc.report("DEFER_BUSY", start, clock, next.name)
                    j.srcSignature = statSignature(next) ?: return acc.report("IDLE", start, clock)
                    j.srcSize = next.length()
                    j.sliceBytes = cfg.sliceBytes
                    ops.delete(File(dir, next.name + TMP_SUFFIX))
                    j.save(jf)
                    startedEpoch[next.name] = ds.epoch
                } finally { ds.lock.unlock() }
                hook("after_journal_create", next.name)
                val r = drive(dir, jf, j, todayIst, isActive, dl, cfg, acc, log)
                return acc.report(r ?: "PROGRESS", start, clock, j.basename)
            } catch (t: Throwable) {
                if (t is SimulatedCrash) throw t
                acc.errors++
                log("EVAL_STORAGE_MIGRATE_ERROR: error=${t.javaClass.simpleName}")
                return acc.report("ERROR", start, clock, reason = t.javaClass.simpleName)
            } finally {
                runLock.unlock()
            }
        }
        private val runLock = ReentrantLock()

        internal class Acc {
            var bytesIn = 0L; var bytesOut = 0L; var bytesVerified = 0L
            var slicesDone = 0; var sliceTotal = 0; var migrated = 0; var abandoned = 0
            var errors = 0; var deadlineHits = 0; var pending = 0; var phase = ""
            var pauses = 0; var pausedBy = ""; var bytesSaved = 0L
            /** Budget expiry vs cooperative pause: the outcome string for a stopped deadline. */
            fun stopped(dl: Deadline): String {
                val p = dl.pausedBy
                return if (p != null) { pauses++; pausedBy = p; "PAUSED_$p" } else { deadlineHits++; "BUDGET" }
            }
            fun report(outcome: String, start: Long, clock: () -> Long, base: String = "", reason: String = "") = Report(
                outcome, base, phase, bytesIn, bytesOut, bytesVerified, slicesDone, sliceTotal,
                migrated, abandoned, errors, deadlineHits, pauses, pausedBy, bytesSaved, pending, clock() - start, reason
            )
        }

        /** Metadata-only (list + stat; never reads file contents) view of the migration queue. */
        data class QueueStats(
            val eligibleFiles: Int, val eligibleBytes: Long,
            val inFlightFiles: Int, val inFlightRemainingBytes: Long,
            val waitingFiles: Int, val waitingBytes: Long,       // explicit exclusions: younger than 7 IST days or written < 48 h ago
            val busyFiles: Int, val busyBytes: Long,             // old enough but pinned by a writer/reader or under an active evaluation
            val compressedFiles: Int, val compressedBytes: Long,
            val nextEligibleAtMs: Long?                          // earliest time a waiting (recent) file becomes eligible
        ) {
            val queueEmpty get() = eligibleFiles == 0 && inFlightFiles == 0 && busyFiles == 0
            val remainingFiles get() = eligibleFiles + inFlightFiles
            val remainingBytes get() = eligibleBytes + inFlightRemainingBytes
        }

        fun queueStats(dir: File, journalDir: File, todayIst: String, isActive: (String) -> Boolean, nowWall: Long, cfg: Config = Config()): QueueStats {
            val files = dir.listFiles() ?: emptyArray()
            val eligible = candidates(dir, journalDir, todayIst, isActive, nowWall, cfg).toSet()
            var inF = 0; var inRem = 0L; var wF = 0; var wB = 0L; var bF = 0; var bB = 0L; var cF = 0; var cB = 0L; var next: Long? = null
            for (jf in journalDir.listFiles() ?: emptyArray()) {
                val base = jf.name.removeSuffix(JOURNAL_SUFFIX)
                if (!jf.name.endsWith(JOURNAL_SUFFIX) || !MIGRATABLE.matches(base)) continue
                val j = Journal.load(jf, base) ?: continue
                inF++; inRem += if (j.state == Journal.COMPRESSING) j.srcSize - j.srcDone() else 0L
            }
            for (f in files) {
                if (f.name.endsWith(".json.gz") && MIGRATABLE.matches(f.name.removeSuffix(".gz")) && !File(dir, f.name.removeSuffix(".gz")).exists()) { cF++; cB += f.length(); continue }
                val m = MIGRATABLE.matchEntire(f.name) ?: continue
                if (!f.isFile || f.length() <= 0 || f in eligible) continue
                if (File(journalDir, f.name + JOURNAL_SUFFIX).exists() || File(dir, f.name + ".gz").exists()) continue
                val date = LocalDate.parse(m.groupValues[2])
                val ageOk = date.plusDays(cfg.minAgeDays).atStartOfDay(NightWindow.ZONE).toInstant().toEpochMilli()
                val coolOk = f.lastModified() + cfg.coolOffMs
                if (maxOf(ageOk, coolOk) <= nowWall && m.groupValues[2] <= LocalDate.parse(todayIst).minusDays(cfg.minAgeDays).toString()) {
                    bF++; bB += f.length(); continue // pinned / active: retried later, never an immediate re-wake
                }
                wF++; wB += f.length()
                val at = maxOf(ageOk, coolOk, nowWall)
                next = if (next == null) at else minOf(next, at)
            }
            return QueueStats(eligible.size, eligible.sumOf { it.length() }, inF, inRem, wF, wB, bF, bB, cF, cB, next)
        }

        fun candidates(dir: File, journalDir: File, todayIst: String, isActive: (String) -> Boolean, nowWall: Long, cfg: Config): List<File> {
            val cutoff = LocalDate.parse(todayIst).minusDays(cfg.minAgeDays).toString()
            return (dir.listFiles() ?: emptyArray()).filter { f ->
                val m = MIGRATABLE.matchEntire(f.name) ?: return@filter false
                val date = m.groupValues[2]
                f.isFile && f.length() > 0 && date <= cutoff &&
                    nowWall - f.lastModified() >= cfg.coolOffMs &&
                    !File(dir, f.name + ".gz").exists() &&
                    !File(journalDir, f.name + JOURNAL_SUFFIX).exists() &&
                    pins(date) == 0 && !isActive(date)
            }.sortedWith(compareBy<File> { dateOf(it.name) }.thenBy { it.name })
        }

        private fun cleanupOrphans(dir: File, journalDir: File, isActive: (String) -> Boolean, log: (String) -> Unit, acc: Acc) {
            for (f in dir.listFiles() ?: emptyArray()) {
                val tm = TMP_NAME.matchEntire(f.name)
                if (tm != null) {
                    val date = tm.groupValues[2]
                    val base = "${tm.groupValues[1]}_$date.json"
                    if (File(journalDir, base + JOURNAL_SUFFIX).exists()) continue
                    val s = state(date)
                    if (!s.tryNow()) continue
                    try { if (ops.delete(f)) { acc.abandoned++; log("EVAL_STORAGE_ORPHAN_TMP_DELETED: file=${f.name}") } } finally { s.lock.unlock() }
                    continue
                }
                if (!f.name.endsWith(".json.gz")) continue
                val base = f.name.removeSuffix(".gz")
                val m = MIGRATABLE.matchEntire(base) ?: continue
                val date = m.groupValues[2]
                val plain = File(dir, base)
                if (!plain.isFile || File(journalDir, base + JOURNAL_SUFFIX).exists()) continue
                val s = state(date)
                if (!s.tryNow()) continue
                try {
                    if (s.pins == 0 && !isActive(date) && plain.isFile) {
                        if (ops.delete(f)) { acc.abandoned++; log("EVAL_STORAGE_SUPERSEDED: file=${f.name} reason=plain_authoritative") }
                    }
                } finally { s.lock.unlock() }
            }
        }

        private fun abandon(dir: File, jf: File, j: Journal, acc: Acc, log: (String) -> Unit, reason: String) {
            val plain = File(dir, j.basename)
            ops.delete(File(dir, j.basename + TMP_SUFFIX))
            if (j.state == Journal.ACTIVATED && plain.isFile) ops.delete(File(dir, j.basename + ".gz"))
            ops.delete(jf)
            startedEpoch.remove(j.basename)
            acc.abandoned++
            log("EVAL_STORAGE_MIGRATION_ABANDONED: file=${j.basename} reason=$reason")
        }

        /** Advances one journal as far as the deadline allows. Returns a terminal outcome or null to continue the run. */
        private fun drive(
            dir: File, jf: File, j: Journal, todayIst: String, isActive: (String) -> Boolean,
            dl: Deadline, cfg: Config, acc: Acc, log: (String) -> Unit
        ): String? {
            val date = dateOf(j.basename)!!
            val plain = File(dir, j.basename)
            val tmp = File(dir, j.basename + TMP_SUFFIX)
            val gz = File(dir, j.basename + ".gz")
            val s = state(date)
            if (startedEpoch[j.basename] == null) {
                // Restart (or other process lifetime): the in-memory epoch baseline is gone, so
                // every byte is re-verified before any activation/removal.
                startedEpoch[j.basename] = epoch(date)
                if (j.state != Journal.COMPRESSING) {
                    // Crash between the atomic rename and the ACTIVATED journal write: the renamed
                    // gz is re-verified byte-for-byte against the journal and the live source.
                    val renamed = j.state != Journal.ACTIVATED && !tmp.exists() && gz.isFile && plain.isFile
                    j.state = if (j.state == Journal.ACTIVATED || renamed) Journal.ACTIVATED else Journal.VERIFYING
                    j.nextVerify = 0
                }
            }
            acc.sliceTotal = ((j.srcSize + j.sliceBytes - 1) / j.sliceBytes).toInt()
            // Restart reconciliation for ACTIVATED.
            if (j.state == Journal.ACTIVATED) {
                if (!plain.isFile && gz.isFile) { ops.delete(jf); startedEpoch.remove(j.basename); acc.migrated++; acc.bytesSaved += maxOf(0L, j.srcSize - gz.length()); log("EVAL_STORAGE_MIGRATED: file=${j.basename} via=recovery"); return "DONE" }
                if (!gz.isFile) { abandon(dir, jf, j, acc, log, "activated_gz_missing"); return "ABANDONED" }
            }
            while (true) {
                if (dl.expired()) return acc.stopped(dl)
                if (!s.tryNow()) return "DEFER_BUSY"
                var outcome: String? = null
                try {
                    if (!jf.exists()) { startedEpoch.remove(j.basename); return "ABANDONED_BY_WRITER" }
                    if (s.pins > 0 || isActive(date)) return "DEFER_BUSY"
                    if (s.epoch != startedEpoch[j.basename]) { abandon(dir, jf, j, acc, log, "epoch_changed"); return "ABANDONED" }
                    if (!plain.isFile || statSignature(plain) != j.srcSignature) {
                        if (j.state == Journal.ACTIVATED && !plain.isFile && gz.isFile) { ops.delete(jf); acc.migrated++; acc.bytesSaved += maxOf(0L, j.srcSize - gz.length()); return "DONE" }
                        abandon(dir, jf, j, acc, log, "source_changed"); return "ABANDONED"
                    }
                    when (j.state) {
                        Journal.COMPRESSING -> { acc.phase = "COMPRESS"; outcome = compressSlice(dir, plain, tmp, jf, j, dl, cfg, acc, log) }
                        Journal.VERIFYING, Journal.ACTIVATED -> {
                            acc.phase = "VERIFY"
                            val cand = if (j.state == Journal.ACTIVATED) gz else tmp
                            outcome = verifySlice(dir, plain, cand, jf, j, dl, cfg, acc, log)
                        }
                        Journal.VERIFIED -> { acc.phase = "ACTIVATE"; outcome = activate(dir, plain, tmp, gz, jf, j, dl, acc, log) }
                    }
                } finally { s.lock.unlock() }
                if (outcome != null) return outcome
                hook("between_slices", j.basename)
            }
        }

        private fun compressSlice(dir: File, plain: File, tmp: File, jf: File, j: Journal, dl: Deadline, cfg: Config, acc: Acc, log: (String) -> Unit): String? {
            val committed = j.compDone()
            if (j.slices.isEmpty() && !tmp.exists()) FileOutputStream(tmp).use { it.fd.sync() }
            if (!tmp.isFile || tmp.length() < committed) { // truncated/corrupt temp: restart cleanly
                abandon(dir, jf, j, acc, log, "tmp_truncated"); return "ABANDONED"
            }
            if (tmp.length() > committed) RandomAccessFile(tmp, "rw").use { it.setLength(committed) } // drop partial member
            if (ops.usableSpace(dir) < cfg.lowDiskReserveBytes + j.sliceBytes) return "DEFER_LOW_DISK"
            val offset = j.srcDone()
            val want = minOf(j.sliceBytes.toLong(), j.srcSize - offset)
            val md = MessageDigest.getInstance("SHA-256")
            var read = 0L
            try {
                ops.beforeWrite(tmp, want)
                RandomAccessFile(plain, "r").use { src ->
                    src.seek(offset)
                    FileOutputStream(tmp, true).use { fos ->
                        val gzOut = GZIPOutputStream(fos, CHUNK)
                        try {
                            val buf = ByteArray(CHUNK)
                            while (read < want) {
                                if (dl.expired()) throw DeadlineHit()
                                val r = src.read(buf, 0, minOf(CHUNK.toLong(), want - read).toInt())
                                if (r < 0) throw EOFException("source shrank")
                                md.update(buf, 0, r); gzOut.write(buf, 0, r); read += r
                                hook("mid_slice", j.basename)
                            }
                            gzOut.finish(); gzOut.flush(); fos.flush(); fos.fd.sync()
                        } finally {
                            try { gzOut.close() } catch (_: IOException) { } // releases the native Deflater
                        }
                    }
                }
            } catch (t: Throwable) {
                if (t is SimulatedCrash) throw t
                RandomAccessFile(tmp, "rw").use { it.setLength(committed) }
                if (t is DeadlineHit) {
                    if (dl.pausedBy != null) return acc.stopped(dl) // durable progress kept; no shrink
                    acc.deadlineHits++
                    if (acc.slicesDone == 0 && j.sliceBytes > cfg.minSliceBytes) {
                        j.sliceBytes = maxOf(cfg.minSliceBytes, j.sliceBytes / 2); j.save(jf)
                    }
                    return "BUDGET"
                }
                acc.errors++
                log("EVAL_STORAGE_COMPRESS_IO: file=${j.basename} error=${t.javaClass.simpleName}")
                return if (t is IOException && t !is EOFException) "DEFER_IO" else { abandon(dir, jf, j, acc, log, "source_short"); "ABANDONED" }
            }
            val compLen = tmp.length() - committed
            j.slices += Journal.Slice(read, compLen, hex(md.digest()))
            acc.bytesIn += read; acc.bytesOut += compLen; acc.slicesDone++
            if (j.srcDone() == j.srcSize) { j.state = Journal.VERIFYING; j.nextVerify = 0 }
            j.save(jf)
            hook("after_slice_commit", j.basename)
            return null
        }

        private fun verifySlice(dir: File, plain: File, cand: File, jf: File, j: Journal, dl: Deadline, cfg: Config, acc: Acc, log: (String) -> Unit): String? {
            if (!cand.isFile || cand.length() != j.compDone()) { abandon(dir, jf, j, acc, log, "candidate_length"); return "ABANDONED" }
            if (j.nextVerify >= j.slices.size) {
                return finishVerify(dir, jf, j, dl, acc, log)
            }
            val i = j.nextVerify
            val sl = j.slices[i]
            val compOff = j.slices.take(i).sumOf { it.compLen }
            val srcOff = j.slices.take(i).sumOf { it.srcLen }
            try {
                val gotGz = RandomAccessFile(cand, "r").use { raf ->
                    raf.seek(compOff)
                    val bounded = BoundedRafInput(raf, sl.compLen)
                    hashStream(GzipMemberInputStream(bounded, singleMember = true), dl).also {
                        if (bounded.remaining() != 0L) throw IOException("member trailing bytes")
                    }
                }
                val gotSrc = RandomAccessFile(plain, "r").use { raf ->
                    raf.seek(srcOff); hashStream(BoundedRafInput(raf, sl.srcLen), dl)
                }
                if (gotGz.second != sl.srcLen || gotGz.first != sl.sha || gotSrc.second != sl.srcLen || gotSrc.first != sl.sha) {
                    abandon(dir, jf, j, acc, log, "verify_mismatch"); acc.errors++; return "ABANDONED"
                }
            } catch (t: Throwable) {
                if (t is SimulatedCrash) throw t
                if (t is DeadlineHit) {
                    if (dl.pausedBy != null) return acc.stopped(dl) // a pause is never a verify stall
                    acc.deadlineHits++
                    if (acc.bytesVerified == 0L && acc.slicesDone == 0) {
                        // Liveness: a verify unit that repeatedly cannot fit one budget window is
                        // re-cut. After 3 zero-progress attempts the temp is dropped and compression
                        // restarts with 1/4-size slices (never below minSliceBytes); the plain source
                        // is untouched throughout. ACTIVATED candidates are never re-cut here.
                        j.verifyStalls += 1
                        if (j.verifyStalls >= 3 && j.state != Journal.ACTIVATED && j.sliceBytes > cfg.minSliceBytes) {
                            ops.delete(cand)
                            j.slices.clear(); j.nextVerify = 0; j.verifyStalls = 0
                            j.sliceBytes = maxOf(cfg.minSliceBytes, j.sliceBytes / 4)
                            j.state = Journal.COMPRESSING
                            log("EVAL_STORAGE_RECUT: file=${j.basename} slice_bytes=${j.sliceBytes}")
                        }
                        j.save(jf)
                    }
                    return "BUDGET"
                }
                abandon(dir, jf, j, acc, log, "verify_${t.javaClass.simpleName}"); acc.errors++; return "ABANDONED"
            }
            acc.bytesVerified += sl.srcLen
            j.nextVerify = i + 1
            if (j.nextVerify >= j.slices.size) return finishVerify(dir, jf, j, dl, acc, log)
            j.save(jf)
            return null
        }

        private fun finishVerify(dir: File, jf: File, j: Journal, dl: Deadline, acc: Acc, log: (String) -> Unit): String? {
            j.totalSha = j.computeTotal()
            if (j.state == Journal.ACTIVATED) {
                j.save(jf)
                return removeSource(File(dir, j.basename), jf, j, dl, acc, log)
            }
            j.state = Journal.VERIFIED
            j.save(jf)
            hook("after_verified", j.basename)
            return null
        }

        /** Caller holds the date lock. Takes the cloud guard exclusively for activation + removal. */
        private fun activate(dir: File, plain: File, tmp: File, gz: File, jf: File, j: Journal, dl: Deadline, acc: Acc, log: (String) -> Unit): String? {
            hook("before_activate", j.basename)
            if (!inventoryGuard.writeLock().tryLock()) return "DEFER_CLOUD_PASS"
            try {
                // Representation change: re-check the window/stop signal under both locks (VERIFIED kept).
                if (dl.pauseNow() != null) return acc.stopped(dl)
                if (gz.exists()) { abandon(dir, jf, j, acc, log, "gz_preexisting"); return "ABANDONED" }
                try {
                    ops.atomicMove(tmp, gz)
                } catch (t: Throwable) {
                    if (t is SimulatedCrash) throw t
                    acc.errors++
                    log("EVAL_STORAGE_ACTIVATE_FAILED: file=${j.basename} error=${t.javaClass.simpleName}")
                    return "DEFER_RENAME_FAILED"
                }
                fsyncDir(dir)
                hook("after_rename", j.basename)
                j.state = Journal.ACTIVATED
                j.save(jf)
                hook("after_activated", j.basename)
                return removeSourceLocked(plain, jf, j, dl, acc, log)
            } finally { inventoryGuard.writeLock().unlock() }
        }

        private fun removeSource(plain: File, jf: File, j: Journal, dl: Deadline, acc: Acc, log: (String) -> Unit): String? {
            if (!inventoryGuard.writeLock().tryLock()) return "DEFER_CLOUD_PASS"
            try { return removeSourceLocked(plain, jf, j, dl, acc, log) } finally { inventoryGuard.writeLock().unlock() }
        }

        private fun removeSourceLocked(plain: File, jf: File, j: Journal, dl: Deadline, acc: Acc, log: (String) -> Unit): String? {
            // Window closed after the rename: keep ACTIVATED with both copies (plain authoritative) and
            // finish removal next night after re-verification. No representation change after close.
            if (dl.pauseNow() != null) return acc.stopped(dl)
            if (statSignature(plain) != j.srcSignature) { abandon(plain.parentFile, jf, j, acc, log, "source_changed_before_removal"); return "ABANDONED" }
            hook("before_remove", j.basename)
            if (!ops.delete(plain) || plain.exists()) {
                acc.errors++
                log("EVAL_STORAGE_SOURCE_REMOVE_FAILED: file=${j.basename}")
                return "DEFER_REMOVE_FAILED" // both present: plain stays authoritative; retried with re-verify
            }
            fsyncDir(plain.parentFile)
            hook("after_remove", j.basename)
            ops.delete(jf)
            startedEpoch.remove(j.basename)
            acc.migrated++
            acc.bytesSaved += maxOf(0L, j.srcSize - j.compDone())
            log("EVAL_STORAGE_MIGRATED: file=${j.basename} bytes=${j.srcSize} gz=${j.compDone()} slices=${j.slices.size}")
            return "DONE"
        }

        private fun hashStream(input: InputStream, dl: Deadline): Pair<String, Long> {
            val md = MessageDigest.getInstance("SHA-256")
            val buf = ByteArray(CHUNK)
            var n = 0L
            while (true) {
                if (dl.expired()) throw DeadlineHit()
                val r = input.read(buf); if (r < 0) break
                md.update(buf, 0, r); n += r
            }
            return hex(md.digest()) to n
        }
    }

    internal class SimulatedCrash(point: String) : RuntimeException("crash@$point")

    internal class BoundedRafInput(private val raf: RandomAccessFile, private var left: Long) : InputStream() {
        fun remaining() = left
        override fun read(): Int { if (left <= 0) return -1; val b = raf.read(); if (b >= 0) left--; return b }
        override fun read(b: ByteArray, off: Int, len: Int): Int {
            if (left <= 0) return -1
            val r = raf.read(b, off, minOf(len.toLong(), left).toInt())
            if (r > 0) left -= r
            return r
        }
    }
}

/**
 * Deterministic multi-member gzip reader (RFC 1952): verifies every member's CRC32
 * and ISIZE, and does not depend on InputStream.available() to find the next member.
 */
class GzipMemberInputStream(private val src: InputStream, private val singleMember: Boolean = false) : InputStream() {
    private val buf = ByteArray(EvaluationStore.CHUNK)
    private var pos = 0
    private var end = 0
    private val inflater = Inflater(true)
    private val crc = CRC32()
    private var count = 0L
    private var inMember = false
    private var eof = false

    private fun fill(): Boolean {
        if (pos < end) return true
        val r = src.read(buf, 0, buf.size)
        if (r <= 0) return false
        pos = 0; end = r
        return true
    }
    private fun u8(): Int { if (!fill()) throw EOFException("gzip truncated"); return buf[pos++].toInt() and 0xff }
    private fun u16(): Int = u8() or (u8() shl 8)
    private fun u32(): Long = (u16().toLong()) or (u16().toLong() shl 16)

    private fun header() {
        if (u8() != 0x1f || u8() != 0x8b) throw java.util.zip.ZipException("not gzip")
        if (u8() != 8) throw java.util.zip.ZipException("bad gzip method")
        val flg = u8()
        repeat(6) { u8() }
        if (flg and 4 != 0) { val n = u16(); repeat(n) { u8() } }
        if (flg and 8 != 0) { while (u8() != 0) {} }
        if (flg and 16 != 0) { while (u8() != 0) {} }
        if (flg and 2 != 0) { u16() }
        inflater.reset(); crc.reset(); count = 0; inMember = true
    }

    override fun read(): Int { val one = ByteArray(1); val r = read(one, 0, 1); return if (r < 0) -1 else one[0].toInt() and 0xff }

    override fun read(b: ByteArray, off: Int, len: Int): Int {
        if (len == 0) return 0
        while (true) {
            if (eof) return -1
            if (!inMember) {
                if (!fill()) { eof = true; return -1 }
                header()
            }
            if (inflater.needsInput()) {
                if (!fill()) throw EOFException("gzip truncated")
                inflater.setInput(buf, pos, end - pos)
                pos = end
            }
            val n = try { inflater.inflate(b, off, len) } catch (e: java.util.zip.DataFormatException) { throw java.util.zip.ZipException("gzip corrupt") }
            if (n > 0) { crc.update(b, off, n); count += n; return n }
            if (inflater.finished()) {
                pos = end - inflater.remaining
                val wantCrc = u32(); val wantSize = u32()
                if (wantCrc != crc.value || wantSize != (count and 0xffffffffL)) throw java.util.zip.ZipException("gzip crc/size mismatch")
                inMember = false
                if (singleMember) { eof = true; return -1 }
                continue
            }
            if (inflater.needsDictionary()) throw java.util.zip.ZipException("gzip dictionary")
        }
    }

    override fun close() { inflater.end(); src.close() }
}
