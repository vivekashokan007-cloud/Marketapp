"""bnf_paper_restore_v1: rebuild missing BNF Paper plans in an EMPTY (or partly empty) phone cache from the owner's remote events.

The phone cache is not the source of truth; `public.bnf_paper_events` (owner-scoped, immutable rows: decision | admission | exit_intent |
close) is. This module takes the rows a signed-in owner reads back and rebuilds each plan through the plan store's OWN primitives, so every
hash is re-verified:
  * the decision record must verify (decision_hash) and match the event's decision_id;
  * the admission event must carry the SEALED admission record, whose admission_hash and decision link are re-computed;
  * a close event must belong to a plan with an admission, and is applied exactly as `plans.close`/`plans.settle` recorded it.
It never overwrites a plan that already exists locally (a different local state is REPORTED, not merged), never invents a fill, fee or
P&L (an event that does not carry them is refused with a named reason), and re-enqueues nothing (the rows are already remote).
The rebuilt chain contains the lifecycle records the events prove (ADMITTED, EXIT_INTENT, SETTLEMENT_PENDING, CLOSED/SETTLED); monitor
ticks are not synced and are not reconstructed -- the plan carries `restored` so that is visible."""
import json
import math

import bnf_decision_plan_v1 as plans
import bnf_market_state_v1 as market
import bnf_scenario_engine_v1 as se
import ev_v12_fees

KINDS = ("decision", "admission", "exit_intent", "settlement", "close")


TOL = 1e-6


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def seal_close(plan_id, admission, close):
    """The remote close event: the close record WRAPPED with the identity it belongs to and a hash over both, so a close can neither be
    altered nor attached to a different plan/admission without detection."""
    body = {"plan_id": plan_id, "decision_hash": admission["entry_decision_hash"], "admission_hash": admission["admission_hash"], "close": close}
    return dict(body, close_hash=se.canon_hash(body))


def seal_settlement(plan_id, admission, settlement):
    body = {"plan_id": plan_id, "decision_hash": admission["entry_decision_hash"], "admission_hash": admission["admission_hash"],
            "mode": settlement.get("mode"), "entered_ms": settlement.get("entered_ms"), "decision": settlement.get("decision")}
    return dict(body, settlement_hash=se.canon_hash(body))


def verify_settlement(did, dec, adm, ev):
    if not isinstance(ev, dict) or ev.get("plan_id") != did or ev.get("decision_hash") != dec["decision_hash"] \
            or ev.get("admission_hash") != adm["admission_hash"]:
        return "SETTLEMENT_EVENT_FOREIGN_OR_UNLINKED"
    if ev.get("settlement_hash") != se.canon_hash({k: v for k, v in ev.items() if k != "settlement_hash"}):
        return "SETTLEMENT_EVENT_HASH_MISMATCH"
    if ev.get("mode") not in ("EXPIRED_WITHOUT_EXIT", "HOLD_BY_DECISION") or not isinstance(ev.get("entered_ms"), int) \
            or isinstance(ev.get("entered_ms"), bool) or ev["entered_ms"] < adm["admitted_ms"]:
        return "SETTLEMENT_EVENT_INVALID"
    cessation = market.ist_to_ms(market.expiry_close(adm["exit_contract"]["expiry"]))
    if ev["mode"] == "EXPIRED_WITHOUT_EXIT" and ev["entered_ms"] < cessation:
        return "SETTLEMENT_BEFORE_CESSATION"
    return None


def verify_close(did, dec, adm, wrapper):
    """Return None when the sealed close is EXACTLY what the admitted plan's own arithmetic produces, else a named refusal. Identity (plan,
    decision, admission hashes), the close hash, times, the executable fills (side and book), exit fee and net are all recomputed."""
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("close"), dict) or "close_hash" not in wrapper:
        return "CLOSE_RECORD_NOT_SEALED"
    if wrapper.get("plan_id") != did or wrapper.get("decision_hash") != dec["decision_hash"] or wrapper.get("admission_hash") != adm["admission_hash"]:
        return "CLOSE_FOR_DIFFERENT_PLAN"
    if wrapper["close_hash"] != se.canon_hash({k: v for k, v in wrapper.items() if k != "close_hash"}):
        return "CLOSE_HASH_MISMATCH"
    c = wrapper["close"]
    ec = adm["exit_contract"]
    legs = ec["legs"]
    need = ("close_id", "trigger", "closed_ms", "net_rupees", "exit_prices", "exit_fee_rupees")
    if any(k not in c for k in need) or not isinstance(c["closed_ms"], int) or isinstance(c["closed_ms"], bool):
        return "CLOSE_RECORD_MALFORMED"
    if not isinstance(c["close_id"], str) or not c["close_id"] or not (c["trigger"] in plans.EXIT_REASONS or c["trigger"] in ("EXIT_PENDING_RETRY", "SETTLEMENT")):
        return "CLOSE_RECORD_MALFORMED"
    if c["closed_ms"] < adm["admitted_ms"]:
        return "CLOSE_BEFORE_ADMISSION"
    px, keys = c["exit_prices"], [lg["instrument_key"] for lg in legs]
    if not isinstance(px, dict) or sorted(px) != sorted(keys) or not all(_num(v) and v >= 0 for v in px.values()) \
            or not _num(c["net_rupees"]) or not _num(c["exit_fee_rupees"]):
        return "CLOSE_RECORD_MALFORMED"
    units, entry_fee = ec["units"], ec["entry_fee_rupees"]
    cash = math.fsum((px[lg["instrument_key"]] - lg["entry_px"]) if lg["side"] == "LONG" else (lg["entry_px"] - px[lg["instrument_key"]]) for lg in legs)
    if c.get("mode") == "OFFICIAL_SETTLEMENT":
        val = c.get("settlement_value")
        official = c.get("official") or {}
        if not _num(val) or val <= 0 or not _num(official.get("published_ms")) or official.get("value") != val:
            return "SETTLEMENT_VALUE_INVALID"
        cease = market.ist_to_ms(market.expiry_close(ec["expiry"]))
        if official["published_ms"] < cease or official["published_ms"] > c["closed_ms"]:
            return "SETTLEMENT_PUBLICATION_TIME_INVALID"
        for lg in legs:
            iv = max(val - lg["strike"], 0.0) if lg["option_type"] == "CE" else max(lg["strike"] - val, 0.0)
            if abs(px[lg["instrument_key"]] - iv) > TOL:
                return "SETTLEMENT_INTRINSIC_MISMATCH"
        costs = c.get("settlement_costs") or {}
        if not _num(costs.get("total_rupees")) or abs(costs["total_rupees"] - c["exit_fee_rupees"]) > TOL:
            return "SETTLEMENT_COSTS_MISMATCH"
        want = units * cash - entry_fee - costs["total_rupees"]
        return None if abs(want - c["net_rupees"]) <= TOL * max(1.0, abs(want)) else "CLOSE_NET_MISMATCH"
    fills = c.get("exit_fills")
    if not isinstance(fills, dict) or sorted(fills) != sorted(keys):
        return "CLOSE_FILLS_MISSING"
    for lg in legs:
        f = fills[lg["instrument_key"]]
        want_side = "SELL" if lg["side"] == "LONG" else "BUY"
        if not isinstance(f, dict) or f.get("order_side") != want_side or not _num(f.get("bid")) or not _num(f.get("ask")) \
                or abs(f.get("fill_px", -1) - (f["bid"] if want_side == "SELL" else f["ask"])) > TOL \
                or abs(f["fill_px"] - px[lg["instrument_key"]]) > TOL:
            return "CLOSE_FILL_NOT_EXECUTABLE_BOOK"
        size = f.get("bid_qty") if want_side == "SELL" else f.get("ask_qty")
        if not _num(size) or size < units:
            return "CLOSE_FILL_SIZE_UNPROVEN"
    sell = math.fsum(px[lg["instrument_key"]] for lg in legs if lg["side"] == "LONG")
    buy = math.fsum(px[lg["instrument_key"]] for lg in legs if lg["side"] == "SHORT")
    fee = ev_v12_fees.one_side_fee(sell, buy, len(legs), units, market.ms_to_ist(c["closed_ms"]).date().isoformat())
    if abs(fee - c["exit_fee_rupees"]) > TOL * max(1.0, abs(fee)):
        return "CLOSE_FEE_MISMATCH"
    want = units * cash - entry_fee - fee
    return None if abs(want - c["net_rupees"]) <= TOL * max(1.0, abs(want)) else "CLOSE_NET_MISMATCH"


def _group(rows):
    by, refused = {}, {}
    for i, r in enumerate(rows or []):
        if not isinstance(r, dict) or r.get("kind") not in KINDS or not isinstance(r.get("payload"), dict) \
                or not isinstance(r.get("decision_id"), str) or not r["decision_id"]:
            did = r.get("decision_id") if isinstance(r, dict) else None
            refused[did if isinstance(did, str) and did else "ROW:%d" % i] = "REMOTE_EVENT_MALFORMED"
            continue
        events = by.setdefault(r["decision_id"], {})
        if r["kind"] in events and se.strict_dumps(events[r["kind"]]) != se.strict_dumps(r["payload"]):
            refused[r["decision_id"]] = "REMOTE_EVENT_REPEAT_DIFFERS"
        events[r["kind"]] = r["payload"]
    # A malformed event invalidates that identity's lifecycle. Restore other
    # independent identities while reporting the incomplete readback.
    return {did: ev for did, ev in by.items() if did not in refused}, refused


def recommendation_only(did, ev):
    """'RECOMMENDATION_ONLY' for a decision event that has NO admission and NO later lifecycle event (an unchosen ENTER, or an
    admission that never reached the server -- either way no position is provable); None otherwise. A close/settlement/exit event without
    an admission is NOT a recommendation: it implies a position existed, so _build refuses it and the gate stays closed."""
    if "decision" in ev and "admission" not in ev and not any(k in ev for k in ("exit_intent", "settlement", "close")):
        return "RECOMMENDATION_ONLY"
    return None


def _build(did, ev, now_ms):
    """-> (plan, None) or (None, named refusal). Every remote event is verified against the plan's OWN sealed admission before it is
    applied; any event that fails refuses the whole plan (never a half-applied state), without touching other plans."""
    dec = ev.get("decision")
    if dec is None:
        return None, "DECISION_EVENT_MISSING"
    try:
        plans.verify_decision(dec)
    except plans.PlanError as error:
        return None, "DECISION_INVALID:" + str(error)
    if dec.get("decision_id") != did:
        return None, "DECISION_ID_MISMATCH"
    adm_ev = ev.get("admission")
    if adm_ev is None:
        return None, "LIFECYCLE_EVENTS_WITHOUT_ADMISSION"
    adm = adm_ev.get("admission")
    if not isinstance(adm, dict):
        return None, "ADMISSION_RECORD_NOT_IN_EVENT"             # an event written before the sealed record was synced
    if adm.get("admission_hash") != se.canon_hash({k: v for k, v in adm.items() if k != "admission_hash"}):
        return None, "ADMISSION_HASH_MISMATCH"
    if adm.get("entry_decision_id") != did or adm.get("entry_decision_hash") != dec["decision_hash"]:
        return None, "ADMISSION_DECISION_LINK_BROKEN"
    admitted_ms = adm["admitted_ms"]
    p = {"plan_id": did, "status": "OPEN", "decision": dec, "admission": adm, "updates": [], "close": None,
         "admitted_ms": admitted_ms, "exit_intent": None}
    plans._append(p, "ADMITTED", admitted_ms, {"mode": "PAPER", "admission_id": adm["admission_id"], "admission_hash": adm["admission_hash"]})
    xi, st, close = ev.get("exit_intent"), ev.get("settlement"), ev.get("close")
    if isinstance(xi, dict) and xi.get("trigger") in plans.EXIT_REASONS and xi.get("resolution") != "HOLD_TO_SETTLEMENT" \
            and _num(xi.get("as_of_ms")):
        plans._set_exit_intent(p, xi["trigger"], xi["as_of_ms"], None)
    if st is not None:
        why = verify_settlement(did, dec, adm, st)
        if why:
            return None, why
        plans._enter_settlement(p, st["entered_ms"], voluntary=st["mode"] == "HOLD_BY_DECISION", decision_record=st.get("decision"))
    if close is not None:
        why = verify_close(did, dec, adm, close)
        if why:
            return None, why
        c = close["close"]
        if c.get("mode") == "OFFICIAL_SETTLEMENT":
            if p["status"] != "SETTLEMENT_PENDING":                # the transition event may be absent; the close itself proves cessation
                plans._enter_settlement(p, min(c["closed_ms"], c["official"]["published_ms"]), voluntary=False, decision_record=None)
            plans._append(p, "SETTLED", c["closed_ms"], {"close_id": c["close_id"], "settlement_value": c.get("settlement_value"),
                                                          "net_rupees": c["net_rupees"], "costs_basis": c.get("costs_basis")})
        else:
            plans._append(p, "CLOSED", c["closed_ms"], {"close_id": c["close_id"], "trigger": c["trigger"], "net_rupees": c["net_rupees"]})
        p["close"] = c
        p["status"] = "CLOSED"
        p["close_confirmation"] = {"state": "CONFIRMED", "source": "SERVER_EVENT_RESTORED"}
    p["restored"] = {"source": "BNF_PAPER_EVENTS_OWNER_SCOPED", "restored_ms": now_ms, "events": sorted(ev),
                     "monitor_ticks": "NOT_SYNCED_NOT_RECONSTRUCTED"}
    try:
        plans.verify_plan(p)
    except plans.PlanError as error:
        return None, "RESTORED_PLAN_FAILED_VERIFICATION:" + str(error)
    return p, None


_RANK = {plans.ADMISSION_PENDING: -1, "OPEN": 0, "EXIT_PENDING": 1, "SETTLEMENT_PENDING": 2, "CLOSED": 3}


def restore(store_dir, rows, now_ms):
    """Rebuild missing plans and move partly restored ones FORWARD. Returns {restored, advanced, already_present, conflicts, refused}.

    Forward reconciliation (safe by construction): a plan that exists locally with the SAME decision and admission hashes may be advanced
    by a remote event the local cache has not seen (OPEN -> SETTLEMENT_PENDING -> CLOSED, e.g. it was closed from a previous install or
    the late close upload arrived after a partial restore) -- only when that event verifies against the local admission, and never
    backwards: a local state that is ahead of the remote one is reported (the phone's outbox will deliver it), a different admission is a
    CONFLICT that is reported and left alone. Nothing is ever overwritten and no fill, fee or P&L is invented."""
    out = {"restored": [], "advanced": [], "already_present": [], "conflicts": [], "refused": {}, "recommendations": []}
    by, malformed = _group(rows)
    out["refused"].update(malformed)
    with plans._lock(plans.check_dir(store_dir)):
        doc = plans._read(store_dir)
        have = {p["plan_id"]: p for p in doc["plans"]}
        changed = False
        for did in sorted(by):
            kind = recommendation_only(did, by[did])
            if kind == "RECOMMENDATION_ONLY":
                # A recommendation the owner never took (or whose admission was never confirmed remotely) is NOT a position: it holds no capital
                # and does not block recovery. It stays on the server for analysis and is listed here, never turned into a plan.
                out["recommendations"].append(did)
                continue
            p, why = _build(did, by[did], now_ms)
            if p is None:
                out["refused"][did] = why
                continue
            local = have.get(did)
            if local is not None and 'archive_ref' in local:
                try:
                    local = plans._plan(doc, did)
                    have[did] = local
                except plans.PlanError as error:
                    out['refused'][did] = str(error)
                    continue
            if local is None:
                doc["plans"].append(p)
                have[did] = p
                out["restored"].append(did)
                changed = True
                continue
            same = local["decision"]["decision_hash"] == p["decision"]["decision_hash"] and local["admission"]["admission_hash"] == p["admission"]["admission_hash"]
            if not same:
                out["conflicts"].append({"plan_id": did, "local": "DIFFERENT_RECORD", "remote": p["status"], "action": "NONE_REPORTED_ONLY"})
                continue
            if local["status"] in (plans.ADMISSION_PENDING, plans.ADMISSION_EXPIRED):
                # The owner's server record HOLDS this admission (restore reads only events bnf_admit committed): the request was accepted -- the
                # response was lost, or the phone expired it a moment too early. The position is real (the server reserved its capital): open it
                # through the ONE transition, then continue as an ordinary forward reconciliation.
                plans.verify_plan(local)
                was = plans.open_in_place(local, now_ms, "SERVER_EVENT_RESTORED")
                out["advanced"].append({"plan_id": did, "from": was, "to": "OPEN"})
                changed = True
            if local["status"] == plans.ADMISSION_REJECTED:
                out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "LOCAL_REJECTED_BY_SERVER_REPORTED_ONLY"})
                continue
            if (p["status"] == "CLOSED" and local["status"] == "CLOSED" and isinstance(p.get("close"), dict) and isinstance(local.get("close"), dict)
                    and se.canon_hash(p["close"]) != se.canon_hash(local["close"])
                    and (local.get("close_confirmation") or {}).get("state") in ("PENDING", "CONFLICT")):
                # ANOTHER device's close reached the server first. The server's is the one that counts; this phone's provisional close is kept,
                # visibly, as superseded (never silently dropped) and the position's economics become the server's single close.
                try:
                    plans.verify_plan(local)
                    local.setdefault("superseded_closes", []).append(dict(local["close"], superseded_ms=now_ms,
                                                                          superseded_by_close_id=p["close"]["close_id"]))
                    c = p["close"]
                    plans._append(local, "CLOSE_SUPERSEDED_BY_SERVER", now_ms, {"close_id": c["close_id"], "net_rupees": c["net_rupees"],
                                                                                "superseded_close_id": local["close"]["close_id"]})
                    local["close"] = c
                    local["close_confirmation"] = {"state": "CONFIRMED", "source": "SERVER_CLOSE_ADOPTED", "at_ms": now_ms}
                    plans.verify_plan(local)
                except plans.PlanError as error:
                    out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "CLOSE_ADOPTION_REFUSED:" + str(error)})
                    continue
                out["advanced"].append({"plan_id": did, "from": "CLOSED_PROVISIONAL", "to": "CLOSED_SERVER_CLOSE_ADOPTED"})
                changed = True
                continue
            if (p["status"] == "CLOSED" and local["status"] == "CLOSED" and isinstance(p.get("close"), dict) and isinstance(local.get("close"), dict)
                    and se.canon_hash(p["close"]) == se.canon_hash(local["close"])
                    and (local.get("close_confirmation") or {}).get("state") in ("PENDING", "CONFLICT")):
                # The owner's server record holds EXACTLY this close (verified by _build against the sealed admission: identity, fills, fee, net).
                # The retry row may be gone (acked before the verdict was written, a reinstall, a lost queue): the server's copy IS the confirmation.
                # Confirmed durably, once, under the store lock; a second restore finds it confirmed and changes nothing. Fill evidence is untouched.
                try:
                    plans.verify_plan(local)
                    plans.confirm_close_in_place(local, now_ms, "SERVER_EVENT_IDENTICAL_CLOSE_RESTORED")
                    plans.verify_plan(local)
                except plans.PlanError as error:
                    out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "CLOSE_CONFIRMATION_REFUSED:" + str(error)})
                    continue
                out["advanced"].append({"plan_id": did, "from": "CLOSED_PROVISIONAL", "to": "CLOSED_CONFIRMED"})
                changed = True
                continue
            if _RANK[p["status"]] > _RANK[local["status"]]:
                # forward-only: replay the verified remote transition onto the LOCAL plan (its own hash chain is kept and extended)
                before = local["status"]
                try:
                    plans.verify_plan(local)
                    if p.get("close") is not None:
                        c = p["close"]
                        if local["status"] in ("OPEN", "EXIT_PENDING") and c.get("mode") == "OFFICIAL_SETTLEMENT":
                            plans._enter_settlement(local, min(c["closed_ms"], c["official"]["published_ms"]), voluntary=False, decision_record=None)
                        plans._append(local, "SETTLED" if c.get("mode") == "OFFICIAL_SETTLEMENT" else "CLOSED", c["closed_ms"],
                                      {"close_id": c["close_id"], "trigger": c["trigger"], "net_rupees": c["net_rupees"]} if c.get("mode") != "OFFICIAL_SETTLEMENT"
                                      else {"close_id": c["close_id"], "settlement_value": c.get("settlement_value"), "net_rupees": c["net_rupees"],
                                            "costs_basis": c.get("costs_basis")})
                        local["close"], local["status"] = c, "CLOSED"
                        local["close_confirmation"] = dict(p["close_confirmation"])
                    elif p["status"] == "SETTLEMENT_PENDING" and local["status"] in ("OPEN", "EXIT_PENDING"):
                        st = p["settlement"]
                        plans._enter_settlement(local, st["entered_ms"], voluntary=st["mode"] == "HOLD_BY_DECISION", decision_record=st.get("decision"))
                    elif p["status"] == "EXIT_PENDING" and local["status"] == "OPEN":
                        plans._set_exit_intent(local, p["exit_intent"]["trigger"], p["exit_intent"]["first_ms"], None)
                    local["reconciled_forward"] = {"source": "BNF_PAPER_EVENTS_OWNER_SCOPED", "at_ms": now_ms, "to": p["status"]}
                    plans.verify_plan(local)
                except plans.PlanError as error:
                    out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "FORWARD_RECONCILE_REFUSED:" + str(error)})
                    continue
                out["advanced"].append({"plan_id": did, "from": before, "to": p["status"]})
                changed = True
            elif _RANK[p["status"]] < _RANK[local["status"]]:
                out["already_present"].append(did)
                out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "LOCAL_AHEAD_OUTBOX_DELIVERS"})
            else:
                if p["status"] == "CLOSED" and se.canon_hash(p.get("close")) != se.canon_hash(local.get("close")):
                    out["conflicts"].append({"plan_id": did, "local": "CLOSED", "remote": "CLOSED",
                                             "action": "CONFIRMED_CLOSE_DIFFERS"})
                else:
                    out["already_present"].append(did)
        if changed:
            plans._write(store_dir, doc)
    return out


def restore_json(store_dir, rows_json, now_ms):
    try:
        rows = json.loads(rows_json)
    except (TypeError, ValueError):
        return se.strict_dumps({"status": "REFUSED", "reason": "ROWS_NOT_JSON"})
    return se.strict_dumps(dict(restore(store_dir, rows, now_ms), status="OK"))


# ------------------------------------------------------------------------------------------------ restore state, gate and entry points
import os  # noqa: E402

STATE_DIR = "bnf_restore_v1"
STATE_FILE = "state.json"
RECHECK_MS = 24 * 3600 * 1000                       # a complete restore is re-reconciled forward at most daily (best effort, never gating)
BACKOFF_MS = (60_000, 120_000, 300_000, 900_000, 3_600_000)


def _state_path(files_dir):
    return os.path.join(files_dir, STATE_DIR, STATE_FILE)


def read_state(files_dir):
    try:
        with open(_state_path(files_dir), "r", encoding="utf-8") as fh:
            st = json.load(fh)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(files_dir, st):
    d = os.path.join(files_dir, STATE_DIR)
    os.makedirs(d, exist_ok=True)
    tmp = _state_path(files_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(st, sort_keys=True, separators=(",", ":"), allow_nan=False))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, _state_path(files_dir))


def cache_empty(files_dir):
    """True when this phone holds NO Paper plan and NO unsent lifecycle event: nothing here can be the owner's only record, so
    whatever the owner has remotely is unknown to this cache."""
    store = os.path.join(files_dir, plans.STATE_DIR_NAME)
    try:
        if os.path.isdir(store) and plans.plan_overview(store):
            return False
    except Exception:
        return False                                     # an unreadable store is NOT an empty one
    ob = os.path.join(files_dir, "bnf_sync_outbox_v1")
    if os.path.isdir(ob) and any(n.endswith(".json") for n in os.listdir(ob)):
        return False
    return True


def request_recheck(files_dir):
    """Make the next status() say needed=True (a conflict was found: the owner's server record must be re-read). Never gates by itself."""
    st = read_state(files_dir)
    st["completed_ms"] = 0
    st["next_attempt_ms"] = 0
    _write_state(files_dir, st)


def status(files_dir, now_ms):
    st = read_state(files_dir)
    done = st.get("status") == "COMPLETE"
    empty = cache_empty(files_dir)
    unresolved = int(st.get("unresolved_conflicts", st.get("conflicts", 0)) or 0)
    refused = int(st.get("refused") or 0)
    integrity = int(st.get("integrity_refused") or 0)
    due = (not done) or bool(unresolved or refused or integrity) or (now_ms - int(st.get("completed_ms") or 0) >= RECHECK_MS)
    nxt = int(st.get("next_attempt_ms") or 0)
    return {"needed": bool(due and now_ms >= nxt), "gating": bool(unresolved or refused or integrity or (empty and not done)), "state": st.get("status", "NOT_ATTEMPTED"),
            "attempts": int(st.get("attempts") or 0), "next_attempt_ms": nxt, "cache_empty": empty,
            "refused": st.get("refused", 0), "integrity_refused": integrity, "last_error": st.get("last_error")}


def gate(files_dir, settings):
    """None when new recommendations/admissions may proceed, else the named reason. An EMPTY cache that has not completed a verified
    owner-scoped readback must not recommend or admit: positions held remotely would be duplicated. Existing installs (a store or an
    unsent event) are the writer of their own record and are not gated. The owner may explicitly start fresh (settings
    remote_restore_override)."""
    st = read_state(files_dir)
    if int(st.get("integrity_refused") or 0):
        return "REMOTE_RESTORE_INTEGRITY_UNPROVEN"
    unresolved = int(st.get("unresolved_conflicts", st.get("conflicts", 0)) or 0)
    if unresolved:
        return "REMOTE_RESTORE_REFUSED_%d_PLANS_UNPROVEN" % unresolved
    if isinstance(settings, dict) and settings.get("remote_restore_override") is True:
        return None
    if st.get("status") == "COMPLETE" and int(st.get("refused") or 0) == 0:
        return None
    if st.get("status") == "COMPLETE":
        return "REMOTE_RESTORE_REFUSED_%d_PLANS_UNPROVEN" % int(st.get("refused") or 0)
    if cache_empty(files_dir):
        return "REMOTE_RESTORE_NOT_COMPLETED:" + str(st.get("status", "NOT_ATTEMPTED"))
    return None


def apply_rows(files_dir, rows, now_ms):
    store = os.path.join(files_dir, plans.STATE_DIR_NAME)
    os.makedirs(store, exist_ok=True)
    res = restore(store, rows, now_ms)
    prev = read_state(files_dir)
    _write_state(files_dir, {"status": "COMPLETE", "completed_ms": now_ms, "attempts": 0, "next_attempt_ms": 0, "last_error": None,
                             "rows": len(rows or []), "restored": len(res["restored"]), "advanced": len(res["advanced"]),
                             "refused": len(res["refused"]), "conflicts": len(res["conflicts"]),
                             "unresolved_conflicts": sum(c["action"] != "LOCAL_AHEAD_OUTBOX_DELIVERS" for c in res["conflicts"]),
                             "recommendations": len(res["recommendations"]),
                             "first_completed_ms": prev.get("first_completed_ms") or now_ms})
    return res


# A failed read caused by the account session (not signed in / sign-in expired) is not an outage: backing off for up to an hour would keep the
# restore gate closed long after the owner has signed in again. Those are retried at the very next poll and do not escalate the backoff.
SESSION_FAILURE_PREFIXES = ("NO_SESSION", "AUTH_EXPIRED", "OWNER_UNVERIFIED")


def record_failure(files_dir, reason, now_ms):
    st = read_state(files_dir)
    n = int(st.get("attempts") or 0)
    if str(reason).upper().startswith(SESSION_FAILURE_PREFIXES):
        st.update(status=st.get("status") if st.get("status") == "COMPLETE" else "FAILED", last_error=str(reason)[:120], next_attempt_ms=int(now_ms))
        _write_state(files_dir, st)
        return st
    st.update(status=st.get("status") if st.get("status") == "COMPLETE" else "FAILED", attempts=n + 1, last_error=str(reason)[:120],
              next_attempt_ms=now_ms + BACKOFF_MS[min(n, len(BACKOFF_MS) - 1)])
    _write_state(files_dir, st)
    return st


def status_json(files_dir, now_ms):
    return se.strict_dumps(status(files_dir, int(now_ms)))


def _integrity_refusal(files_dir, reason, now_ms, refused=None):
    """A corrupt transport batch is NOT a completed read. Apply no plan changes.
    Persist the failure even with a populated cache or an earlier COMPLETE
    read. Only a subsequent successful read can clear this integrity gate."""
    now_ms = int(now_ms)
    refused = refused or {}
    st = read_state(files_dir)
    n = int(st.get("attempts") or 0)
    st.update(status="FAILED", integrity_refused=max(1, len(refused)),
              attempts=n + 1, last_error=reason,
              next_attempt_ms=now_ms + BACKOFF_MS[min(n, len(BACKOFF_MS) - 1)])
    _write_state(files_dir, st)
    return se.strict_dumps({"status": "REFUSED", "reason": reason,
                            "failure_recorded": True, "refused": refused,
                            "restored": [], "advanced": [], "already_present": [],
                            "conflicts": [], "recommendations": []})


def _strict_remote_json(raw):
    def reject_constant(_):
        raise ValueError("NONFINITE_REMOTE_JSON")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("NONFINITE_REMOTE_JSON")
        return number

    return json.loads(raw, parse_constant=reject_constant, parse_float=finite_float)


def _apply_verified_remote_rows(files_dir, rows, now_ms):
    # A contradictory or malformed page breaks the consistency proof for
    # the WHOLE batch. Preflight before touching any plan or claiming COMPLETE.
    _, refused = _group(rows)
    if refused:
        reason = ("EVENT_REPEAT_DIFFERS" if "REMOTE_EVENT_REPEAT_DIFFERS" in refused.values()
                  else "REMOTE_EVENT_MALFORMED")
        return _integrity_refusal(files_dir, reason, now_ms, refused)
    seen, deduped = set(), []
    for r in rows:
        key = (r["decision_id"], r["kind"])
        if key not in seen:
            seen.add(key)
            deduped.append(r)
    return se.strict_dumps(dict(apply_rows(files_dir, deduped, int(now_ms)), status="OK"))


def apply_json(files_dir, rows_json, now_ms):
    try:
        rows = _strict_remote_json(rows_json)
        if not isinstance(rows, list):
            raise ValueError
    except (TypeError, ValueError):
        return _integrity_refusal(files_dir, "ROWS_NOT_A_LIST", now_ms)
    return _apply_verified_remote_rows(files_dir, rows, now_ms)


def apply_pages_json(files_dir, pages_json, now_ms):
    """`pages_json` is a JSON array of RAW page texts (each a JSON array of {decision_id, kind, payload} exactly as the server sent it).
    Parsing here, not on the Android side, keeps 64300.0 a float: an org.json round trip would print 64300 and break the sealed hashes."""
    try:
        pages = _strict_remote_json(pages_json)
        if not isinstance(pages, list):
            raise ValueError
        rows = []
        for text in pages:
            part = _strict_remote_json(text)
            if not isinstance(part, list):
                raise ValueError
            rows.extend(part)
    except (TypeError, ValueError):
        return _integrity_refusal(files_dir, "PAGES_NOT_JSON_ARRAYS", now_ms)
    return _apply_verified_remote_rows(files_dir, rows, now_ms)


def record_failure_json(files_dir, reason, now_ms):
    return se.strict_dumps(record_failure(files_dir, reason, int(now_ms)))
