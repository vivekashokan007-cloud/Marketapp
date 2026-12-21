package com.marketradar.app

/** Deliver a persisted decision before potentially slow cloud/legacy work.
 * This wakes readers only; it grants no admission or execution authority. */
internal object BnfDecisionDelivery {
    fun <T> beforeLegacy(ready: Boolean, signal: () -> Unit,
                         onFailure: (Throwable) -> Unit, subsequent: () -> T): T {
        if (ready) try { signal() } catch (failure: Exception) { onFailure(failure) }
        return subsequent()
    }
}
