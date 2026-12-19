package com.marketradar.app

import android.util.AtomicFile
import org.json.JSONObject
import java.io.File
import java.time.LocalDate

/** Small durable scheduling authority, separate from the potentially large evidence
 * report and raw staging directory. Fail closed only if THIS authority cannot be
 * persisted (never take a second reservation on uncertain attempt state).
 * Nothing here grants admission or treats a dispatch as a forecast. */
internal object BnfSlotReservation {
    const val DIRECTORY = "bnf_slot_reservation_v1"
    private fun file(root: File, day: String, recovered: Boolean = false): AtomicFile {
        require(LocalDate.parse(day).toString() == day)
        val dir = File(root, DIRECTORY)
        require(dir.isDirectory || dir.mkdirs())
        return AtomicFile(File(dir, if(recovered) "$day.recovered.json" else "$day.json"))
    }
    private fun read(f: AtomicFile): JSONObject {
        if (!f.baseFile.exists() && !File(f.baseFile.path+".bak").exists()) {
            require(!File(f.baseFile.path+".new").exists())
            return JSONObject()
        }
        // Bound the stream before allocation; checking size after readBytes() can
        // exhaust the process on a damaged or unexpectedly large file.
        val bytes = f.openRead().use { BnfBoundedBody.read(it, -1, 32 * 1024) }
        return JSONObject(bytes.toString(Charsets.UTF_8))
    }
    private fun exists(f: AtomicFile) = f.baseFile.exists() || File(f.baseFile.path+".bak").exists() ||
        File(f.baseFile.path+".new").exists()

    // Keep the damaged original at its original path. A separate durable
    // generation authorizes collection only; never infer missing admissions.
    @Synchronized fun admissionHeld(root: File, slot: String): Boolean =
        runCatching { exists(file(root,slot.substringBefore('|'),true)) }.getOrDefault(true)

    private fun active(root: File, day: String): AtomicFile =
        file(root,day,exists(file(root,day,true)))

    private fun write(f: AtomicFile, doc: JSONObject) {
        val bytes = doc.toString().toByteArray(Charsets.UTF_8)
        require(bytes.size <= 32*1024)
        val out = f.startWrite()
        try { out.write(bytes); f.finishWrite(out) } catch(t: Throwable) { f.failWrite(out); throw t }
    }

    // Only the live dispatcher invokes this, never historical reports. If the
    // recovery generation itself is damaged/unwritable, refuse rather than reset.
    @Synchronized fun recoverForCapture(root: File, slot: String, now: Long): Boolean = runCatching {
        val w = BnfPollSchedule.windowForKey(slot)
        require(now in w.startMs until w.endMs)
        if (progress(root,slot)!=null) return@runCatching true
        val day = slot.substringBefore('|')
        val recovery = file(root,day,true)
        require(!exists(recovery))
        val original = file(root,day)
        require(exists(original))
        val digest = runCatching {
            original.baseFile.inputStream().use { CloudVault.hash(BnfBoundedBody.read(it,-1,32*1024)) }
        }.getOrNull()
        write(recovery,JSONObject().put("_recovery",JSONObject()
            .put("status","RESERVATION_RECOVERED_DEGRADED")
            .put("recovered_ms",now).put("admission_hold_until_reconciled",true)
            .put("original_sha256",digest ?: JSONObject.NULL)))
        progress(root,slot)!=null
    }.getOrDefault(false)

    @Synchronized fun progress(root: File, slot: String): BnfPollSchedule.Progress? = runCatching {
        val day = slot.substringBefore('|')
        BnfPollSchedule.windowForKey(slot)
        val f = active(root,day)
        val doc = read(f)
        if (admissionHeld(root,slot)) require(doc.getJSONObject("_recovery").getBoolean("admission_hold_until_reconciled"))
        val key = slot.substringAfter('|')
        if (!doc.has(key)) return@runCatching BnfPollSchedule.Progress()
        val r = doc.getJSONObject(key)
        val attempts = r.getInt("attempts")
        require(attempts in 0..BnfPollSchedule.MAX_ATTEMPTS)
        BnfPollSchedule.Progress(attempts, r.getLong("last_start"), r.getLong("last_finish"), r.getBoolean("terminal"))
    }.getOrNull()
    @Synchronized fun record(root: File, slot: String, stage: String, now: Long, fields: JSONObject): Boolean = runCatching {
        val w = BnfPollSchedule.windowForKey(slot)
        require(now > 0)
        val f = active(root, slot.substringBefore('|'))
        val doc = read(f)
        val key = slot.substringAfter('|')
        val prior = progress(root, slot) ?: error("RESERVATION_UNREADABLE")
        val terminal = stage == "forecast" && fields.optBoolean("terminal") &&
            fields.optLong("origin_ms",-1) in w.startMs until w.endMs &&
            (fields.optInt("projected",0)>0 || fields.optString("status") in setOf("CLOSE_SNAPSHOT","FINAL_MODEL_REFUSAL"))
        val n = prior.attempts + if (stage=="started") 1 else 0
        require(n in 0..BnfPollSchedule.MAX_ATTEMPTS)
        if (stage=="started") require(!prior.terminal)
        val r = JSONObject().put("attempts",n)
            .put("last_start", if(stage=="started") maxOf(now,prior.lastStartMs) else prior.lastStartMs)
            .put("last_finish", if(stage=="finished") maxOf(now,prior.lastFinishMs) else prior.lastFinishMs)
            .put("terminal",prior.terminal || terminal)
        doc.put(key,r)
        write(f,doc)
        true
    }.getOrDefault(false)
}
