package com.marketradar.app

import org.json.JSONObject

/** Active product scope. Never used to filter existing positions or historical evidence. */
object BnfScope {
    const val RETIRED = "INDEX_RETIRED_BNF_ONLY"
    val indices = listOf("BNF")

    /** The one authority that recommends, admits, notifies about and manages NEW Bank Nifty Paper entries (python module name). */
    const val ENTRY_AUTHORITY = "bnf_paper_entry_v1"
    const val LEGACY_ENTRY_REFUSAL = "BNF_AUTHORITY_OWNS_ENTRY"

    /** Whether any LEGACY path (index-authority single-leg Paper admission, its alerts) may open a new position. Always false;
     *  existing positions are managed by their own monitor and never read this. */
    fun legacyEntryEnabled(): Boolean = false
    fun permitsNew(index: String?) = index?.trim()?.uppercase() == "BNF"
    fun stripNiftyFields(value: JSONObject): JSONObject {
        val keys = value.keys().asSequence().toList()
        for (key in keys) if (key.lowercase().startsWith("nf") || key == "candle_nf") value.remove(key)
        return value
    }
}
