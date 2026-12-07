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

import bnf_decision_plan_v1 as plans
import bnf_scenario_engine_v1 as se

KINDS = ("decision", "admission", "exit_intent", "close")


def _group(rows):
    by = {}
    for r in rows or []:
        if not isinstance(r, dict) or r.get("kind") not in KINDS or not isinstance(r.get("payload"), dict) \
                or not isinstance(r.get("decision_id"), str):
            continue
        by.setdefault(r["decision_id"], {})[r["kind"]] = r["payload"]
    return by


def _build(did, ev, now_ms):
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
        return None, "ADMISSION_EVENT_MISSING"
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
    xi = ev.get("exit_intent")
    close = ev.get("close")
    if isinstance(xi, dict):
        if xi.get("resolution") == "HOLD_TO_SETTLEMENT":
            plans._enter_settlement(p, xi["as_of_ms"], voluntary=True, decision_record=xi.get("expiry_decision"))
        elif xi.get("trigger") in plans.EXIT_REASONS:
            plans._set_exit_intent(p, xi["trigger"], xi["as_of_ms"], None)
    if isinstance(close, dict):
        need = ("close_id", "trigger", "closed_ms", "net_rupees", "exit_prices", "exit_fee_rupees")
        if any(k not in close for k in need):
            return None, "CLOSE_EVENT_INCOMPLETE"
        if close.get("mode") == "OFFICIAL_SETTLEMENT":
            if p["status"] != "SETTLEMENT_PENDING":
                plans._enter_settlement(p, close["closed_ms"], voluntary=False, decision_record=None)
            plans._append(p, "SETTLED", close["closed_ms"], {"close_id": close["close_id"], "settlement_value": close.get("settlement_value"),
                                                              "net_rupees": close["net_rupees"], "costs_basis": close.get("costs_basis")})
        else:
            plans._append(p, "CLOSED", close["closed_ms"], {"close_id": close["close_id"], "trigger": close["trigger"],
                                                            "net_rupees": close["net_rupees"]})
        p["close"] = close
        p["status"] = "CLOSED"
    p["restored"] = {"source": "BNF_PAPER_EVENTS_OWNER_SCOPED", "restored_ms": now_ms, "events": sorted(ev),
                     "monitor_ticks": "NOT_SYNCED_NOT_RECONSTRUCTED"}
    try:
        plans.verify_plan(p)
    except plans.PlanError as error:
        return None, "RESTORED_PLAN_FAILED_VERIFICATION:" + str(error)
    return p, None


def restore(store_dir, rows, now_ms):
    """Rebuild plans missing from `store_dir`. Returns {restored, already_present, conflicts, refused}."""
    out = {"restored": [], "already_present": [], "conflicts": [], "refused": {}}
    by = _group(rows)
    with plans._lock(plans.check_dir(store_dir)):
        doc = plans._read(store_dir)
        have = {p["plan_id"]: p for p in doc["plans"]}
        changed = False
        for did in sorted(by):
            p, why = _build(did, by[did], now_ms)
            if p is None:
                out["refused"][did] = why
                continue
            local = have.get(did)
            if local is None:
                doc["plans"].append(p)
                have[did] = p
                out["restored"].append(did)
                changed = True
            elif local["decision"]["decision_hash"] == p["decision"]["decision_hash"] and local["admission"]["admission_hash"] == p["admission"]["admission_hash"]:
                out["already_present"].append(did)
                if local["status"] != p["status"]:
                    out["conflicts"].append({"plan_id": did, "local": local["status"], "remote": p["status"], "action": "NONE_REPORTED_ONLY"})
            else:
                out["conflicts"].append({"plan_id": did, "local": "DIFFERENT_RECORD", "remote": p["status"], "action": "NONE_REPORTED_ONLY"})
        if changed:
            plans._write(store_dir, doc)
    return out


def restore_json(store_dir, rows_json, now_ms):
    try:
        rows = json.loads(rows_json)
    except (TypeError, ValueError):
        return se.strict_dumps({"status": "REFUSED", "reason": "ROWS_NOT_JSON"})
    return se.strict_dumps(dict(restore(store_dir, rows, now_ms), status="OK"))
