package com.marketradar.app

import java.io.File
import java.time.Instant
import java.time.LocalTime
import java.time.ZoneId

/**
 * R7 owner direction (Codex R6 night-window reply): evaluation storage migration may change
 * representations only inside [21:00, 07:00) Asia/Kolkata, crossing midnight, whatever zone the
 * device displays. Pure and Android-free so every boundary is unit-testable.
 */
object NightWindow {
    val ZONE: ZoneId = ZoneId.of("Asia/Kolkata")
    val START: LocalTime = LocalTime.of(21, 0)
    val END: LocalTime = LocalTime.of(7, 0)

    fun isOpen(epochMs: Long): Boolean {
        val t = Instant.ofEpochMilli(epochMs).atZone(ZONE).toLocalTime()
        return !t.isBefore(START) || t.isBefore(END)
    }

    /** The 07:00 IST that closes the window containing [epochMs] (or the next one if closed). */
    fun closesAt(epochMs: Long): Long {
        val z = Instant.ofEpochMilli(epochMs).atZone(ZONE)
        val todayEnd = z.toLocalDate().atTime(END).atZone(ZONE)
        return (if (z.isBefore(todayEnd)) todayEnd else todayEnd.plusDays(1)).toInstant().toEpochMilli()
    }

    /** [epochMs] itself when open, else the next 21:00 IST. */
    fun startOnOrAfter(epochMs: Long): Long {
        if (isOpen(epochMs)) return epochMs
        val z = Instant.ofEpochMilli(epochMs).atZone(ZONE)
        return z.toLocalDate().atTime(START).atZone(ZONE).toInstant().toEpochMilli()
    }

    /** Stable key of the night containing/next after [epochMs]: the IST date on which it starts. */
    fun nightKey(epochMs: Long): String {
        val z = Instant.ofEpochMilli(startOnOrAfter(epochMs)).atZone(ZONE)
        val d = if (z.toLocalTime().isBefore(END)) z.toLocalDate().minusDays(1) else z.toLocalDate()
        return d.toString()
    }

    fun todayIst(epochMs: Long): String = Instant.ofEpochMilli(epochMs).atZone(ZONE).toLocalDate().toString()
}

/** One bounded worker session of night migration. Pure; all platform inputs are injected. */
object NightRunner {
    const val SESSION_MS = 8L * 60_000L        // < WorkManager's 10 min execution limit
    const val MIN_SLEEP_MS = 2_000L            // >= elapsed and >= 2 s between runs: <= 50 % duty
    const val MAX_BUSY_IN_ROW = 6
    const val MAX_FAULTS_IN_ROW = 3

    data class SessionResult(
        val outcome: String,            // CONTINUE | EMPTY | PAUSED_WINDOW | PAUSED_STOPPED | DEFERRED
        val reason: String,
        val runs: Int, val migrated: Int, val bytesIn: Long, val bytesSaved: Long, val bytesVerified: Long,
        val pauses: Int, val deadlineHits: Int, val errors: Int, val abandoned: Int,
        val activeMs: Long, val sleptMs: Long,
        val stats: EvaluationStore.Migrator.QueueStats?
    )

    fun runSession(
        dir: File, journalDir: File,
        isActive: (String) -> Boolean,
        elapsed: () -> Long, wall: () -> Long,
        stopped: () -> Boolean,
        safety: () -> String?,
        sleep: (Long) -> Unit,
        sessionMs: Long = SESSION_MS,
        cfg: EvaluationStore.Config = EvaluationStore.Config(),
        log: (String) -> Unit = {}
    ): SessionResult {
        val start = elapsed()
        var runs = 0; var migrated = 0; var bytesIn = 0L; var saved = 0L; var verified = 0L
        var pauses = 0; var hits = 0; var errors = 0; var abandoned = 0; var active = 0L; var slept = 0L
        var busy = 0; var faults = 0
        val pause: () -> String? = { when { !NightWindow.isOpen(wall()) -> "WINDOW"; stopped() -> "STOPPED"; else -> null } }
        fun done(outcome: String, reason: String = ""): SessionResult {
            val stats = runCatching {
                EvaluationStore.Migrator.queueStats(dir, journalDir, NightWindow.todayIst(wall()), isActive, wall(), cfg)
            }.getOrNull()
            var o = outcome; var why = reason
            if (outcome == "IDLE") when {
                stats == null -> { o = "DEFERRED"; why = "STATS_UNAVAILABLE" }
                stats.busyFiles > 0 && stats.eligibleFiles == 0 && stats.inFlightFiles == 0 -> { o = "DEFERRED"; why = "BUSY" }
                stats.queueEmpty -> o = "EMPTY"
                else -> o = "CONTINUE"
            }
            // Liveness guard: a whole session without any durable progress backs off (15 min, in-window) instead of
            // re-chaining every minute.
            if (o == "CONTINUE" && bytesIn == 0L && verified == 0L && migrated == 0 && abandoned == 0) { o = "DEFERRED"; why = "NO_PROGRESS" }
            return SessionResult(o, why, runs, migrated, bytesIn, saved, verified, pauses, hits, errors, abandoned, active, slept, stats)
        }
        while (true) {
            pause()?.let { pauses++; return done("PAUSED_$it") }
            safety()?.let { return done("DEFERRED", it) }
            if (elapsed() - start >= sessionMs) return done("CONTINUE", "session_cap")
            val t0 = elapsed()
            val r = EvaluationStore.Migrator.runOnce(dir, journalDir, NightWindow.todayIst(wall()), isActive,
                clock = elapsed, wallClockMs = wall, cfg = cfg, log = log, pause = pause)
            val spent = maxOf(0L, elapsed() - t0)
            runs++; active += spent; migrated += r.migrated; bytesIn += r.bytesCompressedIn; saved += r.bytesSaved
            verified += r.bytesVerified; pauses += r.pauses; hits += r.deadlineHits; errors += r.errors; abandoned += r.abandoned
            when {
                r.outcome.startsWith("PAUSED_") -> return done(r.outcome)
                r.outcome == "IDLE" || r.outcome == "NO_DIR" -> return done("IDLE")
                r.outcome == "DEFER_LOW_DISK" -> return done("DEFERRED", "LOW_DISK")
                r.outcome == "DEFER_BUSY" || r.outcome == "DEFER_CLOUD_PASS" -> { busy++; if (busy >= MAX_BUSY_IN_ROW) return done("DEFERRED", r.outcome.removePrefix("DEFER_")) }
                r.outcome in setOf("DEFER_IO", "ERROR", "DEFER_RENAME_FAILED", "DEFER_REMOVE_FAILED") -> {
                    faults++; if (faults >= MAX_FAULTS_IN_ROW) return done("DEFERRED", r.outcome)
                }
                else -> { busy = 0; faults = 0 }
            }
            val nap = maxOf(MIN_SLEEP_MS, spent)
            sleep(nap); slept += nap
        }
    }
}

/** Next-wakeup decision. Pure; never schedules outside the window except the 07:00 summary. */
object NightPlanner {
    const val CHAIN_GAP_MS = 60_000L
    const val DEFER_RETRY_MS = 15L * 60_000L

    /** runAt == null => no migration wakeup (queue empty, nothing will become eligible). SYSTEM => WorkManager reschedules. */
    data class Plan(val kind: String, val runAtMs: Long?, val reason: String)

    fun afterSession(outcome: String, nowMs: Long, nextEligibleAtMs: Long?): Plan = when (outcome) {
        "CONTINUE" -> inWindow(nowMs + CHAIN_GAP_MS, "CHAIN")
        "PAUSED_WINDOW" -> Plan("NIGHT", NightWindow.startOnOrAfter(nowMs), "WINDOW_CLOSED")
        "PAUSED_STOPPED" -> Plan("SYSTEM", null, "OS_STOPPED")
        "DEFERRED" -> inWindow(nowMs + DEFER_RETRY_MS, "DEFERRED")
        "EMPTY" -> if (nextEligibleAtMs == null) Plan("NONE", null, "QUEUE_EMPTY")
                   else Plan("DISCOVERY", NightWindow.startOnOrAfter(nextEligibleAtMs), "QUEUE_EMPTY_NEXT_ELIGIBLE")
        else -> inWindow(nowMs + DEFER_RETRY_MS, outcome)
    }

    /** Process start / boot / writer note: what should be enqueued, from the persisted ledger only (no scan). */
    fun initial(nowMs: Long, queueEmpty: Boolean, nextDiscoveryAtMs: Long?): Plan = when {
        !queueEmpty -> Plan("NIGHT", NightWindow.startOnOrAfter(nowMs), "PENDING_WORK")
        nextDiscoveryAtMs == null -> Plan("NONE", null, "QUEUE_EMPTY")
        else -> Plan("DISCOVERY", NightWindow.startOnOrAfter(maxOf(nowMs, nextDiscoveryAtMs)), "QUEUE_EMPTY_NEXT_ELIGIBLE")
    }

    private fun inWindow(at: Long, reason: String): Plan = Plan("NIGHT", NightWindow.startOnOrAfter(at), reason)
}
