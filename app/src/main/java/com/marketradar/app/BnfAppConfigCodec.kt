package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * The step between PostgREST's `app_config?key=eq.K&select=value` response and the bytes handed to Python.
 *
 * Defect reproduced 2026-12-07: the previous code parsed the value and called `.toString()`. org.json prints a double
 * that is a whole number without ".0" (64500.0 -> 64500), so a sealed JSON OBJECT value did not survive the trip and its
 * hash no longer matched. The v2 artifact bundle therefore publishes its artifacts as one raw JSON STRING (`payload`)
 * whose SHA-256 sits beside it. A string value is returned byte-for-byte by [extractValue]; no number inside it is ever
 * parsed. Object values (legacy bundles) are still returned, re-serialised, and Python verifies what it receives.
 *
 * Pure JVM so the real code path is unit-tested with the real producer output.
 */
object BnfAppConfigCodec {
    /** The `value` of the first row, or null when absent/null. A JSON string is returned verbatim; anything else via toString(). */
    fun extractValue(responseJson: String): String? {
        val rows = JSONArray(responseJson)
        if (rows.length() == 0) return null
        val v = rows.getJSONObject(0).opt("value") ?: return null
        return when (v) {
            JSONObject.NULL -> null
            is String -> v
            else -> v.toString()
        }
    }
}
