package com.marketradar.app

import android.util.AtomicFile
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.LocalDate

/**
 * Bounded market-capture evidence only. It does not grant a slot, select a
 * trade or backdate a capture. Missing slots remain explicit at read time
 * from the dated grid; an unfinished attempt remains unfinished after restart.
 */
internal object BnfSlotLedger {
    const val DIRECTORY = "bnf_slot_ledger_v1"
    private fun path(root: File, date: String): AtomicFile {
        require(LocalDate.parse(date).toString() == date)
        val dir = File(root, DIRECTORY).apply { mkdirs() }
        return AtomicFile(File(dir, "$date.json"))
    }

    @Synchronized fun record(root: File, slot: String, stage: String, nowMs: Long, fields: JSONObject = JSONObject()): Boolean =
        runCatching {
            val date = slot.substringBefore('|')
            val ordinal = slot.substringAfter('|').toInt()
            require(ordinal in 1..SessionClock.fullDaySlots(date) && nowMs > 0)
            val f = path(root, date)
            val doc = if (f.baseFile.exists() || File(f.baseFile.path + ".bak").exists())
                JSONObject(f.openRead().use { it.readBytes().toString(Charsets.UTF_8) })
            else JSONObject().put("schema", "mr.bnf.scheduled_slot_ledger.v1")
                .put("session_date", date).put("expected_slots", SessionClock.fullDaySlots(date))
                .put("clock_regime_verified", SessionClock.regimeVerified(LocalDate.parse(date))).put("slots", JSONObject())
            require(doc.getString("session_date") == date && doc.getInt("expected_slots") == SessionClock.fullDaySlots(date))
            val slots = doc.getJSONObject("slots")
            val key = ordinal.toString()
            val row = slots.optJSONObject(key) ?: JSONObject().put("ordinal", ordinal)
            // At most one row per stage. Retries are counted but never replace the
            // first observed timestamp. Late actual timestamps remain actual.
            val prior = row.optJSONObject(stage)
            val record = JSONObject(fields.toString()).put("first_ms", prior?.optLong("first_ms", nowMs) ?: nowMs)
                .put("last_ms", nowMs).put("count", (prior?.optInt("count") ?: 0) + 1)
            row.put(stage, record)
            slots.put(key, row)
            val bytes = doc.toString().toByteArray(Charsets.UTF_8)
            require(bytes.size <= 256 * 1024)
            val output = f.startWrite()
            try { output.write(bytes); f.finishWrite(output) } catch (t: Throwable) { f.failWrite(output); throw t }
            // Independent durable capture of the actual bounded row, at the actual event
            // time. No synthetic success for a missed slot. Start survives an interrupted
            // poll; finish carries exact capture IDs and outcome. Avoid repeated no-token/
            // deferred snapshots for the same slot. Local ledger survives any staging failure.
            if (stage == "started" || stage == "finished" ||
                (stage in setOf("deferred","no_token") && prior == null)) {
                val snapshot = JSONObject().put("schema","mr.bnf.scheduled_slot_observation.v1")
                    .put("session_date",date).put("expected_slots",doc.getInt("expected_slots"))
                    .put("clock_regime_verified",doc.getBoolean("clock_regime_verified"))
                    .put("observed_ms",nowMs).put("event",stage).put("row",JSONObject(row.toString()))
                require(BnfRawCapture.record(root,"marketradar://capture/slot-ledger",
                    nowMs,nowMs,200,snapshot.toString().toByteArray(Charsets.UTF_8))) { "SLOT_EVIDENCE_STAGE_FAILED" }
            }
            true
        }.getOrDefault(false)

    /** Use an explicit due ordinal from the same session clock, including close.
     * This never claims capture occurred for a missing scheduled observation. */
    @Synchronized fun report(root: File, date: String, dueOrdinal: Int): JSONObject {
        val expected = SessionClock.fullDaySlots(LocalDate.parse(date))
        require(dueOrdinal in 0..expected)
        val f = path(root, date)
        val doc = if (f.baseFile.exists() || File(f.baseFile.path + ".bak").exists())
            JSONObject(f.openRead().use { it.readBytes().toString(Charsets.UTF_8) })
        else JSONObject().put("slots", JSONObject())
        val slots = doc.getJSONObject("slots")
        val rows = JSONArray()
        for (i in 1..expected) {
            val row = slots.optJSONObject(i.toString()) ?: JSONObject().put("ordinal", i)
            val status = when {
                row.has("decision") -> row.getJSONObject("decision").optString("state", "UNKNOWN")
                row.has("finished") -> "FINISHED_WITHOUT_DECISION"
                row.has("started") -> "STARTED_UNCONFIRMED"
                row.has("deferred") -> "DEFERRED_NO_START"
                row.has("no_token") -> "TOKEN_UNAVAILABLE"
                i <= dueOrdinal -> "NO_ATTEMPT_OBSERVED"
                else -> "NOT_YET_DUE"
            }
            rows.put(JSONObject(row.toString()).put("coverage_status", status))
        }
        return JSONObject().put("session_date", date).put("expected_slots", expected)
            .put("due_slots", dueOrdinal).put("rows", rows)
    }
}
