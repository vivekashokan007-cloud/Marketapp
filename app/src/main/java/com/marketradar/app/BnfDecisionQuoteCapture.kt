package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

internal enum class BnfDecisionCaptureStatus {
    READY,
    PREVIOUS_CAPTURE_ACTIVE,
    OPTION_MASTER_UNAVAILABLE,
    OPTION_QUOTES_UNAVAILABLE,
    SPOT_QUOTE_UNAVAILABLE,
    CAPTURE_FAILED,
    CAPTURE_TIMEOUT,
}

/** Immutable receipt for one poll. A bare READY flag cannot select the newest files on disk. */
internal data class BnfDecisionCapture(
    val status: BnfDecisionCaptureStatus,
    val startedMs: Long = 0,
    val ids: List<String> = emptyList(),
    val lateBatchIds: Map<String,String> = emptyMap(),
    val lateReferenceId: String? = null,
    val sealedMs: Long = 0,
) {
    fun json(): String = JSONObject().put("status", status.name)
        .put("started_ms", startedMs).put("sealed_ms", sealedMs).put("ids", JSONArray(ids))
        .put("late_batch_ids", JSONObject(lateBatchIds))
        .put("late_reference_id",lateReferenceId ?: JSONObject.NULL).toString()
}

/** One writer, owned by this poll's acquisition coroutine. Only successful atomic publications
 * count. The Python reader checks the IDs and body hashes again at the actual pricing cutoff. */
internal class BnfDecisionBook(private val startedMs: Long) {
    private val ids = mutableListOf<String>()
    private var timedOut = false
    private val lateIds=linkedMapOf<String,String>()
    private var lateReference: String?=null

    fun published(id: String) { ids.add(id) }
    fun timeout() { timedOut = true }
    fun bindLateReference(id:String) { if(lateReference==null && id.isNotBlank()) lateReference=id }
    fun publishedLate(expiry:String,id:String) { if(lateReference!=null && expiry !in lateIds) lateIds[expiry]=id }

    fun seal(listed: Set<String>, quotesComplete: Boolean, hasSpot: Boolean, sealedMs: Long = System.currentTimeMillis()): BnfDecisionCapture {
        val status = when {
            timedOut -> BnfDecisionCaptureStatus.CAPTURE_TIMEOUT
            listed.isEmpty() -> BnfDecisionCaptureStatus.OPTION_MASTER_UNAVAILABLE
            !quotesComplete -> BnfDecisionCaptureStatus.OPTION_QUOTES_UNAVAILABLE
            !hasSpot -> BnfDecisionCaptureStatus.SPOT_QUOTE_UNAVAILABLE
            ids.size < 3 || ids.toSet().size != ids.size -> BnfDecisionCaptureStatus.CAPTURE_FAILED
            else -> BnfDecisionCaptureStatus.READY
        }
        return BnfDecisionCapture(status, startedMs, ids.toList(), lateIds.toMap(), lateReference, sealedMs)
    }
}

internal fun JSONObject.containsInstruments(required: Set<String>): Boolean {
    val remaining = required.toMutableSet()
    for (symbol in keys()) {
        val token = optJSONObject(symbol)?.optString("instrument_token") ?: continue
        remaining.remove(token)
    }
    return remaining.isEmpty()
}


/** Conservative book-start clock includes the oldest quote acquisition. The
 * Python contract still verifies every quote at the actual pricing cutoff. */
internal object BnfCaptureFreshness {
    private const val REFRESH_AGE_MS = 45_000L
    private const val MIN_HEADROOM_MS = 150_000L
    fun choose(initial: BnfDecisionCapture, refreshed: BnfDecisionCapture): BnfDecisionCapture =
        if (refreshed.status == BnfDecisionCaptureStatus.READY) refreshed else initial

    fun shouldRefresh(receipt: BnfDecisionCapture, now: Long, window: BnfPollSchedule.Window): Boolean =
        !window.closingSnapshot && now in window.startMs until window.endMs &&
            receipt.status == BnfDecisionCaptureStatus.READY &&
            receipt.startedMs in window.startMs..now && receipt.sealedMs in receipt.startedMs..now &&
            now-receipt.startedMs >= REFRESH_AGE_MS &&
            window.endMs-now >= MIN_HEADROOM_MS
}
