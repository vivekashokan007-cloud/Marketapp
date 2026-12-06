"""The single poll-time entry point for the BNF Paper recommendation (one authority, one decision id).

The Android poll calls `poll_json(files_dir, settings_json, now_ms)`. Everything between the app's
on-device captures and the Trade card happens here, in the verified Python, so Kotlin stays a thin driver:

  device captures (bnf_raw_capture_v1) -> exact-contract states (fresh executable V3 quotes)
  + sealed causal forecast artifacts (bnf_artifacts_v1/<session>.json) + owner settings
  -> bnf_projection_v1.project() -> ONE decision (ENTER/WAIT) + the card the Trade screen renders.

Nothing is fabricated. Every input that is absent becomes a named entry in `missing_inputs` with the
effect it has, and the decision is a WAIT that says so. This module never admits a position and never
writes to the plan store; admission is a separate explicit step (bnf_decision_plan_v1.admit_json).
"""
from __future__ import annotations

import json
import os
import time

import bnf_action_selector_v1 as selector
import bnf_decision_plan_v1 as plans
import bnf_device_captures_v1 as device
import bnf_market_state_v1 as market
import bnf_premium_forecaster_v1 as forecast
import bnf_projection_v1 as projection
import bnf_sync_outbox_v1 as outbox
import bnf_scenario_engine_v1 as scenarios
import ev_v12_calendar
import ev_v12_fees

VERSION = "bnf_paper_entry_v1"
ARTIFACT_DIR = "bnf_artifacts_v1"
CARD_FILE = "bnf_paper_card_v1.json"
MAX_STATES = 120            # bound on-phone work: nearest strikes per expiry that carry a fresh V3 quote
STRIKES_EACH_SIDE = 8       # default per expiry and option type, nearest the underlying (settings: strikes_each_side)
STRIKES_MIN, STRIKES_MAX = 2, 30
CYCLE_STATE_FILE = "bnf_cycle_state_v1.json"


def artifact_path(files_dir, session_date):
    return os.path.join(files_dir, ARTIFACT_DIR, session_date + ".json")


def card_path(files_dir):
    return os.path.join(files_dir, CARD_FILE)


def load_artifacts(files_dir, session_date):
    """{expiry: {horizon: sealed artifact}} for this session, or ({}, reason). A fitted artifact is causal for every
    poll of its session (it is built only from earlier sessions), so one delivery per session is enough."""
    path = artifact_path(files_dir, session_date)
    if not os.path.isfile(path):
        return {}, "ARTIFACT_FILE_MISSING:" + session_date
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}, "ARTIFACT_FILE_UNREADABLE:" + session_date
    arts = doc.get("artifacts") if isinstance(doc, dict) else None
    if not isinstance(arts, dict) or doc.get("session_date") != session_date:
        return {}, "ARTIFACT_FILE_INVALID:" + session_date
    return arts, None


def write_artifacts(files_dir, session_date, artifacts, provenance):
    """Deliver one session's artifacts to the phone (used by the off-phone fitting job and by tests). The provenance
    string is kept verbatim so the Trade card can show which clock/evidence the forecast came from."""
    d = os.path.join(files_dir, ARTIFACT_DIR)
    os.makedirs(d, exist_ok=True)
    tmp = artifact_path(files_dir, session_date) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps({"session_date": session_date, "provenance": provenance,
                                         "artifacts": artifacts}))
    os.replace(tmp, artifact_path(files_dir, session_date))


def _spot_hint(captures, now_ms):
    """Underlying spot from the newest causal option-chain capture (used only to order strikes, never to price)."""
    rows = sorted((c for c in captures if c["endpoint"] == "/v2/option/chain" and c["receipt_ms"] <= now_ms),
                  key=lambda c: c["receipt_ms"], reverse=True)
    for c in rows:
        for row in (c["body"] or {}).get("data") or []:
            spot = row.get("underlying_spot_price") if isinstance(row, dict) else None
            if isinstance(spot, (int, float)) and not isinstance(spot, bool) and spot > 0:
                return float(spot)
    return None


def _state_keys(captures, now_ms, per_side=STRIKES_EACH_SIDE):
    """Exact option contracts worth building states for: those with a V3 quote in the capture window, nearest the
    underlying first, bounded per expiry and type so a poll's CPU stays small."""
    master = market.option_master(captures, now_ms)
    quoted = set()
    for c in captures:
        if c["endpoint"] != "/v3/market-quote/quotes":
            continue
        for row in ((c["body"] or {}).get("data") or {}).values():
            if isinstance(row, dict) and row.get("instrument_token") in master:
                quoted.add(row["instrument_token"])
    spot = _spot_hint(captures, now_ms)
    if spot is None and quoted:
        strikes = sorted(master[k]["strike"] for k in quoted)
        spot = strikes[len(strikes) // 2]                # the app only quotes near-the-money strikes
    by_group = {}
    for key in quoted:
        ident = master[key]
        by_group.setdefault((ident["expiry"], ident["option_type"]), []).append(ident)
    chosen = []
    for idents in by_group.values():
        idents.sort(key=lambda i: (abs(i["strike"] - spot) if spot else 0.0, i["strike"]))
        chosen += [i["instrument_key"] for i in idents[:per_side]]
    return chosen[:MAX_STATES], master, len(quoted)


def _missing(name, reason, effect):
    return {"input": name, "reason": reason, "effect": effect}


def _wait_reasons(card, missing, limit=6):
    """A WAIT must say WHY. The decision's own list only counts candidate refusals, so with no candidates (no artifact,
    no states) it is empty; merge in the stated missing inputs and per-expiry horizon refusals, most specific first."""
    out = [m["reason"] for m in missing]
    counts = card.get("binding_refusal_counts") or {}
    out += [k for k, _ in sorted(counts.items(), key=lambda kv: -kv[1])]
    for horizons in (card.get("horizon_refusals") or {}).values():
        for name, reason in sorted((horizons or {}).items()):
            out.append("%s:%s" % (name, reason))
    seen, merged = set(), []
    for r in out:
        if r not in seen:
            seen.add(r)
            merged.append(r)
    return merged[:limit]


def poll(files_dir, settings, now_ms, *, calendar=None, cap=None):
    """One decision from the app's actual inputs. Returns {decision, card, missing_inputs, counts}."""
    started = time.monotonic()
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    settings = settings if isinstance(settings, dict) else {}
    missing = []
    session_date = market.ms_to_ist(now_ms).date().isoformat()

    cap = cap if cap is not None else device.read_records(files_dir, now_ms)
    captures = []
    for rec in cap["records"]:
        try:
            captures.append(market.normalize_capture(rec["meta"], rec["body"]))
        except (KeyError, TypeError, ValueError):
            cap["skipped"]["CAPTURE_NORMALIZE_FAILED"] = cap["skipped"].get("CAPTURE_NORMALIZE_FAILED", 0) + 1
    counts = {"captures_read": len(captures), "captures_skipped": cap["skipped"], "states_built": 0,
              "states_refused": {}, "quoted_contracts": 0}

    states = {}
    if not captures:
        missing.append(_missing("broker_captures", "NO_USABLE_DEVICE_CAPTURES",
                                "No exact-contract state can be built, so there is nothing to price."))
    else:
        rate, rate_prov = settings.get("rate"), settings.get("rate_provenance")
        if rate is None or not rate_prov:
            missing.append(_missing("discount_rate", "RATE_INPUT_MISSING",
                                    "Black-76 pricing needs a rate with provenance; every contract state is refused "
                                    "until the owner or a verified feed supplies one."))
        try:
            per_side = settings.get("strikes_each_side", STRIKES_EACH_SIDE)
            per_side = per_side if isinstance(per_side, int) and not isinstance(per_side, bool) else STRIKES_EACH_SIDE
            keys, master, quoted = _state_keys(captures, now_ms, max(STRIKES_MIN, min(STRIKES_MAX, per_side)))
            counts["quoted_contracts"] = quoted
            if not keys:
                missing.append(_missing("executable_v3_quotes", "NO_FRESH_V3_QUOTES_IN_WINDOW",
                                        "Paper needs fresh exact-contract V3 bid/ask; none were captured recently."))
            for key in keys:
                st = market.build_state(captures, instrument_key=key, cutoff_ms=now_ms, rate=rate,
                                        rate_provenance=rate_prov, calendar=calendar)
                if st.get("status") == "OK":
                    ident = st["identity"]
                    states[(ident["expiry"], float(ident["strike"]), ident["option_type"])] = st
                else:
                    for reason in st.get("reasons", ["STATE_REFUSED"]):
                        counts["states_refused"][reason] = counts["states_refused"].get(reason, 0) + 1
        except market.StateRefused as error:
            missing.append(_missing("option_master", str(error),
                                    "Exact contract identity (strike, expiry, lot) is unavailable."))
    counts["states_built"] = len(states)

    artifacts, why = load_artifacts(files_dir, session_date)
    if why:
        missing.append(_missing("forecast_artifacts", why,
                                "No causal forecast is available, so no horizon can be priced; every candidate "
                                "is refused FORECAST_ARTIFACT_UNAVAILABLE."))

    budgets = settings.get("budgets") if isinstance(settings.get("budgets"), dict) else selector.unset_budgets()
    for name, value in budgets.items():
        if name != "settings_source" and value is None:
            missing.append(_missing("budget:" + name, "LOSS_BUDGET_UNSET:" + name,
                                    "An unset owner risk limit refuses every candidate; the entry gate has no "
                                    "default and ₹2.5 lakh is not a fallback balance."))
    external = settings.get("external_open_risk_rupees")
    if not isinstance(external, (int, float)) or isinstance(external, bool) or external < 0:
        missing.append(_missing("external_open_risk_rupees", "OPEN_RISK_INVALID",
                                "Worst-case exposure of legacy/manual Paper positions must be stated explicitly."))

    if not states:
        # Nothing priceable: still ONE decision identity, an explicit WAIT carrying the reasons.
        selection = {"version": projection.VERSION, "authority": "RESEARCH_ONLY", "action": "WAIT", "chosen": None,
                     "n_candidates": 0, "n_eligible": 0, "candidates": [],
                     "binding_refusal_counts": {m["reason"]: 1 for m in missing},
                     "horizon_refusals": {}, "omitted_structures": [], "expiry_eligibility": {},
                     "policy": dict(selector.POLICY), "budgets": selector.budgets_record(budgets),
                     "model_notes": {"entry": VERSION, "state_count": 0}}
        decision = plans.build_decision(selection, cutoff_ms=now_ms, session_date=session_date,
                                        input_provenance={"entry": VERSION, "missing_inputs": missing})
        result = {"decision": decision, "premium_projections": []}
    else:
        result = projection.project(
            states, artifacts, cutoff_ms=now_ms, calendar=calendar, fee_fn=ev_v12_fees.one_side_fee,
            budgets=budgets, margin_evidence=settings.get("margin_evidence"),
            open_worst_case_rupees=external if isinstance(external, (int, float)) and not isinstance(external, bool)
            else None,
            allow_research_clock_forecast_artifacts=bool(settings.get("allow_research_clock_forecast_artifacts", True)))

    decision = result["decision"]
    card = dict(decision["trade_card"], as_of_ms=now_ms, as_of_ist=market.ms_to_ist(now_ms).isoformat(),
                authority=decision["authority"], activation=decision["activation"],
                decision_hash=decision["decision_hash"], missing_inputs=missing,
                forecast_clock_authorization=(decision["entry_provenance"].get("model_notes") or {})
                .get("forecast_clock_authorization"),
                horizon_refusals=decision["review"]["horizon_refusals"],
                binding_refusal_counts=decision["review"]["binding_refusal_counts"])
    if card["action"] == "WAIT":
        card["why"] = _wait_reasons(card, missing)
    candidates = [{"candidate_id": r["candidate_id"], "kind": r["kind"], "horizon": r.get("horizon"),
                   "eligible": r["eligible"], "refusals": r["refusals"]}
                  for r in (result.get("selection") or {}).get("candidates", [])]
    counts["candidates"] = len(candidates)
    counts["elapsed_ms"] = int((time.monotonic() - started) * 1000)          # real phone cost shows up in the logs
    return {"version": VERSION, "decision": decision, "card": card, "missing_inputs": missing, "counts": counts,
            "premium_projections": result.get("premium_projections", []), "candidates": candidates}


def poll_json(files_dir, settings_json, now_ms):
    """JSON bridge for the Android poll. Writes the card file the Trade screen reads (atomic) and returns the
    full result. A malformed settings string is a stated refusal, not a crash."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    result = poll(files_dir, settings, now_ms)
    tmp = card_path(files_dir) + ".tmp"
    os.makedirs(files_dir, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps(result["card"]))
    os.replace(tmp, card_path(files_dir))
    return scenarios.strict_dumps(result)


# ----------------------------------------------------------------------------- the 5-minute lifecycle cycle
# Triggers the Paper brain may close on its own (owner authorization 2026-12-06). EXIT_DEADLINE is the market-exit
# path at the pre-expiry deadline: leaving it unmanaged would strand a position past expiry. 09:45 is NOT a trigger.
MANAGED_TRIGGERS = ("EXIT_STOP", "EXIT_TARGET", "EXIT_THESIS_INVALIDATED", "EXIT_DEADLINE")


def store_dir(files_dir):
    return os.path.join(files_dir, plans.STATE_DIR_NAME)


def _continuation_scenario(artifacts, plan, now_ms, calendar):
    """The scenario set for hold-versus-close-now: the longest SUPPORTED horizon with a fitted artifact that still ends
    before the plan's deadline. None (with the reason) keeps stop/target/deadline monitoring active without continuation."""
    horizons = forecast.projection_horizons(now_ms, plan["expiry"], calendar)
    best = None
    for name, h in horizons.items():
        if h.get("status") != "OK" or h["t1_ms"] > plan["deadline_ms"]:
            continue
        art = (artifacts.get(plan["expiry"]) or {}).get(name)
        if isinstance(art, dict) and art.get("status") == "OK" and (best is None or h["t1_ms"] > best[1]["t1_ms"]):
            best = (name, h, art)
    if best is None:
        return None, "NO_SUPPORTED_CONTINUATION_HORIZON"
    name, h, art = best
    try:
        return scenarios.scenario_set(art, cutoff_ms=now_ms, horizon=dict(h, name=name), calendar=calendar), None
    except forecast.EvidenceError as error:
        return None, str(error)


def _manage_plan(files_dir, plan, settings, records, quotes_source, artifacts, now_ms, calendar, events):
    store = store_dir(files_dir)
    scenario, scenario_why = _continuation_scenario(artifacts, plan, now_ms, calendar)
    request = {"plan_id": plan["plan_id"], "captures": records}
    if settings.get("rate") is not None and settings.get("rate_provenance"):
        request["rate"], request["rate_provenance"] = settings["rate"], settings["rate_provenance"]
    if scenario is not None:
        request["scenario_set"] = scenario
    row = {"plan_id": plan["plan_id"], "structure": plan["structure"], "continuation_unavailable": scenario_why}
    try:
        mon = json.loads(plans.monitor_captures_json(store, scenarios.strict_dumps(request), now_ms))
    except (plans.PlanError, forecast.EvidenceError) as error:
        row.update(action="MONITOR_ERROR", error=str(error))
        return row
    row.update(action=mon.get("action"), trigger=mon.get("trigger"), plan_status=mon.get("plan_status"),
               close_now_net_rupees=(mon.get("close_now") or {}).get("net_rupees"),
               continuation_refusal=(scenario_why if scenario is None else mon.get("continuation_refusal")),
               state_refusals=mon.get("state_refusals"))
    trigger = mon.get("trigger")
    if mon.get("action") not in ("EXIT", "EXIT_PENDING") or trigger not in MANAGED_TRIGGERS:
        return row
    outbox.enqueue(files_dir, "exit_intent", plan["plan_id"],
                   {"plan_id": plan["plan_id"], "trigger": trigger, "as_of_ms": now_ms,
                    "close_now_net_rupees": row["close_now_net_rupees"]}, now_ms)
    events.append("exit_intent:" + plan["plan_id"])
    unattended = settings.get("unattended_exits_enabled", True) is True
    confirmed = settings.get("confirm_close_plan_id") == plan["plan_id"]
    if not (unattended or confirmed):
        row["exit_awaiting"] = "UNATTENDED_EXITS_DISABLED_OWNER_CONFIRMATION_REQUIRED"
        return row
    quotes = plans._exec_quotes_from_captures(quotes_source, plan["instrument_keys"], now_ms, calendar)
    closed = plans.close(store, plan["plan_id"], close_id="auto_" + plan["plan_id"], now_ms=now_ms, leg_quotes=quotes,
                         fee_fn=ev_v12_fees.one_side_fee, trigger=trigger)
    row["close"] = {"status": closed["status"], "reason": closed.get("reason")}
    if closed["status"] == "CLOSED":
        c = closed["close"]
        row["close"].update(net_rupees=c["net_rupees"], trigger=c["trigger"], closed_ms=c["closed_ms"])
        outbox.enqueue(files_dir, "close", plan["plan_id"], c, now_ms)
        events.append("close:" + plan["plan_id"])
    return row


def _cycle_state(files_dir):
    try:
        with open(os.path.join(files_dir, CYCLE_STATE_FILE), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) and isinstance(doc.get("last_now_ms"), int) else None
    except (OSError, ValueError):
        return None


def cycle(files_dir, settings, now_ms, *, calendar=None):
    """One poll tick for the whole BNF Paper lifecycle: recover, manage open plans (closing paired when a managed
    trigger fires and valid quotes exist), take ONE fresh decision, optionally admit it, journal every state change to
    the durable outbox, and write the single card the Trade screen renders."""
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    settings = settings if isinstance(settings, dict) else {}
    # Idempotent per tick: a poll delivered twice, or replayed after a restart, returns the stored result and does
    # nothing. A tick older than the last processed one is refused rather than re-run against a newer store.
    last = _cycle_state(files_dir)
    if last is not None and now_ms <= last["last_now_ms"]:
        replay = dict(last["result"], events=[], replayed=(now_ms == last["last_now_ms"]),
                      stale_tick=(now_ms < last["last_now_ms"]))
        return replay
    store = store_dir(files_dir)
    session_date = market.ms_to_ist(now_ms).date().isoformat()
    events, actions = [], []
    cap = device.read_records(files_dir, now_ms)
    quotes_source = []
    for rec in cap["records"]:
        try:
            quotes_source.append(market.normalize_capture(rec["meta"], rec["body"]))
        except (KeyError, TypeError, ValueError):
            pass
    artifacts, _ = load_artifacts(files_dir, session_date)

    overview = plans.plan_overview(store) if os.path.isdir(store) else []
    recovered = plans.recover(store, now_ms=now_ms) if overview else None
    for plan in overview:
        if plan["status"] in plans.OPEN_STATES:
            actions.append(_manage_plan(files_dir, plan, settings, cap["records"], quotes_source, artifacts,
                                        now_ms, calendar, events))

    result = poll(files_dir, settings, now_ms, calendar=calendar, cap=cap)
    decision = result["decision"]
    after = plans.plan_overview(store) if os.path.isdir(store) else []
    open_now = [p for p in after if p["status"] in plans.OPEN_STATES]

    admission = None
    if decision["action"] == "ENTER":
        outbox.enqueue(files_dir, "decision", decision["decision_id"], decision, now_ms)
        events.append("decision:" + decision["decision_id"])
        tap = settings.get("admit_now")
        # A tap from the Trade card is a one-shot WINDOW (epoch-ms expiry), not a sticky switch: it can only admit a
        # decision made before it expires. `True` is kept for callers that manage their own one-shot.
        tap_ok = tap is True or (isinstance(tap, (int, float)) and not isinstance(tap, bool) and now_ms <= tap)
        wants = settings.get("auto_admit_paper_entries") is True or tap_ok
        limit = settings.get("max_open_positions", 1)
        closing = [a for a in actions if a.get("action") in ("EXIT", "EXIT_PENDING")]
        if closing:
            # The decision was priced on the same quotes that just triggered an exit; the next fresh poll decides.
            admission = {"status": "REFUSED", "reason": "EXIT_IN_PROGRESS_THIS_CYCLE"}
        elif not wants:
            admission = {"status": "NOT_REQUESTED", "reason": "AUTO_ADMIT_OFF_TAP_REQUIRED"}
        elif len(open_now) >= limit:
            admission = {"status": "REFUSED", "reason": "MAX_OPEN_POSITIONS:%d" % limit}
        else:
            keys = [leg["instrument_key"] for leg in decision["exit_contract"]["legs"]]
            quotes = plans._exec_quotes_from_captures(quotes_source, keys, now_ms, calendar)
            try:
                admission = plans.admit(store, decision, now_ms=now_ms, admission_quotes=quotes,
                                        fee_fn=ev_v12_fees.one_side_fee,
                                        external_open_risk_rupees=settings.get("external_open_risk_rupees"),
                                        paper_mode=True, real_enabled=False)
            except plans.PlanError as error:
                admission = {"status": "REFUSED", "reason": str(error)}
            if admission.get("status") == "ADMITTED":
                outbox.enqueue(files_dir, "admission", decision["decision_id"],
                               {"decision_id": decision["decision_id"], "decision_hash": decision["decision_hash"],
                                "plan_id": admission["plan_id"], "admitted_ms": now_ms}, now_ms)
                events.append("admission:" + decision["decision_id"])

    exiting = [a for a in actions if a.get("action") in ("EXIT", "EXIT_PENDING")]
    if exiting:
        state, reason = "EXIT", exiting[0].get("trigger") or exiting[0].get("action")
    elif open_now:
        state, reason = "HOLD", "POSITION_OPEN_STOP_TARGET_AND_THESIS_MONITORED"
    else:
        state, reason = decision["action"], None
    card = dict(result["card"], state=state, state_reason=reason, admission=admission, positions=[
        {"plan_id": p["plan_id"], "structure": p["structure"], "status": p["status"],
         "expiry": p["expiry"], "deadline_ms": p["deadline_ms"]} for p in after], position_actions=actions)
    tmp = card_path(files_dir) + ".tmp"
    os.makedirs(files_dir, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps(card))
    os.replace(tmp, card_path(files_dir))
    out = {"version": VERSION, "card": card, "decision_id": decision["decision_id"], "events": events,
           "actions": actions, "recovered": recovered, "counts": result["counts"],
           "missing_inputs": result["missing_inputs"], "outbox_pending": len(outbox.pending(files_dir)["rows"])}
    state_tmp = os.path.join(files_dir, CYCLE_STATE_FILE + ".tmp")
    with open(state_tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps({"last_now_ms": now_ms, "result": out}))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(state_tmp, os.path.join(files_dir, CYCLE_STATE_FILE))
    return out


def cycle_json(files_dir, settings_json, now_ms):
    """JSON bridge the Android poll calls once per tick. A malformed settings string is treated as no settings."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    return scenarios.strict_dumps(cycle(files_dir, settings, now_ms))
