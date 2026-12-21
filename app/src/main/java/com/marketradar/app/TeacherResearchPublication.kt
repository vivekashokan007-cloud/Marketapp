package com.marketradar.app

import android.content.SharedPreferences
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.concurrent.atomic.AtomicLong

/**
 * b553 R4 (Codex follow-up on 4097ced). The ONE publication path for the teacher-research report and the ONE writer of
 * its status/error/cache keys.
 *
 * Before: NativeBridge published under an instance-private lock (EvaluationStore.withRead only counts a pin and holds
 * no lock while its body runs), and MarketMLService wrote, read back and cached the same report with no lock at all. A
 * bridge paused between its identity check and its rename could overwrite an evening report published in that gap.
 * A deferred bridge attempt also restored its prior status/error unconditionally, rolling back a newer READY.
 *
 * Now, in one process-wide critical section (the manifest declares no android:process, so every NativeBridge instance,
 * MarketMLService and MarketWatchService share this object and the single "market_radar" SharedPreferences instance):
 * - publication order is decided by a persisted generation counter, bumped by every publication, plus the content
 *   hash of the report file (never size/mtime alone);
 * - the evening evaluation always publishes; a rebuild publishes only if no publication happened and the report file
 *   is byte-identical since its attempt began, and its inputs are still current;
 * - file replacement (tmp + fsync + atomic move), readback and the cached copy happen together, so readback and cache
 *   always agree;
 * - a rebuild attempt may write status/error only while it still owns them; any other status write ends that ownership.
 * Input preparation and Python never run inside this lock; it covers only the short commit step.
 */
object TeacherResearchPublication {
    const val K_STATUS = "teacher_research_report_status"
    const val K_ERROR = "teacher_research_report_error"
    const val K_REPORT = "teacher_research_report"
    const val K_DATE = "teacher_research_report_date"
    const val K_GENERATION = "teacher_research_report_generation"
    const val K_OWNER = "teacher_research_report_status_owner"
    private const val TAG = "TeacherResearchPub"

    enum class Source { EVENING, REBUILD }
    enum class Outcome { PUBLISHED, NEWER_REPORT, STALE_INPUT, READBACK_FAILED }
    data class Result(val outcome: Outcome, val report: JSONObject? = null, val error: String? = null)

    /** A rebuild's view of the publication state when it began. [ownerId] is null for an observe-only ticket. */
    class Attempt internal constructor(val ownerId: String?, val generation: Long, val reportSha: String?,
                                       val priorStatus: String?, val priorError: String?)

    private val lock = Any()
    private val seq = AtomicLong()

    /** Test hook: runs inside the lock after every check passed, immediately before the file is replaced. */
    @Volatile internal var beforeReplace: (Source, String) -> Unit = { _, _ -> }
    /** Test hook (b553 R5): runs after the display snapshot was taken, outside the lock. */
    @Volatile internal var afterSnapshot: () -> Unit = {}
    @Volatile internal var logger: (String) -> Unit = { line -> runCatching { LogBuffer.add('I', TAG, line) } }

    private fun sha(file: File): String? = if (file.isFile) CloudVault.hash(file.readBytes()) else null
    fun generation(prefs: SharedPreferences): Long = prefs.getLong(K_GENERATION, 0L)

    /** Bridge: claim the status for one rebuild attempt (REBUILDING) and record what it began from. */
    fun beginRebuild(prefs: SharedPreferences, reportFile: File): Attempt = synchronized(lock) {
        val a = Attempt("rebuild-${System.currentTimeMillis()}-${seq.incrementAndGet()}", generation(prefs), sha(reportFile),
            prefs.getString(K_STATUS, null), prefs.getString(K_ERROR, null))
        prefs.edit().putString(K_STATUS, "REBUILDING").remove(K_ERROR).putString(K_OWNER, a.ownerId).commit()
        a
    }

    /** Observe-only ticket (no status ownership), for direct or remote rebuilds. */
    fun observe(prefs: SharedPreferences, reportFile: File): Attempt = synchronized(lock) {
        Attempt(null, generation(prefs), sha(reportFile), null, null)
    }

    private fun owns(prefs: SharedPreferences, a: Attempt): Boolean = a.ownerId != null &&
        prefs.getString(K_OWNER, null) == a.ownerId && generation(prefs) == a.generation &&
        prefs.getString(K_STATUS, null) == "REBUILDING"

    /** A deferred/stale rebuild hands the status back only if nothing else wrote it since the attempt began. */
    fun restoreIfOwner(prefs: SharedPreferences, a: Attempt): Boolean = synchronized(lock) {
        if (!owns(prefs, a)) { logger("TEACHER_RESEARCH_STATUS_KEPT: attempt=${a.ownerId} action=restore reason=NOT_OWNER"); return@synchronized false }
        prefs.edit().apply {
            if (a.priorStatus == null) remove(K_STATUS) else putString(K_STATUS, a.priorStatus)
            if (a.priorError == null) remove(K_ERROR) else putString(K_ERROR, a.priorError)
            remove(K_OWNER)
        }.commit()
        true
    }

    fun failIfOwner(prefs: SharedPreferences, a: Attempt, error: String): Boolean = synchronized(lock) {
        if (!owns(prefs, a)) { logger("TEACHER_RESEARCH_STATUS_KEPT: attempt=${a.ownerId} action=fail reason=NOT_OWNER"); return@synchronized false }
        prefs.edit().putString(K_STATUS, "FAILED").putString(K_ERROR, error).remove(K_OWNER).commit()
        true
    }

    /**
     * Every other status write (evaluation lifecycle, evening failures). [extra] adds the caller's other keys to the
     * same commit. Ends any rebuild attempt's ownership, so that attempt can no longer roll this write back.
     */
    fun setStatus(prefs: SharedPreferences, status: String, error: String?,
                  extra: (SharedPreferences.Editor) -> Unit = {}): Unit = synchronized(lock) {
        val e = prefs.edit()
        extra(e)
        e.putString(K_STATUS, status)
        if (error == null) e.remove(K_ERROR) else e.putString(K_ERROR, error)
        e.remove(K_OWNER).commit()
    }

    /**
     * The one publication operation. Short: no Python and no input preparation inside. [stillCurrent] re-checks a
     * rebuild's input identity under the lock. Returns the read-back report that was cached.
     */
    fun publish(prefs: SharedPreferences, reportFile: File, date: String, report: JSONObject, source: Source,
                attempt: Attempt? = null, stillCurrent: () -> Boolean = { true }): Result = synchronized(lock) {
        if (source == Source.REBUILD) {
            val a = requireNotNull(attempt) { "rebuild publication needs its attempt" }
            if (generation(prefs) != a.generation || sha(reportFile) != a.reportSha) {
                logger("TEACHER_RESEARCH_PUBLISH_SKIPPED: date=$date source=REBUILD reason=NEWER_REPORT generation=${generation(prefs)} attempt_generation=${a.generation}")
                return@synchronized Result(Outcome.NEWER_REPORT)
            }
            if (!stillCurrent()) {
                logger("TEACHER_RESEARCH_PUBLISH_SKIPPED: date=$date source=REBUILD reason=INPUT_CHANGED")
                return@synchronized Result(Outcome.STALE_INPUT)
            }
        }
        beforeReplace(source, date)
        val text = report.toString()
        reportFile.parentFile?.mkdirs()
        val tmp = File(reportFile.parentFile, reportFile.name + ".publishing")
        FileOutputStream(tmp).use { it.write(text.toByteArray(Charsets.UTF_8)); it.fd.sync() }
        Files.move(tmp.toPath(), reportFile.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
        val generation = generation(prefs) + 1
        val readback = runCatching { JSONObject(reportFile.readText().trim()) }
        val parsed = readback.getOrNull()
        val error = when {
            parsed == null -> "teacher_research_report_readback_${readback.exceptionOrNull()?.javaClass?.simpleName}"
            !parsed.optBoolean("ok", false) -> parsed.optString("error", "teacher_research_report_not_ok_after_write")
            parsed.toString() != text -> "teacher_research_report_readback_mismatch"
            else -> null
        }
        val e = prefs.edit().putLong(K_GENERATION, generation).remove(K_OWNER)
        if (error != null) {
            e.putString(K_STATUS, "FAILED").putString(K_ERROR, error).commit()
            logger("TEACHER_RESEARCH_PUBLISH_FAILED: date=$date source=$source error=$error generation=$generation")
            return@synchronized Result(Outcome.READBACK_FAILED, error = error)
        }
        // The cached copy is exactly the read-back bytes, and never moves back to an older date.
        val cachedDate = prefs.getString(K_DATE, "") ?: ""
        if (cachedDate <= date) e.putString(K_DATE, date).putString(K_REPORT, parsed!!.toString())
        e.putString(K_STATUS, "READY").remove(K_ERROR).commit()
        logger("TEACHER_RESEARCH_PUBLISHED: date=$date source=$source generation=$generation bytes=${text.length}")
        Result(Outcome.PUBLISHED, parsed)
    }

    /** b553 R5: the cached date, JSON, status and error read together under the publication lock (one snapshot). */
    data class CacheSnapshot(val date: String, val report: String, val status: String, val error: String?)

    fun snapshot(prefs: SharedPreferences): CacheSnapshot = synchronized(lock) {
        CacheSnapshot(prefs.getString(K_DATE, "") ?: "", prefs.getString(K_REPORT, "") ?: "",
            prefs.getString(K_STATUS, "") ?: "", prefs.getString(K_ERROR, null))
    }

    /**
     * b553 R5: the cached report for [date], or null. Date and JSON come from one snapshot, so a concurrent publication
     * can never pair one date with another date's payload; a payload whose own session_date differs is also refused.
     */
    fun cachedReportFor(prefs: SharedPreferences, date: String): String? {
        val snap = snapshot(prefs)
        afterSnapshot()
        if (snap.date != date || !snap.report.trim().startsWith("{")) return null
        val obj = runCatching { JSONObject(snap.report) }.getOrNull() ?: return null
        val own = obj.optString("session_date", "")
        if (own.isNotEmpty() && own != date) {
            logger("TEACHER_RESEARCH_CACHE_REFUSED: date=$date payload_session_date=$own")
            return null
        }
        return snap.report
    }

    /**
     * Bridge read path: load the published file for [date] and, under the publication lock, cache it only when [date]
     * is not older than the cached date (same guard as [publish]). An older requested date is returned for display but
     * changes neither the newer cached report nor status/error/ownership (b553 R5). Never writes the report file.
     */
    fun loadAndCache(prefs: SharedPreferences, reportFile: File, date: String): JSONObject? = synchronized(lock) {
        if (!reportFile.isFile) return@synchronized null
        val obj = JSONObject(reportFile.readText().trim())
        val cachedDate = prefs.getString(K_DATE, "") ?: ""
        if (cachedDate > date) {
            logger("TEACHER_RESEARCH_CACHE_KEPT: requested=$date cached=$cachedDate reason=OLDER_DATE")
            return@synchronized obj
        }
        prefs.edit().putString(K_DATE, date).putString(K_REPORT, obj.toString())
            .putString(K_STATUS, "READY").remove(K_ERROR).remove(K_OWNER).commit()
        obj
    }
}
