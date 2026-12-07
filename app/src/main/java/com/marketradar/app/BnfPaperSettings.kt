package com.marketradar.app

import org.json.JSONObject

/**
 * Owner settings for the BNF Paper cycle: who may write the Paper account.
 *
 * `paper_account = {balance_rupees, as_of_ms, source, previous?}` means: the owner's account balance was `balance_rupees` AT `as_of_ms`.
 * Python (`bnf_paper_entry_v1.capital_state`) adds the net P&L of closes strictly AFTER `as_of_ms`. That makes `as_of_ms` the dividing
 * line between "already inside the balance" and "still to be added", so it must move ONLY when the owner deliberately re-states the
 * balance -- never as a side effect of saving an unrelated limit (that silently dropped booked losses/gains).
 *
 * Rules:
 *  - [merge] (ordinary save): the stored `paper_account` always wins; whatever the caller sends for it is ignored. An ordinary save
 *    can neither create nor change the account.
 *  - [reset] (explicit owner action): `balanceRupees` is the owner's CURRENT total balance (booked gains/losses included). The new
 *    `as_of_ms` is stamped HERE with the native clock, so every close up to now is treated as already inside the balance (no double
 *    count) and later closes are added. Reservations for open positions are unaffected (they are subtracted separately by Python).
 *    The prior account is kept as `previous` (bounded: one level, no chain) so the change is auditable.
 * Pure JVM (org.json only) so it is unit-tested; the bridge never calls Python for this.
 */
object BnfPaperSettings {
    const val ACCOUNT_SOURCE = "OWNER_CONFIGURED_PAPER_ACCOUNT"

    fun merge(storedJson: String?, incomingJson: String): String {
        val incoming = JSONObject(incomingJson)
        val stored = parse(storedJson)
        val kept = stored.optJSONObject("paper_account")
        incoming.remove("paper_account")
        if (kept != null) incoming.put("paper_account", JSONObject(kept.toString()))
        return incoming.toString()
    }

    /** Returns the new settings JSON, or null when the balance is not a finite non-negative number. */
    fun reset(storedJson: String?, balanceRupees: Double, nowMs: Long): String? {
        if (!balanceRupees.isFinite() || balanceRupees < 0.0 || nowMs <= 0L) return null
        val stored = parse(storedJson)
        val prev = stored.optJSONObject("paper_account")
        val acct = JSONObject().put("balance_rupees", balanceRupees).put("as_of_ms", nowMs).put("source", ACCOUNT_SOURCE)
        if (prev != null) {
            val p = JSONObject(prev.toString()); p.remove("previous")
            acct.put("previous", p)
        }
        return stored.put("paper_account", acct).toString()
    }

    private fun parse(json: String?): JSONObject = try { JSONObject(json ?: "{}") } catch (t: Exception) { JSONObject() }
}
