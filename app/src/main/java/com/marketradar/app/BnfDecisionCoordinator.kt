package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * Single BNF Paper recommendation authority for the existing Trade card (Checkpoint 2, 2026-12-06).
 *
 * This is the ONE decision + position-lifecycle coordinator. It drives the Python authority
 * (`bnf_projection_v1` + `bnf_decision_plan_v1`) through their JSON bridges and never prices,
 * ranks or exits in Kotlin — all economics stay in the verified Python so the phone and the
 * review branch share one implementation.
 *
 * Owner rules wired here (2026-12-06):
 *  - Real is disabled. `admit_json` hard-codes real_enabled=false; this class never passes a
 *    real-mode flag and has no real-order path.
 *  - Manual Paper is untouched: this coordinator owns ONLY the `bnf_decision_v1` plan store,
 *    a different directory from the manual single-leg Paper store.
 *  - A legacy research-clock forecast MAY drive the recommendation (owner authorization), but a
 *    position is admitted or closed ONLY on fresh exact-contract BROKER_SNAPSHOT_V3 captures —
 *    enforced inside the Python bridges, not here.
 *  - Unattended exits: when the market is open and fresh V3 quotes exist, a monitor tick that
 *    returns EXIT for EXIT_STOP / EXIT_TARGET / EXIT_THESIS_INVALIDATED is closed automatically,
 *    including before 10:00 IST. 09:45 is a reassessment point, never a forced exit (the Python
 *    monitor has no 09:45 exit and this class adds none). With no valid quotes the plan stays
 *    EXIT_PENDING and is retried on the next tick; the durable exit intent is never lost.
 *
 * Compilation / wiring note: this file is self-contained and depends only on [PyBridge] (a thin
 * Chaquopy seam), [Clock], [Market] and [Sink] callbacks that MarketWatchService supplies, plus
 * org.json. It has NOT been compiled in the review environment (no Android SDK); the signed
 * release workflow is the compile gate. The exact call sites to add in MarketWatchService /
 * MainActivity / SupabaseClient are listed in docs/bnf_paper_candidate/CP2_INTEGRATION.md.
 */
class BnfDecisionCoordinator(
    /** Absolute path of the Python plan store (filesDir/bnf_decision_v1). Created by Python on first write. */
    private val storeDir: String,
    private val py: PyBridge,
    private val clock: Clock,
    private val market: Market,
    private val sink: Sink,
) {
    companion object {
        const val PROJECTION_MODULE = "bnf_projection_v1"
        const val PLAN_MODULE = "bnf_decision_plan_v1"
        const val STORE_DIR_NAME = "bnf_decision_v1"
        // Shared Chaquopy timeout key: a stuck Python call holds the GIL, so one key is correct.
        const val PY_KEY = "bnf_paper.coordinator"
        const val PY_TIMEOUT_MS = 90_000L
        val UNATTENDED_TRIGGERS = setOf("EXIT_STOP", "EXIT_TARGET", "EXIT_THESIS_INVALIDATED")
        val EXIT_ACTIONS = setOf("EXIT", "EXIT_PENDING")
    }

    /** Thin seam over Chaquopy so the coordinator stays testable and SDK-free. Returns the bridge's JSON string. */
    interface PyBridge {
        /** Python.getInstance().getModule(module).callAttr(fn, *args).toString(), wrapped in PyTimeout. Null on timeout. */
        fun call(module: String, fn: String, vararg args: Any?): String?
    }

    interface Clock { fun nowMs(): Long }

    interface Market {
        /** NSE cash/F&O session open with fresh data available right now (coordinator does not hard-code hours). */
        fun isOpenWithFreshQuotes(nowMs: Long): Boolean
        /** Owner authorization flag for unattended managed Paper exits. Defaults off until the owner enables it. */
        fun unattendedExitsEnabled(): Boolean
        /** Worst-case rupee exposure of positions OUTSIDE this store (legacy / manual Paper); must be explicit. */
        fun externalOpenWorstCaseRupees(): Double?
    }

    interface Sink {
        /** Render the one BNF Trade card (ENTER / WAIT) in the existing card slot via the WebView bridge. */
        fun renderTradeCard(decision: JSONObject)
        /** Persist the decision / admission / close under one decision_id to Supabase trades_v2 (idempotent upsert). */
        fun persist(kind: String, decisionId: String, body: JSONObject)
        /** Fresh exact-contract V3 broker captures ({meta, body} records) for the given instrument keys, or [] if none. */
        fun capturesFor(instrumentKeys: List<String>, nowMs: Long): JSONArray
    }

    private fun bridge(module: String, fn: String, vararg args: Any?): String {
        val out = py.call(module, fn, *args)
            ?: throw IllegalStateException("BNF_PY_TIMEOUT:$module.$fn")
        return out
    }

    /**
     * Produce the single BNF recommendation from already-fitted causal artifacts and current V3 states, render the
     * Trade card and persist the decision. Research-clock artifacts are permitted to drive the recommendation
     * (owner authorization); admission still requires V3 and is a separate, explicit step.
     */
    fun decideAndRender(projectionRequest: JSONObject): JSONObject {
        projectionRequest.put("allow_research_clock_forecast_artifacts", true)
        val decisionResult = JSONObject(bridge(PROJECTION_MODULE, "project_json", projectionRequest.toString()))
        val decision = decisionResult.getJSONObject("decision")
        runCatching { sink.renderTradeCard(decision) }
        runCatching { sink.persist("decision", decision.getString("decision_id"), decision) }
        return decisionResult
    }

    /**
     * Admit an ENTER decision as a Paper position from fresh V3 captures. Idempotent by decision_id (a repeat returns
     * ALREADY_ADMITTED). Returns the admission result, or a refusal JSON ({error}) that leaves nothing stored.
     */
    fun admit(decision: JSONObject, externalOpenWorstCaseRupees: Double?): JSONObject {
        if (decision.optString("action") != "ENTER") {
            return JSONObject().put("status", "SKIPPED_NOT_ENTER")
        }
        if (externalOpenWorstCaseRupees == null) {
            // The portfolio budget must include positions outside this store; never guess it.
            return JSONObject().put("status", "REFUSED").put("reason", "EXTERNAL_OPEN_RISK_UNSET")
        }
        val keys = instrumentKeys(decision.getJSONObject("exit_contract"))
        val now = clock.nowMs()
        val req = JSONObject()
            .put("decision", decision)
            .put("captures", sink.capturesFor(keys, now))
            .put("external_open_risk_rupees", externalOpenWorstCaseRupees)
        val res = callOrError(PLAN_MODULE, "admit_json", storeDir, req.toString(), now)
        if (res.optString("status") == "ADMITTED") {
            runCatching { sink.persist("admission", decision.getString("decision_id"), res) }
        }
        return res
    }

    /**
     * One 5-minute monitor + unattended-exit pass over every open / exit-pending Paper plan. For each plan it builds
     * current states from fresh V3 captures in Python, evaluates stop / target / thesis-invalidation / deadline, and
     * — when the owner has enabled unattended exits and the market is open with valid quotes — executes the paired
     * close. Returns one summary row per plan. Never closes a single leg of a spread; a plan with no valid quotes
     * stays EXIT_PENDING.
     */
    fun monitorTick(rate: Double?, rateProvenance: String?, scenarioSetByPlan: Map<String, JSONObject>): JSONArray {
        val now = clock.nowMs()
        val open = JSONObject(bridge(PLAN_MODULE, "quote_targets_json", storeDir)).optJSONArray("plans") ?: JSONArray()
        val summary = JSONArray()
        val marketOpen = market.isOpenWithFreshQuotes(now)
        val unattended = market.unattendedExitsEnabled()
        for (i in 0 until open.length()) {
            val plan = open.getJSONObject(i)
            val planId = plan.getString("plan_id")
            val keys = mutableListOf<String>()
            val arr = plan.optJSONArray("instrument_keys") ?: JSONArray()
            for (j in 0 until arr.length()) keys.add(arr.getString(j))
            val captures = sink.capturesFor(keys, now)
            val monReq = JSONObject().put("plan_id", planId).put("captures", captures)
            if (rate != null) monReq.put("rate", rate)
            if (rateProvenance != null) monReq.put("rate_provenance", rateProvenance)
            scenarioSetByPlan[planId]?.let { monReq.put("scenario_set", it) }
            val mon = callOrError(PLAN_MODULE, "monitor_captures_json", storeDir, monReq.toString(), now)
            val row = JSONObject().put("plan_id", planId).put("monitor", mon)

            val action = mon.optString("action")
            val trigger = mon.optString("trigger")
            if (action == "EXIT" && trigger in UNATTENDED_TRIGGERS && unattended && marketOpen) {
                val closeReq = JSONObject()
                    .put("plan_id", planId).put("close_id", "coord_${planId}_$now")
                    .put("trigger", trigger).put("captures", captures)
                val closed = callOrError(PLAN_MODULE, "close_json", storeDir, closeReq.toString(), now)
                row.put("close", closed)
                if (closed.optString("status") == "CLOSED") {
                    runCatching { sink.persist("close", planId, closed) }
                }
                // status != CLOSED (EXIT_PENDING) keeps the durable intent; retried next tick.
            } else if (action == "EXIT" && trigger in UNATTENDED_TRIGGERS) {
                row.put("deferred", if (!unattended) "UNATTENDED_EXITS_DISABLED" else "MARKET_CLOSED_OR_NO_FRESH_QUOTES")
            }
            summary.put(row)
        }
        return summary
    }

    /** Restart recovery: verify the hash chain and re-arm EXIT_PENDING / SETTLEMENT_PENDING plans on this clock. */
    fun recover(): JSONObject = JSONObject(bridge(PLAN_MODULE, "recover_json", storeDir, clock.nowMs()))

    private fun instrumentKeys(exitContract: JSONObject): List<String> {
        val legs = exitContract.getJSONArray("legs")
        return (0 until legs.length()).map { legs.getJSONObject(it).getString("instrument_key") }
    }

    /** Invoke a bridge, turning a Python refusal (raised exception surfaced as text) into a structured JSON result. */
    private fun callOrError(module: String, fn: String, vararg args: Any?): JSONObject = try {
        JSONObject(bridge(module, fn, *args))
    } catch (t: Throwable) {
        // Catch Throwable, not Exception: a Python/JNI error (or OOM on a large payload) must not abort the poll
        // or the WebView bridge (known-issue #9). The plan store's own locking keeps it consistent.
        JSONObject().put("status", "ERROR").put("error", t.message ?: t.javaClass.simpleName)
    }
}
