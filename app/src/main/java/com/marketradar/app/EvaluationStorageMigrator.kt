package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File

/**
 * Android wiring for [EvaluationStore]: paths, pins for app callers, and the duty-cycled
 * background migration. All transaction logic lives in the Android-free core.
 *
 * Duty: one run is at most [EvaluationStore.Config.budgetMs] (8 s, enforced cooperatively
 * every 64 KiB inside compress/verify), never while the market is open, never in a cached
 * (background) process, and the next run waits max(60 s, 9 x elapsed) => <= 10 % duty.
 */
object EvaluationStorageMigrator {
    const val JOURNAL_DIR = "evaluation_compress_journal_v2"
    private const val TAG = "EvalStorage"
    const val MIN_GAP_MS = 60_000L
    const val GAP_MULTIPLIER = 9L

    fun dir(c: Context) = File(c.filesDir, "day_evaluation")
    fun journalDir(c: Context) = File(c.noBackupFilesDir, JOURNAL_DIR)
    @PublishedApi internal val log: (String) -> Unit = { line -> runCatching { LogBuffer.add('I', TAG, line) } }

    /**
     * Writer pin: restores gz-only members to plain and supersedes stale gz before [block]
     * (inline so suspend evaluation code can run inside the pin).
     */
    inline fun <T> withWrite(c: Context, date: String, block: () -> T): T =
        if (!EvaluationStore.isDate(date)) block() // non-date keys never map to a migratable file
        else EvaluationStore.withWrite(dir(c), journalDir(c), date, log, block)

    inline fun <T> withRead(date: String, block: () -> T): T =
        if (!EvaluationStore.isDate(date)) block() else EvaluationStore.withRead(date, block)

    // ---- duty/diagnostics state (in-memory; process restart resumes from the journal)
    @Volatile private var nextAllowedElapsed = 0L
    @Volatile var lastReport: EvaluationStore.Report? = null
        private set
    private val totals = LongArray(6) // runs, migrated, abandoned, errors, deadlineHits, bytesIn
    internal var marketOpen: () -> Boolean = { runCatching { MarketOpenScheduler.currentStatus().marketOpen }.getOrDefault(true) }
    internal var config = EvaluationStore.Config()

    internal fun resetForTest() { nextAllowedElapsed = 0L; lastReport = null; totals.fill(0); marketOpen = { false }; config = EvaluationStore.Config() }

    fun maybeMigrate(
        c: Context,
        elapsed: () -> Long = CloudRecovery.elapsed,
        background: () -> Boolean = CloudRecovery.background,
        todayIst: String = MarketMLService.todayIstDate()
    ): EvaluationStore.Report? {
        val now = elapsed()
        if (now < nextAllowedElapsed) return null
        if (background() || marketOpen()) return null
        val r = EvaluationStore.Migrator.runOnce(
            dir(c), journalDir(c), todayIst,
            isActive = { MarketMLService.isEvaluationSessionActive(it) },
            clock = elapsed, cfg = config, log = log
        )
        val spent = maxOf(0L, elapsed() - now)
        nextAllowedElapsed = elapsed() + maxOf(MIN_GAP_MS, GAP_MULTIPLIER * spent)
        synchronized(totals) {
            totals[0]++; totals[1] += r.migrated.toLong(); totals[2] += r.abandoned.toLong()
            totals[3] += r.errors.toLong(); totals[4] += r.deadlineHits.toLong(); totals[5] += r.bytesCompressedIn
        }
        lastReport = r
        if (r.outcome != "IDLE" || r.abandoned > 0) log(
            "EVAL_STORAGE_RUN outcome=${r.outcome} phase=${r.phase} in=${r.bytesCompressedIn} out=${r.bytesCompressedOut} " +
                "verified=${r.bytesVerified} slices=${r.slicesDone}/${r.sliceTotalEstimate} migrated=${r.migrated} " +
                "abandoned=${r.abandoned} errors=${r.errors} deadline_hits=${r.deadlineHits} pending=${r.pendingEligible} elapsed_ms=${r.elapsedMs}"
        )
        return r
    }

    fun diagnostics(): JSONObject = synchronized(totals) {
        val r = lastReport
        JSONObject().put("runs", totals[0]).put("migrated", totals[1]).put("abandoned", totals[2])
            .put("errors", totals[3]).put("deadline_hits", totals[4]).put("bytes_in", totals[5])
            .put("last_outcome", r?.outcome ?: JSONObject.NULL).put("last_pending", r?.pendingEligible ?: JSONObject.NULL)
    }
}
