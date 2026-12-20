package com.marketradar.app

import android.util.AtomicFile
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.time.LocalDate

/**
 * Bounded market-capture evidence only. It does not grant a slot, select a
 * trade or backdate a capture. Missing slots remain explicit at read time from the dated grid. The scheduler
 * may retry a persisted incomplete attempt; its original timestamps remain evidence.
 */
internal object BnfSlotLedger {
    const val DIRECTORY = "bnf_slot_ledger_v1"
    private const val MAX_LEDGER_BYTES = 256 * 1024
    private const val MAX_RESERVATION_BYTES = 32 * 1024
    private fun boundedBytes(file: AtomicFile, cap: Int): ByteArray =
        file.openRead().use { BnfBoundedBody.read(it, -1, cap) }
    private fun path(root: File, date: String): AtomicFile {
        require(LocalDate.parse(date).toString() == date)
        val dir = File(root, DIRECTORY).apply { mkdirs() }
        return AtomicFile(File(dir, "$date.json"))
    }

    private fun sameMarker(marker: AtomicFile, value: String): Boolean =
        runCatching { boundedBytes(marker,64).toString(Charsets.UTF_8)==value }.getOrDefault(false)

    private fun writeMarker(marker: AtomicFile, value: String) {
        val output = marker.startWrite()
        try { output.write(value.toByteArray(Charsets.UTF_8)); marker.finishWrite(output) }
        catch (t: Throwable) { marker.failWrite(output); throw t }
    }

    /** Deduplicate an already staged fault, not a successful final report.
     * For readable bounded bytes, use their exact digest. For missing,
     * oversized or unreadable files, the coarse file-state fingerprint is
     * explicitly NOT a digest of an unreadable original. */
    private fun recordRecoveryFault(root: File, date: String, nowMs: Long, journal: AtomicFile,
                                    bounded: ByteArray?, marker: AtomicFile) {
        val basis = if (bounded != null) "BOUNDED_BYTES" else "FILE_STATE_ONLY"
        val state = if (bounded != null) CloudVault.hash(bounded) else
            listOf(journal.baseFile, File(journal.baseFile.path + ".bak"), File(journal.baseFile.path + ".new"))
                .joinToString("|") { f -> "${f.exists()}:${f.isFile}:${f.length()}:${f.lastModified()}" }
        val fingerprint = CloudVault.hash(("$basis:$state").toByteArray(Charsets.UTF_8))
        if (sameMarker(marker,fingerprint)) return
        val staged = BnfRawCapture.record(root,"marketradar://capture/slot-ledger",nowMs,nowMs,200,
            JSONObject().put("schema","mr.bnf.scheduled_slot_observation.v1")
                .put("session_date",date).put("event","recovery_journal_unreadable")
                .put("observed_ms",nowMs).put("evidence_status","EVIDENCE_DEGRADED")
                .put("reason","RECOVERY_JOURNAL_UNREADABLE")
                .put("fault_fingerprint",fingerprint).put("fault_basis",basis)
                .toString().toByteArray(Charsets.UTF_8))
        // Do not suppress retries after failed storage. An interruption between
        // the raw receipt and marker can duplicate a fault rather than lose it.
        if (staged) writeMarker(marker,fingerprint)
    }

    @Synchronized fun record(root: File, slot: String, stage: String, nowMs: Long, fields: JSONObject = JSONObject()): Boolean {
        val authoritative = stage in setOf("started", "finished", "forecast")
        if (authoritative && !BnfSlotReservation.record(root,slot,stage,nowMs,fields)) return false
        val evidenceSaved = runCatching {
            val date = slot.substringBefore('|')
            val ordinal = slot.substringAfter('|').toInt()
            require(ordinal in 1..SessionClock.fullDaySlots(date) && nowMs > 0)
            val f = path(root, date)
            val doc = if (f.baseFile.exists() || File(f.baseFile.path + ".bak").exists())
                JSONObject(boundedBytes(f, MAX_LEDGER_BYTES).toString(Charsets.UTF_8))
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
            val compact = JSONObject(fields.toString())
            // Full exact capture receipts already survive in the raw evidence store.
            // The daily summary contains the exact count and digest, avoiding unbounded ID arrays.
            if (stage == "forecast") {
                compact.remove("refused_expiry_horizons")
                compact.remove("expiry_state_coverage")
            }
            if (stage in setOf("capture","early_capture_superseded")) compact.optJSONArray("ids")?.let { ids ->
                compact.put("capture_id_count",ids.length()).put("capture_id_sha256",CloudVault.hash(ids.toString().toByteArray(Charsets.UTF_8)))
                compact.remove("ids")
            }
            val record = compact.put("first_ms", prior?.optLong("first_ms", nowMs) ?: nowMs)
                .put("last_ms", nowMs).put("count", (prior?.optInt("count") ?: 0) + 1)
            row.put(stage, record)
            slots.put(key, row)
            val bytes = doc.toString().toByteArray(Charsets.UTF_8)
            require(bytes.size <= MAX_LEDGER_BYTES)
            val output = f.startWrite()
            try { output.write(bytes); f.finishWrite(output) } catch (t: Throwable) { f.failWrite(output); throw t }
            // Independent durable capture of the actual bounded row, at the actual event
            // time. No synthetic success for a missed slot. Start survives an interrupted
            // poll; finish carries exact capture IDs and outcome. Avoid repeated no-token/
            // deferred snapshots for the same slot. Local ledger survives any staging failure.
            if (stage == "started" || stage == "finished" || stage == "forecast" ||
                (stage == "capture" && fields.has("ids")) ||
                (stage in setOf("deferred","no_token") && prior == null)) {
                val snapshot = JSONObject().put("schema","mr.bnf.scheduled_slot_observation.v1")
                    .put("session_date",date).put("expected_slots",doc.getInt("expected_slots"))
                    .put("clock_regime_verified",doc.getBoolean("clock_regime_verified"))
                    .put("observed_ms",nowMs).put("event",stage).put("row",JSONObject(row.toString()))
                    .put("calendar_status", calendarStatus(date))
                if (stage=="capture") snapshot.put("capture_ids",fields.optJSONArray("ids"))
                if (stage=="forecast" && fields.has("refused_expiry_horizons"))
                    snapshot.put("refused_expiry_horizons",fields.optJSONObject("refused_expiry_horizons"))
                if (stage=="forecast" && fields.has("expiry_state_coverage"))
                    snapshot.put("expiry_state_coverage",fields.optJSONObject("expiry_state_coverage"))
                require(BnfRawCapture.record(root,"marketradar://capture/slot-ledger",
                    nowMs,nowMs,200,snapshot.toString().toByteArray(Charsets.UTF_8))) { "SLOT_EVIDENCE_STAGE_FAILED" }
            }
            true
        }.getOrDefault(false)
        if (!evidenceSaved) {
            // Best effort independent observation; a corrupt/oversized report is never
            // overwritten or interpreted as evidence of success. A raw staging failure
            // may also prevent this fallback; scheduler state remains durable.
            runCatching {
                BnfRawCapture.record(root,"marketradar://capture/slot-ledger",nowMs,nowMs,200,
                    JSONObject().put("schema","mr.bnf.scheduled_slot_observation.v1")
                        .put("session_date",slot.substringBefore('|')).put("event",stage)
                        .put("calendar_status",calendarStatus(slot.substringBefore('|')))
                        .put("observed_ms",nowMs).put("evidence_status","EVIDENCE_DEGRADED")
                        .put("row",JSONObject().put("ordinal",slot.substringAfter('|').toInt())
                            .put(stage,fields)).toString().toByteArray(Charsets.UTF_8))
            }
            // Reservation succeeds even when optional local/cloud evidence staging fails.
            // Do not suppress a valid reserved poll. Other evidence callers get a failure.
            if (stage == "started") {
                runCatching { com.marketradar.app.util.LogBuffer.add('W',"BnfSlotLedger","EVIDENCE_DEGRADED slot=$slot") }
                return true
            }
        }
        return evidenceSaved
    }

    private fun calendarStatus(date: String): String = when (NseHolidayAuthority.isSession(LocalDate.parse(date))) {
        true -> if (SessionClock.regimeVerified(LocalDate.parse(date))) "VERIFIED_SESSION" else "CALENDAR_UNVERIFIED"
        false -> "NON_SESSION"
        null -> "CALENDAR_UNVERIFIED"
    }

    fun progress(root: File, slot: String): BnfPollSchedule.Progress? =
        BnfSlotReservation.progress(root,slot)

    /** Classify an actual Python pricing receipt. No count can be invented from
     * a WAIT/ENTER/EVALUATED card or from a previous/replayed slot. */
    fun forecastFields(window: BnfPollSchedule.Window, raw: JSONObject?, reason: String?, observedMs: Long): JSONObject {
        val evidence = raw?.optJSONObject("forecast_evidence")
        val origin = evidence?.optLong("origin_ms", -1) ?: -1
        val completed = evidence?.optLong("completed_ms", -1) ?: -1
        val count = evidence?.optInt("projected", -1) ?: -1
        val byExpiry = evidence?.optJSONObject("by_expiry_horizon")
        var verifiedTotal = 0L
        val cohortsValid = byExpiry != null && byExpiry.length() <= 16 && runCatching {
            val obj = requireNotNull(byExpiry)
            val expiries = obj.keys()
            while (expiries.hasNext()) {
                val expiry = expiries.next()
                require(LocalDate.parse(expiry).toString() == expiry)
                val horizons = obj.getJSONObject(expiry)
                require(horizons.length() <= 366)
                val names = horizons.keys()
                while (names.hasNext()) {
                    val name = names.next()
                    require(name.length in 1..40)
                    val n = horizons.getInt(name)
                    require(n > 0)
                    verifiedTotal += n
                }
            }
            verifiedTotal == count.toLong()
        }.getOrDefault(false)
        val valid = origin > 0 && completed >= origin && completed <= observedMs && count >= 0 && cohortsValid &&
            raw?.optBoolean("stale_tick") != true && (count == 0 || evidence?.optString("status") in setOf("GENERATED", "SUPERSEDED"))
        val inSlot = valid && origin in window.startMs until window.endMs
        // A late-session research receipt is independent of the incumbent
        // forecast. Require separate, strictly bounded counts and durable
        // local evidence; never turn its marks into active candidate pricing.
        val research = evidence?.optJSONObject("late_research")
        val researchValid = inSlot && !window.closingSnapshot && window.key.substringAfter('|').toInt()>=76 &&
            research != null && runCatching {
                require(research.optString("schema")=="mr.bnf.late_slot_research.v1")
                require(research.optString("authority")=="RESEARCH_ONLY_NOT_ADMISSION")
                require(research.optString("model")=="UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL")
                require(research.optString("fit_status")=="UNQUALIFIED")
                require(research.optLong("origin_ms")==origin && research.optLong("completed_ms")==completed)
                require(research.optString("research_sha256").matches(Regex("[0-9a-f]{64}")))
                val by=research.getJSONObject("by_expiry_horizon")
                require(by.length()<=4)
                var n=0L
                for(e in by.keys()) {
                    require(LocalDate.parse(e).toString()==e)
                    val hs=by.getJSONObject(e)
                    require(hs.length() in 1..6)
                    for(h in hs.keys()) {
                        require(h in setOf("remaining_session","next_open_30m","sessions_1","sessions_2","sessions_3","sessions_4"))
                        val v=hs.getInt(h);require(v in 6..62 && v%2==0);n+=v
                    }
                }
                require(n==research.optLong("projected",-1) && n in 0L..1488L)
                require(research.optString("status")== (if(n>0) "BASELINE_GENERATED" else "NO_BASELINE_GENERATED"))
                true
            }.getOrDefault(false)
        val researchGenerated = researchValid && research!!.optInt("projected")>0 &&
            raw?.optString("evidence_status")=="RECORDED" && evidence?.optString("status")=="REFUSED"
        val status = when {
            !valid -> "NO_FORECAST_RECEIPT"
            !inSlot -> "ORIGIN_OUTSIDE_SLOT"
            evidence?.optString("status") == "SUPERSEDED" -> "SUPERSEDED"
            count > 0 && completed >= window.endMs -> "GENERATED_LATE"
            count > 0 -> "GENERATED"
            window.closingSnapshot && evidence?.optString("status") == "REFUSED" &&
                evidence?.optString("reason")?.contains("ENTRY_AFTER_DERIVATIVES_CLOSE") == true -> "CLOSE_SNAPSHOT"
            researchGenerated -> "FINAL_MODEL_REFUSAL"
            // A missing or interrupted late research capture can recover via
            // the bounded same-slot retry; model nonqualification is explicit.
            else -> "NO_FORECAST_GENERATED"
        }
        val detail = evidence?.optJSONObject("coverage")
        val refusals = detail?.optJSONObject("refused_expiry_horizons")
        val expiryStateCoverage = detail?.optJSONObject("expiry_state_coverage")
        val cohortCounts = JSONObject()
        if (valid && detail != null && detail.optInt("candidate_horizon_repricings",-1)==count) {
            for (key in listOf("distinct_scenario_sets","distinct_expiry_horizons","distinct_contracts")) {
                val n = detail.optInt(key,-1)
                if (n >= 0 && n.toLong() <= count.toLong()*2) cohortCounts.put(key,n)
            }
            if (refusals != null) cohortCounts.put("refusals_sha256",CloudVault.hash(refusals.toString().toByteArray(Charsets.UTF_8)))
            if (expiryStateCoverage != null) cohortCounts.put("expiry_state_coverage_sha256", CloudVault.hash(expiryStateCoverage.toString().toByteArray(Charsets.UTF_8)))
        }
        return JSONObject().put("coverage_counts", cohortCounts)
            .put("late_research", if(researchValid) research else JSONObject.NULL)
            .put("late_research_completed_late",researchGenerated && completed>=window.endMs)
            .put("late_research_status",if(researchGenerated) "RECORDED_BASELINE_ONLY" else if(researchValid) research!!.optString("status") else "NO_VERIFIED_RESEARCH_RECEIPT")
            .put("refused_expiry_horizons", if (valid) refusals else JSONObject.NULL)
            .put("expiry_state_coverage", if (valid) expiryStateCoverage else JSONObject.NULL)
            .put("decision_id",raw?.optString("decision_id")?.takeIf { it.isNotBlank() } ?: JSONObject.NULL)
            .put("decision_hash",raw?.optJSONObject("card")?.optString("decision_hash")?.takeIf { it.isNotBlank() } ?: JSONObject.NULL)
            .put("status", status).put("origin_ms", if (valid) origin else JSONObject.NULL)
            .put("completed_ms", if (valid) completed else JSONObject.NULL)
            .put("projected", if (valid) count else JSONObject.NULL)
            .put("by_expiry_horizon", if (valid) byExpiry else JSONObject.NULL)
            .put("terminal", status in setOf("GENERATED", "GENERATED_LATE", "CLOSE_SNAPSHOT", "FINAL_MODEL_REFUSAL"))
            .put("replayed", raw?.optBoolean("replayed") == true)
            .put("evidence_status", raw?.optString("evidence_status", "UNKNOWN") ?: "UNKNOWN")
            .put("reason", (reason ?: evidence?.optString("reason", "") ?: "").take(240))
            .put("attempt_slot", window.key)
    }

    /** Seal an observed session's full grid after its last receipt window.
     * Unattempted slots are derived gap observations, not backdated captures.
     * Stage with the actual reconciliation timestamp; never claim cloud ack. */
    @Synchronized fun finalizeSession(root: File, date: String, nowMs: Long): Boolean = runCatching {
        val total = SessionClock.fullDaySlots(LocalDate.parse(date))
        if (nowMs < BnfPollSchedule.windowForKey("$date|$total").endMs) return@runCatching false
        val ledger = path(root, date)
        val reservation = AtomicFile(File(File(root,BnfSlotReservation.DIRECTORY),"$date.json"))
        val ledgerExists = ledger.baseFile.exists() || File(ledger.baseFile.path + ".bak").exists()
        val reservationExists = reservation.baseFile.exists() || File(reservation.baseFile.path + ".bak").exists()
        val recovered = BnfSlotReservation.admissionHeld(root,"$date|1")
        if (!ledgerExists && !reservationExists && !recovered) return@runCatching false
        val marker = AtomicFile(File(ledger.baseFile.parentFile, "$date.complete"))
        val faultMarker = AtomicFile(File(ledger.baseFile.parentFile, "$date.recovery_fault"))
        // A non-cooperative poll may unwind after close. Re-seal only if the
        // durable ledger changed; an old full-day report must not hide its
        // actual late receipt. Readers can order revisions by observed_ms.
        val overview = report(root,date,total)
        // An unreadable or oversized existing authority must not be replaced by
        // the hash of an empty file: that would fabricate a final-report identity.
        val scheme: String
        val ledgerHash: String
        if (recovered) {
            // A damaged original may exceed the bound. Seal the exact derived
            // report and the bounded recovered journal, NOT an invented hash of
            // the original. The journal retains original_sha256 only if read.
            val journal = AtomicFile(File(File(root,BnfSlotReservation.DIRECTORY),"$date.recovered.json"))
            var boundedJournal: ByteArray? = null
            val journalText = try {
                val bytes = boundedBytes(journal,MAX_RESERVATION_BYTES)
                boundedJournal = bytes
                bytes.toString(Charsets.UTF_8).also {
                    require(JSONObject(it).getJSONObject("_recovery").getBoolean("admission_hold_until_reconciled"))
                }
            } catch (e: Exception) {
                // An actual bounded fault observation, never a successful final report.
                recordRecoveryFault(root,date,nowMs,journal,boundedJournal,faultMarker)
                return@runCatching false
            }
            val info = JSONObject(journalText).getJSONObject("_recovery")
            overview.put("reservation_recovery_record",info)
            // Exact sorted report text is embedded before adding final-envelope
            // fields. Consumers recompute from these bytes and compare the parsed
            // payload to every final report field, avoiding cross-runtime numbers.
            val reportText = EvaluationRunLedger.canonicalJson(overview)
            scheme = "RECOVERY_EXACT_TEXT_V2"
            ledgerHash = CloudVault.hash((CloudVault.hash(reportText.toByteArray(Charsets.UTF_8))+":"+
                CloudVault.hash(journalText.toByteArray(Charsets.UTF_8))).toByteArray(Charsets.UTF_8))
            overview.put("recovery_report_text",reportText).put("recovery_journal_text",journalText)
        } else {
            val ledgerBytes = if (ledgerExists) boundedBytes(ledger, MAX_LEDGER_BYTES) else ByteArray(0)
            val reservationBytes = if (reservationExists) boundedBytes(reservation, MAX_RESERVATION_BYTES) else ByteArray(0)
            val combined = overview.optBoolean("evidence_degraded") || !ledgerExists
            scheme = if (combined) "DEGRADED_COMBINED_V1" else "LEDGER_BYTES_V1"
            ledgerHash = if (combined) CloudVault.hash((CloudVault.hash(ledgerBytes)+":"+CloudVault.hash(reservationBytes)).toByteArray(Charsets.UTF_8))
                else CloudVault.hash(ledgerBytes)
        }
        val previousHash = runCatching { boundedBytes(marker,64).toString(Charsets.UTF_8) }.getOrNull()
        if (previousHash == ledgerHash) {
            faultMarker.delete()
            return@runCatching true
        }
        val doc = overview.put("schema", "mr.bnf.scheduled_slot_final_report.v1")
            .put("observed_ms", nowMs).put("event", "session_final_report")
            .put("ledger_sha256", ledgerHash).put("ledger_hash_scheme", scheme).put("supersedes_ledger_sha256",
                previousHash?.takeIf { it.matches(Regex("[0-9a-f]{64}")) } ?: JSONObject.NULL)
        require(BnfRawCapture.record(root,"marketradar://capture/slot-ledger",
            nowMs,nowMs,200,doc.toString().toByteArray(Charsets.UTF_8)))
        writeMarker(marker,ledgerHash)
        faultMarker.delete()
        true
    }.getOrDefault(false)

    /** Reconcile recent observed days on startup/post-close if the app missed
     * the end-of-session callback. No files or invented rows for days never seen. */
    fun finalizePastSessions(root: File, nowMs: Long) {
        listOf(DIRECTORY,BnfSlotReservation.DIRECTORY).flatMap { File(root,it).listFiles()?.toList().orEmpty() }
            .map { it.name }.filter { it.matches(Regex("[0-9]{4}-[0-9]{2}-[0-9]{2}[.]json")) }
            .distinct().sortedDescending().take(3).forEach { finalizeSession(root,it.removeSuffix(".json"),nowMs) }
    }

    /** Use an explicit due ordinal from the same session clock, including close.
     * This never claims capture occurred for a missing scheduled observation. */
    @Synchronized fun report(root: File, date: String, dueOrdinal: Int): JSONObject {
        val expected = SessionClock.fullDaySlots(LocalDate.parse(date))
        require(dueOrdinal in 0..expected)
        val f = path(root, date)
        val parsed = runCatching {
            if (f.baseFile.exists() || File(f.baseFile.path + ".bak").exists())
                JSONObject(boundedBytes(f, MAX_LEDGER_BYTES).toString(Charsets.UTF_8)).getJSONObject("slots")
            else JSONObject()
        }
        val recoveryHeld = BnfSlotReservation.admissionHeld(root,"$date|1")
        var degraded = parsed.isFailure || recoveryHeld
        val slots = parsed.getOrDefault(JSONObject())
        val rows = JSONArray()
        for (i in 1..expected) {
            val row = slots.optJSONObject(i.toString()) ?: JSONObject().put("ordinal", i)
            val reservation = progress(root,"$date|$i")
            if (reservation == null || ((reservation.attempts > 0 || reservation.terminal) && !row.has("started"))) degraded = true
            if (reservation?.terminal == true && !row.has("forecast")) degraded = true
            val status = when {
                row.has("decision") -> row.getJSONObject("decision").optString("state", "UNKNOWN")
                row.has("finished") -> "FINISHED_WITHOUT_DECISION"
                row.has("started") -> "STARTED_UNCONFIRMED"
                row.has("deferred") -> "DEFERRED_NO_START"
                row.has("no_token") -> "TOKEN_UNAVAILABLE"
                (reservation?.attempts ?: 0) > 0 -> "EVIDENCE_DEGRADED"
                i <= dueOrdinal && (parsed.isFailure || reservation == null || recoveryHeld) -> "EVIDENCE_DEGRADED"
                i <= dueOrdinal && calendarStatus(date) != "VERIFIED_SESSION" -> "CALENDAR_UNVERIFIED"
                i <= dueOrdinal -> "NO_ATTEMPT_OBSERVED"
                else -> "NOT_YET_DUE"
            }
            val forecast = row.optJSONObject("forecast")
            val forecastStatus = forecast?.optString("status")?.takeIf { it.isNotBlank() }
                ?: if (reservation?.terminal == true || (i <= dueOrdinal && (parsed.isFailure || reservation == null || recoveryHeld))) "EVIDENCE_DEGRADED" else if (i > dueOrdinal) "NOT_YET_DUE" else "NO_FORECAST_RECEIPT"
            rows.put(JSONObject(row.toString()).put("coverage_status", status)
                .put("forecast_status", forecastStatus))
        }
        return JSONObject().put("session_date", date).put("expected_slots", expected)
            .put("calendar_status",calendarStatus(date)).put("coverage_eligible",calendarStatus(date)=="VERIFIED_SESSION")
            .put("evidence_degraded",degraded)
            .put("reservation_recovery",if(recoveryHeld) "RESERVATION_RECOVERED_DEGRADED" else JSONObject.NULL)
            .put("due_slots", dueOrdinal).put("rows", rows)
    }
}
