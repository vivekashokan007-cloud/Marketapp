package com.marketradar.app.util

import kotlinx.coroutines.*

object LogcatCaptureService {
    private var job: Job? = null
    private var lastSeenSignature: String? = null

    private val LOGCAT_FILTERS = arrayOf(
        "-s", 
        "MarketRadarApp", "MarketWatchService", "NativeBridge",
        "LogProbe", "MainActivity", "OkHttp",
        "python.stdout", "python.stderr", "Chaquopy"
    )

    fun start(scope: CoroutineScope) {
        if (job?.isActive == true) return
        val pid = android.os.Process.myPid()
        job = scope.launch(Dispatchers.IO) {
            while (isActive) {
                try {
                    val cmd = arrayOf("logcat", "-d", "--pid=$pid", "-v", "time") + LOGCAT_FILTERS
                    val proc = Runtime.getRuntime().exec(cmd)
                    val reader = proc.inputStream.bufferedReader()
                    val lines = reader.readLines()
                    proc.destroy()
                    ingest(lines)
                } catch (e: Exception) {
                    LogBuffer.add('E', "LogcatCapture", "exec failed: ${e.message}")
                }
                delay(5000)
            }
        }
    }

    internal fun resetForTest() { lastSeenSignature = null }

    fun stop() { 
        job?.cancel()
        job = null 
    }

    /** b553 W3: epoch ms of a `logcat -v time` stamp ("MM-DD HH:MM:SS.mmm", device zone, no year), or null. */
    internal fun logcatTimeMs(stamp: String, nowMs: Long, zone: java.time.ZoneId = java.time.ZoneId.systemDefault()): Long? = runCatching {
        val now = java.time.Instant.ofEpochMilli(nowMs).atZone(zone)
        val t = java.time.LocalDateTime.parse("${now.year}-$stamp".replace(' ', 'T'))
        var at = t.atZone(zone)
        if (at.isAfter(now.plusDays(1))) at = at.minusYears(1)   // a December line read in January
        at.toInstant().toEpochMilli()
    }.getOrNull()

    internal fun ingest(lines: List<String>, nowMs: Long = System.currentTimeMillis()) {
        // logcat -v time format: "MM-DD HH:MM:SS.mmm L/TAG  ( PID): message"
        val pattern = Regex("""^(\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\s+([VDIWEF])/([^(]+)\(\s*\d+\):\s*(.*)$""")
        val startIndex = if (lastSeenSignature == null) {
            -1
        } else {
            lines.indexOfLast { it.take(200) == lastSeenSignature }
        }
        val newLines = if (startIndex >= 0 && startIndex < lines.size - 1) {
            lines.subList(startIndex + 1, lines.size)
        } else if (startIndex == lines.size - 1) {
            emptyList()
        } else {
            lines
        }

        for (line in newLines) {
            val m = pattern.matchEntire(line) ?: continue
            val (stamp, level, tag, msg) = m.destructured
            // b553 W3: compare with the line's own time, so a late poll cannot re-add a line as a new event.
            val at = logcatTimeMs(stamp, nowMs)
            if (at != null && LogBuffer.wasSeenAround(level[0], tag.trim(), msg, at)) continue
            if (at == null && LogBuffer.wasRecentlySeen(level[0], tag.trim(), msg)) continue
            // Do not mirror captured logcat lines back into logcat.
            // Mirroring here creates self-amplifying feedback loops.
            LogBuffer.add(level[0], tag.trim(), msg, mirrorToLogcat = false, timestampMs = at ?: nowMs)
        }
        if (lines.isNotEmpty()) lastSeenSignature = lines.last().take(200)
    }
}
