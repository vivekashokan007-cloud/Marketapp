package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File
import java.time.LocalDate
import java.time.format.DateTimeParseException

/**
 * One-file-at-a-time lossless gzip of closed `files/day_evaluation` JSON arrays.
 * Never touches the active IST session, never invents a new cloud archive path,
 * and never deletes the plain source until a streaming recompress hash agrees.
 * Journal + temp + atomic rename so a crash mid-file can be retried.
 */
object EvaluationStorageMigrator {
    const val JOURNAL_DIR = "evaluation_compress_journal_v1"
    const val TIME_BUDGET_MS = 8_000L
    const val MAX_FILES_PER_RUN = 1
    private const val TAG = "EvalStorageMigrator"
    internal val EVAL_JSON = Regex("^(snapshots|chain_filtered_v3|outcomes|teacher_research)_(\\d{4}-\\d{2}-\\d{2})\\.json$")

    data class Report(
        val considered: Int = 0,
        val migrated: Int = 0,
        val skippedActive: Int = 0,
        val skippedUnstable: Int = 0,
        val bytesIn: Long = 0,
        val bytesOut: Long = 0,
        val repairedJournal: Int = 0,
        val outcome: String = "IDLE"
    )

    internal fun sessionDateOf(file: File): String? = EVAL_JSON.matchEntire(file.name)?.groupValues?.get(2)

    internal fun isMigratablePlain(
        file: File,
        todayIst: String,
        isActive: (String) -> Boolean
    ): Boolean {
        if (!file.isFile || EvaluationJsonFile.isGzip(file)) return false
        val date = sessionDateOf(file) ?: return false
        if (date >= todayIst) return false
        if (isActive(date)) return false
        val tmp = File(file.parentFile, file.name + ".tmp")
        if (tmp.exists()) return false
        return true
    }

    fun maybeMigrate(
        c: Context,
        todayIst: String = MarketMLService.todayIstDate(),
        isActive: (String) -> Boolean = { MarketMLService.isEvaluationSessionActive(it) },
        nowMs: () -> Long = System::currentTimeMillis,
        timeBudgetMs: Long = TIME_BUDGET_MS,
        maxFiles: Int = MAX_FILES_PER_RUN
    ): Report {
        val dir = File(c.filesDir, "day_evaluation")
        val journalDir = File(c.noBackupFilesDir, JOURNAL_DIR).apply { mkdirs() }
        return maybeMigrateDir(dir, journalDir, todayIst, isActive, nowMs, timeBudgetMs, maxFiles)
    }

    internal fun maybeMigrateDir(
        dir: File,
        journalDir: File,
        todayIst: String,
        isActive: (String) -> Boolean,
        nowMs: () -> Long,
        timeBudgetMs: Long,
        maxFiles: Int
    ): Report {
        journalDir.mkdirs()
        var repaired = repairJournal(dir, journalDir)
        if (!dir.isDirectory) return Report(repairedJournal = repaired, outcome = "NO_DIR")
        // Leftover temps from a killed compressor: never accumulate.
        dir.listFiles { f -> f.isFile && (f.name.endsWith(".tmp.gz") || f.name.endsWith(".gz.tmp")) }
            ?.forEach { it.delete() }
        val start = nowMs()
        val candidates = dir.listFiles()?.filter { isMigratablePlain(it, todayIst, isActive) }
            ?.sortedWith(compareBy<File> { sessionDateOf(it) ?: it.name }.thenBy { it.name })
            ?: emptyList()
        val skippedActive = dir.listFiles()?.count { f ->
            val d = sessionDateOf(f)
            d != null && !EvaluationJsonFile.isGzip(f) && (d >= todayIst || isActive(d))
        } ?: 0
        if (candidates.isEmpty()) {
            return Report(considered = 0, skippedActive = skippedActive, repairedJournal = repaired, outcome = "NONE")
        }
        var migrated = 0
        var bytesIn = 0L
        var bytesOut = 0L
        var considered = 0
        var skippedUnstable = 0
        var outcome = "NONE"
        for (src in candidates) {
            if (migrated >= maxFiles) break
            if (nowMs() - start >= timeBudgetMs) { outcome = "BUDGET"; break }
            considered++
            when (val result = migrateOne(src, journalDir)) {
                is OneResult.Migrated -> {
                    migrated++
                    bytesIn += result.bytesIn
                    bytesOut += result.bytesOut
                    outcome = "MIGRATED"
                    LogBuffer.add('I', TAG, "EVAL_COMPRESS migrated=${src.name} in=${result.bytesIn} out=${result.bytesOut}")
                }
                is OneResult.Unstable -> {
                    skippedUnstable++
                    outcome = "UNSTABLE"
                    LogBuffer.add('I', TAG, "EVAL_COMPRESS unstable=${src.name} reason=${result.reason}")
                }
            }
        }
        return Report(considered, migrated, skippedActive, skippedUnstable, bytesIn, bytesOut, repaired, outcome)
    }

    private sealed class OneResult {
        data class Migrated(val bytesIn: Long, val bytesOut: Long) : OneResult()
        data class Unstable(val reason: String) : OneResult()
    }

    private fun migrateOne(src: File, journalDir: File): OneResult {
        val dest = EvaluationJsonFile.gzipSibling(src)
        val tmp = File(src.parentFile, src.name + ".tmp.gz")
        val journal = File(journalDir, src.name + ".journal")
        try {
            if (!src.isFile) return OneResult.Unstable("SOURCE_MISSING")
            val before = EvaluationJsonFile.sha256Uncompressed(src)
            if (dest.isFile) {
                val existing = EvaluationJsonFile.sha256Uncompressed(dest)
                if (existing == before) {
                    if (!src.delete()) return OneResult.Unstable("SOURCE_DELETE_FAILED")
                    journal.delete()
                    return OneResult.Migrated(0, dest.length())
                }
                // Dest exists but does not match: leave both, do not delete source.
                return OneResult.Unstable("DEST_HASH_MISMATCH")
            }
            val bytesIn = src.length()
            journal.writeText(JSONObject()
                .put("src", src.name)
                .put("dest", dest.name)
                .put("uncompressed_sha256", before)
                .put("started_at", System.currentTimeMillis())
                .toString())
            if (tmp.exists() && !tmp.delete()) return OneResult.Unstable("TMP_STALE")
            EvaluationJsonFile.compressPlainTo(src, tmp)
            val after = EvaluationJsonFile.sha256Uncompressed(tmp)
            if (after != before) {
                tmp.delete()
                journal.delete()
                return OneResult.Unstable("RECOMPRESS_HASH_MISMATCH")
            }
            if (dest.exists() && !dest.delete()) return OneResult.Unstable("DEST_EXISTS")
            if (!tmp.renameTo(dest)) {
                tmp.copyTo(dest, overwrite = false)
                tmp.delete()
            }
            if (!dest.isFile) return OneResult.Unstable("RENAME_FAILED")
            val verify = EvaluationJsonFile.sha256Uncompressed(dest)
            if (verify != before) {
                dest.delete()
                return OneResult.Unstable("POST_SWAP_HASH_MISMATCH")
            }
            if (!src.delete()) return OneResult.Unstable("SOURCE_DELETE_FAILED")
            journal.delete()
            return OneResult.Migrated(bytesIn, dest.length())
        } catch (e: Exception) {
            tmp.delete()
            return OneResult.Unstable(e.javaClass.simpleName)
        }
    }

    /** Resume a journal left by a crash: if dest verifies, drop the source; otherwise drop dest/tmp and retry later. */
    private fun repairJournal(dir: File, journalDir: File): Int {
        val journals = journalDir.listFiles { f -> f.isFile && f.name.endsWith(".journal") } ?: return 0
        var repaired = 0
        for (journal in journals) {
            val obj = try { JSONObject(journal.readText()) } catch (_: Exception) { journal.delete(); repaired++; continue }
            val src = File(dir, obj.optString("src"))
            val dest = File(dir, obj.optString("dest"))
            val expected = obj.optString("uncompressed_sha256")
            try {
                if (dest.isFile && expected.length == 64 && EvaluationJsonFile.sha256Uncompressed(dest) == expected) {
                    if (src.exists()) src.delete()
                    journal.delete()
                    repaired++
                } else {
                    File(dir, src.name + ".tmp.gz").delete(); File(dir, src.name + ".gz.tmp").delete()
                    if (dest.exists() && (expected.length != 64 || EvaluationJsonFile.sha256Uncompressed(dest) != expected)) {
                        dest.delete()
                    }
                    journal.delete()
                    repaired++
                }
            } catch (_: Exception) {
                journal.delete()
                repaired++
            }
        }
        return repaired
    }
}
