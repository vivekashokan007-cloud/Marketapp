package com.marketradar.app

import android.content.Context
import com.marketradar.app.util.LogBuffer
import org.json.JSONObject
import java.io.File

/**
 * Android wiring for [EvaluationStore]: paths and pins for app callers. All transaction logic
 * lives in the Android-free core. R7: migration runs only from [EvaluationNightWorker] inside
 * the [NightWindow] (21:00-07:00 Asia/Kolkata); there is no daytime or recovery-pass trigger.
 */
object EvaluationStorageMigrator {
    const val JOURNAL_DIR = "evaluation_compress_journal_v2"
    private const val TAG = "EvalStorage"

    fun dir(c: Context) = File(c.filesDir, "day_evaluation")
    fun journalDir(c: Context) = File(c.noBackupFilesDir, JOURNAL_DIR)
    @PublishedApi internal val log: (String) -> Unit = { line -> runCatching { LogBuffer.add('I', TAG, line) } }

    /**
     * Writer pin: restores gz-only members to plain and supersedes stale gz before [block]
     * (inline so suspend evaluation code can run inside the pin).
     */
    inline fun <T> withWrite(c: Context, date: String, block: () -> T): T =
        if (!EvaluationStore.isDate(date)) block() // non-date keys never map to a migratable file
        else EvaluationStore.withRead(date) {
            ColdHistory.ensureDate(c, date)
            EvaluationStore.withWrite(dir(c), journalDir(c), date, log, block)
        }

    inline fun <T> withRead(c: Context, date: String, block: () -> T): T =
        if (!EvaluationStore.isDate(date)) block() else EvaluationStore.withRead(date) {
            ColdHistory.ensureDate(c, date)
            block()
        }

    /** R7: diagnostics come from the persisted night ledger (the daytime duty path was removed). */
    fun diagnostics(c: Context): JSONObject = EvaluationNightScheduler.diagnostics(c)
}
