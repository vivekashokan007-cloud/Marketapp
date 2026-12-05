"""bnf_decision_plan_v1 — Checkpoint 2 versioned decision + exit-plan schema and durable lifecycle (RESEARCH_ONLY).

One schema (mr.bnf_decision_exit_plan.v1) carries what the existing Trade card, Paper admission, HOLD/EXIT,
notifications and review need, under ONE decision_id (blueprint L143-L149):
  * immutable entry provenance (quotes, capture ids, model artifact, scenario set, policy, budgets, b554 per-index
    decision) sealed by decision_hash; never overwritten (L149);
  * exit_contract: planned exit = min(horizon exit, pre-expiry deadline), forecast-supported target / stop,
    worst-case loss, affordability and margin stored separately;
  * append-only position_forecast_update records, hash-chained (L149);
  * HOLD / EXIT_TARGET / EXIT_STOP / EXIT_FORECAST_DECAY / EXIT_DEADLINE from fresh executable quotes only (L145-L147);
    a trigger without valid quotes -> EXIT_PENDING, never a fabricated fill or an extended deadline (L148);
  * restart recovery (integrity check; overdue OPEN -> EXIT_PENDING) and close-at-most-once.
Storage reuses the existing local components (daily_review_v1._atomic_write, local_lock_v1.FileLock), in its own
app-private directory 'bnf_decision_v1' — the manual Paper store and single_leg_v1 are untouched. Paper only:
admission refuses when Real is enabled or Paper mode is off. Not wired into the app (owner approval required).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta

import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc
import bnf_scenario_engine_v1 as se
from daily_review_v1 import _atomic_write
from local_lock_v1 import FileLock

SCHEMA = "mr.bnf_decision_exit_plan.v1"
EXIT_CONTRACT_VERSION = "bnf_exit_contract_v1"
STATE_DIR_NAME = "bnf_decision_v1"
DOC = "plans.json"
ADMIT_MAX_DECISION_AGE_S = 360          # same freshness window as single_leg_store_v1
PRE_EXPIRY_GUARD_MIN = fc.CLOSE_GUARD_MIN
OPEN_STATES = ("OPEN", "EXIT_PENDING")
EXIT_REASONS = ("EXIT_DEADLINE", "EXIT_STOP", "EXIT_TARGET", "EXIT_FORECAST_DECAY")


class PlanError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ schema
def pre_expiry_deadline_ms(expiry):
    return ms.ist_to_ms(ms.expiry_close(expiry) - timedelta(minutes=PRE_EXPIRY_GUARD_MIN))


def build_decision(selection, *, cutoff_ms, session_date, b554_decision=None, input_provenance=None):
    """ENTER or WAIT decision record. decision_id is deterministic in the decision content."""
    ch = selection.get("chosen")
    action = selection["action"]
    if action not in ("ENTER", "WAIT") or (action == "ENTER") != bool(ch):
        raise PlanError("SELECTION_INCONSISTENT")
    prov = {"cutoff_ms": cutoff_ms, "cutoff_ist": ms.ms_to_ist(cutoff_ms).isoformat(), "session_date": session_date,
            "index": "BNF", "selector_version": selection["version"], "policy": selection["policy"],
            "budgets": selection["budgets"], "model_notes": selection.get("model_notes", {}),
            "b554_by_index_bnf": b554_decision, "inputs": input_provenance or {},
            "module_versions": {"state": ms.VERSION, "forecaster": fc.STEP1_VERSION, "scenarios": se.VERSION}}
    exit_contract = trade_card = None
    if ch:
        ev = ch["economics"]
        deadline = min(ch["horizon_t1_ms"], pre_expiry_deadline_ms(ev["expiry"]))
        prov.update(candidate_id=ch["candidate_id"], model_id=ch["model_id"], artifact_id=ev["artifact_id"],
                    scenario_set_id=ch["scenario_set_id"], horizon=ch["horizon"],
                    legs=[dict(lg) for lg in ev["legs"]], entry_fee_rupees=ev["entry_fee_rupees"],
                    forecast_stats=ch["stats"])
        exit_contract = {"version": EXIT_CONTRACT_VERSION, "structure": ch["kind"], "units": ev["units"],
                         "expiry": ev["expiry"],
                         "legs": [{"instrument_key": lg["instrument_key"], "side": lg["side"], "strike": lg["strike"],
                                   "option_type": lg["option_type"], "entry_px": lg["entry_px"]} for lg in ev["legs"]],
                         "planned_exit_ms": ch["horizon_t1_ms"], "pre_expiry_deadline_ms": pre_expiry_deadline_ms(ev["expiry"]),
                         "deadline_ms": deadline, "deadline_ist": ms.ms_to_ist(deadline).isoformat(),
                         "planned_target_rupees": ch["planned_target_rupees"],
                         "planned_stop_rupees": ch["planned_stop_rupees"],
                         "worst_case_loss_rupees": ch["worst_case_loss_rupees"],
                         "worst_case_basis": ch["worst_case_basis"],
                         "affordability_capital_rupees": ch["affordability_capital_rupees"],
                         "required_margin_rupees": ch["required_margin_rupees"],
                         "remaining_risk_limit_rupees": selection["budgets"].get("max_loss_budget_rupees"),
                         "entry_fee_rupees": ev["entry_fee_rupees"]}
    body = {"schema": SCHEMA, "authority": "RESEARCH_ONLY", "activation": "NOT_ACTIVATED_OWNER_APPROVAL_REQUIRED",
            "action": action, "entry_provenance": prov, "exit_contract": exit_contract,
            "review": {"n_candidates": selection["n_candidates"], "n_eligible": selection["n_eligible"],
                       "binding_refusal_counts": selection["binding_refusal_counts"],
                       "horizon_refusals": selection["horizon_refusals"]}}
    decision_id = "bnfd1_" + se.canon_hash(body)[:24]
    if exit_contract:
        lg = exit_contract["legs"]
        trade_card = {"decision_id": decision_id, "index": "BNF", "action": "ENTER", "structure": exit_contract["structure"],
                      "legs": ["%s %s %d %s @ %.2f" % (l["side"], exit_contract["expiry"], l["strike"], l["option_type"], l["entry_px"]) for l in lg],
                      "target_rupees": exit_contract["planned_target_rupees"], "stop_rupees": exit_contract["planned_stop_rupees"],
                      "max_loss_rupees": exit_contract["worst_case_loss_rupees"],
                      "capital_rupees": exit_contract["affordability_capital_rupees"], "exit_by_ist": exit_contract["deadline_ist"],
                      "mode": "PAPER"}
    else:
        trade_card = {"decision_id": decision_id, "index": "BNF", "action": "WAIT",
                      "why": sorted(body["review"]["binding_refusal_counts"], key=lambda k: -body["review"]["binding_refusal_counts"][k])[:3],
                      "mode": "PAPER"}
    notification = {"decision_id": decision_id, "title": "BNF %s" % action,
                    "body": (trade_card["structure"] + " exit by " + trade_card["exit_by_ist"]) if action == "ENTER"
                    else "WAIT: " + ", ".join(trade_card["why"])}
    rec = dict(body, decision_id=decision_id, trade_card=trade_card, notification=notification)
    return dict(rec, decision_hash=se.canon_hash(rec))


def verify_decision(dec):
    if not isinstance(dec, dict) or dec.get("schema") != SCHEMA:
        raise PlanError("DECISION_SCHEMA_INVALID")
    if dec.get("decision_hash") != se.canon_hash({k: v for k, v in dec.items() if k != "decision_hash"}):
        raise PlanError("DECISION_HASH_MISMATCH")
    return dec


# ------------------------------------------------------------------------------------------------ store
def check_dir(d):
    if not isinstance(d, str) or not os.path.isabs(d) or os.path.basename(os.path.normpath(d)) != STATE_DIR_NAME:
        raise PlanError("STATE_DIR_INVALID")
    return d


def _lock(d):
    os.makedirs(d, exist_ok=True)
    return FileLock(os.path.join(d, ".lock"), timeout_s=5.0)


def _read(d):
    try:
        with open(os.path.join(d, DOC), "rb") as f:
            doc = json.loads(f.read().decode())
    except FileNotFoundError:
        return {"schema": SCHEMA + ".store", "plans": []}
    except Exception:
        raise PlanError("STORE_CORRUPT")              # fail closed: never invent state
    if not isinstance(doc, dict) or not isinstance(doc.get("plans"), list):
        raise PlanError("STORE_CORRUPT")
    return doc


def _write(d, doc):
    _atomic_write(os.path.join(d, DOC), json.dumps(doc, sort_keys=True, separators=(",", ":")).encode())


def _plan(doc, plan_id):
    p = next((p for p in doc["plans"] if p["plan_id"] == plan_id), None)
    if p is None:
        raise PlanError("PLAN_NOT_FOUND")
    return p


def _append(p, kind, now_ms, payload):
    prev = p["updates"][-1]["hash"] if p["updates"] else p["decision"]["decision_hash"]
    u = {"seq": len(p["updates"]), "kind": kind, "plan_id": p["plan_id"], "entry_decision_id": p["plan_id"],
         "eval_ts_ms": now_ms, "eval_ts_ist": ms.ms_to_ist(now_ms).isoformat(), "prev_hash": prev, **payload}
    u["hash"] = se.canon_hash(u)
    p["updates"].append(u)
    return u


def verify_plan(p):
    verify_decision(p["decision"])
    prev = p["decision"]["decision_hash"]
    for i, u in enumerate(p["updates"]):
        if u["seq"] != i or u["prev_hash"] != prev or u["hash"] != se.canon_hash({k: v for k, v in u.items() if k != "hash"}):
            raise PlanError("UPDATE_CHAIN_BROKEN:%d" % i)
        prev = u["hash"]
    return p


def _quotes_valid(ec, leg_quotes, now_ms):
    """Fresh exact-contract executable quotes for every leg (broker snapshot re-validated at now)."""
    out = {}
    for lg in ec["legs"]:
        q = (leg_quotes or {}).get(lg["instrument_key"])
        ok, why = ms.admission_evidence(q, now_ms, ec["units"]) if q else (False, "QUOTE_MISSING")
        if not ok:
            return None, "%s:%s" % (lg["instrument_key"], why)
        out[lg["instrument_key"]] = q
    return out, None


def _close_now(ec, quotes, now_ms, fee_fn):
    sell = sum(quotes[l["instrument_key"]]["bid"] for l in ec["legs"] if l["side"] == "LONG")
    buy = sum(quotes[l["instrument_key"]]["ask"] for l in ec["legs"] if l["side"] == "SHORT")
    cash = sum((quotes[l["instrument_key"]]["bid"] - l["entry_px"]) if l["side"] == "LONG"
               else (l["entry_px"] - quotes[l["instrument_key"]]["ask"]) for l in ec["legs"])
    exit_fee = fee_fn(sell, buy, len(ec["legs"]), ec["units"], ms.ms_to_ist(now_ms).date().isoformat())
    return {"exit_fee_rupees": exit_fee, "net_rupees": ec["units"] * cash - ec["entry_fee_rupees"] - exit_fee,
            "exit_prices": {l["instrument_key"]: (quotes[l["instrument_key"]]["bid"] if l["side"] == "LONG"
                                                  else quotes[l["instrument_key"]]["ask"]) for l in ec["legs"]}}


def admit(d, decision, *, now_ms, admission_quotes, paper_mode=True, real_enabled=False):
    """Paper admission of an ENTER decision: idempotent by decision_id, fresh exact-contract evidence on every leg."""
    check_dir(d)
    if real_enabled:
        raise PlanError("REAL_DISABLED")
    if not paper_mode:
        raise PlanError("PAPER_MODE_REQUIRED")
    verify_decision(decision)
    if decision["action"] != "ENTER":
        raise PlanError("NOT_AN_ENTER_DECISION")
    if now_ms - decision["entry_provenance"]["cutoff_ms"] > ADMIT_MAX_DECISION_AGE_S * 1000:
        raise PlanError("DECISION_TOO_OLD")
    with _lock(d):
        doc = _read(d)
        for p in doc["plans"]:
            if p["plan_id"] == decision["decision_id"]:
                return {"status": "ALREADY_ADMITTED", "plan_id": p["plan_id"], "plan_status": p["status"]}
        _, why = _quotes_valid(decision["exit_contract"], admission_quotes, now_ms)
        if why:
            raise PlanError("ADMISSION_EVIDENCE_INVALID:" + why)
        p = {"plan_id": decision["decision_id"], "status": "OPEN", "decision": decision, "updates": [], "close": None,
             "admitted_ms": now_ms}
        _append(p, "ADMITTED", now_ms, {"mode": "PAPER"})
        doc["plans"].append(p)
        _write(d, doc)
    return {"status": "ADMITTED", "plan_id": p["plan_id"]}


def append_forecast_update(d, plan_id, *, now_ms, model_version, remaining_stats, artifact_id=None):
    """Append-only position_forecast_update (L149); the entry forecast is never modified."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] not in OPEN_STATES:
            raise PlanError("PLAN_NOT_OPEN")
        u = _append(p, "position_forecast_update", now_ms, {"model_version": model_version, "artifact_id": artifact_id,
                                                            "remaining_stats": remaining_stats})
        _write(d, doc)
    return u


def monitor(d, plan_id, *, now_ms, leg_quotes, fee_fn, remaining_stats=None):
    """HOLD / EXIT_* from fresh executable quotes; EXIT_PENDING when a trigger fires without valid quotes."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] == "CLOSED":
            return {"action": "CLOSED", "plan_id": plan_id}
        ec = p["decision"]["exit_contract"]
        quotes, why = _quotes_valid(ec, leg_quotes, now_ms)
        trigger, cn = None, None
        if now_ms >= ec["deadline_ms"]:
            trigger = "EXIT_DEADLINE"
        elif p["status"] == "EXIT_PENDING":
            trigger = p["updates"][-1].get("trigger") or "EXIT_PENDING_RETRY"
        if quotes:
            cn = _close_now(ec, quotes, now_ms, fee_fn)
            if trigger is None:
                if cn["net_rupees"] <= ec["planned_stop_rupees"]:
                    trigger = "EXIT_STOP"
                elif cn["net_rupees"] >= ec["planned_target_rupees"]:
                    trigger = "EXIT_TARGET"
                elif remaining_stats is not None and (remaining_stats["mean"] <= 0 or (
                        ec["remaining_risk_limit_rupees"] is not None
                        and remaining_stats["p10_var10"] < -ec["remaining_risk_limit_rupees"])):
                    trigger = "EXIT_FORECAST_DECAY"
        if trigger and not quotes:
            p["status"] = "EXIT_PENDING"
            out = {"action": "EXIT_PENDING", "trigger": trigger, "reason": why}
        elif trigger:
            out = {"action": "EXIT", "trigger": trigger, "close_now": cn}
        else:
            out = {"action": "HOLD", "close_now": cn, "reason": why}
        _append(p, "MONITOR", now_ms, {"result": out["action"], "trigger": out.get("trigger"),
                                       "close_now_net_rupees": (cn or {}).get("net_rupees"), "quote_issue": why,
                                       "remaining_stats": remaining_stats})
        _write(d, doc)
    return dict(out, plan_id=plan_id, plan_status=p["status"])


def close(d, plan_id, *, close_id, now_ms, leg_quotes, fee_fn, trigger):
    """Close at most once. A repeat (same or different close_id) returns the original close, never a 2nd P&L."""
    if trigger not in EXIT_REASONS and trigger != "EXIT_PENDING_RETRY":
        raise PlanError("EXIT_TRIGGER_INVALID")
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] == "CLOSED":
            return {"status": "ALREADY_CLOSED", "close": p["close"]}
        ec = p["decision"]["exit_contract"]
        quotes, why = _quotes_valid(ec, leg_quotes, now_ms)
        if not quotes:
            p["status"] = "EXIT_PENDING"
            _append(p, "CLOSE_DEFERRED", now_ms, {"trigger": trigger, "quote_issue": why})
            _write(d, doc)
            return {"status": "EXIT_PENDING", "reason": why}
        cn = _close_now(ec, quotes, now_ms, fee_fn)
        p["close"] = {"close_id": close_id, "trigger": trigger, "closed_ms": now_ms,
                      "closed_ist": ms.ms_to_ist(now_ms).isoformat(), **cn}
        p["status"] = "CLOSED"
        _append(p, "CLOSED", now_ms, {"close_id": close_id, "trigger": trigger, "net_rupees": cn["net_rupees"]})
        _write(d, doc)
    return {"status": "CLOSED", "close": p["close"]}


def recover(d, *, now_ms):
    """Restart recovery: verify every plan; overdue OPEN plans move to EXIT_PENDING (never silently extended)."""
    with _lock(check_dir(d)):
        doc = _read(d)
        changed, open_ids = False, []
        for p in doc["plans"]:
            verify_plan(p)
            if p["status"] == "OPEN" and now_ms >= p["decision"]["exit_contract"]["deadline_ms"]:
                p["status"] = "EXIT_PENDING"
                _append(p, "RECOVERED_OVERDUE", now_ms, {"trigger": "EXIT_DEADLINE"})
                changed = True
            if p["status"] in OPEN_STATES:
                open_ids.append((p["plan_id"], p["status"]))
        if changed:
            _write(d, doc)
    return {"open": open_ids, "n_plans": len(doc["plans"])}


def open_worst_case_rupees(d):
    doc = _read(check_dir(d))
    return sum(-p["decision"]["exit_contract"]["worst_case_loss_rupees"] for p in doc["plans"] if p["status"] in OPEN_STATES)
