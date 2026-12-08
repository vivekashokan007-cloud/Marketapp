package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject

/**
 * Thin Android driver for the single BNF Paper authority.
 *
 * ALL decision, admission, monitoring and exit logic lives in the verified Python
 * (`bnf_paper_entry_v1.cycle_json`). Kotlin does exactly four things:
 *   1. calls the Python cycle once per poll tick with the owner's settings and the current clock;
 *   2. raises each decision / admission / exit / close notification exactly once;
 *   3. flushes the Python-side durable outbox to Supabase, acknowledging a row only after a confirmed send, so a
 *      failed send is retried (never dropped) and a retry is idempotent (the server upsert is keyed the same way);
 *   4. exposes the single card the Trade screen renders (Python writes it atomically; NativeBridge reads the file).
 *
 * Owner rules this class does not weaken (they are enforced in Python and covered by its tests): Real is disabled,
 * manual Paper is a separate store, fills use fresh exact-contract V3 quotes only, no naked short, one decision id.
 *
 * It has no Android dependency, so it compiles and is unit-tested on the plain JVM against the REAL Python.
 */
class BnfDecisionCoordinator(
    private val filesDir: String,
    private val py: PyBridge,
    private val clock: Clock,
    private val settings: SettingsSource,
    private val notifier: Notifier,
    private val sender: RowSender,
    private val log: (String) -> Unit = {},
    private val margin: MarginProvider? = null,
    private val artifacts: ArtifactSource? = null,
    private val quotes: QuoteRefresher? = null,
    private val funds: FundsProvider? = null,
    private val events: EventSource? = null,
    private val restorePageSize: Int = RESTORE_PAGE,
    private val settingsSync: SettingsSync? = null,
    private val admissions: AdmissionSender? = null,
    private val owner: OwnerSource? = null,
    private val storedEvents: StoredEventSource? = null,
    private val lookup: AdmissionLookup? = null,
    private val keysetEvents: KeysetEventSource? = null,
) {
    companion object {
        const val ENTRY_MODULE = "bnf_paper_entry_v1"
        const val OUTBOX_MODULE = "bnf_sync_outbox_v1"
        /** One Chaquopy timeout key: a stuck Python call holds the GIL, so a single key is correct (see PyTimeout). */
        const val PY_KEY = "bnf_paper.cycle"
        const val PY_TIMEOUT_MS = 90_000L
        const val MAX_ROWS_PER_FLUSH = 25
        const val OWNER_MODULE = "bnf_owner_scope_v1"
        const val RESTORE_MODULE = "bnf_paper_restore_v1"
        const val RESTORE_PAGE = 200
        const val MAX_RESTORE_PAGES = 100
        const val RESTORE_PAGE_ATTEMPTS = 3
    }

    /** Seam over Chaquopy (`PyTimeout.callWithTimeout` + `getModule(m).callAttr(fn, *args).toString()`); null on timeout. */
    fun interface PyBridge { fun call(module: String, fn: String, vararg args: Any?): String? }
    fun interface Clock { fun nowMs(): Long }
    /** The owner's settings JSON (rate, budgets, switches). Missing keys are reported by Python as named WAIT reasons. */
    fun interface SettingsSource { fun json(): String }
    /** Raises a notification; returns true if it was posted. `key` makes it once-only across ticks and restarts. */
    interface Notifier {
        fun alreadySent(key: String): Boolean
        fun send(key: String, title: String, body: String, type: String): Boolean
    }
    /** The server's answer to one admission delivered through its atomic bnf_admit(). status: ok (body is the JSON verdict) | auth_expired |
     *  network | error. A verdict of REJECTED/CONFLICT is NOT a transport failure: Python records it on the plan. */
    data class AdmissionResponse(val status: String, val body: String? = null, val detail: String? = null)
    fun interface AdmissionSender { fun admit(row: JSONObject): AdmissionResponse }
    /** The raw page `[{"payload":{...}}]` the owner's database holds for (decision, kind), or null when it cannot be read. Used to reconcile an
     *  immutable-payload refusal against what is ACTUALLY stored (never against a guess). */
    fun interface StoredEventSource { fun fetch(decisionId: String, kind: String): String? }

    /** Did the server COMMIT this admission operation (reservation by operation id)? ok+found | ok+absent | network | error. Resolves a request whose
     *  response was lost: a committed admission IS a position, an uncommitted one past expiry is void. */
    data class LookupResult(val status: String, val found: Boolean = false)
    fun interface AdmissionLookup { fun find(operationId: String): LookupResult }

    /** The signed-in account. onSwitched lets the host move per-account settings aside when the account changes. */
    interface OwnerSource {
        fun ownerId(): String?
        fun onSwitched(from: String?, to: String)
    }

    /** Sends one outbox row to Supabase. Returns true only on a confirmed success; throws or returns false otherwise. */
    fun interface RowSender { fun send(row: JSONObject): Boolean }

    /** Fetches ONE hedged-structure margin quote from the broker for a target {candidate_id, quantity, legs[]}. Returns the
     *  evidence row {required_margin_rupees, includes_debit, as_of_ms, source} or null when unavailable (never a guess). */
    fun interface MarginProvider { fun fetch(target: JSONObject, nowMs: Long): JSONObject? }
    /** Returns the dated artifact bundle JSON for a session date (yyyy-MM-dd), or null when none is published/reachable. */
    fun interface ArtifactSource { fun fetch(sessionDate: String): String? }

    /** Fetches FRESH executable V3 quotes for the exact keys and stores them where the Python authority reads captures. Returns
     *  true only if a capture was stored. Never throws into the caller's flow. */
    fun interface QuoteRefresher { fun refresh(keys: List<String>): Boolean }
    /** Refreshes the stored broker funds (read-only, bounded). Called from background steps, never from construction. */
    fun interface FundsProvider { fun refresh(nowMs: Long) }

    /** One page of the SIGNED-IN OWNER's remote lifecycle events ({decision_id, kind, payload}), ordered (decision_id, kind). status is
     *  "ok" only for a successful authenticated read; "no_session" (no user JWT -- an anonymous read would be silently EMPTY under the
     *  owner-scoped policy and must never be taken for "nothing remote"), "auth_expired", "network" or "error" otherwise.
     *  [rowsJson] is the RAW response text and is never parsed here: only Python parses it, so floats stay floats (see apply_pages_json). */
    /** Reconciles the owner's settings + Paper account with the owner-scoped remote record (push / adopt / nothing). Never throws into a poll. */
    fun interface SettingsSync { fun reconcile(nowMs: Long) }
    data class EventPage(val status: String, val rowsJson: String = "[]", val count: Int = 0, val detail: String? = null)
    fun interface EventSource { fun page(offset: Int, limit: Int): EventPage }

    /** Position of a lifecycle event in the server's (decision_id, kind) order. */
    data class EventKey(val decisionId: String, val kind: String)
    /** One keyset page. [last] is the key of the final row (the next page starts strictly after it); [rowsJson] is raw server text, never re-parsed here. */
    data class KeysetPage(val status: String, val rowsJson: String = "[]", val count: Int = 0, val last: EventKey? = null, val detail: String? = null)
    /** The server's commit-safe snapshot cursor (bnf_sync_cursor = snapshot xmin): every transaction with a smaller id has finished. */
    data class Watermark(val status: String, val value: Long? = null, val detail: String? = null)

    /**
     * Restore source with a CONSISTENT read. Offset paging can skip or repeat rows when another device writes during the read (the offsets shift);
     * this reads strictly after the previous page's last (decision_id, kind) key, so a concurrent insert cannot move a row across a page boundary,
     * and a final TAIL pass (`sinceTxid` = the watermark taken BEFORE the scan) picks up every row written by a transaction that was still open at
     * the start. A row committed before the start is present for the whole scan; a row committed after it carries txid >= watermark and is in the tail.
     */
    interface KeysetEventSource {
        fun watermark(): Watermark
        fun page(after: EventKey?, sinceTxid: Long?, limit: Int): KeysetPage
    }
    data class RestoreOutcome(val attempted: Boolean, val complete: Boolean, val reason: String?, val rows: Int, val summary: JSONObject?)

    data class CycleOutcome(val ok: Boolean, val state: String?, val decisionId: String?, val events: List<String>,
                            val error: String?, val raw: JSONObject?)
    data class FlushOutcome(val sent: Int, val failed: Int, val remaining: Int, val corrupt: Int)

    private fun callPy(module: String, fn: String, vararg args: Any?): String =
        py.call(module, fn, *args) ?: throw IllegalStateException("BNF_PY_TIMEOUT:$module.$fn")

    /** One poll tick. Never throws: a Python/JNI error (or an OOM on a large payload) is a reported failure, not a
     *  crashed poll -- catching Throwable on purpose (known-issue #9). */
    fun onPoll(): CycleOutcome = try {
        bindOwner()                            // FIRST: another account's plans/unsent events must never be seen, managed or delivered here
        try { settingsSync?.reconcile(clock.nowMs()) } catch (t: Throwable) { log("BNF_SETTINGS_SYNC_FAILED ${t.javaClass.simpleName}") }
        ensureRestored()                       // BEFORE any recommendation: an empty cache must learn what the owner already holds
        prepareInputs()
        val raw = JSONObject(callPy(ENTRY_MODULE, "cycle_json", filesDir, settings.json(), clock.nowMs()))
        val card = raw.optJSONObject("card")
        val decisionId = raw.optString("decision_id").ifEmpty { null }
        val events = raw.optJSONArray("events").toStrings()
        events.forEach { notifyEvent(it, card) }
        log("BNF_CYCLE state=${card?.optString("state")} decision=$decisionId events=$events " +
            "elapsed_ms=${raw.optJSONObject("counts")?.optInt("elapsed_ms", -1)} replayed=${raw.optBoolean("replayed")}")
        CycleOutcome(true, card?.optString("state"), decisionId, events, null, raw)
    } catch (t: Throwable) {
        log("BNF_CYCLE_FAILED ${t.javaClass.simpleName}: ${t.message}")
        CycleOutcome(false, null, null, emptyList(), t.message ?: t.javaClass.simpleName, null)
    }

    /** Keeps one account's local BNF stores apart from another's (moves, never merges). A refused/unknown owner changes nothing. */
    fun bindOwner(): String? {
        val src = owner ?: return null
        return try {
            val id = src.ownerId() ?: return null
            val r = JSONObject(callPy(OWNER_MODULE, "bind_json", filesDir, id, clock.nowMs()))
            if (r.optString("status") == "SWITCHED") {
                log("BNF_OWNER_SWITCHED stores_moved=${r.optJSONArray("moved")?.length() ?: 0}")
                src.onSwitched(r.optString("previous_owner_id").ifEmpty { null }, id)
            }
            r.optString("status")
        } catch (t: Throwable) { log("BNF_OWNER_BIND_FAILED ${t.javaClass.simpleName}"); null }
    }

    /** Restore gate + reconcile, driven by Python's own state (backoff, attempts, completion). Never throws. */
    fun ensureRestored(): RestoreOutcome {
        if (events == null && keysetEvents == null) return RestoreOutcome(false, false, "NO_EVENT_SOURCE", 0, null)
        return try {
            val now = clock.nowMs()
            val st = JSONObject(callPy(RESTORE_MODULE, "status_json", filesDir, now))
            if (!st.optBoolean("needed")) RestoreOutcome(false, st.optString("state") == "COMPLETE", null, 0, null)
            else if (keysetEvents != null) restoreKeyset(keysetEvents, now)      // production: consistent keyset + tail read
            else restoreFromRemote(events!!, now)
        } catch (t: Throwable) {
            log("BNF_RESTORE_FAILED ${t.javaClass.simpleName}: ${t.message}")
            RestoreOutcome(true, false, "EXCEPTION_" + t.javaClass.simpleName, 0, null)
        }
    }

    private fun failRestore(status: String, detail: String?, offsetLabel: String, rows: Int, now: Long): RestoreOutcome {
        callPy(RESTORE_MODULE, "record_failure_json", filesDir, status.uppercase() + (detail?.let { ":$it" } ?: ""), now)
        log("BNF_RESTORE_PAGE_FAILED status=$status $offsetLabel")
        return RestoreOutcome(true, false, status, rows, null)
    }

    /** Keyset restore: watermark -> full scan (keyset pages) -> tail (txid >= watermark) -> ONE Python apply over every page. Any failed or truncated
     *  step records a backed-off failure and leaves the gate CLOSED for an empty cache; only a completely read result completes it. */
    private fun restoreKeyset(src: KeysetEventSource, now: Long): RestoreOutcome {
        var wm = Watermark("error", detail = "NOT_ATTEMPTED")
        for (attempt in 1..RESTORE_PAGE_ATTEMPTS) {
            wm = try { src.watermark() } catch (t: Throwable) { Watermark("error", detail = t.javaClass.simpleName) }
            if (wm.status == "ok" || wm.status == "no_session" || wm.status == "auth_expired") break
        }
        val since = wm.value
        if (wm.status != "ok" || since == null) return failRestore(if (wm.status == "ok") "error" else wm.status, wm.detail ?: "WATERMARK_UNAVAILABLE", "stage=watermark", 0, now)
        val pages = JSONArray()
        var total = 0
        for ((label, sinceTxid) in listOf("scan" to null, "tail" to since)) {
            var after: EventKey? = null
            var done = false
            for (page in 0 until MAX_RESTORE_PAGES) {
                var p = KeysetPage("error", detail = "NOT_ATTEMPTED")
                for (attempt in 1..RESTORE_PAGE_ATTEMPTS) {
                    p = try { src.page(after, sinceTxid, restorePageSize) } catch (t: Throwable) { KeysetPage("error", detail = t.javaClass.simpleName) }
                    if (p.status == "ok" || p.status == "no_session" || p.status == "auth_expired") break
                }
                if (p.status != "ok") return failRestore(p.status, p.detail, "stage=$label after=${after?.decisionId}/${after?.kind}", total, now)
                pages.put(p.rowsJson)
                total += p.count
                if (p.count < restorePageSize) { done = true; break }
                after = p.last ?: return failRestore("error", "LAST_KEY_MISSING", "stage=$label", total, now)
            }
            if (!done) {
                callPy(RESTORE_MODULE, "record_failure_json", filesDir, "TRUNCATED_AT_${MAX_RESTORE_PAGES}_PAGES", now)
                return RestoreOutcome(true, false, "TRUNCATED", total, null)
            }
        }
        val summary = JSONObject(callPy(RESTORE_MODULE, "apply_pages_json", filesDir, pages.toString(), now))
        if (summary.optString("status") != "OK") return failRestore("error", summary.optString("reason", "APPLY_REFUSED"), "stage=apply", total, now)
        try { callPy(ENTRY_MODULE, "refresh_card_json", filesDir, now) } catch (_: Throwable) { }
        log("BNF_RESTORE keyset rows=$total watermark=$since restored=${summary.optJSONArray("restored")?.length()} advanced=${summary.optJSONArray("advanced")?.length()} " +
            "refused=${summary.optJSONObject("refused")?.length()}")
        return RestoreOutcome(true, summary.optString("status") == "OK", summary.optString("reason").ifEmpty { null }, total, summary)
    }

    /** Owner-scoped, paged, retried readback -> Python restore/forward-reconcile. A failed or truncated read records a backed-off failure
     *  and leaves the gate CLOSED for an empty cache; only a fully read (even if zero-row) authenticated result completes it. */
    private fun restoreFromRemote(src: EventSource, now: Long): RestoreOutcome {
        val pages = JSONArray()
        var total = 0
        var offset = 0
        for (page in 0 until MAX_RESTORE_PAGES) {
            var p = EventPage("error", detail = "NOT_ATTEMPTED")
            for (attempt in 1..RESTORE_PAGE_ATTEMPTS) {
                p = try { src.page(offset, restorePageSize) } catch (t: Throwable) { EventPage("error", detail = t.javaClass.simpleName) }
                if (p.status == "ok" || p.status == "no_session" || p.status == "auth_expired") break      // retrying these cannot help
            }
            if (p.status != "ok") {
                callPy(RESTORE_MODULE, "record_failure_json", filesDir, p.status.uppercase() + (p.detail?.let { ":$it" } ?: ""), now)
                log("BNF_RESTORE_PAGE_FAILED status=${p.status} offset=$offset")
                return RestoreOutcome(true, false, p.status, total, null)
            }
            pages.put(p.rowsJson)
            total += p.count
            if (p.count < restorePageSize) {
                val summary = JSONObject(callPy(RESTORE_MODULE, "apply_pages_json", filesDir, pages.toString(), now))
                // a restore can confirm/open/void plans: the screen follows at once, not at the next 5-minute poll
                try { callPy(ENTRY_MODULE, "refresh_card_json", filesDir, now) } catch (_: Throwable) { }
                log("BNF_RESTORE rows=$total restored=${summary.optJSONArray("restored")?.length()} advanced=${summary.optJSONArray("advanced")?.length()} " +
                    "refused=${summary.optJSONObject("refused")?.length()}")
                return RestoreOutcome(true, summary.optString("status") == "OK", summary.optString("reason").ifEmpty { null }, total, summary)
            }
            offset += restorePageSize
        }
        callPy(RESTORE_MODULE, "record_failure_json", filesDir, "TRUNCATED_AT_${MAX_RESTORE_PAGES}_PAGES", now)
        return RestoreOutcome(true, false, "TRUNCATED", total, null)
    }

    private fun sessionDate(nowMs: Long): String =
        java.time.Instant.ofEpochMilli(nowMs).atZone(java.time.ZoneId.of("Asia/Kolkata")).toLocalDate().toString()

    /** Before each cycle: install today's artifact bundle if it is not yet installed, and fetch the hedged margin quotes the
     *  previous poll said it lacked (so the evidence is seconds old when this poll uses it). Failures only log: a missing
     *  input surfaces as a named WAIT reason from Python, never as a guessed value. */
    fun prepareInputs() {
        try { funds?.refresh(clock.nowMs()) } catch (t: Throwable) { log("BNF_FUNDS_REFRESH_FAILED ${t.javaClass.simpleName}") }
        val now = clock.nowMs()
        try {
            val session = sessionDate(now)
            val src = artifacts
            if (src != null && !callPy(ENTRY_MODULE, "artifacts_installed", filesDir, session).toBoolean()) {
                src.fetch(session)?.let { bundle ->
                    log("BNF_ARTIFACT_INSTALL " + callPy(ENTRY_MODULE, "install_artifact_bundle_json", filesDir, bundle, now).take(300))
                }
            }
        } catch (t: Throwable) { log("BNF_ARTIFACT_INSTALL_FAILED ${t.javaClass.simpleName}: ${t.message}") }
        try { refreshMargins(JSONArray(callPy(ENTRY_MODULE, "margin_targets_json", filesDir)), now) }
        catch (t: Throwable) { log("BNF_MARGIN_PREPARE_FAILED ${t.javaClass.simpleName}: ${t.message}") }
    }

    private fun refreshMargins(targets: JSONArray, now: Long) {
        val provider = margin ?: return
        val rows = JSONObject()
        for (i in 0 until targets.length()) {
            val t = targets.getJSONObject(i)
            val row = try { provider.fetch(t, now) } catch (e: Exception) { null }
            if (row != null) rows.put(t.getString("candidate_id"), row)
        }
        if (rows.length() > 0) log("BNF_MARGIN_INGEST " + callPy(ENTRY_MODULE, "ingest_margin_evidence_json", filesDir, rows.toString(), now))
    }

    /** The Trade-card tap: bound to the decision id + legs signature the owner saw. Margin for a hedged structure is
     *  re-fetched first (Python refuses a stale one). Never throws; the result is the ledger entry as JSON. */
    fun requestAdmission(decisionId: String, legsSignature: String): String = try {
        val now = clock.nowMs()
        val target = callPy(ENTRY_MODULE, "margin_target_for_decision_json", filesDir, decisionId)
        if (target != "null") refreshMargins(JSONArray().put(JSONObject(target)), now)
        val req = JSONObject().put("decision_id", decisionId).put("legs_signature", legsSignature).toString()
        val raw = JSONObject(callPy(ENTRY_MODULE, "admit_request_json", filesDir, settings.json(), req, now))
        val events = raw.optJSONArray("events").toStrings()
        events.forEach { notifyEvent(it, null) }
        flushOutbox()
        log("BNF_ADMIT_REQUEST ${raw.optJSONObject("request")?.optString("status")} decision=$decisionId")
        raw.toString()
    } catch (t: Throwable) {
        log("BNF_ADMIT_REQUEST_FAILED ${t.javaClass.simpleName}: ${t.message}")
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.message ?: t.javaClass.simpleName))
            .put("events", JSONArray()).toString()
    }

    // ------------------------------------------------------------------ responsive tap / close (bridge thread vs worker)
    private fun keysOf(json: String): List<String> = JSONArray(json).let { a -> (0 until a.length()).map { a.getString(it) } }

    /** BRIDGE THREAD: durable registration only (no network). The result is PENDING; processing happens on a worker. */
    fun registerAdmission(decisionId: String, legsSignature: String): String = try {
        val req = JSONObject().put("decision_id", decisionId).put("legs_signature", legsSignature).toString()
        callPy(ENTRY_MODULE, "admit_register_json", filesDir, req, clock.nowMs())
    } catch (t: Throwable) {
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.message ?: t.javaClass.simpleName)).toString()
    }

    /** WORKER: refresh funds, FRESH quotes for the selected exact legs and the hedged margin, THEN attempt the one admission.
     *  A changed recommendation or an elapsed decision ends the request with a precise reason; it never admits another trade. */
    fun processAdmission(decisionId: String): String = try {
        val now = clock.nowMs()
        try { funds?.refresh(now) } catch (t: Throwable) { log("BNF_FUNDS_REFRESH_FAILED ${t.javaClass.simpleName}") }
        val keys = keysOf(callPy(ENTRY_MODULE, "decision_keys_json", filesDir, decisionId))
        val fetched = try { keys.isNotEmpty() && quotes?.refresh(keys) == true } catch (t: Throwable) { false }
        val target = callPy(ENTRY_MODULE, "margin_target_for_decision_json", filesDir, decisionId)
        if (target != "null") refreshMargins(JSONArray().put(JSONObject(target)), now)
        val at = clock.nowMs()                                                    // processing time is AFTER the refreshes
        val raw = JSONObject(callPy(ENTRY_MODULE, "admit_process_json", filesDir, settings.json(), decisionId, at))
        raw.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
        flushOutbox()
        log("BNF_ADMIT_PROCESSED ${raw.optJSONObject("request")?.optString("status")} fresh_quotes=$fetched decision=$decisionId")
        raw.put("fresh_quotes", fetched).toString()
    } catch (t: Throwable) {
        log("BNF_ADMIT_PROCESS_FAILED ${t.javaClass.simpleName}: ${t.message}")
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.message ?: t.javaClass.simpleName)).toString()
    }

    fun registerClose(planId: String): String = try {
        callPy(ENTRY_MODULE, "close_register_json", filesDir, planId, clock.nowMs())
    } catch (t: Throwable) {
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.message ?: t.javaClass.simpleName)).toString()
    }

    /** WORKER: fresh quotes for the position's exact legs, then the close attempt (a spread leg without a quote stays pending). */
    fun processClose(planId: String): String = try {
        val keys = keysOf(callPy(ENTRY_MODULE, "plan_keys_json", filesDir, planId))
        val fetched = try { keys.isNotEmpty() && quotes?.refresh(keys) == true } catch (t: Throwable) { false }
        val raw = JSONObject(callPy(ENTRY_MODULE, "request_close_json", filesDir, settings.json(), planId, clock.nowMs()))
        raw.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
        flushOutbox()
        log("BNF_CLOSE_PROCESSED ${raw.optJSONObject("request")?.optString("status")} fresh_quotes=$fetched plan=$planId")
        raw.put("fresh_quotes", fetched).toString()
    } catch (t: Throwable) {
        log("BNF_CLOSE_PROCESS_FAILED ${t.javaClass.simpleName}: ${t.message}")
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.message ?: t.javaClass.simpleName)).toString()
    }

    /** Owner-entered OFFICIAL final settlement value (read from NSE's publication). The poll books it, exactly once. */
    fun recordSettlementValue(expiry: String, value: Double, sourceRef: String): String = try {
        val now = clock.nowMs()
        val v = JSONObject().put("expiry", expiry).put("value", value).put("published_ms", now)
            .put("source", "OWNER_ENTERED_FROM_NSE_PUBLICATION").put("source_ref", sourceRef.take(200)).toString()
        callPy(ENTRY_MODULE, "ingest_settlement_value_json", filesDir, v, now)
    } catch (t: Throwable) {
        JSONObject().put("stored", false).put("reason", "ERROR_${t.javaClass.simpleName}").toString()
    }

    /** Event strings are "kind:decision_id" (decision | admission | exit_intent | close). */
    private fun notifyEvent(event: String, card: JSONObject?) {
        val kind = event.substringBefore(':')
        val id = event.substringAfter(':', "")
        val structure = card?.optJSONArray("legs")?.toStrings()?.joinToString(" / ") ?: ""
        val (title, body, type) = when (kind) {
            "decision" -> Triple("BNF Paper: new recommendation", "$structure (decision $id)", "entry")
            "admission_requested" -> return          // a request is NOT a position: nothing is announced until the server accepts it
            "admission" -> Triple("BNF Paper position opened", "Decision $id accepted by the server; admitted on fresh V3 fills", "update")
            "exit_intent" -> Triple("BNF Paper exit triggered", "Plan $id: exit trigger recorded", "warning")
            "close" -> Triple("BNF Paper position closed", "Plan $id closed (both legs)", "update")
            "settlement_hold" -> Triple("BNF Paper: holding to official settlement", "Plan $id: verified hold decision; awaiting the exchange's final value", "update")
            "settlement_pending" -> Triple("BNF Paper: position expired without an exit", "Plan $id settles at the official value; enter it on Trade when NSE publishes it", "warning")
            "admit_request" -> {
                val status = id.substringAfterLast(':')
                if (status == "ADMITTED" || status == "PENDING") return          // admission has its own notice
                Triple("BNF Paper: admit request not executed", "${id.substringBeforeLast(':')}: $status. Open Trade for the current recommendation.", "warning")
            }
            else -> return
        }
        if (notifier.alreadySent(event)) return
        runCatching { notifier.send(event, title, body, type) }
    }

    /** HTTP 4xx other than auth (401/403), timeout (408) and throttling (429) is the database's own refusal of this payload (constraint,
     *  immutability, ordering rule): retrying the identical row can never succeed. */
    private fun isPermanentRefusal(msg: String): Boolean {
        val m = Regex("^HTTP_(4\\d\\d)(:.*)?$", RegexOption.DOT_MATCHES_ALL).find(msg) ?: return false
        return m.groupValues[1] !in setOf("401", "403", "408", "429")
    }

    /** Drain the durable outbox. A failure marks the row and stops this flush (do not hammer a dead network); the row
     *  stays queued and is retried on the next flush. A row is acknowledged ONLY after RowSender confirms success. */
    fun flushOutbox(): FlushOutcome {
        var sent = 0
        var failed = 0
        var corrupt = 0
        var remaining = 0
        try {
            val pending = JSONObject(callPy(OUTBOX_MODULE, "pending_json", filesDir))
            corrupt = pending.optJSONArray("corrupt")?.length() ?: 0
            val rows = pending.optJSONArray("rows") ?: JSONArray()
            remaining = rows.length()
            for (i in 0 until minOf(rows.length(), MAX_ROWS_PER_FLUSH)) {
                val row = rows.getJSONObject(i)
                val key = row.getString("key")
                if (admissions != null && row.optString("kind") == "admission") {
                    val did = row.getString("decision_id")
                    // GATE first: a stale offline request must never become a new managed trade on reconnect (fresh quotes at entry).
                    val gate = JSONObject(callPy(ENTRY_MODULE, "admission_gate_json", filesDir, did, row.optInt("attempts", 0), clock.nowMs()))
                    when (gate.optString("action")) {
                        "DROP", "EXPIRED_UNSENT" -> { callPy(OUTBOX_MODULE, "ack_json", filesDir, key); sent++; remaining--; continue }
                        "WAIT" -> continue
                        "LOOKUP" -> {
                            val found = try { lookup?.find(gate.optString("operation_id")) } catch (_: Throwable) { null }
                            if (found == null || found.status != "ok") { failed++; break }
                            val r = JSONObject(callPy(ENTRY_MODULE, "apply_admission_lookup_json", filesDir, did, found.found, clock.nowMs()))
                            r.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
                            callPy(OUTBOX_MODULE, "ack_json", filesDir, key); sent++; remaining--; continue
                        }
                    }
                    // An admission is decided by the server atomically across devices; its verdict is applied to the plan by Python.
                    val resp = try { admissions.admit(row) } catch (t: Throwable) { AdmissionResponse("network", detail = t.javaClass.simpleName) }
                    val action = if (resp.status == "ok") {
                        JSONObject(callPy(ENTRY_MODULE, "apply_admission_result_json", filesDir, did, resp.body ?: "null", clock.nowMs()))
                    } else null
                    if (action != null && action.optString("action") == "ACK") {
                        // the position opened ONLY NOW (server accepted): announce it after the local verdict is durable
                        action.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
                        callPy(OUTBOX_MODULE, "ack_json", filesDir, key); sent++; remaining--; continue
                    }
                    callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key,
                        action?.optString("reason")?.ifEmpty { null } ?: (resp.status + (resp.detail?.let { ":$it" } ?: "")), clock.nowMs())
                    failed++
                    break
                }
                if (row.optString("kind") == "close") {
                    // The local verdict is persisted and VERIFIED (inside Python) BEFORE the retry row is removed: a process death anywhere
                    // leaves the row queued, the next flush repeats an idempotent send, and the state converges to one confirmation.
                    val did = row.getString("decision_id")
                    var verdict: JSONObject? = null
                    var transport: String? = null
                    try {
                        if (sender.send(row)) verdict = JSONObject(callPy(ENTRY_MODULE, "close_row_outcome_json", filesDir, did, "STORED", "", clock.nowMs()))
                        else transport = "SEND_REJECTED"
                    } catch (t: Throwable) {
                        val msg = t.message ?: t.javaClass.simpleName
                        transport = msg
                        if (isPermanentRefusal(msg)) {
                            verdict = JSONObject(callPy(ENTRY_MODULE, "close_row_outcome_json", filesDir, did, "REFUSED", msg, clock.nowMs()))
                            if (verdict.optString("action") == "RECONCILE") {
                                val stored = try { storedEvents?.fetch(did, "close") } catch (_: Throwable) { null }
                                verdict = if (stored == null) JSONObject().put("action", "RETRY").put("reason", "STORED_CLOSE_UNREADABLE")
                                          else JSONObject(callPy(ENTRY_MODULE, "reconcile_close_conflict_json", filesDir, did, stored, clock.nowMs()))
                            }
                        }
                    }
                    when (verdict?.optString("action")) {
                        "ACK" -> { callPy(OUTBOX_MODULE, "ack_json", filesDir, key); sent++; remaining-- }
                        "QUARANTINE" -> {
                            callPy(OUTBOX_MODULE, "quarantine_json", filesDir, key, verdict.optString("reason").ifEmpty { transport ?: "REFUSED" }, clock.nowMs())
                            failed++; remaining--
                        }
                        else -> {
                            callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key, verdict?.optString("reason")?.ifEmpty { null } ?: (transport ?: "RETRY"), clock.nowMs())
                            failed++
                            break
                        }
                    }
                    continue
                }
                val ok = try { sender.send(row) } catch (t: Throwable) {
                    val msg = t.message ?: t.javaClass.simpleName
                    if (isPermanentRefusal(msg)) {
                        // The server refuses THIS row for good (a constraint or ordering rule). Keep it, visibly, with its ACTUAL cause, but take
                        // it out of the queue so it cannot block every row behind it.
                        callPy(OUTBOX_MODULE, "quarantine_json", filesDir, key, msg, clock.nowMs())
                        failed++
                        remaining--
                        continue
                    }
                    callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key, msg, clock.nowMs())
                    failed++
                    break
                }
                if (ok) {
                    callPy(OUTBOX_MODULE, "ack_json", filesDir, key)
                    sent++
                    remaining--
                } else {
                    callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key, "SEND_REJECTED", clock.nowMs())
                    failed++
                    break
                }
            }
        } catch (t: Throwable) {
            log("BNF_OUTBOX_FLUSH_FAILED ${t.javaClass.simpleName}: ${t.message}")
        }
        return FlushOutcome(sent, failed, remaining, corrupt)
    }

    /** The one card the Trade screen renders: the Python-written file, verbatim ("null" when none yet). */
    fun cardJson(): String = try {
        java.io.File(filesDir, "bnf_paper_card_v1.json").takeIf { it.isFile }?.readText() ?: "null"
    } catch (_: Throwable) { "null" }

    private fun JSONArray?.toStrings(): List<String> =
        if (this == null) emptyList() else (0 until length()).map { optString(it) }
}
