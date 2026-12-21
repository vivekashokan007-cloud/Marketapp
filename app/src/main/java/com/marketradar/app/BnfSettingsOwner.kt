package com.marketradar.app

import android.content.SharedPreferences
import org.json.JSONObject

/**
 * Which signed-in account the CURRENT owner settings (rate, loss limits, Paper account, switches) belong to.
 *
 * The settings live in one SharedPreferences slot ([BnfPaperAndroidWiring.PREF_SETTINGS]). Before this existed, the WebView bridge's Save and Reset
 * wrote that slot without asking whose it was, and only the next poll's owner binding moved settings between accounts. So a save made after the
 * account changed but before a poll would have landed in the previous account's slot, and a sync could push one account's limits under another's
 * session. Every write and every push of settings now goes through [bind] first.
 *
 * Pure SharedPreferences logic (no network, no Python, no Keystore): safe on the bridge thread and unit-tested on the JVM.
 *  - no session (owner == null): nothing changes. A save is kept locally, exactly as before; nothing is pushed anywhere.
 *  - first binding (no marker yet): the existing record is ADOPTED unchanged for this account (a single-owner phone from before this release keeps its
 *    Paper account, its original as_of timestamp, its rate and limits). Nothing is copied, rewritten or deleted.
 *  - same account: nothing.
 *  - a different account: the outgoing account's record is kept under its own key and the incoming account's own record (or a blank one, which the
 *    next reconcile fills from that account's remote record) is put in place. Never merged.
 */
object BnfSettingsOwner {
    const val PREF_OWNER = "bnf_paper_settings_owner"

    sealed class Bind {
        object NoSession : Bind()
        object Unchanged : Bind()
        data class FirstBind(val owner: String) : Bind()
        data class Switched(val from: String, val to: String) : Bind()
    }

    fun markerOf(prefs: SharedPreferences): String? = prefs.getString(PREF_OWNER, null)?.takeIf { it.isNotBlank() }

    /** One atomic commit. [hint] is the previous owner as the Python binding saw it, used only when no marker exists yet. */
    fun bind(prefs: SharedPreferences, owner: String?, hint: String? = null): Bind {
        if (owner.isNullOrBlank()) return Bind.NoSession
        val marker = markerOf(prefs) ?: hint?.takeIf { it.isNotBlank() && it != owner }
        if (marker == owner) { if (markerOf(prefs) == null) prefs.edit().putString(PREF_OWNER, owner).commit(); return Bind.Unchanged }
        val ed = prefs.edit()
        if (marker == null) {
            ed.putString(PREF_OWNER, owner).commit()
            return Bind.FirstBind(owner)
        }
        val key = BnfPaperAndroidWiring.PREF_SETTINGS
        val cur = prefs.getString(key, null)
        if (!cur.isNullOrBlank()) ed.putString(key + "__" + marker, cur)
        val mine = prefs.getString(key + "__" + owner, null)
        if (mine.isNullOrBlank()) ed.remove(key) else ed.putString(key, mine)
        ed.putString(PREF_OWNER, owner)
        ed.commit()
        return Bind.Switched(marker, owner)
    }

    /** The bridge's Save: bind to the cached account first, then merge. Returns the stored JSON, or null when it could not be stored. */
    fun save(prefs: SharedPreferences, owner: String?, incomingJson: String, nowMs: Long): String? {
        bind(prefs, owner)
        val merged = BnfPaperSettings.merge(prefs.getString(BnfPaperAndroidWiring.PREF_SETTINGS, null), incomingJson, nowMs)
        return if (prefs.edit().putString(BnfPaperAndroidWiring.PREF_SETTINGS, merged).commit()) merged else null
    }

    /** The bridge's explicit Paper-account reset: bind first, then restate. Returns the stored JSON, or null (invalid balance / not stored). */
    fun reset(prefs: SharedPreferences, owner: String?, balanceRupees: Double, nowMs: Long): String? {
        bind(prefs, owner)
        val next = BnfPaperSettings.reset(prefs.getString(BnfPaperAndroidWiring.PREF_SETTINGS, null), balanceRupees, nowMs) ?: return null
        return if (prefs.edit().putString(BnfPaperAndroidWiring.PREF_SETTINGS, next).commit()) next else null
    }

    /** True when the stored record may be pushed under [owner]'s session: the marker names exactly that account (call [bind] first). */
    fun mayPush(prefs: SharedPreferences, owner: String): Boolean = markerOf(prefs) == owner

    @Suppress("unused") internal fun describe(prefs: SharedPreferences) = JSONObject().put("owner", markerOf(prefs) ?: JSONObject.NULL).toString()
}
