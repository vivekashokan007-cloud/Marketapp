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
 *  - REMOVED KEYS: the owner removed the per-trade capital cap (2026-12-07). It is stripped from every save, reset, stored value and remote
 *    payload, so an older saved or restored value can never silently reinstate it (Python ignores it as well).
 *  - REMOTE (Supabase `bnf_paper_settings`, owner-scoped, latest-wins): every save/reset is stamped `updated_ms`; [reconcile] decides
 *    whether to push the local record, adopt the remote one (a clean install: local blank), or do nothing. Only a WHITELIST of keys travels.
 * Pure JVM (org.json only) so it is unit-tested; the bridge never calls Python for this.
 */
object BnfPaperSettings {
    const val ACCOUNT_SOURCE = "OWNER_CONFIGURED_PAPER_ACCOUNT"
    const val UPDATED_KEY = "updated_ms"
    const val RATE_KNOWN_KEY = "rate_known_ms"
    val REMOVED_BUDGET_KEYS = listOf("max_per_trade_capital_rupees")
    /** Keys that may travel to Supabase. Anything else stays on the phone (tokens, URLs and live inputs are never in this list). */
    val REMOTE_KEYS = listOf("rate", "rate_provenance", RATE_KNOWN_KEY, "budgets", "paper_account", "auto_admit_paper_entries", "strikes_each_side",
        "unattended_exits_enabled", "allow_research_clock_forecast_artifacts", "max_open_positions")
    /** Device-local by design and NEVER synced: `remote_restore_override` lets the owner start a device fresh past the restore gate. Synced, one
     *  device's override would silently switch the safety gate off on every other device (and on the next clean install), so it is excluded
     *  from the push payload and ignored on adoption (an adoption keeps whatever this device already holds). */
    val DEVICE_LOCAL_KEYS = listOf("remote_restore_override")

    fun stripRemoved(o: JSONObject): JSONObject {
        o.remove("joint_path_candidate")
        o.optJSONObject("budgets")?.let { b -> REMOVED_BUDGET_KEYS.forEach { b.remove(it) } }
        return o
    }

    fun merge(storedJson: String?, incomingJson: String, nowMs: Long = System.currentTimeMillis()): String {
        val incoming = stripRemoved(JSONObject(incomingJson))
        val stored = parse(storedJson)
        val kept = stored.optJSONObject("paper_account")
        incoming.remove("paper_account")
        if (kept != null) incoming.put("paper_account", JSONObject(kept.toString()))
        // The general settings revision is not evidence of when the rate was learned.
        incoming.remove(RATE_KNOWN_KEY)
        val hasRate = incoming.has("rate") && !incoming.isNull("rate")
        val validRate = incoming.optDouble("rate", Double.NaN).isFinite() &&
            incoming.optString("rate_provenance", "").isNotBlank() && nowMs > 0
        if (hasRate && validRate) {
            val same = stored.optDouble("rate", Double.NaN) == incoming.optDouble("rate") &&
                stored.optString("rate_provenance", "") == incoming.optString("rate_provenance", "")
            val prior = stored.optLong(RATE_KNOWN_KEY, 0L)
            if (!same && prior <= nowMs && stored.optLong(UPDATED_KEY, 0L) <= nowMs) incoming.put(RATE_KNOWN_KEY, nowMs)
            else if (prior in 1L..nowMs) incoming.put(RATE_KNOWN_KEY, prior)
            // A same-value save of a legacy unknown revision does not invent a receipt.
        }
        incoming.put(UPDATED_KEY, nowMs)
        return incoming.toString()
    }

    /** No owner-entered limits, rate or account at all: a clean install / cleared data. */
    fun isBlank(json: String?): Boolean {
        val o = parse(json)
        val b = o.optJSONObject("budgets")
        val anyBudget = b != null && listOf("max_loss_budget_rupees", "max_worst_case_loss_rupees", "portfolio_max_loss_rupees").any { !b.isNull(it) && b.has(it) }
        return !anyBudget && o.isNull("rate") && o.optJSONObject("paper_account") == null
    }

    fun updatedMs(json: String?): Long = parse(json).optLong(UPDATED_KEY, 0L)

    /** The whitelisted, removed-key-free payload that goes to Supabase. */
    fun remotePayload(json: String?): JSONObject {
        val o = parse(json)
        val out = JSONObject()
        REMOTE_KEYS.forEach { k -> if (o.has(k) && !o.isNull(k)) out.put(k, o.get(k)) }
        return stripRemoved(JSONObject(out.toString()))
    }

    sealed class Reconcile {
        object NoOp : Reconcile()
        data class Push(val payload: JSONObject, val updatedMs: Long) : Reconcile()
        data class Adopt(val json: String) : Reconcile()
    }

    /**
     * Local vs the owner's remote record. Latest save wins (the monotonic database trigger enforces it server-side too):
     *  - remote absent: push local when it holds anything (stamping it if it pre-dates stamping);
     *  - local blank (clean install / cleared data): ADOPT remote, including the Paper account with its original `as_of_ms`;
     *  - remote newer: adopt it, keeping local-only keys; local newer: push; equal: nothing.
     * An unreadable remote is the caller's problem (never call this with a guess): a failed read must not push or adopt.
     */
    fun reconcile(localJson: String?, remotePayload: JSONObject?, remoteUpdatedMs: Long, nowMs: Long): Reconcile {
        val localBlank = isBlank(localJson)
        val lu = updatedMs(localJson)
        if (remotePayload == null) return if (localBlank) Reconcile.NoOp else Reconcile.Push(remotePayload(localJson), if (lu > 0) lu else nowMs)
        if (localBlank || remoteUpdatedMs > lu) {
            val local = parse(localJson)
            val merged = JSONObject(local.toString())
            val remote = stripRemoved(JSONObject(remotePayload.toString()))
            REMOTE_KEYS.forEach { k -> merged.remove(k); if (remote.has(k)) merged.put(k, remote.get(k)) }
            merged.put(UPDATED_KEY, remoteUpdatedMs)
            return Reconcile.Adopt(merged.toString())
        }
        return if (lu > remoteUpdatedMs) Reconcile.Push(remotePayload(localJson), lu) else Reconcile.NoOp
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
        stripRemoved(stored)
        stored.put(UPDATED_KEY, nowMs)
        return stored.put("paper_account", acct).toString()
    }

    private fun parse(json: String?): JSONObject = try { stripRemoved(JSONObject(json ?: "{}")) } catch (t: Exception) { JSONObject() }
}
