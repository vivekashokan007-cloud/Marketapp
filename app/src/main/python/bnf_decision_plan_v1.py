"""bnf_decision_plan_v1 — Checkpoint 2 versioned decision + exit-plan schema and durable lifecycle (RESEARCH_ONLY).

One schema (mr.bnf_decision_exit_plan.v1) carries what the existing Trade card, Paper admission, HOLD/EXIT,
notifications and review need, under ONE decision_id (blueprint L143-L149):
  * immutable entry provenance (quotes, capture ids, model artifact, scenario set, policy, budgets, b554 per-index
    decision) sealed by decision_hash; never overwritten (L149);
  * exit_contract: forecast outlook and expiry deadline, forecast-supported target / stop,
    worst-case loss, affordability and margin stored separately;
  * append-only position_forecast_update records, hash-chained (L149);
  * HOLD / EXIT_TARGET / EXIT_STOP / EXIT_FORECAST_DECAY / EXIT_DEADLINE from fresh executable quotes only (L145-L147);
    a trigger without valid quotes -> EXIT_PENDING, never a fabricated fill or an extended deadline (L148);
  * restart recovery (integrity check; overdue OPEN -> EXIT_PENDING) and close-at-most-once.
  * Paper admission records ACTUAL fills from validated fresh side-specific snapshots (BUY at ask, SELL at bid),
    re-prices the original forecast scenarios at those fills and re-runs the shared selector gates; a separately
    sealed admission record links to the decision by decision_id + decision_hash. Monitoring uses the admission's
    effective exit contract (actual fills), never the decision-time entry prices.
Storage reuses the existing local components (daily_review_v1._atomic_write, local_lock_v1.FileLock), in its own
app-private directory 'bnf_decision_v1' — the manual Paper store and single_leg_v1 are untouched. Paper only:
admission refuses when Real is enabled or Paper mode is off. Not wired into the app (owner approval required).
"""
from __future__ import annotations

import math
import json
import os
from datetime import datetime, timedelta

import bnf_action_selector_v1 as sel
import bnf_market_state_v1 as ms
import bnf_premium_forecaster_v1 as fc
import bnf_scenario_engine_v1 as se
from daily_review_v1 import _atomic_write
from local_lock_v1 import FileLock

SCHEMA = "mr.bnf_decision_exit_plan.v1"
# The stored/uploaded decision is the COMPACT representation of what the brain decided (selected legs, exit contract, entry provenance,
# review counts -- not the full scenario/candidate tables). Its version and hash contract are part of the sealed content, so a reader can
# tell exactly how to verify it. A decision written before the field existed verifies as the legacy representation; an unknown version is
# refused, never guessed.
REPRESENTATION = {"version": "bnf_decision_compact_v1", "hash": "sha256_canonical_json_v1", "content": "SELECTED_CANDIDATE_EXIT_CONTRACT_AND_PROVENANCE"}
COMPACT_REPRESENTATION = dict(REPRESENTATION, version="bnf_decision_compact_v2")
SUPPORTED_REPRESENTATIONS = (REPRESENTATION["version"], COMPACT_REPRESENTATION["version"])
EXIT_CONTRACT_VERSION = "bnf_exit_contract_v1"
STATE_DIR_NAME = "bnf_decision_v1"
DOC = "plans.json"
ADMIT_MAX_DECISION_AGE_S = 360          # same freshness window as single_leg_store_v1
PRE_EXPIRY_GUARD_MIN = fc.CLOSE_GUARD_MIN
OPEN_STATES = ("OPEN", "EXIT_PENDING")
# A managed position exists only after the SERVER accepted its admission. Until then the entry is a REQUEST: it carries its sealed evidence and
# reserves capital/exposure (so a second tap cannot overspend) but it is NOT monitored, cannot be exited, produces no result and is not an outcome.
ADMISSION_PENDING = "ADMISSION_PENDING"
ADMISSION_EXPIRED = "ADMISSION_EXPIRED"          # terminal: never reached the server (or the server's own clock refused it) before expiry
ADMISSION_REQUEST_TTL_MS = 90_000                 # upper bound, further limited by each fill and the first forecast tick
ADMISSION_CLOCK_SKEW_MS = 30_000
HELD_STATES = OPEN_STATES + ("SETTLEMENT_PENDING",)     # exposure/limits count a position awaiting official settlement
EXIT_REASONS = ("EXIT_DEADLINE", "EXIT_STOP", "EXIT_TARGET", "EXIT_FORECAST_DECAY", "EXIT_THESIS_INVALIDATED", "EXIT_MANUAL")


class PlanError(Exception):
    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail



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
        deadline = pre_expiry_deadline_ms(ev["expiry"])
        prov.update(candidate_id=ch["candidate_id"], model_id=ch["model_id"], artifact_id=ev["artifact_id"],
                    scenario_set_id=ch["scenario_set_id"], horizon=ch["horizon"],
                    legs=[dict(lg) for lg in ev["legs"]], entry_fee_rupees=ev["entry_fee_rupees"],
                    forecast_stats=ch["stats"],
                    economics_basis={"kind": ch["kind"], "width": ch.get("width"), "units": ev["units"],
                                     "t1_ms": ev["t1_ms"], "net_debit_points": ev["net_debit_points"],
                                     "entry_fee_rupees": ev["entry_fee_rupees"],
                                     "n_independent_sessions": ch["n_independent_sessions"],
                                     "crosses_close": ch["crosses_close"],
                                     "required_margin_rupees": ch["required_margin_rupees"],
                                     "margin_includes_debit": ch.get("margin_includes_debit"),
                                     "max_exit_sell_premium_points": ev["max_exit_sell_premium_points"],
                                     "max_exit_buy_premium_points": ev["max_exit_buy_premium_points"],
                                     "path_model": ev["path_model"], "scenario_sessions": ev["scenario_sessions"],
                                     "scenario_pnl_by_sid": ev["pnl_by_sid"],
                                     "scenario_tick_pnl_by_sid": ev["tick_pnl_by_sid"]})
        if ch.get('candidate_forecast'):
            prov['candidate_forecast'] = ch['candidate_forecast']
            prov['candidate_seed'] = ch['candidate_seed']
        exit_contract = {"version": EXIT_CONTRACT_VERSION, "structure": ch["kind"], "units": ev["units"],
                         "expiry": ev["expiry"],
                         "legs": [{"instrument_key": lg["instrument_key"], "side": lg["side"], "strike": lg["strike"],
                                   "option_type": lg["option_type"], "entry_px": lg["entry_px"]} for lg in ev["legs"]],
                         "initial_outlook_ms": ch["horizon_t1_ms"], "planned_exit_ms": ch["horizon_t1_ms"], "pre_expiry_deadline_ms": pre_expiry_deadline_ms(ev["expiry"]),
                         "deadline_ms": deadline, "deadline_ist": ms.ms_to_ist(deadline).isoformat(),
                         "planned_target_rupees": ch["planned_target_rupees"],
                         "planned_stop_rupees": ch["planned_stop_rupees"],
                         "worst_case_loss_rupees": ch["worst_case_loss_rupees"],
                         "worst_case_basis": ch["worst_case_basis"],
                         "affordability_capital_rupees": ch["affordability_capital_rupees"],
                         "required_margin_rupees": ch["required_margin_rupees"],
                         "realized_stop_rupees": ch["realized_stop_rupees"],
                         "exit_policy": selection["policy"]["exit_policy"],
                         "monitor_cadence_ms": selection["policy"]["monitor_cadence_ms"],
                         "remaining_risk_limit_rupees": selection["budgets"].get("max_loss_budget_rupees"),
                         "entry_fee_rupees": ev["entry_fee_rupees"],
                         "thesis": ch.get("thesis"), "stop_px": ch.get("stop_px"), "target_px": ch.get("target_px")}
    body = {"schema": SCHEMA, "representation": REPRESENTATION, "authority": "RESEARCH_ONLY", "activation": "NOT_ACTIVATED_OWNER_APPROVAL_REQUIRED",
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
                      "target_px": exit_contract.get("target_px"), "stop_px": exit_contract.get("stop_px"),
                      "direction_sign": (exit_contract.get("thesis") or {}).get("direction_sign"),
                      "initial_outlook_ist": ms.ms_to_ist(exit_contract["initial_outlook_ms"]).isoformat(),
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


def compact_for_outbox(decision, max_bytes):
    """Compact an oversize decision before publishing its ID or persisting it locally."""
    import copy
    import bnf_decision_paths_v2 as paths_v2

    if len(se.strict_dumps(decision).encode("utf-8")) <= max_bytes:
        return decision
    verify_decision(decision)
    if (decision["action"] != "ENTER"
            or (decision.get("representation") or {}).get("version") != REPRESENTATION["version"]):
        raise PlanError("DECISION_COMPACTION_REQUIRES_LEGACY_ENTER")
    packed = copy.deepcopy({k: v for k, v in decision.items() if k != "entry_provenance"})
    prov = dict(decision["entry_provenance"])
    eb = dict(prov["economics_basis"])
    paths = eb.pop("scenario_tick_pnl_by_sid")
    ids = list(paths)
    eb["compact_tick_paths"] = paths_v2.pack(paths, ids, len(eb["path_model"]["tick_ms"]))
    eb["compact_scenario_ids"] = ids
    # Preserve the legacy independent admission stream after changing the transport identity.
    eb["admission_seed_decision_id"] = decision["decision_id"]
    prov["economics_basis"] = eb
    packed["entry_provenance"] = prov
    packed["representation"] = COMPACT_REPRESENTATION
    body = {k: v for k, v in packed.items() if k not in ("trade_card", "notification", "decision_id", "decision_hash")}
    did = "bnfd1_" + se.canon_hash(body)[:24]
    packed["decision_id"] = did
    packed["trade_card"]["decision_id"] = did
    packed["notification"]["decision_id"] = did
    del packed["decision_hash"]
    packed["decision_hash"] = se.canon_hash(packed)
    if len(se.strict_dumps(packed).encode("utf-8")) > max_bytes:
        raise PlanError("DECISION_COMPACT_OUTBOX_OVERSIZE")
    return packed


def _decision_paths(decision, eb, n_ticks):
    if (decision.get("representation") or {}).get("version") != COMPACT_REPRESENTATION["version"]:
        return eb["scenario_tick_pnl_by_sid"]
    import bnf_decision_paths_v2 as paths_v2

    ids = eb.get("compact_scenario_ids")
    terminals = eb.get("scenario_pnl_by_sid") or {}
    try:
        seed = eb.get("admission_seed_decision_id")
        if not isinstance(seed, str) or not seed:
            raise ValueError("invalid admission seed identity")
        if not isinstance(ids, list) or len(ids) != len(eb["scenario_sessions"]) or set(ids) != terminals.keys():
            raise ValueError("invalid scenario ids")
        if len(ids) != len(terminals):
            raise ValueError("duplicate scenario id")
        paths = paths_v2.unpack(eb.get("compact_tick_paths"), ids, n_ticks)
        if any(x[-1] != terminals[sid] for sid, x in paths.items()):
            raise ValueError("differing terminal values")
        return paths
    except (KeyError, TypeError, ValueError) as exc:
        raise PlanError("DECISION_COMPACT_PATHS_INVALID") from exc


def verify_decision(dec):
    if not isinstance(dec, dict) or dec.get("schema") != SCHEMA:
        raise PlanError("DECISION_SCHEMA_INVALID")
    rep = dec.get("representation")
    if rep is not None and (not isinstance(rep, dict) or rep.get("version") not in SUPPORTED_REPRESENTATIONS or rep.get("hash") != REPRESENTATION["hash"]):
        raise PlanError("DECISION_REPRESENTATION_UNSUPPORTED:%s" % (rep.get("version") if isinstance(rep, dict) else "MALFORMED"))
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


def _read(d, materialize=False):
    try:
        with open(os.path.join(d, DOC), "rb") as f:
            doc = json.loads(f.read().decode())
    except FileNotFoundError:
        return {"schema": SCHEMA + ".store", "plans": []}
    except Exception:
        raise PlanError("STORE_CORRUPT")              # fail closed: never invent state
    if not isinstance(doc, dict) or not isinstance(doc.get("plans"), list):
        raise PlanError("STORE_CORRUPT")
    doc['_store_dir'] = d
    for plan in doc['plans']:
        if 'archive_ref' in plan:
            _verify_archive_ref(plan)
    if materialize:
        doc['plans'] = [materialize_plan(d, p) for p in doc['plans']]
    return doc


CLOSED_ARCHIVE_MIN_BYTES = 64 * 1024


def _verify_archive_ref(p):
    ref = p.get('archive_ref') or {}
    digest = ref.get('sha256')
    import re
    if p.get('status') != 'CLOSED' or p.get('closed_archive_version') != 1 or type(ref.get('bytes')) is not int or not 0 < ref['bytes'] <= 32 * 1024 * 1024 or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest) \
            or p.get('archive_hash') != se.canon_hash({k: v for k, v in p.items() if k != 'archive_hash'}) \
            or (p.get('overview') or {}).get('plan_id') != p.get('plan_id') \
            or (p.get('overview') or {}).get('status') != 'CLOSED' or ((p.get('overview') or {}).get('close_confirmation') or {}).get('state') != 'CONFIRMED':
        raise PlanError('CLOSED_ARCHIVE_REFERENCE_INVALID')
    return ref


def materialize_plan(d, p):
    if 'archive_ref' not in p:
        return p
    ref = _verify_archive_ref(p)
    path = os.path.join(d, 'closed', ref['sha256'] + '.json')
    import hashlib
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(ref['bytes'] + 1)
    except OSError:
        raise PlanError('CLOSED_ARCHIVE_UNAVAILABLE')
    if len(raw) != ref.get('bytes') or hashlib.sha256(raw).hexdigest() != ref['sha256']:
        raise PlanError('CLOSED_ARCHIVE_HASH_MISMATCH')
    plan = verify_plan(json.loads(raw))
    if plan['plan_id'] != p['plan_id'] or plan['status'] != 'CLOSED' or provisional_close(plan):
        raise PlanError('CLOSED_ARCHIVE_IDENTITY_MISMATCH')
    return plan


def _archive_closed(d, plan):
    if 'archive_ref' in plan:
        _verify_archive_ref(plan)
        return plan
    if plan.get('status') != 'CLOSED' or (plan.get('close_confirmation') or {}).get('state') != 'CONFIRMED':
        return plan
    raw = se.strict_dumps(plan).encode()
    if len(raw) < CLOSED_ARCHIVE_MIN_BYTES or len(raw) > 32 * 1024 * 1024:
        return plan
    verify_plan(plan)
    import hashlib
    digest = hashlib.sha256(raw).hexdigest()
    directory = os.path.join(d, 'closed')
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, digest + '.json')
    if not os.path.exists(path):
        _atomic_write(path, raw)
    with open(path, 'rb') as check:
        if check.read() != raw:
            raise PlanError('CLOSED_ARCHIVE_READBACK_FAILED')
    # These files stay in the app's CloudRecovery inventory. No source cache or pending upload is evicted here.
    ref = {'plan_id': plan['plan_id'], 'status': 'CLOSED', 'closed_archive_version': 1,
           'archive_ref': {'sha256': digest, 'bytes': len(raw)}, 'overview': _overview(plan)}
    return dict(ref, archive_hash=se.canon_hash(ref))


def expand_closed_archives(d):
    """Materialize the original store before rollback. All archives verify before the store changes."""
    with _lock(check_dir(d)):
        doc = _read(d, materialize=True)
        _write(d, doc, archive=False)
    return len(doc['plans'])


def _write(d, doc, archive=True):
    try:                                              # Gemini B11: strict JSON persistence, no NaN / Infinity
        saved = {k: v for k, v in doc.items() if not k.startswith('_')}
        saved['plans'] = [_archive_closed(d, p) for p in doc['plans']] if archive else doc['plans']
        data = json.dumps(saved, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError:
        raise PlanError("NONFINITE_VALUE_IN_STORE")
    _atomic_write(os.path.join(d, DOC), data.encode())


def _plan(doc, plan_id):
    p = next((p for p in doc["plans"] if p["plan_id"] == plan_id), None)
    if p is None:
        raise PlanError("PLAN_NOT_FOUND")
    if 'archive_ref' in p:
        expanded = materialize_plan(doc['_store_dir'], p)
        doc['plans'][doc['plans'].index(p)] = expanded
        p = expanded
    return p


def _append(p, kind, now_ms, payload):
    prev = p["updates"][-1]["hash"] if p["updates"] else p["decision"]["decision_hash"]
    u = {"seq": len(p["updates"]), "kind": kind, "plan_id": p["plan_id"], "entry_decision_id": p["plan_id"],
         "eval_ts_ms": now_ms, "eval_ts_ist": ms.ms_to_ist(now_ms).isoformat(), "prev_hash": prev, **payload}
    u["hash"] = se.canon_hash(u)
    p["updates"].append(u)
    return u


def _seal_admission(adm):
    return dict(adm, admission_hash=se.canon_hash(adm))


def _ec(p):
    """Effective exit contract: the ACTUAL Paper fills and re-gated economics recorded at admission."""
    return p["admission"]["exit_contract"]


def _effective_remaining_risk(plan):
    """Honor the tighter sealed admission economics on restored older plans.
    Never rewrite historical plan/admission hashes or relax a recorded limit.
    """
    a = plan["admission"]
    limits = (_ec(plan).get("remaining_risk_limit_rupees"),
              (a.get("economics", {}).get("budgets_applied") or {}).get("max_loss_budget_rupees"))
    valid = [float(v) for v in limits if _fin(v) and v > 0]
    return min(valid) if valid else None


def verify_plan(p):
    dec = verify_decision(p["decision"])
    adm = p.get("admission")
    if not isinstance(adm, dict) or adm.get("admission_hash") != se.canon_hash(
            {k: v for k, v in adm.items() if k != "admission_hash"}):
        raise PlanError("ADMISSION_HASH_MISMATCH")
    if adm["entry_decision_id"] != dec["decision_id"] or adm["entry_decision_hash"] != dec["decision_hash"] \
            or p["plan_id"] != dec["decision_id"]:
        raise PlanError("ADMISSION_DECISION_LINK_BROKEN")
    prev = dec["decision_hash"]
    for i, u in enumerate(p["updates"]):
        if u["seq"] != i or u["prev_hash"] != prev or u["hash"] != se.canon_hash({k: v for k, v in u.items() if k != "hash"}):
            raise PlanError("UPDATE_CHAIN_BROKEN:%d" % i)
        prev = u["hash"]
    # Gemini B5: a durable exit intent must match its hash-chained EXIT_INTENT record; EXIT_PENDING needs one.
    xi = p.get("exit_intent")
    if xi is not None:
        rec = next((u for u in p["updates"] if u["kind"] == "EXIT_INTENT"), None)
        if rec is None or rec["hash"] != xi.get("update_hash") or rec["trigger"] != xi.get("trigger"):
            raise PlanError("EXIT_INTENT_INVALID")
    if p["status"] == "EXIT_PENDING" and xi is None:
        raise PlanError("EXIT_INTENT_MISSING")
    if p["status"] == "SETTLEMENT_PENDING" and not any(u["kind"] == "SETTLEMENT_PENDING" for u in p["updates"]):
        raise PlanError("SETTLEMENT_RECORD_MISSING")
    if p["status"] == "CLOSED" and (p.get("close") or {}).get("mode") == "OFFICIAL_SETTLEMENT" \
            and not any(u["kind"] == "SETTLED" for u in p["updates"]):
        raise PlanError("SETTLED_RECORD_MISSING")
    return p


def _now(p, now_ms):
    """Gemini B5: integer epoch ms, never before the plan's last recorded evaluation (no clock regression)."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool):
        raise PlanError("CLOCK_INVALID")
    if p is not None and p["updates"] and now_ms < p["updates"][-1]["eval_ts_ms"]:
        raise PlanError("CLOCK_REGRESSION")
    return now_ms


REMAINING_BASIS = "NET_RUPEES_IF_HELD_TO_PLANNED_EXIT_FROM_NOW"
CONTINUATION_BASIS = "INCREMENTAL_NET_RUPEES_VS_CLOSE_NOW"


def _remaining(rs):
    """Gemini B5: forecast-decay inputs must be finite and declare the remaining-value basis.

    The incremental (CONTINUATION_BASIS) summary additionally carries the §2.2 invalidation signals
    (session LCB, VaR10, continuing win probability and the current forward). They are optional and
    validated only when present, so the older forecast-decay basis is unchanged, but they are
    preserved here rather than silently dropped -- otherwise the regime and gap/flash branches that
    read them could never fire in the real forecast_and_monitor path."""
    if rs is None:
        return None
    if not isinstance(rs, dict) or rs.get("basis") not in (REMAINING_BASIS, CONTINUATION_BASIS) or not fc.is_finite_number(rs.get("mean")) \
            or not fc.is_finite_number(rs.get("p10_var10")):
        raise PlanError("REMAINING_STATS_INVALID")
    out = {"basis": rs["basis"], "mean": float(rs["mean"]), "p10_var10": float(rs["p10_var10"])}
    for key in ("lcb_rupees", "var10_rupees", "prob_target_first", "forward"):
        v = rs.get(key)
        if v is None:
            continue
        if not fc.is_finite_number(v):
            raise PlanError("REMAINING_STATS_INVALID:" + key)
        out[key] = float(v)
    return out


def _set_exit_intent(p, trigger, now_ms, why=None):
    """Persist the exit trigger BEFORE EXIT / EXIT_PENDING is returned; it survives forecast updates and restarts."""
    if p.get("exit_intent") is None:
        u = _append(p, "EXIT_INTENT", now_ms, {"trigger": trigger, "quote_issue": why})
        p["exit_intent"] = {"trigger": trigger, "first_ms": now_ms, "update_hash": u["hash"]}
    p["status"] = "EXIT_PENDING"
    return p["exit_intent"]["trigger"]


ENTRY_ORDER_SIDE = {"LONG": "BUY", "SHORT": "SELL"}
EXIT_ORDER_SIDE = {"LONG": "SELL", "SHORT": "BUY"}


def _fills(ec, leg_quotes, now_ms, side_map):
    """Validated side-specific fills for every leg, or (None, reason). The contract must still be TRADING at `now_ms`
    (ms.execution_window_refusal): a quote stamped 15:29:59 is not an executable price at 15:30:01 for an expiring option, however
    "fresh" its age is, so no entry or exit fill is produced at or after cessation -- whoever asks."""
    cease = ms.execution_window_refusal(ec["expiry"], now_ms)
    if cease:
        return None, cease
    out = {}
    for lg in ec["legs"]:
        q = (leg_quotes or {}).get(lg["instrument_key"]) if isinstance(leg_quotes, dict) else None
        if q is None:
            return None, "%s:QUOTE_MISSING" % lg["instrument_key"]
        f, why = ms.admission_fill(q, now_ms, ec["units"], side_map[lg["side"]], instrument_key=lg["instrument_key"])
        if f is None:
            return None, "%s:%s" % (lg["instrument_key"], why)
        if side_map is ENTRY_ORDER_SIDE:                          # Gemini B4: entry needs an unlocked, tight book
            why = ms.entry_book_refusal(f)
            if why:
                return None, "%s:%s" % (lg["instrument_key"], why)
        out[lg["instrument_key"]] = f
    return out, None


def _close_now(ec, fills, now_ms, fee_fn):
    px = {k: f["fill_px"] for k, f in fills.items()}
    sell = math.fsum(px[l["instrument_key"]] for l in ec["legs"] if l["side"] == "LONG")
    buy = math.fsum(px[l["instrument_key"]] for l in ec["legs"] if l["side"] == "SHORT")
    cash = math.fsum((px[l["instrument_key"]] - l["entry_px"]) if l["side"] == "LONG" else (l["entry_px"] - px[l["instrument_key"]])
               for l in ec["legs"])
    exit_fee = fee_fn(sell, buy, len(ec["legs"]), ec["units"], ms.ms_to_ist(now_ms).date().isoformat())
    return {"exit_fee_rupees": exit_fee, "net_rupees": ec["units"] * cash - ec["entry_fee_rupees"] - exit_fee,
            "exit_prices": px,
            # the exact executable fills the close was priced from: remote verification needs them (side, fill, book, size, snapshot time)
            "exit_fills": {k: {key: f.get(key) for key in ("order_side", "fill_px", "bid", "ask", "bid_qty", "ask_qty", "snapshot_ts",
                                                          "snapshot_receipt_ms", "capture_id")} for k, f in fills.items()}}


POLICY_REUSE_BASIS = "ORIGINAL_PATHS_REUSED_ONLY_BEFORE_FIRST_FORECAST_TICK"


def _policy_ticks(decision):
    tms = decision["entry_provenance"]["economics_basis"]["path_model"]["tick_ms"]
    if not isinstance(tms, list) or not tms or not all(_int(t) for t in tms) or tms != sorted(set(tms)):
        raise PlanError("DECISION_PATH_TICKS_INVALID")
    return tms


def _admission_expiry(decision, fills, now_ms):
    """Latest inclusive server acceptance time for a newly sealed Paper request.

    The original forecast cannot be reused after its first tick. Quote age is
    measured from generation, not from the time the request was queued.
    This does not change already sealed requests or an accepted position.
    """
    limits = [now_ms + ADMISSION_REQUEST_TTL_MS, _policy_ticks(decision)[0] - 1,
              decision['exit_contract']['deadline_ms'] - 1,
              decision['entry_provenance']['cutoff_ms'] + ADMIT_MAX_DECISION_AGE_S * 1000]
    try:
        for fill in fills.values():
            stamp = datetime.fromisoformat(fill['snapshot_ts'])
            receipt = fill['snapshot_receipt_ms']
            if stamp.tzinfo is None or not _int(receipt) or not 0 < receipt <= now_ms:
                raise ValueError('noncausal fill receipt')
            limits.append(math.floor(stamp.timestamp() * 1000 + ms.MAX_QUOTE_AGE_S * 1000))
            limits.append(receipt + ms.MAX_QUOTE_AGE_S * 1000)
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise PlanError('ADMISSION_EVIDENCE_INVALID:REQUEST_CLOCK_INVALID') from error
    expiry = min(limits)
    if not fills or expiry < now_ms:
        raise PlanError('ADMISSION_EVIDENCE_INVALID:REQUEST_ALREADY_STALE')
    return expiry


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def effective_budgets(decision_budgets, current_budgets):
    """The limits applied at ADMISSION: the decision's own recorded budgets, TIGHTENED (never loosened) by the owner's CURRENT settings.
    An owner who lowers a limit between the recommendation and the tap is respected; a limit raised afterwards does not retroactively
    admit what the recommendation refused. Returns (budgets, [keys tightened])."""
    out, tightened = dict(decision_budgets or {}), []
    for k in tuple(sel.REMOVED_OWNER_KEYS) + tuple(sel.DERIVED_LIMIT_KEYS):
        out.pop(k, None)               # a removed owner cap, or the decision-time free capital: admission checks CURRENT free capital itself
    for k in sel.BUDGET_KEYS:
        dv, cv = out.get(k), (current_budgets or {}).get(k) if isinstance(current_budgets, dict) else None
        ok = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0
        if ok(cv) and (not ok(dv) or cv < dv):
            out[k] = float(cv)
            tightened.append(k)
    return out, tightened


def admission_economics(decision, fills, *, now_ms, fee_fn, open_worst_case_rupees, fresh_margin=None, current_budgets=None):
    """Re-price the ORIGINAL immutable forecast paths at the ACTUAL Paper fills and re-run the shared gates.
    Exit-side values do not depend on the entry price, so at every tick of every scenario path:
      value_actual = value_decision + units * sum(signed entry-price change) + entry_fee_decision - entry_fee_actual,
    then the terminal stats, the path-dependent exit policy (B8) and every gate are recomputed."""
    prov, ec0 = decision["entry_provenance"], decision["exit_contract"]
    eb = prov["economics_basis"]
    units = eb["units"]
    delta_pts, legs, buy, sell = 0.0, [], 0.0, 0.0
    for lg in ec0["legs"]:
        f = fills[lg["instrument_key"]]
        if lg["side"] == "LONG":
            delta_pts += lg["entry_px"] - f["fill_px"]; buy += f["fill_px"]
        else:
            delta_pts += f["fill_px"] - lg["entry_px"]; sell += f["fill_px"]
        legs.append(dict(lg, entry_px=f["fill_px"], decision_entry_px=lg["entry_px"], bid=f["bid"], ask=f["ask"]))
    entry_fee = fee_fn(sell, buy, len(legs), units, ms.ms_to_ist(now_ms).date().isoformat())
    shift = units * delta_pts + eb["entry_fee_rupees"] - entry_fee
    tms = _policy_ticks(decision)
    if now_ms >= tms[0]:
        raise PlanError("DECISION_PATH_ELAPSED:REREQUEST_DECISION")
    paths = _decision_paths(decision, eb, len(tms))
    ticks = {sid: [v + shift for v in path] for sid, path in paths.items()}
    pnl = {sid: path[-1] for sid, path in ticks.items()}
    s = se.stats(list(pnl.values()), sessions=list(eb["scenario_sessions"]))
    pol = sel.path_policy(ticks, eb["scenario_sessions"], s)
    events = [tms[o["tick"]] for o in pol["outcome_by_sid"].values()]
    if len(tms) != len(next(iter(ticks.values()))) or min(events) <= now_ms:
        raise PlanError("DECISION_PATH_TICKS_INVALID")
    window = {"basis": POLICY_REUSE_BASIS, "admitted_ms": now_ms, "first_tick_ms": tms[0], "last_tick_ms": tms[-1],
              "ticks_used": len(tms), "earliest_policy_event_ms": min(events),
              # Forecast completion B: bound of the delayed-entry approximation. Paths are not re-conditioned on the
              # move between cutoff and admission; that span is < one monitor interval (<= MONITOR_CADENCE_MS) and is
              # reported exactly. Its price effect enters only through actual-fill re-basing.
              "unconditioned_elapsed_ms": now_ms - prov["cutoff_ms"],
              "unconditioned_fraction_of_first_interval": (now_ms - prov["cutoff_ms"]) / (tms[0] - prov["cutoff_ms"]),
              "approximation_bound": "AT_MOST_ONE_MONITOR_INTERVAL_UNCONDITIONED"}
    # The sealed paths retain the ORIGINAL exit haircuts, even when admission
    # books have narrower spreads. Never calculate a smaller structural bound
    # from those narrower spreads while reusing the old paths.
    original = {lg['instrument_key']: lg for lg in prov['legs']}
    bound_legs = []
    for lg in legs:
        prev = original[lg['instrument_key']]
        spread = max(lg['ask'] - lg['bid'], prev['ask'] - prev['bid'])
        bound_legs.append(dict(lg, ask=lg['bid'] + spread))
    ev_like = {"units": units, "legs": bound_legs, "t1_ms": eb["t1_ms"], "net_debit_points": buy - sell,
               "entry_fee_rupees": entry_fee, "max_exit_sell_premium_points": eb["max_exit_sell_premium_points"],
               "max_exit_buy_premium_points": eb["max_exit_buy_premium_points"]}
    worst, basis = sel._worst_case({"kind": eb["kind"], "width": eb["width"]}, ev_like, fee_fn)
    # The structural estimate is not a proof for all market paths. At a minimum
    # it must cover every after-cost tick of the actual-fill-rebased forecast.
    path_floor = min(min(path) for path in ticks.values())
    if path_floor < worst:
        worst = path_floor
        basis += '|REBASED_FORECAST_PATH_FLOOR'
    margin_v, includes_debit = eb["required_margin_rupees"], eb["margin_includes_debit"]
    if fresh_margin is not None:             # margin RE-FETCHED at admission time replaces the decision-time figure
        margin_v, includes_debit = float(fresh_margin["required_margin_rupees"]), fresh_margin["includes_debit"]
    margin = margin_v if margin_v in (None, 0.0) and includes_debit is None \
        else {"required_margin_rupees": margin_v, "includes_debit": includes_debit}
    afford = sel.affordability(buy - sell, units, entry_fee, margin)
    budgets_now, tightened = effective_budgets(prov["budgets"], current_budgets)
    m, refusals = sel.gate(s, pol, crosses_close=eb["crosses_close"], worst=worst, afford=afford,
                           budgets=budgets_now, open_worst_case_rupees=open_worst_case_rupees,
                           model_id=prov["model_id"])
    if eb['kind'] in ('BULL_CALL', 'BEAR_PUT', 'BULL_PUT', 'BEAR_CALL'):
        # Do not use a debit-spread loss formula for a credit structure (or
        # vice versa) if fresh prices have crossed zero or exceeded the width.
        price_refusal = sel.vertical_price_refusal(eb['kind'], eb['width'], buy - sell)
        if price_refusal:
            refusals.append('ADMISSION_' + price_refusal)
    if margin_v is None:
        refusals.append("MARGIN_EVIDENCE_MISSING")
    boot = None
    if not refusals:                           # Forecast completion B: same bootstrap gate at actual fills
        seed_id = decision["decision_id"]
        if (decision.get("representation") or {}).get("version") == COMPACT_REPRESENTATION["version"]:
            seed_id = eb["admission_seed_decision_id"]
        if prov.get('candidate_seed'):
            seed_id = prov['candidate_seed'] + '|' + prov['candidate_id']
        boot = sel.policy_bootstrap(ticks, eb["scenario_sessions"], seed_id + "|ADMISSION")
        why = sel.bootstrap_refusal(boot)
        if why:
            refusals.append(why)
    return {"legs": legs, "entry_fee_rupees": entry_fee, "net_debit_points": buy - sell, "stats": s,
            "policy": {k: v for k, v in pol.items() if k != "outcome_by_sid"},
            "worst_case_basis": basis, "required_margin_rupees": margin_v, "policy_window": window, "bootstrap": boot,
            "budgets_applied": budgets_now, "budgets_tightened_at_admission": tightened, **m}, refusals


RESERVING_STATES = HELD_STATES + (ADMISSION_PENDING,)      # capital + exposure are held from the request on, so requests cannot overspend


def _open_worst(doc):
    """Open worst-case exposure of THIS store, read under the store lock from verified plans (Gemini B5)."""
    for p in doc["plans"]:
        if 'archive_ref' not in p:
            verify_plan(p)
    return math.fsum(-_ec(p)["worst_case_loss_rupees"] for p in doc["plans"] if p["status"] in RESERVING_STATES)


def _fin(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


CLOSE_STATES = ("PENDING", "CONFIRMED", "CONFLICT")


def provisional_close(p):
    """A close the SERVER has not confirmed (still queued, or refused as a conflict with another device's close). Until confirmed it keeps
    its capital reserved and its P&L unrealized. A plan without the field (written before it existed, or rebuilt FROM the server) is confirmed."""
    return p.get("status") == "CLOSED" and (p.get("close_confirmation") or {}).get("state") in ("PENDING", "CONFLICT")


def confirm_close_in_place(p, now_ms, source):
    """The single mutation that confirms a provisional close (caller holds the store lock; idempotent). Returns True when it changed anything."""
    cur = (p.get("close_confirmation") or {}).get("state")
    if p.get("status") != "CLOSED" or cur == "CONFIRMED" or cur is None:
        return False                                    # nothing provisional here (a plan without the field is confirmed by definition)
    _append(p, "CLOSE_CONFIRMED", now_ms, {"reason": str(source)[:120], "close_id": (p.get("close") or {}).get("close_id")})
    p["close_confirmation"] = {"state": "CONFIRMED", "at_ms": now_ms, "reason": str(source)[:120]}
    return True


def record_close_confirmation(d, plan_id, state, reason, now_ms):
    """CONFIRMED (the server stored this exact close) or CONFLICT (it refused it: another device's different close already holds the
    record). Idempotent; a CONFIRMED close is final; a CONFLICT can only move to CONFIRMED by adopting the server's close (restore)."""
    if state not in CLOSE_STATES or state == "PENDING":
        raise PlanError("CLOSE_CONFIRMATION_STATE_INVALID")
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] != "CLOSED":
            raise PlanError("CLOSE_CONFIRMATION_PLAN_NOT_CLOSED")
        cur = (p.get("close_confirmation") or {}).get("state")
        if cur in (None, "CONFIRMED") and state == "CONFLICT":
            return {"status": "UNCHANGED", "close_confirmation": p.get("close_confirmation")}     # a confirmed close is never un-confirmed
        if cur == state or (cur in (None, "CONFIRMED") and state == "CONFIRMED"):
            return {"status": "UNCHANGED", "close_confirmation": p.get("close_confirmation")}
        if state == "CONFIRMED":
            confirm_close_in_place(p, now_ms, reason)
        else:
            _append(p, "CLOSE_" + state, now_ms, {"reason": str(reason)[:120], "close_id": (p.get("close") or {}).get("close_id")})
            p["close_confirmation"] = {"state": state, "at_ms": now_ms, "reason": str(reason)[:120]}
        _write(d, doc)
    return {"status": "RECORDED", "close_confirmation": p["close_confirmation"]}


def note_close_error(d, plan_id, reason, now_ms):
    """A close the server refused for a reason that is NOT 'another close won' (constraint, ordering, payload rule...). The close stays
    PENDING -- it is not confirmed and not a conflict -- but the actual cause is recorded on the plan so it is visible, not hidden."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        cc = dict(p.get("close_confirmation") or {"state": "PENDING", "at_ms": now_ms})
        if p["status"] != "CLOSED" or cc.get("state") != "PENDING":
            return {"status": "UNCHANGED"}
        cc["last_error"] = str(reason)[:200]
        cc["last_error_ms"] = now_ms
        p["close_confirmation"] = cc
        _write(d, doc)
    return {"status": "RECORDED"}


def capital_reserved(doc):
    """Paper capital reserved by positions that are open, exit-pending or awaiting settlement. This is DERIVED from plan
    state, so a closed position releases its reservation exactly once and a repeated close cannot release it twice.
    Reservation (money set aside to hold the position: debit + fee for long options and debit spreads, margin-based for
    credit spreads, from the admission's own affordability) is separate from worst-case LOSS (risk budgets)."""
    total = 0.0
    for p in doc["plans"]:
        if p["status"] in RESERVING_STATES or provisional_close(p):
            v = p["admission"]["economics"].get("affordability_capital_rupees")
            total += v if _fin(v) else _ec(p).get("affordability_capital_rupees") or 0.0
    return total


def _refusal_detail(decision, fills, eco, refusals, now_ms):
    """Observational-only refusal diagnostics for admission rechecks; never alters gate verdicts."""
    prov = decision.get("entry_provenance") if isinstance(decision.get("entry_provenance"), dict) else {}
    eb = prov.get("economics_basis") if isinstance(prov.get("economics_basis"), dict) else {}
    ec0 = decision.get("exit_contract") if isinstance(decision.get("exit_contract"), dict) else {}
    orig_legs = {lg["instrument_key"]: lg for lg in (prov.get("legs") or []) if isinstance(lg, dict) and lg.get("instrument_key")}
    units = ec0.get("units", eb.get("units", 0))
    legs_out = []
    delta_pts = 0.0
    for l in (eco.get("legs") or []):
        ik = l.get("instrument_key")
        orig = orig_legs.get(ik) or {}
        fresh = (fills or {}).get(ik) if isinstance(fills, dict) else {}
        fresh = fresh if isinstance(fresh, dict) else {}
        side = l.get("side")
        dec_px = l.get("decision_entry_px")
        fresh_px = l.get("entry_px")
        if _fin(dec_px) and _fin(fresh_px):
            delta_pts += (dec_px - fresh_px) if side == "LONG" else (fresh_px - dec_px)
        legs_out.append({
            "instrument_key": ik,
            "side": side,
            "decision_entry_px": dec_px,
            "fresh_entry_px": fresh_px,
            "original_bid": orig.get("bid"),
            "original_ask": orig.get("ask"),
            "original_bid_qty": orig.get("bid_qty"),
            "original_ask_qty": orig.get("ask_qty"),
            "original_snapshot_ts": orig.get("snapshot_ts"),
            "original_snapshot_receipt_ms": orig.get("snapshot_receipt_ms"),
            "original_capture_id": orig.get("capture_id"),
            "fresh_bid": fresh.get("bid"),
            "fresh_ask": fresh.get("ask"),
            "fresh_bid_qty": fresh.get("bid_qty"),
            "fresh_ask_qty": fresh.get("ask_qty"),
            "fresh_snapshot_ts": fresh.get("snapshot_ts"),
            "fresh_snapshot_receipt_ms": fresh.get("snapshot_receipt_ms"),
            "fresh_capture_id": fresh.get("capture_id"),
        })
    orig_entry_fee = eb.get("entry_fee_rupees")
    if orig_entry_fee is None:
        orig_entry_fee = prov.get("entry_fee_rupees")
    fresh_entry_fee = eco.get("entry_fee_rupees")
    extra_entry_cost = sum(
        (l["entry_px"] - l["decision_entry_px"]) * (1 if l["side"] == "LONG" else -1)
        for l in (eco.get("legs") or [])
    ) * units
    shift_rupees = None
    if _fin(units) and _fin(delta_pts) and _fin(orig_entry_fee) and _fin(fresh_entry_fee):
        shift_rupees = units * delta_pts + orig_entry_fee - fresh_entry_fee
    overnight_mult = sel.POLICY["overnight_se_multiplier"] if eb.get("crosses_close") else 1.0
    orig_lcb = orig_mean = orig_se_session = None
    try:
        tms = _policy_ticks(decision)
        orig_paths = _decision_paths(decision, eb, len(tms))
        orig_pnl = {sid: path[-1] for sid, path in orig_paths.items()}
        orig_s = se.stats(list(orig_pnl.values()), sessions=list(eb["scenario_sessions"]))
        orig_pol = sel.path_policy(orig_paths, eb["scenario_sessions"], orig_s)
        orig_ps = orig_pol.get("stats") or {}
        orig_mean = orig_ps.get("session_mean")
        orig_se_session = orig_ps.get("se_session")
        orig_t_crit = orig_ps.get("t_crit")
        if orig_ps.get("uncertainty_status") == "OK" and _fin(orig_mean) and _fin(orig_se_session) and _fin(orig_t_crit):
            orig_lcb = orig_mean - orig_t_crit * orig_se_session * overnight_mult
    except Exception:
        pass
    boot = eco.get("bootstrap")
    boot_summary = ({"status": boot.get("status"), "lcb_rupees": boot.get("lcb_rupees")}
                    if isinstance(boot, dict) else None)
    return {
        "checked_at_ms": now_ms,
        "refusal_codes": list(refusals),
        "legs": legs_out,
        "extra_entry_cost_rupees": extra_entry_cost,
        "fresh_entry_fee_rupees": fresh_entry_fee,
        "recalculated_lcb_rupees": eco.get("lcb_rupees"),
        "original_lcb_rupees": orig_lcb,
        "original_mean_rupees": orig_mean,
        "original_se_session_rupees": orig_se_session,
        "original_entry_fee_rupees": orig_entry_fee,
        "recheck_mean_rupees": eco.get("policy_session_mean_rupees"),
        "recheck_se_session_rupees": eco.get("se_session_rupees"),
        "shift_rupees": shift_rupees,
        "delta_pts": delta_pts,
        "t_crit": eco.get("t_crit"),
        "overnight_mult": overnight_mult,
        "policy_window": eco.get("policy_window"),
        "bootstrap": boot_summary,
    }


def admit(d, decision, *, now_ms, admission_quotes, fee_fn, external_open_risk_rupees=None, paper_mode=True,
          real_enabled=False, fresh_margin=None, require_fresh_margin=False, capital=None, require_capital=False,
          current_budgets=None, pending=False, pending_event_check=None):
    """Paper admission of an ENTER decision, idempotent by decision_id. With pending=True (the production path) the plan is created as an
    ADMISSION_PENDING *request* whose sealed admission carries `request.requested_ms/expires_ms`; it becomes OPEN only through
    confirm_admission() after the server accepted that exact operation. Fills come from validated fresh
    side-specific exact-contract snapshots (LONG at ask, SHORT at bid); fees, affordability, worst case and the
    risk / 1:2 / LCB / budget gates are recomputed under the ORIGINAL forecast at the ACTUAL fills. Economics that
    fail are refused (ADMISSION_ECONOMICS_REFUSED:...) and nothing is stored. The decision (forecast provenance)
    and the admission (actual fills) are sealed separately and linked by decision_id + decision_hash.
    Gemini B5: now_ms must be an integer at/after the decision cutoff and before the exit deadline; the caller must
    state the worst-case exposure of positions OUTSIDE this store (legacy / manual Paper) explicitly, so the portfolio
    budget includes it (None -> EXTERNAL_OPEN_RISK_UNSET; wiring it to the app is Checkpoint 2)."""
    check_dir(d)
    if real_enabled:
        raise PlanError("REAL_DISABLED")
    if not paper_mode:
        raise PlanError("PAPER_MODE_REQUIRED")
    verify_decision(decision)
    if decision["action"] != "ENTER":
        raise PlanError("NOT_AN_ENTER_DECISION")
    _now(None, now_ms)
    if now_ms < decision["entry_provenance"]["cutoff_ms"]:
        raise PlanError("DECISION_FROM_FUTURE")
    if now_ms >= decision["exit_contract"]["deadline_ms"]:
        raise PlanError("DECISION_EXPIRED")
    if now_ms - decision["entry_provenance"]["cutoff_ms"] > ADMIT_MAX_DECISION_AGE_S * 1000:
        raise PlanError("DECISION_TOO_OLD")
    if now_ms >= _policy_ticks(decision)[0]:
        # Codex R3: the stored paths start at the decision cutoff. Once the first forecast/monitor tick has elapsed
        # the original policy cannot be validly reused (dropping elapsed ticks would not condition the remaining
        # path on what was observed), so the decision must be re-requested from fresh causal evidence.
        raise PlanError("DECISION_PATH_ELAPSED:REREQUEST_DECISION")
    ext, ext_refusals = sel.validate_open_risk(external_open_risk_rupees)
    if external_open_risk_rupees is None:
        raise PlanError("EXTERNAL_OPEN_RISK_UNSET")
    if ext_refusals:
        raise PlanError("EXTERNAL_OPEN_RISK_INVALID")
    with _lock(d):
        doc = _read(d)
        for p in doc["plans"]:
            if p["plan_id"] == decision["decision_id"]:
                p = _plan(doc, p["plan_id"])
                return {"status": "ALREADY_ADMITTED", "plan_id": p["plan_id"], "plan_status": p["status"],
                        "admission_id": p["admission"]["admission_id"]}
        fills, why = _fills(decision["exit_contract"], admission_quotes, now_ms, ENTRY_ORDER_SIDE)
        if why:
            raise PlanError("ADMISSION_EVIDENCE_INVALID:" + why)
        request_expiry = _admission_expiry(decision, fills, now_ms) if pending else None
        if require_fresh_margin and fresh_margin is None and \
                any(lg["side"] == "SHORT" for lg in decision["exit_contract"]["legs"]):
            # A hedged structure's margin must be re-confirmed at admission, not inherited from decision time.
            raise PlanError("ADMISSION_EVIDENCE_INVALID:MARGIN_REFRESH_REQUIRED")
        eco, refusals = admission_economics(decision, fills, now_ms=now_ms, fee_fn=fee_fn,
                                            open_worst_case_rupees=_open_worst(doc) + ext,
                                            fresh_margin=fresh_margin, current_budgets=current_budgets)
        if refusals:
            raise PlanError("ADMISSION_ECONOMICS_REFUSED:" + ",".join(refusals),
                            detail=_refusal_detail(decision, fills, eco, refusals, now_ms))
        reserved = capital_reserved(doc)
        if require_capital:
            # Capital is checked HERE, under the store lock and after the quote/margin-refreshed economics, so two requests
            # cannot spend the same free capital. `capital` = {available_rupees (before reservations), as_of_ms, source, basis}.
            if not isinstance(capital, dict) or not _fin(capital.get("available_rupees")):
                raise PlanError("AVAILABLE_FUNDS_UNAVAILABLE")
            need = eco["affordability_capital_rupees"]
            free = capital["available_rupees"] - reserved
            if need is None or need > free + 1e-9:
                raise PlanError("INSUFFICIENT_AVAILABLE_CAPITAL:need=%.2f,free=%.2f,reserved=%.2f" % (
                    need if need is not None else float("nan"), free, reserved))
        ec = dict(decision["exit_contract"], legs=[{k: lg[k] for k in ("instrument_key", "side", "strike", "option_type",
                                                                     "entry_px", "decision_entry_px")}
                                                   for lg in eco["legs"]],
                  entry_fee_rupees=eco["entry_fee_rupees"], planned_target_rupees=eco["planned_target_rupees"],
                  planned_stop_rupees=eco["planned_stop_rupees"], worst_case_loss_rupees=eco["worst_case_loss_rupees"],
                  worst_case_basis=eco["worst_case_basis"], realized_stop_rupees=eco["realized_stop_rupees"],
                  affordability_capital_rupees=eco["affordability_capital_rupees"],
                  remaining_risk_limit_rupees=eco["budgets_applied"]["max_loss_budget_rupees"],
                  basis="ACTUAL_PAPER_FILLS")
        adm = {"schema": SCHEMA + ".admission", "mode": "PAPER", "entry_decision_id": decision["decision_id"],
               "entry_decision_hash": decision["decision_hash"], "admitted_ms": now_ms,
               "admitted_ist": ms.ms_to_ist(now_ms).isoformat(),
               "fills": [dict(fills[lg["instrument_key"]], side=lg["side"], decision_entry_px=lg["entry_px"])
                         for lg in decision["exit_contract"]["legs"]],
               "economics": {k: eco[k] for k in ("entry_fee_rupees", "net_debit_points", "stats", "lcb_rupees",
                                                 "var10_rupees", "score", "planned_target_rupees", "planned_stop_rupees",
                                                 "worst_case_loss_rupees", "affordability_capital_rupees",
                                                 "required_margin_rupees", "reward_to_risk", "policy",
                                                 "realized_stop_rupees", "policy_window",
                                                 "uncertainty_calibration", "bootstrap", "budgets_applied",
                                                 "budgets_tightened_at_admission")},
               "external_open_risk_rupees": ext,
               **({"request": {"requested_ms": now_ms, "expires_ms": request_expiry}} if pending else {}),
               "capital": ({"available_rupees": capital.get("available_rupees"), "as_of_ms": capital.get("as_of_ms"),
                            "source": capital.get("source"), "basis": capital.get("basis"),
                            "reserved_before_rupees": reserved,
                            "reservation_rupees": eco["affordability_capital_rupees"]}
                           if isinstance(capital, dict) else None),
               "exit_contract": ec}
        adm["admission_id"] = "bnfa1_" + se.canon_hash(adm)[:24]
        adm = _seal_admission(adm)
        p = {"plan_id": decision["decision_id"], "status": ADMISSION_PENDING if pending else "OPEN", "decision": decision, "admission": adm,
             "updates": [], "close": None, "admitted_ms": now_ms, "exit_intent": None}
        _append(p, "ADMISSION_REQUESTED" if pending else "ADMITTED", now_ms,
                {"mode": "PAPER", "admission_id": adm["admission_id"], "admission_hash": adm["admission_hash"]})
        # A pending request must be transportable before reserving capital.
        # The production caller verifies the exact sealed event size here.
        if pending and pending_event_check is not None:
            pending_event_check(p)
        doc["plans"].append(p)
        _write(d, doc)
    return {"status": "ADMISSION_PENDING" if pending else "ADMITTED", "plan_id": p["plan_id"], "admission_id": adm["admission_id"],
            "economics": adm["economics"], "fills": adm["fills"]}


def append_forecast_update(d, plan_id, *, now_ms, model_version, remaining_stats, artifact_id=None):
    """Append-only position_forecast_update (L149); the entry forecast is never modified."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] not in OPEN_STATES:
            raise PlanError("PLAN_NOT_OPEN")
        _now(p, now_ms)
        u = _append(p, "position_forecast_update", now_ms, {"model_version": model_version, "artifact_id": artifact_id,
                                                            "remaining_stats": _remaining(remaining_stats)})
        _write(d, doc)
    return u


def continuation_forecast(d, plan_id, *, now_ms, states_by_key, scenario_set, fee_fn, calendar=None):
    """Reprice an admitted position on current joint scenarios and its original stop/target.

    Returns incremental net P&L relative to an executable close now. The caller
    can pass remaining_stats directly to monitor for this same quote snapshot.
    """
    with _lock(check_dir(d)):
        p = verify_plan(_plan(_read(d), plan_id))
        if p['status'] != 'OPEN':
            raise PlanError('PLAN_NOT_OPEN')
        _now(p, now_ms)
    ec = _ec(p)
    legs = []
    quotes = {}
    for entry in ec['legs']:
        key = entry['instrument_key']
        state = states_by_key.get(key) if isinstance(states_by_key, dict) else None
        if not isinstance(state, dict) or state.get('cutoff_ms') != now_ms:
            raise PlanError('CONTINUATION_STATE_MISSING_OR_STALE:' + key)
        identity = state.get('identity', {})
        if (state.get('instrument_key') != key or identity.get('expiry') != ec['expiry']
                or identity.get('strike') != entry['strike']
                or identity.get('option_type') != entry['option_type']
                or state.get('lot', {}).get('lot_size') != ec['units']):
            raise PlanError('CONTINUATION_CONTRACT_MISMATCH:' + key)
        quote = state.get('quote')
        if not isinstance(quote, dict):
            raise PlanError('CONTINUATION_QUOTE_MISSING:' + key)
        quotes[key] = dict(quote, snapshot=state.get('_snapshot'))
        legs.append({'state': state, 'side': entry['side']})
    fills, why = _fills(ec, quotes, now_ms, EXIT_ORDER_SIDE)
    if why:
        raise PlanError('CONTINUATION_QUOTE_INVALID:' + why)
    close_now = _close_now(ec, fills, now_ms, fee_fn)
    evaluated = se.evaluate_structure(legs, scenario_set, fee_fn=fee_fn, calendar=calendar)
    if evaluated['t1_ms'] > ec['deadline_ms']:
        raise PlanError('CONTINUATION_HORIZON_AFTER_DEADLINE')
    hypothetical = {leg['instrument_key']: leg for leg in evaluated['legs']}
    entry_adjustment = math.fsum(
        (hypothetical[leg['instrument_key']]['entry_px'] - leg['entry_px'])
        * (1 if leg['side'] == 'LONG' else -1) for leg in ec['legs']) * ec['units']
    adjustment = entry_adjustment + evaluated['entry_fee_rupees'] - ec['entry_fee_rupees']
    paths = {sid: [value + adjustment for value in values]
             for sid, values in evaluated['tick_pnl_by_sid'].items()}
    outcomes = se.policy_outcomes(paths, ec['planned_target_rupees'], ec['planned_stop_rupees'])
    values = [outcomes[sid][0] - close_now['net_rupees'] for sid in paths]
    if 'scenario_weights' in evaluated:
        from bnf_joint_path_v1 import stats as weighted_stats
        summary = weighted_stats(values, evaluated['scenario_weights'])
    else:
        summary = se.stats(values, sessions=evaluated['scenario_sessions'])
    # §2.2 downside branch needs the incremental session LCB and the continuing probability of reaching the
    # target before the stop. The overnight multiplier is applied when the forecast horizon crosses a close, the
    # same convention the entry gate uses. p_win(t) is the share of scenarios whose barrier is the target.
    crosses_close = ms.ms_to_ist(now_ms).date() != ms.ms_to_ist(evaluated['t1_ms']).date()
    mult = sel.POLICY["overnight_se_multiplier"] if crosses_close else 1.0
    if summary.get('uncertainty_status') == 'OK' and summary.get('se_session') is not None \
            and summary.get('t_crit') is not None:
        lcb = summary['session_mean'] - summary['t_crit'] * summary['se_session'] * mult
    else:
        lcb = None
    n_out = len(outcomes) or 1
    if 'scenario_weights' in evaluated:
        p_win = math.fsum(w for sid,w in zip(paths,evaluated['scenario_weights']) if outcomes[sid][1] == 'EXIT_TARGET')
    else:
        p_win = sum(1 for sid in outcomes if outcomes[sid][1] == 'EXIT_TARGET') / n_out
    forward_now = (legs[0]['state'].get('forward') or {}).get('forward') if legs else None
    return {'basis': CONTINUATION_BASIS, 'mean': summary['mean'],
            'p10_var10': summary['p10_var10'], 'close_now': close_now, 'forward': forward_now,
            'lcb_rupees': lcb, 'var10_rupees': summary['p10_var10'], 'prob_target_first': p_win,
            'crosses_close': crosses_close, 'overnight_multiplier': mult,
            'artifact_id': scenario_set.get('artifact_id'), 'horizon_identity': scenario_set.get('horizon_identity'),
            'scenario_set_id': evaluated['scenario_set_id'], 'horizon_end_ms': evaluated['t1_ms'],
            'plan_id': p['plan_id'], 'admission_hash': p['admission']['admission_hash'],
            'model_id': scenario_set.get('model_id'),
            'as_of_ms': now_ms, 'exit_fills_hash': se.canon_hash(fills),
            'session_statistics': summary}


def candidate_outlook_end(plan):
    """Original admission endpoint or most recent explicitly supported extension."""
    original = _ec(plan)["initial_outlook_ms"]
    for u in reversed(plan["updates"]):
        if u["kind"] == "MONITOR" and u.get("extension_policy") == "SUPPORTED_INCREMENTAL_EXTENSION":
            return u["active_outlook_ms"]
    return original


def monitor(d, plan_id, *, now_ms, leg_quotes, fee_fn, remaining_stats=None, continuation_refusal=None, protection_only=False):
    """HOLD / EXIT_* from fresh executable quotes. Gemini B5: any trigger is persisted as a durable exit intent
    (status EXIT_PENDING + hash-chained EXIT_INTENT) BEFORE EXIT / EXIT_PENDING is returned, so the trigger survives
    forecast updates and restarts; the plan is CLOSED only by close(). Gemini B4: an exit is never spread-capped; a
    required side without liquidity keeps the plan EXIT_PENDING and is retried on the next tick."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] == "CLOSED":
            return {"action": "CLOSED", "plan_id": plan_id}
        if p["status"] == "SETTLEMENT_PENDING":
            return {"action": "SETTLEMENT_PENDING", "plan_id": plan_id, "plan_status": p["status"]}
        _now(p, now_ms)
        ec = _ec(p)
        rs = None
        # Refused forecasts cannot suppress exact-price protection.
        try:
            if isinstance(remaining_stats, dict) and (remaining_stats.get("qualification") or
                    remaining_stats.get("status") == "UNQUALIFIED_CONTINUATION_DIAGNOSTIC_ONLY"):
                continuation_refusal = "CONTINUATION_RESEARCH_ONLY"
            else:
                rs = _remaining(remaining_stats)
        except PlanError as error:
            continuation_refusal = str(error)
        if p["status"] in OPEN_STATES and now_ms >= _cessation_ms(ec):
            _enter_settlement(p, now_ms, voluntary=False, decision_record=None)
            _write(d, doc)
            return {"action": "SETTLEMENT_PENDING", "plan_id": plan_id, "plan_status": p["status"],
                    "reason": "CONTRACT_CEASED_TRADING"}
        quotes, why = _fills(ec, leg_quotes, now_ms, EXIT_ORDER_SIDE)
        trigger, cn = None, None
        invalid = False
        extension_policy = None
        candidate = p["decision"]["entry_provenance"].get("candidate_forecast")
        active_end = candidate_outlook_end(p) if candidate else None
        extension_end = active_end
        if p.get("exit_intent") is not None:
            trigger = p["exit_intent"]["trigger"]
        elif now_ms >= ec["deadline_ms"]:
            trigger = "EXIT_DEADLINE"
        if quotes:
            cn = _close_now(ec, quotes, now_ms, fee_fn)
            # A forecast bound to a prior snapshot must never drive an exit on
            # a newer quote. Stop, target and deadline checks still run.
            if (rs is not None and isinstance(remaining_stats, dict)
                    and 'exit_fills_hash' in remaining_stats
                    and (remaining_stats.get('as_of_ms') != now_ms
                         or remaining_stats['exit_fills_hash'] != se.canon_hash(quotes))):
                rs = None
                why = 'CONTINUATION_SNAPSHOT_CHANGED'
            if rs is not None and rs["basis"] == CONTINUATION_BASIS:
                if (remaining_stats.get("plan_id") != p["plan_id"]
                        or remaining_stats.get("admission_hash") != p["admission"]["admission_hash"]
                        or remaining_stats.get("as_of_ms") != now_ms
                        or remaining_stats.get("exit_fills_hash") != se.canon_hash(quotes)
                        or not all(isinstance(remaining_stats.get(k), str) and remaining_stats[k]
                                   for k in ("artifact_id", "scenario_set_id", "model_id"))
                        or not isinstance(remaining_stats.get("horizon_identity"), dict)
                        or not remaining_stats["horizon_identity"]
                        or type(remaining_stats.get("horizon_end_ms")) is not int
                        or not now_ms < remaining_stats["horizon_end_ms"] <= ec["deadline_ms"]
                        or se.uncertainty_calibration(remaining_stats["model_id"])["status"] != "OK"):
                    rs = None
                    continuation_refusal = "CONTINUATION_IDENTITY_OR_MODEL_UNVERIFIED"
            if trigger is None:
                if cn["net_rupees"] <= ec["planned_stop_rupees"]:
                    trigger = "EXIT_STOP"
                elif cn["net_rupees"] >= ec["planned_target_rupees"]:
                    trigger = "EXIT_TARGET"
                elif rs is not None and rs["basis"] == CONTINUATION_BASIS:
                    # §2.2 causal invalidation on the incremental (hold-from-now vs close-now) basis. The deadband is
                    # the round-trip spread only; exit fees are already inside both P&L bases.
                    spread_noise = ec["units"] * sum(q["ask"] - q["bid"] for q in quotes.values())
                    mu = rs["mean"]
                    lcb_d = rs.get("lcb_rupees")
                    var10_d = rs.get("var10_rupees")
                    # (1) negative continuation edge beyond spread noise.
                    cond_edge = mu < -spread_noise
                    # (2) adverse regime / downside break: incremental LCB below zero AND the downside either breaches
                    # the remaining risk limit, or drives close-now+VaR10 through the entry stop while the continuing
                    # win probability has collapsed to under half its entry value (thesis p_win(t0)).
                    thesis = ec.get("thesis") or {}
                    p0 = thesis.get("initial_prob_target_first")
                    pw = rs.get("prob_target_first")
                    limit = _effective_remaining_risk(p)
                    cond_regime = (lcb_d is not None and lcb_d < 0 and var10_d is not None and (
                        (limit is not None and var10_d < -limit)
                        or (cn["net_rupees"] + var10_d < ec["planned_stop_rupees"]
                            and p0 is not None and pw is not None and pw < 0.5 * p0)))
                    invalid = bool(cond_edge or cond_regime)
                    previous = next((u for u in reversed(p["updates"]) if u["kind"] == "MONITOR" and not u.get("protection_only")), None)
                    cadence = ec["monitor_cadence_ms"]
                    # Two successive observations confirm a thesis break. The window is derived from the monitor cadence, not
                    # a new trading constant: [cadence/2, 2*cadence] (150-600 s at the 300 s cadence). Real polls jitter
                    # (296 s apart is normal), a duplicate callback (gap ~0) is NOT a second observation, and a long gap
                    # (> 2 cadences) is not "successive".
                    gap_ms = (now_ms - previous["eval_ts_ms"]) if previous else None
                    prior_artifact = (previous.get('continuation') or {}).get('artifact_id') if previous else None
                    current_artifact = remaining_stats.get('artifact_id') if isinstance(remaining_stats, dict) else None
                    model_changed = bool(prior_artifact and current_artifact and prior_artifact != current_artifact)
                    confirmed = (invalid and previous and previous.get("continuation_invalid") is True
                                 and bool(prior_artifact and current_artifact)
                                 and previous.get("continuation", {}).get("scenario_set_id") != remaining_stats.get("scenario_set_id")
                                 and previous.get("continuation", {}).get("artifact_id") == remaining_stats.get("artifact_id")
                                 and previous.get("continuation", {}).get("horizon_identity") == remaining_stats.get("horizon_identity")
                                 and cadence / 2 <= gap_ms <= 2 * cadence)
                    # Gap / flash exception: a single fresh tick exits when the loss of holding is more than twice the
                    # spread noise AND the forward has moved against the thesis direction since entry (the thesis
                    # invalidation boundary). This bypasses the 2-tick anti-whipsaw filter.
                    gap = False
                    f_now = rs.get("forward")
                    f0 = thesis.get("entry_forward")
                    dsign = thesis.get("direction_sign")
                    if mu < -2 * spread_noise and f_now is not None and f0 is not None and dsign:
                        gap = (f_now - f0) * dsign < 0
                    # A new forecast alone is not evidence of a fresh market gap. Stops, target and deadline above remain immediate.
                    if model_changed:
                        gap = False
                    if confirmed or gap:
                        trigger = "EXIT_THESIS_INVALIDATED"
                elif rs is not None and "initial_outlook_ms" not in ec and (rs["mean"] <= 0 or (
                        _effective_remaining_risk(p) is not None
                        and rs["p10_var10"] < -_effective_remaining_risk(p))):
                    trigger = "EXIT_FORECAST_DECAY"
        if protection_only:
            extension_policy = "TARGETED_PROTECTION_ONLY" if candidate else None
        elif candidate and now_ms >= active_end and trigger is None:
            if continuation_refusal == "CANDIDATE_ROLLED_BACK_HARD_EXITS_ACTIVE":
                extension_policy = "ROLLED_BACK_HARD_EXITS_ONLY"
            elif not quotes:
                extension_policy = "AWAITING_EXECUTABLE_QUOTES"
            else:
                risk = _effective_remaining_risk(p)
                supported = (rs is not None and rs["basis"] == CONTINUATION_BASIS
                             and rs.get("lcb_rupees") is not None and rs["lcb_rupees"] > 0
                             and rs.get("var10_rupees") is not None and risk is not None
                             and rs["var10_rupees"] >= -risk
                             and cn["net_rupees"] + rs["var10_rupees"] > ec["planned_stop_rupees"]
                             and type(remaining_stats.get("horizon_end_ms")) is int
                             and now_ms < remaining_stats["horizon_end_ms"] <= ec["deadline_ms"])
                extension_policy = "SUPPORTED_INCREMENTAL_EXTENSION" if supported else "NO_SUPPORTED_INCREMENTAL_EXTENSION"
                if supported:
                    extension_end = remaining_stats["horizon_end_ms"]
                else:
                    trigger = "EXIT_FORECAST_DECAY"
        if trigger:
            trigger = _set_exit_intent(p, trigger, now_ms, why)
            out = {"action": "EXIT", "trigger": trigger, "close_now": cn} if quotes else \
                {"action": "EXIT_PENDING", "trigger": trigger, "reason": why}
        else:
            out = {"action": "HOLD", "close_now": cn, "reason": why}
        continuation = {}
        if rs is not None and isinstance(remaining_stats, dict):
            for field in ("artifact_id", "scenario_set_id", "horizon_end_ms", "as_of_ms", "exit_fills_hash"):
                value = remaining_stats.get(field)
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    continuation[field] = value
        if isinstance(remaining_stats, dict) and isinstance(remaining_stats.get("horizon_identity"), dict):
            continuation["horizon_identity"] = remaining_stats["horizon_identity"]
        if candidate:
            continuation["memory_candidate"] = remaining_stats.get("memory_candidate") if isinstance(remaining_stats, dict) else None
            out["extension_policy"] = extension_policy
            out["active_outlook_ms"] = extension_end
        _append(p, "MONITOR", now_ms, {"result": out["action"], "trigger": out.get("trigger"),
                                       "close_now_net_rupees": (cn or {}).get("net_rupees"), "quote_issue": why,
                                       "close_observation": cn, "remaining_stats": rs, "continuation_invalid": invalid,
                                       "continuation": continuation, "continuation_refusal": continuation_refusal,
                                       **({"protection_only": True} if protection_only else {}),
                                       **({"extension_policy": extension_policy, "active_outlook_ms":extension_end} if candidate else {})})
        _write(d, doc)
    return dict(out, plan_id=plan_id, plan_status=p["status"], continuation_refusal=continuation_refusal)


def prepare_continuation(d, plan_id, *, now_ms, states_by_key, scenario_set, fee_fn, calendar=None, unavailable_reason=None):
    """Read-only forecast preparation. Never hold the plan lock during pricing."""
    leg_quotes = {}
    if isinstance(states_by_key, dict):
        for key, state in states_by_key.items():
            if isinstance(state, dict) and isinstance(state.get('quote'), dict):
                leg_quotes[key] = dict(state['quote'], snapshot=state.get('_snapshot'))
    try:
        if scenario_set is None:
            # An absent scenario set is not a hash problem: say so, so a reviewer is not sent chasing a tamper check.
            raise PlanError(unavailable_reason or 'CONTINUATION_SCENARIO_SET_MISSING')
        forecast = continuation_forecast(d, plan_id, now_ms=now_ms, states_by_key=states_by_key,
                                         scenario_set=scenario_set, fee_fn=fee_fn, calendar=calendar)
        if scenario_set.get("memory_candidate"):
            forecast["memory_candidate"] = scenario_set["memory_candidate"]
        refusal = None
    except (PlanError, fc.EvidenceError) as error:
        forecast = None
        refusal = str(error)
    return dict(leg_quotes=leg_quotes, remaining_stats=forecast, continuation_refusal=refusal)


def commit_continuation(d, plan_id, *, now_ms, fee_fn, prepared):
    result = monitor(d, plan_id, now_ms=now_ms, fee_fn=fee_fn, **prepared)
    forecast, refusal = prepared["remaining_stats"], prepared["continuation_refusal"]
    result['continuation'] = forecast
    result['continuation_refusal'] = result.get('continuation_refusal') or refusal
    return result


def forecast_and_monitor(d, plan_id, *, now_ms, states_by_key, scenario_set, fee_fn, calendar=None, unavailable_reason=None):
    prepared = prepare_continuation(d, plan_id, now_ms=now_ms, states_by_key=states_by_key,
        scenario_set=scenario_set, fee_fn=fee_fn, calendar=calendar, unavailable_reason=unavailable_reason)
    return commit_continuation(d, plan_id, now_ms=now_ms, fee_fn=fee_fn, prepared=prepared)


def close(d, plan_id, *, close_id, now_ms, leg_quotes, fee_fn, trigger):
    """Close at most once. A repeat (same or different close_id) returns the original close, never a 2nd P&L.
    Gemini B5: close_id must be a non-empty string; the recorded trigger is the durable exit intent when one exists
    (the caller's value is kept as requested_trigger)."""
    if trigger not in EXIT_REASONS and trigger != "EXIT_PENDING_RETRY":
        raise PlanError("EXIT_TRIGGER_INVALID")
    if not isinstance(close_id, str) or not close_id.strip():
        raise PlanError("CLOSE_ID_INVALID")
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] == "CLOSED":
            return {"status": "ALREADY_CLOSED", "close": p["close"]}
        if p["status"] == "SETTLEMENT_PENDING":
            # The contract has ceased; only the official settlement can close it. A market close is never booked.
            return {"status": "SETTLEMENT_PENDING", "reason": "AWAITING_OFFICIAL_SETTLEMENT"}
        if p["status"] not in OPEN_STATES:
            raise PlanError("PLAN_NOT_OPEN")
        _now(p, now_ms)
        ec = _ec(p)
        if now_ms >= _cessation_ms(ec):
            # Decided HERE, inside the store lock, at the final execution point: a manual close, an automatic exit or a retry
            # that reaches an expired contract becomes SETTLEMENT_PENDING (no fill, no P&L) in the same transaction.
            _enter_settlement(p, now_ms, voluntary=False, decision_record=None)
            _write(d, doc)
            return {"status": "SETTLEMENT_PENDING", "reason": "CONTRACT_CEASED_TRADING"}
        quotes, why = _fills(ec, leg_quotes, now_ms, EXIT_ORDER_SIDE)
        if not quotes:
            eff = _set_exit_intent(p, trigger if trigger in EXIT_REASONS else "EXIT_PENDING_RETRY", now_ms, why)
            _append(p, "CLOSE_DEFERRED", now_ms, {"trigger": eff, "requested_trigger": trigger, "quote_issue": why})
            _write(d, doc)
            return {"status": "EXIT_PENDING", "reason": why, "trigger": eff}
        eff = p["exit_intent"]["trigger"] if p.get("exit_intent") else trigger
        cn = _close_now(ec, quotes, now_ms, fee_fn)
        p["close"] = {"close_id": close_id, "trigger": eff, "requested_trigger": trigger, "closed_ms": now_ms,
                      "closed_ist": ms.ms_to_ist(now_ms).isoformat(), **cn}
        p["status"] = "CLOSED"
        p["close_confirmation"] = {"state": "PENDING", "at_ms": now_ms}      # provisional until the server confirms this exact close
        _append(p, "CLOSED", now_ms, {"close_id": close_id, "trigger": eff, "net_rupees": cn["net_rupees"]})
        _write(d, doc)
    return {"status": "CLOSED", "close": p["close"]}


def get_plan(d, plan_id):
    """A verified deep copy of one plan (read under the store lock)."""
    with _lock(check_dir(d)):
        return json.loads(json.dumps(verify_plan(_plan(_read(d), plan_id))))


def _cessation_ms(ec):
    """The instant the plan's own contract stops trading (expiring-contract close of its expiry date)."""
    return ms.ist_to_ms(ms.expiry_close(ec["expiry"]))


def _enter_settlement(p, now_ms, *, voluntary, decision_record):
    mode = "HOLD_BY_DECISION" if voluntary else "EXPIRED_WITHOUT_EXIT"
    p["settlement"] = {"mode": mode, "entered_ms": now_ms, "decision": decision_record}
    p["status"] = "SETTLEMENT_PENDING"
    _append(p, "SETTLEMENT_PENDING", now_ms, {"mode": mode, "decision": decision_record})
    return mode


def to_settlement(d, plan_id, *, now_ms, voluntary, expiry_close_ms, decision_record=None):
    """Move an open position to SETTLEMENT_PENDING. voluntary=True: a verified hold decision taken before the 15:30
    cessation (at/after the pre-expiry deadline). voluntary=False: the position was never exited and the exchange
    settles it anyway (now at/after the cessation). Idempotent; positions already past this point are untouched."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] in ("SETTLEMENT_PENDING", "CLOSED"):
            return {"status": "ALREADY_" + p["status"]}
        if p["status"] not in OPEN_STATES:
            raise PlanError("PLAN_NOT_OPEN")
        _now(p, now_ms)
        if voluntary and not (_ec(p)["deadline_ms"] <= now_ms < expiry_close_ms):
            raise PlanError("HOLD_DECISION_OUTSIDE_WINDOW")
        if not voluntary and now_ms < expiry_close_ms:
            raise PlanError("EXPIRY_NOT_REACHED")
        mode = _enter_settlement(p, now_ms, voluntary=voluntary, decision_record=decision_record)
        _write(d, doc)
    return {"status": "SETTLEMENT_PENDING", "mode": mode}


def settle(d, plan_id, *, official, now_ms, cost_fn, expiry_close_ms):
    """Book the OFFICIAL settlement value, at most once. `official` = {value, published_ms, source, source_ref}.
    cost_fn(ec, intrinsic_by_key) -> {total_rupees, unverified, complete, ...}. Payoff per leg is exact intrinsic
    (CE: max(S-K,0), PE: max(K-S,0)); LONG receives it, SHORT pays it. A repeat, or a later different value, never
    produces a second P&L: the original close is returned and a differing value is only recorded as a discrepancy."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        val = official.get("value")
        if p["status"] == "CLOSED":
            c = p["close"]
            if c.get("mode") == "OFFICIAL_SETTLEMENT" and isinstance(val, (int, float)) and abs(val - c["settlement_value"]) > 1e-9 \
                    and not any(u["kind"] == "SETTLEMENT_VALUE_DISCREPANCY" and u.get("value") == val for u in p["updates"]):
                _append(p, "SETTLEMENT_VALUE_DISCREPANCY", now_ms, {"value": val, "booked_value": c["settlement_value"],
                                                                    "source": official.get("source")})
                _write(d, doc)
            return {"status": "ALREADY_CLOSED", "close": c}
        if p["status"] != "SETTLEMENT_PENDING":
            raise PlanError("NOT_AWAITING_SETTLEMENT")
        _now(p, now_ms)
        pub = official.get("published_ms")
        if not (isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0) \
                or not _int(pub) or pub < expiry_close_ms or pub > now_ms:
            raise PlanError("OFFICIAL_VALUE_INVALID")
        ec = _ec(p)
        iv = {}
        for lg in ec["legs"]:
            iv[lg["instrument_key"]] = max(val - lg["strike"], 0.0) if lg["option_type"] == "CE" else max(lg["strike"] - val, 0.0)
        cash = math.fsum((iv[lg["instrument_key"]] - lg["entry_px"]) if lg["side"] == "LONG"
                         else (lg["entry_px"] - iv[lg["instrument_key"]]) for lg in ec["legs"])
        costs = cost_fn(ec, iv)
        net = ec["units"] * cash - ec["entry_fee_rupees"] - costs["total_rupees"]
        p["close"] = {"close_id": "settle_" + plan_id, "trigger": "SETTLEMENT", "mode": "OFFICIAL_SETTLEMENT",
                      "closed_ms": now_ms, "closed_ist": ms.ms_to_ist(now_ms).isoformat(), "settlement_value": float(val),
                      "official": {k: official.get(k) for k in ("value", "published_ms", "source", "source_ref")},
                      "exit_prices": iv, "exit_fee_rupees": costs["total_rupees"], "net_rupees": net,
                      "settlement_costs": costs,
                      "costs_basis": "COMPLETE" if costs.get("complete") else "INCOMPLETE_UNVERIFIED:" + ",".join(costs.get("unverified", []))}
        p["status"] = "CLOSED"
        p["close_confirmation"] = {"state": "PENDING", "at_ms": now_ms}
        _append(p, "SETTLED", now_ms, {"close_id": p["close"]["close_id"], "settlement_value": float(val),
                                      "net_rupees": net, "costs_basis": p["close"]["costs_basis"]})
        _write(d, doc)
    return {"status": "CLOSED", "close": p["close"]}


def recover(d, *, now_ms):
    """Restart recovery: verify every plan; overdue OPEN plans get a durable EXIT_DEADLINE intent (EXIT_PENDING);
    an EXIT_PENDING plan keeps its original trigger (never silently extended or re-derived)."""
    if not isinstance(now_ms, int) or isinstance(now_ms, bool):
        raise PlanError("CLOCK_INVALID")
    with _lock(check_dir(d)):
        doc = _read(d)
        changed, open_ids = False, []
        for p in doc["plans"]:
            if 'archive_ref' in p:
                continue
            verify_plan(p)
            if p["status"] == "OPEN" and now_ms >= _ec(p)["deadline_ms"]:
                _now(p, now_ms)
                _set_exit_intent(p, "EXIT_DEADLINE", now_ms)
                _append(p, "RECOVERED_OVERDUE", now_ms, {"trigger": "EXIT_DEADLINE"})
                changed = True
            if p["status"] in OPEN_STATES:
                open_ids.append((p["plan_id"], p["status"]))
        if changed:
            _write(d, doc)
    return {"open": open_ids, "n_plans": len(doc["plans"]),
            "exit_intents": {p["plan_id"]: p["exit_intent"]["trigger"] for p in doc["plans"]
                             if p["status"] in OPEN_STATES and p.get("exit_intent")}}


def open_worst_case_rupees(d):
    """Gemini B5: read under the store lock, every plan verified."""
    with _lock(check_dir(d)):
        return _open_worst(_read(d))


def monitor_json(d, request_json, now_ms):
    """JSON bridge for an existing research Paper plan and fresh caller-supplied states.

    Scenario sets are validated by the existing sealed scenario verifier. A missing
    or invalid scenario leaves stop, target and expiry monitoring available.
    """
    import ev_v12_calendar
    import ev_v12_fees

    try:
        request = json.loads(request_json)
    except (TypeError, ValueError):
        raise PlanError('MONITOR_REQUEST_INVALID')
    if not isinstance(request, dict) or not isinstance(request.get('plan_id'), str) or not request['plan_id']:
        raise PlanError('MONITOR_REQUEST_INVALID')
    states = request.get('states_by_key')
    if not isinstance(states, dict):
        raise PlanError('MONITOR_STATES_INVALID')
    result = forecast_and_monitor(d, request['plan_id'], now_ms=now_ms, states_by_key=states,
                                  scenario_set=request.get('scenario_set'), fee_fn=ev_v12_fees.one_side_fee,
                                  calendar=ev_v12_calendar.DEFAULT_CALENDAR)
    return se.strict_dumps(result)


def quote_targets_json(d):
    """Return exact contracts for open and exit-pending Paper plans."""
    with _lock(check_dir(d)):
        doc = _read(d)
        plans = []
        for raw_plan in doc['plans']:
            if 'archive_ref' in raw_plan:
                continue
            plan = verify_plan(raw_plan)
            if plan['status'] not in OPEN_STATES:
                continue
            contract = _ec(plan)
            plans.append({'plan_id': plan['plan_id'], 'status': plan['status'],
                          'expiry': contract['expiry'],
                          'instrument_keys': [leg['instrument_key'] for leg in contract['legs']]})
        return se.strict_dumps({'plans': plans})


def recover_json(d, now_ms):
    """Recover pending Paper plans for a native caller using its own clock."""
    return se.strict_dumps(recover(d, now_ms=now_ms))


def prepare_monitor_captures(d, request_json, now_ms):
    """Build exact-contract states from captured broker data and monitor one Paper plan."""
    import ev_v12_calendar
    import ev_v12_fees

    try:
        request = json.loads(request_json)
    except (TypeError, ValueError):
        raise PlanError('MONITOR_REQUEST_INVALID')
    if not isinstance(request, dict) or not isinstance(request.get('plan_id'), str) or not request['plan_id']:
        raise PlanError('MONITOR_REQUEST_INVALID')
    records = request.get('captures')
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise PlanError('MONITOR_CAPTURES_INVALID')
    try:
        captures = [ms.normalize_capture(record['meta'], record['body']) for record in records]
    except (KeyError, TypeError, ValueError):
        raise PlanError('MONITOR_CAPTURES_INVALID')
    with _lock(check_dir(d)):
        plan = verify_plan(_plan(_read(d), request['plan_id']))
        keys = [leg['instrument_key'] for leg in _ec(plan)['legs']]
    states = {key: ms.build_state(captures, instrument_key=key, cutoff_ms=now_ms,
                                  rate=request.get('rate'), rate_provenance=request.get('rate_provenance'),
                                  calendar=ev_v12_calendar.DEFAULT_CALENDAR) for key in keys}
    # A forecast may lack a forward or rate while an executable exit quote exists.
    # Preserve the independently captured broker snapshot for stop/target checks.
    for key, state in states.items():
        if isinstance(state.get('quote'), dict):
            continue
        rows, _ = ms._v3_rows(captures, key, now_ms)
        if not rows:
            continue
        capture, symbol, row = rows[0]
        snapshots, _ = ms._pbs.parse_v3_response(
            [key], {'status': 'success', 'data': {symbol: row}},
            request_start_ms=capture['request_started_ms'], receipt_ms=capture['receipt_ms'])
        snapshot = snapshots.get(key)
        if isinstance(snapshot, dict):
            state['quote'] = {'instrument_key': key, 'quote_basis': ms.QUOTE_BASIS_EXEC,
                              'bid': snapshot.get('bid'), 'ask': snapshot.get('ask'),
                              'capture_id': capture['capture_id']}
            state['_snapshot'] = snapshot
    prepared = prepare_continuation(d, request['plan_id'], now_ms=now_ms, states_by_key=states,
                                  scenario_set=request.get('scenario_set'), fee_fn=ev_v12_fees.one_side_fee,
                                  calendar=ev_v12_calendar.DEFAULT_CALENDAR,
                                  unavailable_reason=(request.get("continuation_refusal") if plan["decision"]["entry_provenance"].get("candidate_forecast") else None))
    refusals = {key: state.get('reasons', []) for key, state in states.items()
                                if state.get('status') != 'OK'}
    return prepared, refusals


def monitor_captures_json(d, request_json, now_ms):
    import ev_v12_fees
    prepared, refusals = prepare_monitor_captures(d, request_json, now_ms)
    result = commit_continuation(d, json.loads(request_json)["plan_id"], now_ms=now_ms,
                                 fee_fn=ev_v12_fees.one_side_fee, prepared=prepared)
    result["state_refusals"] = refusals
    return se.strict_dumps(result)


# -------------------------------------------------------------- native coordinator JSON bridges (Checkpoint 2)
def _exec_quotes_from_captures(captures, keys, now_ms, calendar):
    """Fresh side-specific executable V3 quotes (+ sealed snapshot) per instrument key from live broker captures.

    This is the ONLY quote path the Paper lifecycle admits or fills on: a legacy research-clock forecast may drive
    the recommendation (owner authorization 2026-12-06), but a position is opened or closed only on a validated
    exact-contract BROKER_SNAPSHOT_V3. A key with no fresh two-sided snapshot is simply absent, so admit()/close()
    fail closed (ADMISSION_EVIDENCE_INVALID / EXIT_PENDING) rather than fabricating a fill."""
    quotes = {}
    for key in keys:
        rows, _ = ms._v3_rows(captures, key, now_ms)
        if not rows:
            continue
        capture, symbol, row = rows[0]
        snapshots, _ = ms._pbs.parse_v3_response(
            [key], {"status": "success", "data": {symbol: row}},
            request_start_ms=capture["request_started_ms"], receipt_ms=capture["receipt_ms"])
        snap = snapshots.get(key)
        if isinstance(snap, dict):
            quotes[key] = {"instrument_key": key, "quote_basis": ms.QUOTE_BASIS_EXEC,
                           "bid": snap.get("bid"), "ask": snap.get("ask"),
                           "capture_id": capture["capture_id"], "snapshot": snap}
    return quotes


def _captures_from_request(request):
    records = request.get("captures")
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise PlanError("MONITOR_CAPTURES_INVALID")
    try:
        return [ms.normalize_capture(r["meta"], r["body"]) for r in records]
    except (KeyError, TypeError, ValueError):
        raise PlanError("MONITOR_CAPTURES_INVALID")


def admit_json(d, request_json, now_ms):
    """Admit an ENTER decision as a Paper plan from fresh V3 captures. Real stays disabled; manual Paper is a
    separate store and is untouched. The caller states external open worst-case (legacy / manual Paper) explicitly."""
    import ev_v12_calendar
    import ev_v12_fees
    try:
        request = json.loads(request_json)
    except (TypeError, ValueError):
        raise PlanError("ADMIT_REQUEST_INVALID")
    decision = request.get("decision")
    if not isinstance(decision, dict) or decision.get("action") != "ENTER":
        raise PlanError("ADMIT_REQUEST_INVALID")
    keys = [leg["instrument_key"] for leg in decision["exit_contract"]["legs"]]
    captures = _captures_from_request(request)
    quotes = _exec_quotes_from_captures(captures, keys, now_ms, ev_v12_calendar.DEFAULT_CALENDAR)
    result = admit(d, decision, now_ms=now_ms, admission_quotes=quotes, fee_fn=ev_v12_fees.one_side_fee,
                   external_open_risk_rupees=request.get("external_open_risk_rupees"),
                   paper_mode=True, real_enabled=False)
    return se.strict_dumps(result)


def close_json(d, request_json, now_ms):
    """Execute the paired close of an open / exit-pending Paper plan from fresh V3 captures (unattended exits,
    owner authorization 2026-12-06). Both legs fill together or the plan stays EXIT_PENDING; never a partial close,
    never a fabricated fill. Idempotent by the plan's close-once guard."""
    import ev_v12_calendar
    import ev_v12_fees
    try:
        request = json.loads(request_json)
    except (TypeError, ValueError):
        raise PlanError("CLOSE_REQUEST_INVALID")
    plan_id, close_id, trigger = request.get("plan_id"), request.get("close_id"), request.get("trigger")
    if not (isinstance(plan_id, str) and plan_id and isinstance(close_id, str) and close_id):
        raise PlanError("CLOSE_REQUEST_INVALID")
    with _lock(check_dir(d)):
        keys = [leg["instrument_key"] for leg in _ec(verify_plan(_plan(_read(d), plan_id)))["legs"]]
    captures = _captures_from_request(request)
    quotes = _exec_quotes_from_captures(captures, keys, now_ms, ev_v12_calendar.DEFAULT_CALENDAR)
    result = close(d, plan_id, close_id=close_id, now_ms=now_ms, leg_quotes=quotes,
                   fee_fn=ev_v12_fees.one_side_fee, trigger=trigger)
    return se.strict_dumps(result)


def open_in_place(p, now_ms, source):
    """The single mutation that turns an accepted request into a managed position (caller holds the store lock)."""
    was = p["status"]
    _append(p, "ADMITTED", now_ms, {"mode": "PAPER", "admission_id": p["admission"]["admission_id"],
                                    "admission_hash": p["admission"]["admission_hash"], "confirmed_by": str(source)[:60],
                                    "reopened_after_local_expiry": was == ADMISSION_EXPIRED})
    p["status"] = "OPEN"
    p["server_admission"] = {"state": "CONFIRMED", "reason": str(source)[:120], "at_ms": now_ms}
    return was


def confirm_admission(d, plan_id, now_ms, source):
    """THE one local transition to OPEN: the server accepted this exact admission operation (answer, replay after a lost response, a lookup by
    operation id, or the owner's restored event). A request that expired locally but is proven COMMITTED on the server is opened too: the server
    already holds its reservation, so the position is real. Idempotent."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] not in (ADMISSION_PENDING, ADMISSION_EXPIRED):
            return {"status": "UNCHANGED", "plan_status": p["status"]}
        open_in_place(p, now_ms, source)
        _write(d, doc)
    return {"status": "OPENED", "plan_status": "OPEN"}


def expire_admission(d, plan_id, now_ms, reason):
    """An unsent / expired request never became a position: terminal, releases its reservation, no outcome. A plan that is no longer
    PENDING is left exactly as it is."""
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        if p["status"] != ADMISSION_PENDING:
            return {"status": "UNCHANGED", "plan_status": p["status"]}
        _append(p, "ADMISSION_EXPIRED", now_ms, {"reason": str(reason)[:120]})
        p["status"] = ADMISSION_EXPIRED
        p["server_admission"] = {"state": "EXPIRED", "reason": str(reason)[:120], "at_ms": now_ms}
        _write(d, doc)
    return {"status": "EXPIRED", "plan_status": ADMISSION_EXPIRED}


SERVER_ADMISSION_STATES = ("CONFIRMED", "REJECTED", "CONFLICT")
ADMISSION_REJECTED = "ADMISSION_REJECTED"           # terminal: the server (the shared source of truth) refused this admission


def record_server_admission(d, plan_id, state, reason, now_ms, detail=None):
    """Record the SERVER's verdict on an admission the phone made (the server checks capital and exposure across every device
    atomically). CONFIRMED just records it. REJECTED/CONFLICT voids a position that is still OPEN/EXIT_PENDING: it becomes the terminal
    ADMISSION_REJECTED, releases its reserved capital, is never monitored, and is excluded from the evening outcomes (it never was a
    position the shared account could hold). A position that has already moved on (settlement pending / closed) is NOT rewritten: it is
    flagged `server_conflict` and stays visible for the owner. Idempotent: the same verdict twice changes nothing."""
    if state not in SERVER_ADMISSION_STATES:
        raise PlanError("SERVER_ADMISSION_STATE_INVALID")
    if state == "CONFIRMED":
        with _lock(check_dir(d)):                                   # a still-pending (or locally expired but server-committed) request opens
            awaiting = verify_plan(_plan(_read(d), plan_id))["status"] in (ADMISSION_PENDING, ADMISSION_EXPIRED)
        if awaiting:
            return confirm_admission(d, plan_id, now_ms, reason)
    with _lock(check_dir(d)):
        doc = _read(d)
        p = verify_plan(_plan(doc, plan_id))
        cur = (p.get("server_admission") or {}).get("state")
        if cur == state or cur == "CONFIRMED" and state != "CONFIRMED":
            return {"status": "UNCHANGED", "server_admission": p.get("server_admission")}    # a confirmed admission is never un-confirmed
        _append(p, "SERVER_ADMISSION_" + state, now_ms, {"reason": str(reason)[:120], "detail": detail})
        p["server_admission"] = {"state": state, "reason": str(reason)[:120], "at_ms": now_ms}
        if state != "CONFIRMED":
            if p["status"] in OPEN_STATES or p["status"] == ADMISSION_PENDING:
                p["status"] = ADMISSION_REJECTED
            else:
                p["server_conflict"] = str(reason)[:120]
        _write(d, doc)
    return {"status": "RECORDED", "server_admission": p["server_admission"], "plan_status": p["status"]}


def plan_overview(d):
    """Every plan in the store with what a coordinator needs to manage it. Read-only; verifies each plan's hash chain."""
    out = []
    with _lock(check_dir(d)):
        for raw in _read(d)["plans"]:
            if 'archive_ref' in raw:
                out.append(dict(raw['overview']))
                continue
            out.append(_overview(verify_plan(raw)))
    return out


def _overview(plan):
    contract = _ec(plan)
    return {"plan_id": plan["plan_id"], "status": plan["status"], "expiry": contract["expiry"],
                        "deadline_ms": contract["deadline_ms"], "units": contract["units"],
                        "structure": contract["structure"],
                        "instrument_keys": [leg["instrument_key"] for leg in contract["legs"]],
                        "legs": [dict(leg) for leg in contract["legs"]],
                        "entry_fee_rupees": contract.get("entry_fee_rupees"),
                        "planned_stop_rupees": contract.get("planned_stop_rupees"),
                        "planned_target_rupees": contract.get("planned_target_rupees"),
                        "thesis": contract.get("thesis"),
                        "latest_monitor": next((h for h in reversed(plan.get("updates", [])) if h.get("kind") == "MONITOR"), None),
                        "exit_intent": plan.get("exit_intent"), "settlement": plan.get("settlement"),
                        "reserved_capital_rupees": (plan["admission"]["economics"].get("affordability_capital_rupees")
                                                    if plan["status"] in RESERVING_STATES or provisional_close(plan) else 0.0),
                        "close": plan.get("close"), "admission": plan.get("admission"),
                        "server_admission": plan.get("server_admission"), "server_conflict": plan.get("server_conflict"),
                        "close_confirmation": plan.get("close_confirmation"), "superseded_closes": plan.get("superseded_closes")}
