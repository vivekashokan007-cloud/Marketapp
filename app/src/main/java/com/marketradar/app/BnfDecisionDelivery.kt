package com.marketradar.app

/** Deliver a persisted decision before potentially slow cloud/legacy work.
 * This wakes readers only; it grants no admission or execution authority. */
internal object BnfDecisionDelivery {
    const val EXTRA_SLOT = "slot"
    const val EXTRA_DECISION_ID = "decision_id"
    const val EXTRA_CUTOFF_MS = "cutoff_ms"
    const val EXTRA_SIGNAL_KIND = "signal_kind"
    const val EXTRA_SIGNAL_SENT_MS = "signal_sent_ms"
    const val EXTRA_SIGNAL_SENT_MONO_MS = "signal_sent_mono_ms"

    const val KIND_BNF_EARLY = "bnf_early"
    const val KIND_LEGACY_COMPLETE = "legacy_complete"

    fun <T> beforeLegacy(ready: Boolean, signal: () -> Unit,
                         onFailure: (Throwable) -> Unit, subsequent: () -> T): T {
        if (ready) try { signal() } catch (failure: Exception) { onFailure(failure) }
        return subsequent()
    }
}
