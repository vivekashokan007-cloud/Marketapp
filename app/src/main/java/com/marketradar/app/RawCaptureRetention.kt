package com.marketradar.app

import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import org.json.JSONObject

/** Bounded acknowledged raw cache. Full server payload readback is injected by the uploader.
 * A per-file fsynced receipt precedes deletion. Pending captures never enter this transaction.
 */
object RawCaptureRetention {
    const val CAP = 64L * 1024 * 1024
    private val ID = Regex("[0-9]+_[0-9a-fA-F-]{36}")
    /**
     * [protections] counts WHY files were kept, by reason, and [startedBytes]/[startedFiles]
     * record the cache before the pass. Bounded on purpose: reason counts only, never a copy of
     * the inventory, and at most [MAX_PROTECTION_REASONS] distinct reasons.
     */
    data class Result(val files: Int, val freed: Long, val remaining: Long, val errors: Int,
                      val startedBytes: Long = 0L, val startedFiles: Int = 0,
                      val protections: Map<String, Int> = emptyMap()) {
        fun diagnostic(): String =
            "eligibility=${RawCaptureEligibility.VERSION} files=$startedFiles->${startedFiles - files} " +
                "bytes=$startedBytes->$remaining deleted=$files freed=$freed errors=$errors " +
                "kept=" + (protections.entries.sortedByDescending { it.value }
                    .joinToString(",") { "${it.key}:${it.value}" }.ifEmpty { "none" })
    }

    const val MAX_PROTECTION_REASONS = 12

    fun trim(root: File, ack: File, receiptDir: File, owner: String, now: () -> Long,
             allowed: () -> Boolean, verify: (File, String) -> Unit, cap: Long = CAP, maxFiles: Int = 40): Result {
        require(owner.isNotBlank() && cap >= 0 && maxFiles in 1..40)
        val protections = LinkedHashMap<String, Int>()
        fun protection(reason: String) {
            if (protections.containsKey(reason) || protections.size < MAX_PROTECTION_REASONS)
                protections[reason] = (protections[reason] ?: 0) + 1
        }
        // Finish a transaction interrupted after metadata removal but before receipt/ack cleanup.
        receiptDir.listFiles()?.filter { it.isFile && it.name.endsWith(".json") }?.take(8)?.forEach { receipt ->
            val id = receipt.name.removeSuffix(".json")
            if (allowed() && ID.matches(id) && !File(root, "$id.json").exists()) runCatching {
                require(CloudDataPolicy.ownedFile(receiptDir, receipt))
                val r = JSONObject(receipt.readText())
                require(r.getString("owner") == owner)
                val body = File(root, "$id.body.gz")
                if (body.exists()) {
                    require(CloudDataPolicy.ownedFile(root, body) && EvaluationStore.sha256Plain(body) == r.getString("body_sha256"))
                    require(body.delete())
                }
                File(ack,id).delete(); receipt.delete()
            }
        }
        val metas = root.listFiles { f -> f.isFile && ID.matches(f.name.removeSuffix(".json")) && f.name.endsWith(".json") }
            ?.sortedBy { it.name } ?: emptyList()
        var remaining = root.listFiles()?.filter { it.isFile }?.sumOf { it.length() } ?: 0L
        val startedBytes = remaining
        val startedFiles = metas.size
        var count=0; var freed=0L; var errors=0; val started=now()
        for (meta in metas) {
            if (!allowed() || now()-started >= 20_000 || count >= maxFiles || freed >= 16L * 1024 * 1024) break
            val id=meta.name.removeSuffix(".json")
            val receipt=File(receiptDir,"$id.json")
            if (remaining <= cap && !receipt.exists()) { protection("WITHIN_CACHE_TARGET"); continue }
            if (!File(ack,id).isFile) { protection("NO_LOCAL_ACKNOWLEDGEMENT"); continue }
            val eligibility = RawCaptureEligibility.decide(id, now())
            if (!eligibility.eligible) { protection(eligibility.reason); continue }
            try {
                require(CloudDataPolicy.ownedFile(root,meta))
                val hash=EvaluationStore.sha256Plain(meta)
                val m=JSONObject(meta.readText())
                val name=m.optString("body_file", "").takeUnless { it.isBlank() || it == "null" }
                require(name == null || name == "$id.body.gz")
                val body=name?.let { File(root,it) }
                if (body != null) require(CloudDataPolicy.ownedFile(root,body))
                if (receipt.exists()) {
                    val r=JSONObject(receipt.readText())
                    require(r.getString("owner")==owner && r.getString("metadata_sha256")==hash)
                    if (body?.exists()==true) require(EvaluationStore.sha256Plain(body)==r.getString("body_sha256"))
                } else {
                    val bodyHash=body?.let { EvaluationStore.sha256Plain(it) }.orEmpty()
                    verify(meta,id) // authenticated readback of actual remote bytes, not the old local ack
                    require(EvaluationStore.sha256Plain(meta)==hash)
                    if (body != null) require(EvaluationStore.sha256Plain(body)==bodyHash)
                    if (!allowed()) break
                    receiptDir.mkdirs()
                    val tmp=File(receiptDir,"$id.tmp")
                    FileOutputStream(tmp).use { it.write(JSONObject().put("owner",owner).put("metadata_sha256",hash)
                        .put("body_sha256",bodyHash).toString().toByteArray());it.fd.sync() }
                    Files.move(tmp.toPath(),receipt.toPath(),StandardCopyOption.ATOMIC_MOVE,StandardCopyOption.REPLACE_EXISTING)
                    EvaluationStore.fsyncDir(receiptDir)
                }
                if (!allowed()) break
                val proof = JSONObject(receipt.readText())
                require(EvaluationStore.sha256Plain(meta) == proof.getString("metadata_sha256"))
                if (body?.exists() == true) require(EvaluationStore.sha256Plain(body) == proof.getString("body_sha256"))
                if (!allowed() || now()-started >= 20_000) break
                val size=meta.length()+(body?.length() ?: 0)
                if (body?.exists()==true) require(body.delete())
                require(meta.delete())
                EvaluationStore.fsyncDir(root)
                File(ack,id).delete();receipt.delete()
                remaining-=size;freed+=size;count++
            } catch (_:Exception) { errors++; protection("VERIFICATION_OR_IO_FAILURE"); if (errors >= 3) break }
        }
        return Result(count, freed, remaining, errors, startedBytes, startedFiles, protections)
    }
}
