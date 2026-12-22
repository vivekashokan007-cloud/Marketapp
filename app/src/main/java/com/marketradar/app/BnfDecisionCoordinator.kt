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
    private val targetedQuotes: TargetedQuoteRefresher? = null,
    private val projections: ArtifactSource? = null,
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
        /** Full re-scans allowed when the verifying count shows a commit landed during the read; then the restore FAILS (never reports COMPLETE). */
        const val RESTORE_VERIFY_ROUNDS = 3
        const val REC_NOTIF_TAG = "bnf_rec"
        const val REC_NOTIF_ID = 3901
    }

    @Volatile private var activeRecDecisionId: String? = null

    /** Seam over Chaquopy (`PyTimeout.callWithTimeout` + `getModule(m).callAttr(fn, *args).toString()`); null on timeout. */
    fun interface PyBridge { fun call(module: String, fn: String, vararg args: Any?): String? }
    fun interface Clock { fun nowMs(): Long }
    /** The owner's settings JSON (rate, budgets, switches). Missing keys are reported by Python as named WAIT reasons. */
    fun interface SettingsSource { fun json(): String }
    /** Raises a notification; returns true if it was posted. `key` makes it once-only across ticks and restarts. */
    interface Notifier {
        fun alreadySent(key: String): Boolean
        fun send(key: String, title: String, body: String, type: String): Boolean
        fun sendOrReplace(tag: String, id: Int, key: String, title: String, body: String, type: String): Boolean =
            send(key, title, body, type)
        fun cancel(tag: String, id: Int): Boolean = false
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
    data class LookupResult(val status: String, val found: Boolean = false, val closePayload: String? = null)
    fun interface AdmissionLookup { fun find(operationId: String, decisionId: String, row: JSONObject): LookupResult }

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
    fun interface TargetedQuoteRefresher { fun refresh(keys: List<String>): List<String> }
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
    /** The server's EXACT number of this owner's events, taken in ONE statement (PostgREST `Prefer: count=exact`). */
    data class RemoteCount(val status: String, val value: Long? = null, val detail: String? = null)

    /**
     * Restore source with a PROVABLY consistent read.
     *
     * Events are append-only (owner policy: select/insert/update only, no delete; an immutability trigger refuses any change to a stored event),
     * so the owner's set only ever grows and a stored event never changes. Let R be the set read by a keyset scan and S_t the server's set at
     * a later time t. Because nothing is deleted, R is a subset of S_t. One statement at time t returns |S_t| (an exact count in a single
     * snapshot). If |S_t| == |R| then R == S_t: the phone holds EVERY event committed before t, whatever order the commits happened in, including
     * a transaction that committed behind the scan cursor, a long-running transaction that committed late, and several events written by one
     * transaction (a transaction is visible to a statement entirely or not at all, so a split read shows up as a count that is too small).
     * If |S_t| > |R| something committed during the read: re-scan, a bounded number of times, and otherwise FAIL (the gate stays closed).
     * Events committed after t are LATER commits: they are reconciled by the scheduled forward re-check (restore state `completed_ms` +
     * RECHECK_MS), by `request_recheck` on any conflict, and the server's atomic admission/close idempotence protects against duplicates meanwhile.
     */
    interface KeysetEventSource {
        fun count(): RemoteCount
        fun page(after: EventKey?, limit: Int): KeysetPage
    }
    data class RestoreOutcome(val attempted: Boolean, val complete: Boolean, val reason: String?, val rows: Int, val summary: JSONObject?)

    data class CycleOutcome(val ok: Boolean, val state: String?, val decisionId: String?, val events: List<String>,
                            val error: String?, val raw: JSONObject?)
    data class FlushOutcome(val sent: Int, val failed: Int, val remaining: Int, val corrupt: Int)

    private fun callPy(module: String, fn: String, vararg args: Any?): String =
        py.call(module, fn, *args) ?: throw IllegalStateException("BNF_PY_TIMEOUT:$module.$fn")

    /** One poll tick. Never throws: a Python/JNI error (or an OOM on a large payload) is a reported failure, not a
     *  crashed poll -- catching Throwable on purpose (known-issue #9). */
    fun onPoll(): CycleOutcome = pollWithQuoteCapture(null)

    internal fun onPoll(quoteCapture: BnfDecisionCapture): CycleOutcome = pollWithQuoteCapture(quoteCapture)

    /** Bind the owner first; market-only capture may overlap restoration and input preparation. */
    internal fun preparePoll(onOwnerReady: (() -> Unit)? = null) {

        // FIRST: another account's plans/unsent events must never be seen, managed or delivered here. Only a VERIFIED binding lets anything
        // owner-scoped leave or enter the phone; the local cycle (recommendations, monitoring, offline exits) always runs.
        val gate = ownerGate()
        // Capture is market-only and does not grant a decision or admission.
        // The caller still waits for this entire method before invoking the cycle.
        if (gate != OwnerGate.BIND_FAILED) {
            try { onOwnerReady?.invoke() }
            catch (cancelled: java.util.concurrent.CancellationException) { throw cancelled }
            catch (t: Throwable) { log("BNF_EARLY_CAPTURE_START_FAILED ${t.javaClass.simpleName}") }
        }
        if (gate == OwnerGate.VERIFIED) try { settingsSync?.reconcile(clock.nowMs()) } catch (t: Throwable) { log("BNF_SETTINGS_SYNC_FAILED ${t.javaClass.simpleName}") }
        else log("BNF_OWNER_GATE $gate: settings sync held")
        if (gate == OwnerGate.BIND_FAILED) {
            // Incomplete owner transaction must not create a new active restore store.
            if (java.io.File(filesDir, "bnf_owner_switch_v1.json").exists()) return
            // reading the signed-in account's events into stores whose owner could not be verified would mix two owners: say so, do not read
            try { callPy(RESTORE_MODULE, "record_failure_json", filesDir, "OWNER_UNVERIFIED:BIND_FAILED", clock.nowMs()) } catch (_: Throwable) { }
            return
        } else ensureRestored()                // BEFORE any recommendation: an empty cache must learn what the owner already holds (no session -> records the cause, sends nothing)
        prepareInputs()
    }

    internal fun onPreparedPoll(quoteCapture: BnfDecisionCapture, window: BnfPollSchedule.Window? = null,
                                allowScheduledAdmission: Boolean = true): CycleOutcome =
        pollWithQuoteCapture(quoteCapture, prepared = true, liveClock = true, window = window, allowScheduledAdmission = allowScheduledAdmission)

    private fun pollWithQuoteCapture(quoteCapture: BnfDecisionCapture?, prepared: Boolean = false,
                                     liveClock: Boolean = false, window: BnfPollSchedule.Window? = null,
                                     allowScheduledAdmission: Boolean = true): CycleOutcome {
        return try {
            if (!prepared) preparePoll()
            if ((prepared || java.io.File(filesDir, "bnf_owner_switch_v1.json").exists()) &&
                ownerGate() == OwnerGate.BIND_FAILED) error("OWNER_UNVERIFIED")
            val cycleStart = System.nanoTime()
            val raw = try {
                val settingsJson = settings.json()
                val cutoff = clock.nowMs()
                val result = if (quoteCapture == null) {
                    callPy(ENTRY_MODULE, "cycle_json", filesDir, settingsJson, cutoff)
                } else {
                    if (liveClock && window != null)
                        callPy(ENTRY_MODULE, "cycle_live_json", filesDir, settingsJson, cutoff, quoteCapture.json(), window.startMs, window.endMs)
                    else callPy(ENTRY_MODULE, if (liveClock) "cycle_live_json" else "cycle_json", filesDir, settingsJson, cutoff, quoteCapture.json())
                }
                JSONObject(result)
            } finally {
                log("BNF_CYCLE_WALL ms=${(System.nanoTime() - cycleStart) / 1_000_000}")
            }
            val card = raw.optJSONObject("card")
            if (card == null) {
                val reason = raw.optString("status").ifBlank { "CYCLE_CARD_MISSING" }
                log("BNF_CYCLE_ABORTED reason=$reason stage=${raw.optString("stage")}")
                return CycleOutcome(false, null, null, emptyList(), reason, raw)
            }
            raw.optJSONObject("counts")?.optJSONObject("capture_metadata_index")?.let { index ->
                log("BNF_CAPTURE_INDEX inventory=${index.optInt("inventory")} opens=${index.optInt("metadata_opens")} " +
                    "hits=${index.optInt("classification_hits")} retained=${index.optInt("retained")}")
            }
            val decisionId = raw.optString("decision_id").ifEmpty { null }
            val events = raw.optJSONArray("events").toStrings()
            val refresh = if (allowScheduledAdmission && liveClock && !raw.optBoolean("replayed") && !raw.optBoolean("stale_tick") &&
                (window == null || clock.nowMs() < window.endMs))
                raw.optJSONObject("admission_refresh") else null
            val pendingRefreshIds = refresh?.optJSONArray("pending_ids").toStrings()
            val autoRefreshId = refresh?.optString("auto_decision_id")?.takeUnless { it.isBlank() || it == "null" }
            val deferAutoRecEvent = if (refresh != null && targetedQuotes != null && pendingRefreshIds.isEmpty() && autoRefreshId != null) {
                "decision:$autoRefreshId"
            } else null
            events.forEach { ev ->
                if (ev != deferAutoRecEvent) notifyEvent(ev, card)
            }
            log("BNF_CYCLE state=${card.optString("state")} decision=$decisionId events=$events " +
                "elapsed_ms=${raw.optJSONObject("counts")?.optInt("elapsed_ms", -1)} replayed=${raw.optBoolean("replayed")}")
            val reasons = card.optJSONArray("why")
            for (i in 0 until (reasons?.length() ?: 0)) {
                val reason = reasons?.optString(i)?.take(160) ?: continue
                log("BNF_WAIT_REASON decision=$decisionId reason=$reason")
            }
            val counts = raw.optJSONObject("counts")
            val progress = counts?.optJSONObject("poll_progress")
            if (counts != null && progress != null && !raw.optBoolean("replayed") && !raw.optBoolean("stale_tick")) {
                log("BNF_POLL_TIMING decision=$decisionId poll_ms=${counts.optLong("elapsed_ms")} " +
                    "fallback_ms=${counts.optLong("fallback_ms")} bootstraps=${progress.optInt("bootstraps_started")} " +
                    "budget_stage=${counts.optJSONObject("budget_exceeded")?.optString("stage")}")
                progress.optJSONObject("native_pricing")?.let { kernel ->
                    log("BNF_PRICING_KERNEL decision=$decisionId status=${kernel.optString("status")} " +
                        "grid_rows=${kernel.optLong("grid_rows")} economics_rows=${kernel.optLong("economics_rows")}")
                }
                val bundles = card.optJSONObject("inputs")?.optJSONObject("forecast_artifacts")?.optJSONArray("bundles")
                for (i in 0 until (bundles?.length() ?: 0)) {
                    val bundle = bundles?.optJSONObject(i) ?: continue
                    log("BNF_POLL_ARTIFACT decision=$decisionId session=${bundle.optString("session_date")} " +
                        "sha256=${bundle.optString("payload_sha256")}")
                }
                val spans = progress.optJSONArray("horizons")
                for (i in 0 until (spans?.length() ?: 0)) {
                    val span = spans?.optJSONObject(i) ?: continue
                    log("BNF_HORIZON decision=$decisionId $span")
                }
            }
            if (counts != null && !raw.optBoolean("replayed") && !raw.optBoolean("stale_tick")) {
                counts.optJSONObject("wait_diagnostics")?.let { wd ->
                    log("BNF_WAIT_DIAGNOSTICS decision=$decisionId status=${wd.optString("status")} " +
                        "expected=${wd.opt("expected_candidates")} accounted=${wd.opt("accounted_candidates")} " +
                        "eligible=${wd.optInt("eligible_candidates")} " +
                        "economic_partitions=${wd.optJSONObject("economic_partitions")?.toString()?.take(240) ?: "{}"} " +
                        "source_session_count_histogram=${wd.optJSONObject("source_session_count_histogram")?.toString()?.take(160) ?: "{}"}")
                }
            }
            // The full scan owns forecasting only. A live entry obtains a new
            // exact-contract REST receipt AFTER pricing, then reuses the same
            // durable Paper request and native admission authority as a manual tap.
            var deferredResolved = false
            if (refresh != null && targetedQuotes != null) {
                val expectedOwner = if (refresh.isNull("owner")) "null" else JSONObject.quote(refresh.getString("owner"))
                val autoId = autoRefreshId
                val pending = pendingRefreshIds
                try {
                    if (ownerGate() != OwnerGate.BIND_FAILED) {
                        if (pending.isNotEmpty()) {
                            processPendingAdmission(pending.first(), expectedOwner)
                        } else if (autoId != null) {
                            val registered = JSONObject(callPy(ENTRY_MODULE, "auto_admit_register_live_json", filesDir,
                                settings.json(), autoId, card.getString("legs_signature"), expectedOwner, clock.nowMs()))
                            if (registered.optJSONObject("request")?.optString("status") == "PENDING") {
                                val procRaw = JSONObject(processPendingAdmission(autoId, expectedOwner))
                                val procStatus = procRaw.optJSONObject("request")?.optString("status").orEmpty()
                                if (procStatus.isNotBlank() && procStatus != "PENDING" && procStatus != "ERROR") {
                                    deferredResolved = true
                                }
                            }
                        }
                    }
                } catch (t: Throwable) {
                    log("BNF_POST_SCAN_ADMISSION_FAILED ${t.javaClass.simpleName}")
                }
            }
            if (deferAutoRecEvent != null && !deferredResolved && events.contains(deferAutoRecEvent)) {
                notifyEvent(deferAutoRecEvent, card)
            }
            if (!allowScheduledAdmission) {
                raw.put("scheduled_admission_status","RESERVATION_RECOVERED_DEGRADED")
                log("RESERVATION_RECOVERED_DEGRADED: scheduled admission held; manual Paper unchanged")
            }
            val resultingCard = if (refresh != null) runCatching { JSONObject(cardJson()) }.getOrNull() ?: card else card
            val resultingState = resultingCard.optString("state")
            if (resultingState == "WAIT" && activeRecDecisionId != null && events.none { it.startsWith("decision:") }) {
                runCatching { notifier.cancel(REC_NOTIF_TAG, REC_NOTIF_ID) }
                activeRecDecisionId = null
            }
            raw.put("card", resultingCard)
            CycleOutcome(true, resultingState, decisionId, events, null, raw)
        } catch (t: Throwable) {
            log("BNF_CYCLE_FAILED ${t.javaClass.simpleName}: ${t.message}")
            CycleOutcome(false, null, null, emptyList(), t.message ?: t.javaClass.simpleName, null)
        }
    }

    /** Read-only, verified local plan descriptors for the native wake-up detector. */
    internal fun streamPositionTargets(): BnfPositionStreamGate.Targets? = try {
        if (ownerGate() == OwnerGate.BIND_FAILED) error("OWNER_UNVERIFIED")
        val raw = JSONObject(callPy(ENTRY_MODULE, "position_monitor_stream_targets_json", filesDir, clock.nowMs()))
        val unavailable = raw.optJSONArray("unavailable")?.length() ?: 0
        if (unavailable > 0) log("BNF_STREAM_TARGET_UNAVAILABLE count=$unavailable")
        BnfPositionStreamGate.Targets.parse(raw)
    } catch (t: Throwable) {
        log("BNF_STREAM_TARGETS_FAILED ${t.javaClass.simpleName}")
        null
    }

    /** Independent risk/protection tick. No full book, preparation, training or candidate generation.
     * A WebSocket hint is only a reason to acquire REST quotes; it is never passed as a fill. */
    internal fun onPositionMonitor(hint: BnfPositionStreamGate.Hint? = null, periodic: Boolean = hint == null): String = try {
        if (ownerGate() == OwnerGate.BIND_FAILED) error("OWNER_UNVERIFIED")
        val targets = JSONObject(callPy(ENTRY_MODULE, "position_monitor_targets_json", filesDir))
        val targetOwner = if (targets.isNull("owner")) null else targets.getString("owner")
        if (!periodic && hint != null && (hint.owner != targetOwner ||
                hint.planId !in targets.optJSONArray("plan_ids").toStrings())) {
            log("BNF_STREAM_HINT_STALE id=${hint.id}")
            "STALE_STREAM_HINT"
        } else if (targets.optInt("held") == 0) {
            "NO_POSITION"
        } else {
            val keys = targets.optJSONArray("keys").toStrings()
            val ownerJson = if (targets.isNull("owner")) "null" else JSONObject.quote(targets.getString("owner"))
            val before = clock.nowMs()
            val ids = if (keys.isEmpty()) emptyList() else targetedQuotes?.refresh(keys).orEmpty()
            if (ownerGate() == OwnerGate.BIND_FAILED) error("OWNER_UNVERIFIED")
            val raw = JSONObject(callPy(ENTRY_MODULE, "position_monitor_live_json", filesDir, settings.json(),
                clock.nowMs(), JSONArray(ids).toString(), ownerJson))
            val events = raw.optJSONArray("events").toStrings()
            events.forEach { notifyEvent(it, null) }
            // Cloud transport belongs to the existing outbox; do not wait on network on each quote tick.
            log("BNF_POSITION_MONITOR status=${raw.optString("status")} keys=${keys.size} captures=${ids.size} events=$events elapsed_ms=${clock.nowMs()-before} source=${if (periodic) "REST_FALLBACK" else "STREAM_REST_CONFIRM"} hint_id=${hint?.id ?: "none"} receipt_ids=$ids")
            raw.optString("status")
        }
    } catch (t: Throwable) {
        log("BNF_POSITION_MONITOR_FAILED ${t.javaClass.simpleName}: ${t.message}")
        "MONITOR_FAILED_RETRY"
    }

    /** Whether owner-scoped work may touch the network. VERIFIED = the local stores are bound to the signed-in account (or no owner source is
     *  configured, as in JVM seams); NO_SESSION = no usable account session (nothing can be sent; queued data stays durable); BIND_FAILED = a session
     *  exists but the binding was refused or failed, so the stores' owner is UNVERIFIED and nothing is sent or read under it. */
    enum class OwnerGate { VERIFIED, NO_SESSION, BIND_FAILED }

    @Volatile private var verifiedOwnerId: String? = null

    /** Evaluated at the top of EVERY path that sends or reads owner-scoped data (poll sync/restore, outbox flush and so the admission, close,
     *  lookup and stored-event reads that live inside it). Cheap once bound: the binding is re-run only when the account changes. */
    fun ownerGate(): OwnerGate {
        val src = owner ?: return OwnerGate.VERIFIED
        val id = try { src.ownerId() } catch (_: Throwable) { null }
        val switching = java.io.File(filesDir, "bnf_owner_switch_v1.json").exists()
        if (id == null) { verifiedOwnerId = null; return if (switching) OwnerGate.BIND_FAILED else OwnerGate.NO_SESSION }
        if (verifiedOwnerId == id && !switching) return OwnerGate.VERIFIED
        bindOwner()                             // sets verifiedOwnerId only on a successful binding
        return if (verifiedOwnerId == id) OwnerGate.VERIFIED else OwnerGate.BIND_FAILED
    }

    /** Keeps one account's local BNF stores apart from another's (moves, never merges). A refused/unknown owner changes nothing and is NOT verified. */
    fun bindOwner(): String? {
        val src = owner ?: return null
        verifiedOwnerId = null
        return try {
            val id = src.ownerId() ?: return null
            val r = JSONObject(callPy(OWNER_MODULE, "bind_json", filesDir, id, clock.nowMs()))
            val status = r.optString("status")
            if (status == "SWITCHED") {
                log("BNF_OWNER_SWITCHED stores_moved=${r.optJSONArray("moved")?.length() ?: 0}")
                src.onSwitched(r.optString("previous_owner_id").ifEmpty { null }, id)
            }
            if (status == "OK" || status == "BOUND" || status == "SWITCHED") verifiedOwnerId = id
            else log("BNF_OWNER_BIND_REFUSED status=$status reason=${r.optString("reason")}")
            status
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

    /** Keyset restore: scan every page, then VERIFY the exact server count in one statement (see [KeysetEventSource]); apply once, only when verified.
     *  Any failed, truncated, inconsistent or still-unstable read records a backed-off failure and leaves the gate CLOSED for an empty cache. */
    private fun restoreKeyset(src: KeysetEventSource, now: Long): RestoreOutcome {
        var lastTotal = 0
        for (round in 1..RESTORE_VERIFY_ROUNDS) {
            val pages = JSONArray()
            var total = 0
            var after: EventKey? = null
            var scanned = false
            for (page in 0 until MAX_RESTORE_PAGES) {
                var p = KeysetPage("error", detail = "NOT_ATTEMPTED")
                for (attempt in 1..RESTORE_PAGE_ATTEMPTS) {
                    p = try { src.page(after, restorePageSize) } catch (t: Throwable) { KeysetPage("error", detail = t.javaClass.simpleName) }
                    if (p.status == "ok" || p.status == "no_session" || p.status == "auth_expired") break
                }
                if (p.status != "ok") return failRestore(p.status, p.detail, "round=$round after=${after?.decisionId}/${after?.kind}", total, now)
                pages.put(p.rowsJson)
                total += p.count
                if (p.count < restorePageSize) { scanned = true; break }
                after = p.last ?: return failRestore("error", "LAST_KEY_MISSING", "round=$round", total, now)
            }
            if (!scanned) {
                callPy(RESTORE_MODULE, "record_failure_json", filesDir, "TRUNCATED_AT_${MAX_RESTORE_PAGES}_PAGES", now)
                return RestoreOutcome(true, false, "TRUNCATED", total, null)
            }
            lastTotal = total
            var c = RemoteCount("error", detail = "NOT_ATTEMPTED")
            for (attempt in 1..RESTORE_PAGE_ATTEMPTS) {
                c = try { src.count() } catch (t: Throwable) { RemoteCount("error", detail = t.javaClass.simpleName) }
                if (c.status == "ok" || c.status == "no_session" || c.status == "auth_expired") break
            }
            val remote = c.value
            if (c.status != "ok" || remote == null) return failRestore(if (c.status == "ok") "error" else c.status, c.detail ?: "COUNT_UNAVAILABLE", "round=$round stage=count", total, now)
            when {
                remote == total.toLong() -> {
                    val summary = JSONObject(callPy(RESTORE_MODULE, "apply_pages_json", filesDir, pages.toString(), now))
                    if (summary.optString("status") != "OK") {
                        if (!summary.optBoolean("failure_recorded")) return failRestore("error", summary.optString("reason", "APPLY_REFUSED"), "stage=apply", total, now)
                        // Python has already persisted a backed-off integrity
                        // failure. Do not count the same failed read twice.
                        try { callPy(ENTRY_MODULE, "refresh_card_json", filesDir, now) } catch (_: Throwable) { }
                        log("BNF_RESTORE_APPLY_REFUSED reason=${summary.optString("reason")}")
                        return RestoreOutcome(true, false, "error", total, summary)
                    }
                    try { callPy(ENTRY_MODULE, "refresh_card_json", filesDir, now) } catch (_: Throwable) { }
                    log("BNF_RESTORE keyset rows=$total verified_count=$remote rounds=$round restored=${summary.optJSONArray("restored")?.length()} " +
                        "advanced=${summary.optJSONArray("advanced")?.length()} refused=${summary.optJSONObject("refused")?.length()}")
                    return RestoreOutcome(true, true, summary.optString("reason").ifEmpty { null }, total, summary)
                }
                // events only ever accumulate, so a count BELOW what was read cannot happen on a healthy server: refuse rather than guess
                remote < total -> return failRestore("error", "COUNT_BELOW_READ:$remote<$total", "round=$round", total, now)
                else -> log("BNF_RESTORE_UNSTABLE round=$round read=$total server=$remote (a commit landed during the read; re-scanning)")
            }
        }
        return failRestore("unstable", "RESTORE_UNSTABLE_AFTER_${RESTORE_VERIFY_ROUNDS}_ROUNDS", "rows=$lastTotal", lastTotal, now)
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
                    log("BNF_ARTIFACT_INSTALL " + callPy(ENTRY_MODULE, "install_artifact_bundle_json", filesDir, bundle, clock.nowMs(), session).take(300))
                }
            }
        } catch (t: Throwable) { log("BNF_ARTIFACT_INSTALL_FAILED ${t.javaClass.simpleName}: ${t.message}") }
        try {
            val session = sessionDate(clock.nowMs())
            projections?.fetch(session)?.let { projection ->
                val receipt = JSONObject(callPy(ENTRY_MODULE, "install_research_projection_json",
                    filesDir, projection, clock.nowMs(), session))
                log("BNF_RESEARCH_PROJECTION " + receipt.toString().take(640))
            }
        } catch (t: Throwable) { log("BNF_RESEARCH_PROJECTION_FAILED ${t.javaClass.simpleName}") }
        try { refreshMargins(JSONArray(callPy(ENTRY_MODULE, "margin_targets_json", filesDir))) }
        catch (t: Throwable) { log("BNF_MARGIN_PREPARE_FAILED ${t.javaClass.simpleName}: ${t.message}") }
    }

    private fun refreshMargins(targets: JSONArray) {
        val provider = margin ?: return
        val rows = JSONObject()
        for (i in 0 until targets.length()) {
            val t = targets.getJSONObject(i)
            val row = try { provider.fetch(t, clock.nowMs()) } catch (e: Exception) { null }
            if (row != null) rows.put(t.getString("candidate_id"), row)
        }
        if (rows.length() > 0) log("BNF_MARGIN_INGEST " + callPy(ENTRY_MODULE, "ingest_margin_evidence_json", filesDir, rows.toString(), clock.nowMs()))
    }

    /** The Trade-card tap: bound to the decision id + legs signature the owner saw. Margin for a hedged structure is
     *  re-fetched first (Python refuses a stale one). Never throws; the result is the ledger entry as JSON. */
    fun requestAdmission(decisionId: String, legsSignature: String): String = try {
        val target = callPy(ENTRY_MODULE, "margin_target_for_decision_json", filesDir, decisionId)
        if (target != "null") refreshMargins(JSONArray().put(JSONObject(target)))
        val now = clock.nowMs()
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
        val existing = JSONObject(callPy(ENTRY_MODULE, "admission_request_json", filesDir, decisionId))
        if (existing.optJSONObject("request")?.optString("status") != "PENDING") {
            existing.put("replayed", true).toString()
        } else processPendingAdmission(decisionId)
    } catch (t: Throwable) {
        JSONObject().put("request", JSONObject().put("status", "ERROR").put("reason", t.javaClass.simpleName)).toString()
    }

    private fun processPendingAdmission(decisionId: String, expectedOwnerJson: String? = null): String = try {
        if (ownerGate() == OwnerGate.BIND_FAILED) error("OWNER_UNVERIFIED")
        val ownerSnapshot = expectedOwnerJson ?: if (targetedQuotes != null) JSONObject(callPy(ENTRY_MODULE, "position_monitor_targets_json", filesDir)).let {
            if (it.isNull("owner")) "null" else JSONObject.quote(it.getString("owner"))
        } else "null"
        val now = clock.nowMs()
        try { funds?.refresh(now) } catch (t: Throwable) { log("BNF_FUNDS_REFRESH_FAILED ${t.javaClass.simpleName}") }
        val keys = keysOf(callPy(ENTRY_MODULE, "decision_keys_json", filesDir, decisionId))
        val target = callPy(ENTRY_MODULE, "margin_target_for_decision_json", filesDir, decisionId)
        if (target != "null") refreshMargins(JSONArray().put(JSONObject(target)))
        // All slower input preparation before the exact leg refresh, for the real admission clock.
        val ids = if (targetedQuotes != null) targetedQuotes.refresh(keys) else null
        val fetched = if (ids != null) ids.isNotEmpty() else try { keys.isNotEmpty() && quotes?.refresh(keys) == true } catch (t: Throwable) { false }
        val at = clock.nowMs()                                                    // processing time is AFTER the refreshes
        val raw = JSONObject(if (ids != null) callPy(ENTRY_MODULE, "admit_process_live_json", filesDir, settings.json(), decisionId, at, JSONArray(ids).toString(), ownerSnapshot)
            else callPy(ENTRY_MODULE, "admit_process_json", filesDir, settings.json(), decisionId, at))
        val reqObj = raw.optJSONObject("request")
        val reqReason = reqObj?.optString("reason")?.takeIf { it.isNotBlank() && it != "null" }
        raw.optJSONArray("events").toStrings().forEach { notifyEvent(it, null, reqReason) }
        flushOutbox()
        val detailObj = reqObj?.optJSONObject("detail")
        val lcbStr = if (detailObj != null && detailObj.has("recalculated_lcb_rupees") && !detailObj.isNull("recalculated_lcb_rupees"))
            detailObj.opt("recalculated_lcb_rupees")?.toString() else null
        val extraCostStr = if (detailObj != null && detailObj.has("extra_entry_cost_rupees") && !detailObj.isNull("extra_entry_cost_rupees"))
            detailObj.opt("extra_entry_cost_rupees")?.toString() else null
        val freshFeeStr = if (detailObj != null && detailObj.has("fresh_entry_fee_rupees") && !detailObj.isNull("fresh_entry_fee_rupees"))
            detailObj.opt("fresh_entry_fee_rupees")?.toString() else null
        val captureIdsLog = ids?.joinToString(",", "[", "]") ?: "[]"
        log("BNF_ADMIT_PROCESSED ${reqObj?.optString("status")} fresh_quotes=$fetched decision=$decisionId " +
            "reason=${reqReason ?: "null"} recalculated_lcb_rupees=${lcbStr ?: "null"} " +
            "extra_entry_cost_rupees=${extraCostStr ?: "null"} fresh_entry_fee_rupees=${freshFeeStr ?: "null"} " +
            "capture_ids=$captureIdsLog")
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
        val ids = if (targetedQuotes != null) targetedQuotes.refresh(keys) else null
        val fetched = if (ids != null) ids.isNotEmpty() else try { keys.isNotEmpty() && quotes?.refresh(keys) == true } catch (t: Throwable) { false }
        val raw = JSONObject(if (ids != null) callPy(ENTRY_MODULE, "request_close_json", filesDir, settings.json(), planId, clock.nowMs(), JSONArray(ids).toString())
            else callPy(ENTRY_MODULE, "request_close_json", filesDir, settings.json(), planId, clock.nowMs()))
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

    /** Event strings are "kind:decision_id" (decision | admission | exit_intent | close | admit_request:<id>:<status>). */
    private fun notifyEvent(event: String, card: JSONObject?, reason: String? = null) {
        val kind = event.substringBefore(':')
        if (kind in setOf("admission", "close", "exit_intent", "settlement_hold", "settlement_pending")) {
            // Refresh subscription targets even if the OS has already received this notification.
            BnfPositionWatchSignals.changed()
        }
        val id = event.substringAfter(':', "")
        val structure = card?.optJSONArray("legs")?.toStrings()?.joinToString(" / ") ?: ""
        when (kind) {
            "decision" -> {
                if (notifier.alreadySent(event)) return
                val posted = runCatching {
                    notifier.sendOrReplace(
                        REC_NOTIF_TAG,
                        REC_NOTIF_ID,
                        event,
                        "BNF Paper: new recommendation",
                        "$structure (decision $id) · Pending confirmation",
                        "entry"
                    )
                }.getOrDefault(false)
                if (posted) activeRecDecisionId = id
                return
            }
            "admission_requested" -> return          // a request is NOT a position: nothing is announced until the server accepts it
            "admission" -> {
                runCatching { notifier.cancel(REC_NOTIF_TAG, REC_NOTIF_ID) }
                if (activeRecDecisionId == id) activeRecDecisionId = null
                if (notifier.alreadySent(event)) return
                runCatching {
                    notifier.send(event, "BNF Paper position opened", "Decision $id accepted by the server; admitted on fresh V3 fills", "update")
                }
                return
            }
            "exit_intent" -> {
                if (notifier.alreadySent(event)) return
                runCatching { notifier.send(event, "BNF Paper exit triggered", "Plan $id: exit trigger recorded", "warning") }
                return
            }
            "close" -> {
                if (notifier.alreadySent(event)) return
                runCatching { notifier.send(event, "BNF Paper position closed", "Plan $id closed (both legs)", "update") }
                return
            }
            "settlement_hold" -> {
                if (notifier.alreadySent(event)) return
                runCatching { notifier.send(event, "BNF Paper: holding to official settlement", "Plan $id: verified hold decision; awaiting the exchange's final value", "update") }
                return
            }
            "settlement_pending" -> {
                if (notifier.alreadySent(event)) return
                runCatching { notifier.send(event, "BNF Paper: position expired without an exit", "Plan $id settles at the official value; enter it on Trade when NSE publishes it", "warning") }
                return
            }
            "admit_request" -> {
                val decisionId = id.substringBeforeLast(':')
                val status = id.substringAfterLast(':')
                if (status == "PENDING") return
                if (status == "ADMITTED") {
                    runCatching { notifier.cancel(REC_NOTIF_TAG, REC_NOTIF_ID) }
                    if (activeRecDecisionId == decisionId) activeRecDecisionId = null
                    return          // admission has its own notice
                }
                if (activeRecDecisionId == decisionId) activeRecDecisionId = null
                if (notifier.alreadySent(event)) return
                val title = when {
                    status.startsWith("REFUSED") -> "BNF Paper: recommendation refused"
                    status.startsWith("EXPIRED") -> "BNF Paper: recommendation expired"
                    else -> "BNF Paper: recommendation not executed"
                }
                val prefix = decisionId.take(14)
                val why = reason?.takeIf { it.isNotBlank() }?.take(120)?.let { " ($it)" } ?: ""
                val body = "$prefix: $status$why. Open Trade for current status."
                runCatching { notifier.sendOrReplace(REC_NOTIF_TAG, REC_NOTIF_ID, event, title, body, "warning") }
                return
            }
            else -> return
        }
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
        val gate = ownerGate()
        if (gate != OwnerGate.VERIFIED) {
            // Nothing is sent under an unverified or missing owner. The queue is not touched (no attempt is counted, nothing is marked failed or
            // dropped): every row stays durable and is delivered, under its OWN owner, once the binding is verified.
            val held = try { JSONObject(callPy(OUTBOX_MODULE, "pending_json", filesDir)) } catch (_: Throwable) { null }
            log("BNF_OUTBOX_HELD owner_gate=$gate rows=${held?.optJSONArray("rows")?.length() ?: -1}")
            return FlushOutcome(0, 0, held?.optJSONArray("rows")?.length() ?: 0, held?.optJSONArray("corrupt")?.length() ?: 0)
        }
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
                            // A blocked prerequisite is handled as reconciliation-only below.
                            // It cannot hold up unrelated events or be sent as a fresh admission.
                            if (gate.optBoolean("blocked_delivery")) continue
                            val r = reconcileAdmission(row, gate.optString("operation_id"))
                            if (r.optString("action") == "ACK") {
                                r.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
                                callPy(OUTBOX_MODULE, "ack_json", filesDir, key); sent++; remaining--; continue
                            }
                            callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key,
                                r.optString("reason").ifEmpty { "LOOKUP_APPLY_UNCONFIRMED" }, clock.nowMs())
                            failed++; continue
                        }
                        "SEND" -> Unit
                        else -> { failed++; continue }
                    }
                    // SEND must also be the exact sealed event. A valid file hash by itself
                    // does not establish that its body matches this local plan.
                    if (!admissionEvidenceValid(row, gate.optString("operation_id").ifEmpty {
                            row.optJSONObject("body")?.optJSONObject("admission")?.optString("admission_id") ?: ""
                        }, false)) {
                        callPy(OUTBOX_MODULE, "mark_failed_json", filesDir, key, "ADMISSION_EVIDENCE_UNVERIFIED", clock.nowMs())
                        failed++; continue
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
            // A quarantined/oversized or missing event may have lost a server
            // response. Reconcile from the verified plan after expiry instead
            // of re-enqueuing it, assuming absence, or blocking other sends.
            if (admissions != null && lookup != null) {
                val blocked = JSONObject(callPy(ENTRY_MODULE, "pending_blocked_reconciliations_json",
                    filesDir, clock.nowMs())).optJSONArray("rows") ?: JSONArray()
                for (i in 0 until minOf(blocked.length(), MAX_ROWS_PER_FLUSH)) {
                    val row = blocked.getJSONObject(i)
                    val r = reconcileAdmission(row, row.getString("operation_id"), row.optBoolean("absence_only"))
                    if (r.optString("action") == "ACK") {
                        r.optJSONArray("events").toStrings().forEach { notifyEvent(it, null) }
                        // Keep original quarantine/corrupt evidence. A valid ordinary
                        // retry row can be retired by its normal terminal-plan gate.
                        log("BNF_BLOCKED_ADMISSION_RECONCILED decision=${row.optString("decision_id")} state=${r.optString("state")}")
                    } else {
                        failed++
                        log("BNF_BLOCKED_ADMISSION_PENDING decision=${row.optString("decision_id")} reason=${r.optString("reason")}")
                        break  // bounded retry, do not hammer a failing endpoint
                    }
                }
            }
        } catch (t: Throwable) {
            log("BNF_OUTBOX_FLUSH_FAILED ${t.javaClass.simpleName}: ${t.message}")
        }
        return FlushOutcome(sent, failed, remaining, corrupt)
    }

    private fun admissionEvidenceValid(row: JSONObject, op: String, absenceOnly: Boolean): Boolean = try {
        val did = row.getString("decision_id")
        val raw = row.optString("body_json")
        val result = if (absenceOnly) callPy(ENTRY_MODULE, "validate_admission_recovery_json", filesDir, did, op, raw, true)
            else callPy(ENTRY_MODULE, "validate_admission_recovery_json", filesDir, did, op, raw)
        JSONObject(result).optBoolean("valid", false)
    } catch (_: Throwable) { false }

    private fun reconcileAdmission(row: JSONObject, op: String, absenceOnly: Boolean = false): JSONObject {
        fun retry(reason: String) = JSONObject().put("action", "RETRY").put("reason", reason)
        val did = row.getString("decision_id")
        if (!admissionEvidenceValid(row, op, absenceOnly)) return retry("ADMISSION_EVIDENCE_UNVERIFIED")
        val found = try { lookup?.find(op, did, row) } catch (_: Throwable) { null }
        if (found == null || found.status !in setOf("ok", "released")) return retry("LOOKUP_UNAVAILABLE")
        // An intentionally compact oversized request cannot verify an existing
        // admission's full immutable payload. Only ABSENT_EXPIRED is usable.
        if (absenceOnly && (found.found || found.status != "ok")) return retry("FULL_ADMISSION_EVIDENCE_REQUIRED")
        return if (found.status == "released" && found.closePayload != null)
            JSONObject(callPy(ENTRY_MODULE, "reconcile_released_admission_json", filesDir, did, row.optString("body_json"), found.closePayload, clock.nowMs()))
        else if (found.status == "ok")
            JSONObject(callPy(ENTRY_MODULE, "apply_admission_lookup_json", filesDir, did, found.found, clock.nowMs()))
        else retry("RELEASED_CLOSE_MISSING")
    }

    /** The one card the Trade screen renders: the Python-written file, verbatim ("null" when none yet). */
    fun cardJson(): String = try {
        java.io.File(filesDir, "bnf_paper_card_v1.json").takeIf { it.isFile }?.readText() ?: "null"
    } catch (_: Throwable) { "null" }

    private fun JSONArray?.toStrings(): List<String> =
        if (this == null) emptyList() else (0 until length()).map { optString(it) }
}
