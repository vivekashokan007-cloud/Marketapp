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

import hashlib
import json
import math
import os
import re
import tempfile
import time
from datetime import datetime

import bnf_action_selector_v1 as selector
import bnf_budget as budget
import bnf_close_request_v1 as close_req
import bnf_admit_request_v1 as admit_req
import bnf_decision_plan_v1 as plans
import bnf_device_captures_v1 as device
import bnf_expiry_v1 as expiry
import bnf_market_state_v1 as market
import bnf_paper_restore_v1 as restore
import bnf_poll_evidence_v1 as poll_evidence
import bnf_premium_forecaster_v1 as forecast
import bnf_projection_v1 as projection
import bnf_experimental_paper_authority_v1 as experimental
import bnf_settlement_inputs_v1 as settle_in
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
DECISIONS_DIR = "bnf_decisions_v1"      # every ENTER decision the owner was shown (a tap can only admit one of these)
KEEP_DECISIONS = 24
# Ship the compatible reader before enabling this writer on owner devices.
COMPACT_DECISION_WRITER_ENABLED = False
MARGIN_EVIDENCE_FILE = "bnf_margin_evidence_v1.json"
MARGIN_TARGETS_FILE = "bnf_margin_targets_v1.json"
MARGIN_MAX_AGE_MS = selector.POLICY["margin_evidence_max_age_s"] * 1000
MARGIN_TARGETS_MAX = 4
FUNDS_MAX_AGE_MS = 15 * 60 * 1000
CAPTURE_SCAN_BUDGET_S = 12.0       # independent cooperative pre-scan budget; never publish a partial book
DEFAULT_WORK_BUDGET_S = 60.0       # below the Kotlin PyTimeout (90 s): the poll stops ITSELF, nothing is left running
_DECISION_ID = re.compile(r"^bnfd1_[0-9a-f]{24}$")
DECISION_CAPTURE_REFUSALS = {
    "PREVIOUS_CAPTURE_ACTIVE": "The previous BankNifty decision quote capture was still active.",
    "OPTION_MASTER_UNAVAILABLE": "The current option contract list could not be captured.",
    "OPTION_QUOTES_UNAVAILABLE": "A required BankNifty option quote batch could not be captured.",
    "SPOT_QUOTE_UNAVAILABLE": "The current BankNifty spot quote could not be captured.",
    "CAPTURE_FAILED": "The BankNifty decision quote capture did not complete.",
    "CAPTURE_TIMEOUT": "A BankNifty broker request timed out during this poll.",
    "CAPTURE_MISMATCH": "The saved responses do not match this poll's BankNifty quote receipt.",
}
REASON_TEXT = {
    "DECISION_QUOTE_CAPTURE": "This poll could not validate its required BankNifty quotes before pricing.",
    "MARGIN_EVIDENCE_MISSING": "A hedged structure needs a fresh broker margin quote and none is available.",
    "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL": "The cached broker margin quote is stale or not causal for this timestamp; refreshing it.",
    "MARGIN_EVIDENCE_IDENTITY_MISMATCH": "The broker margin quote is not for these exact ordered legs and quantity; refreshing it.",
    experimental.MENU_REFUSAL: "Only long options and fully protected verticals are in the experimental Paper menu.",
    experimental.RISK_REFUSAL: "No allowed eligible candidate has a valid structural-risk score.",
    "AFFORDABILITY_EXCEEDS_CAPITAL": "The required capital exceeds the available Paper capital.",
    "LCB_NOT_POSITIVE": "The lower confidence bound after costs is not positive.",
    "TARGET_STOP_UNSUPPORTED": "The forecast does not support this stop and target.",
    "RATE_INPUT_MISSING": "No discount rate has been entered, so option prices cannot be modelled.",
    "OPEN_RISK_INVALID": "Existing Paper exposure could not be determined.",
    "NO_FRESH_V3_QUOTES_IN_WINDOW": "No fresh executable bid/ask has been captured recently.",
    "NO_USABLE_DEVICE_CAPTURES": "The app has not captured market data yet.",
    "ARTIFACT_NOT_YET_INSTALLED": "A forecast bundle exists on this phone, but it was installed AFTER this decision's time, so this decision cannot use it "
                                  "(a bundle applies only to decisions made after its installation).",
    "ARTIFACT_FILE_MISSING": "No forecast bundle is installed for this session, so no horizon can be priced. The bundle is published by the cloud "
                             "job; the phone installs it at the next poll once it exists.",
    "REMOTE_RESTORE_NOT_COMPLETED": "Recommendations are paused until this phone has read your saved Paper record (so a position you already hold "
                                    "is never duplicated). Candidates were NOT evaluated.",
    "REMOTE_RESTORE_INTEGRITY_UNPROVEN": "The saved Paper record could not be read consistently. Existing positions were preserved. "
                                        "New managed recommendations await a clean readback; retry is automatic.",
}

# What the restore gate's last failure means to the owner. The gate string alone ("...:FAILED") hides the cause; the cause decides what to do.
RESTORE_CAUSE_TEXT = (
    ("NO_SESSION", "This phone could not read your Paper record because the app is not signed in to your Market Radar account (Cloud setup). "
                   "Sign in once; nothing is lost and the retry is automatic."),
    ("AUTH_EXPIRED", "Your account session was refused or has expired. Sign in again in Cloud setup; nothing is lost and the retry is automatic."),
    ("OWNER_UNVERIFIED", "This phone could not verify which account its saved Paper data belongs to, so nothing is read from or sent to the server until it can. "
                         "Your data on this phone is untouched and positions can still be exited."),
    ("NETWORK", "The server could not be reached. The read retries automatically with backoff; nothing is lost."),
    ("TRUNCATED", "The saved record is larger than one read could page through; it will be retried."),
)


def _reason_text(code):
    if code.startswith("DECISION_QUOTE_CAPTURE:"):
        return DECISION_CAPTURE_REFUSALS.get(code.split(":", 1)[1], REASON_TEXT["DECISION_QUOTE_CAPTURE"])
    if code in REASON_TEXT:
        return REASON_TEXT[code]
    base = code.split(":")[0]
    if base in REASON_TEXT:
        return REASON_TEXT[base]
    if base.startswith("REMOTE_RESTORE_REFUSED_"):
        return ("Your saved Paper record contains positions this phone could not prove from the server's events, so recommendations stay paused "
                "rather than risk duplicating them. Nothing was changed or deleted.")
    return code


def _restore_cause(state):
    err = str((state or {}).get("last_error") or "")
    if (state or {}).get("integrity_refused"):
        return err or "REMOTE_RESTORE_INTEGRITY_UNPROVEN", REASON_TEXT["REMOTE_RESTORE_INTEGRITY_UNPROVEN"]
    for prefix, text in RESTORE_CAUSE_TEXT:
        if err.upper().startswith(prefix):
            return err, text
    return (err or None), None


def artifact_path(files_dir, session_date):
    return os.path.join(files_dir, ARTIFACT_DIR, session_date + ".json")


def card_path(files_dir):
    return os.path.join(files_dir, CARD_FILE)


def _read_artifact_doc(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    arts = doc.get("artifacts") if isinstance(doc, dict) else None
    return doc if isinstance(arts, dict) and isinstance(doc.get("session_date"), str) else None


def _sessions_between(calendar, d0, d1):
    n, d = 0, d0
    while d < d1 and n < 60:
        d = calendar.next_session(d)
        n += 1
    return n


def reuse_policy(art, session_date, calendar):
    """May an artifact fitted for an EARLIER session inform THIS session? It keeps its own identity (artifact id, training
    cutoff, production time); a new date label never creates evidence. Policy REUSE_WITHIN_FITTED_DTE_WINDOW: the fit
    conditioned its pairs on entry DTE within +/- dte_half of the DTE of its own target session, so it represents only
    that band. Reuse is allowed while TODAY's DTE for the artifact's expiry stays inside that same band (this bounds age
    by the fit's own construction, not by an arbitrary number of days) and the contract-level surface support check in
    the engine still applies to every leg. Artifacts without a recorded fit_context cannot be reused (legacy v1 bundles).
    Returns (ok, detail)."""
    fc_ = art.get("fit_context")
    if not isinstance(fc_, dict) or not all(isinstance(fc_.get(k), int) and not isinstance(fc_.get(k), bool)
                                            for k in ("target_dte", "dte_half")):
        return False, "REUSE_UNSUPPORTED_NO_FIT_CONTEXT"
    from datetime import date as _date
    try:
        today_dte = (_date.fromisoformat(art["expiry"]) - _date.fromisoformat(session_date)).days
        fit_day = _date.fromisoformat(art["session_date"])
    except (KeyError, TypeError, ValueError):
        return False, "REUSE_IDENTITY_INVALID"
    if today_dte < 0:
        return False, "REUSE_EXPIRY_PASSED"
    if abs(today_dte - fc_["target_dte"]) > fc_["dte_half"]:
        return False, "REUSE_DTE_OUTSIDE_FIT_WINDOW:today=%d,fit=%d,half=%d" % (today_dte, fc_["target_dte"], fc_["dte_half"])
    try:
        age = _sessions_between(calendar, fit_day, _date.fromisoformat(session_date))
    except Exception:                                    # calendar coverage gap: fail closed
        return False, "REUSE_CALENDAR_UNAVAILABLE"
    return True, {"fit_session": art["session_date"], "age_sessions": age, "today_dte": today_dte,
                  "fit_target_dte": fc_["target_dte"], "dte_half": fc_["dte_half"], "artifact_id": art["artifact_id"],
                  "model_cutoff_ms": art.get("model_cutoff_ms"), "produced_ms": fc_.get("produced_ms")}


def load_artifacts_with_meta(files_dir, session_date, calendar=None, now_ms=None):
    """({expiry: {horizon: artifact}}, reason, meta). Today's own artifacts first; for any (expiry, horizon) that today's
    bundle does not supply, the newest older installed artifact that passes `reuse_policy`. meta lists exactly what was
    reused (with original identity) and what was refused and why, for the Trade card.

    CAUSALITY (`now_ms` = the decision's own time): a bundle the phone INSTALLED after `now_ms` is not available to that decision, whatever its
    session date says -- a bundle produced and installed mid-session applies only to decisions made after its installation, never backwards to
    earlier decisions or a replay of them. Its true production and installation times are listed in meta["bundles"] for the card."""
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    d = os.path.join(files_dir, ARTIFACT_DIR)
    meta = {"session": session_date, "own": [], "reused": [], "refused": {}, "bundles": [], "not_yet_installed": []}
    arts = {}
    names = sorted((f for f in os.listdir(d) if f.endswith(".json") and not f.startswith(".")), reverse=True) if os.path.isdir(d) else []
    for f in names:
        doc = _read_artifact_doc(os.path.join(d, f))
        if doc is None:
            meta["refused"][f] = "ARTIFACT_FILE_UNREADABLE"
            continue
        fit_session = doc["session_date"]
        if fit_session > session_date:
            continue
        bmeta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
        installed = bmeta.get("installed_ms")
        if now_ms is not None and isinstance(installed, int) and not isinstance(installed, bool) and installed > now_ms:
            meta["not_yet_installed"].append({"session_date": fit_session, "installed_ms": installed, "produced_ms": bmeta.get("produced_ms")})
            continue
        taken_before = len(meta["own"]) + len(meta["reused"])
        for expiry, hs in sorted(doc["artifacts"].items()):
            if not isinstance(hs, dict):
                continue
            for name, art in sorted(hs.items()):
                if name in arts.get(expiry, {}):
                    continue
                if fit_session == session_date:
                    arts.setdefault(expiry, {})[name] = art
                    meta["own"].append("%s/%s" % (expiry, name))
                    continue
                if not isinstance(art, dict) or art.get("status") != "OK":
                    continue
                ok, detail = reuse_policy(art, session_date, calendar)
                if ok:
                    arts.setdefault(expiry, {})[name] = art
                    meta["reused"].append(dict(detail, expiry=expiry, horizon=name))
                else:
                    meta["refused"]["%s/%s@%s" % (expiry, name, fit_session)] = detail
        if len(meta["own"]) + len(meta["reused"]) > taken_before and bmeta:
            meta["bundles"].append({"session_date": fit_session, "payload_sha256": bmeta.get("payload_sha256"), "producer": bmeta.get("producer"),
                                    "produced_ms": bmeta.get("produced_ms"), "installed_ms": installed,
                                    "training_cutoff_ms": bmeta.get("training_cutoff_ms")})
            if fit_session == session_date and now_ms is not None and "research_forecast" in bmeta:
                from bnf_research_forecast_view import upcoming, validate
                try:
                    packet = validate(bmeta["research_forecast"], fit_session, bmeta["produced_ms"])
                    view = upcoming(packet, now_ms)
                    if view:
                        meta["bundles"][-1]["research_forecast"] = view
                except (TypeError, KeyError, OverflowError, ValueError, OSError):
                    meta["bundles"][-1]["research_forecast_status"] = "INVALID_OPTIONAL_PROJECTION"
    if now_ms is not None:
        from bnf_rolling_projection_v1 import view
        meta["research_projection"] = view(files_dir, session_date, now_ms)
    if arts:
        return arts, None, meta
    if not names:
        return {}, "ARTIFACT_FILE_MISSING:" + session_date, meta
    if meta["not_yet_installed"] and not meta["refused"]:
        return {}, "ARTIFACT_NOT_YET_INSTALLED:" + session_date, meta
    reasons = sorted(set(str(v).split(":")[0] for v in meta["refused"].values()))
    return {}, "ARTIFACT_FILE_MISSING:%s(REUSE_REFUSED:%s)" % (session_date, ",".join(reasons) or "NONE_ELIGIBLE"), meta


def load_artifacts(files_dir, session_date):
    """{expiry: {horizon: sealed artifact}} usable for this session, or ({}, reason). See load_artifacts_with_meta."""
    arts, why, _ = load_artifacts_with_meta(files_dir, session_date)
    return arts, why


def write_artifacts(files_dir, session_date, artifacts, provenance, meta=None):
    """Deliver one session's artifacts to the phone (used by the off-phone fitting job and by tests). The provenance
    string is kept verbatim so the Trade card can show which clock/evidence the forecast came from."""
    d = os.path.join(files_dir, ARTIFACT_DIR)
    os.makedirs(d, exist_ok=True)
    tmp = artifact_path(files_dir, session_date) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps({"session_date": session_date, "provenance": provenance,
                                         "artifacts": artifacts, **({"meta": meta} if meta else {})}))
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


def _state_keys(captures, now_ms, per_side=STRIKES_EACH_SIDE, *, audit=None):
    """Exact option contracts worth building states for: those with a V3 quote in the capture window, nearest the
    underlying first, bounded per expiry and type so a poll's CPU stays small."""
    master = market.option_master(captures, now_ms)
    quoted = set()
    for c in captures:
        budget.check("state_keys")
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
    # Stable, breadth-first allocation of the bounded state budget. The
    # previous set-driven group ordering selected whole expiry/side groups
    # before truncating, so Python hash randomization could starve CE or PE
    # and whole expiries on restart. Never take a partial depth round just
    # because one group sorts first. Real missing quotes remain missing.
    groups = []
    for group in sorted(by_group):
        idents = by_group[group]
        idents.sort(key=lambda i: (abs(i["strike"] - spot) if spot else 0.0,
                                  i["strike"], i["instrument_key"]))
        groups.append(idents[:per_side])
    selected = []
    for depth in range(per_side):
        round_keys = [group[depth]["instrument_key"] for group in groups if depth < len(group)]
        if not round_keys or len(selected) + len(round_keys) > MAX_STATES:
            break
        selected.extend(round_keys)
    if audit is not None:
        # The exact master may include many unquoted contracts. Keep every state
        # within the separate audit cap or explicitly report capacity, never trim.
        if len(master) > 4096:
            audit["status"] = "MASTER_EXCEEDS_AUDIT_CAP"
        else:
            keys = set(selected)
            audit["states"] = {key: {"instrument_key": key, "expiry": row.get("expiry"),
                "strike": row.get("strike"), "option_type": row.get("option_type"),
                "status": ("STATE_BUILD_REQUESTED" if key in keys else "OUTSIDE_SCAN_LIMIT" if key in quoted else "NO_V3_QUOTE_IN_CAPTURE"),
                "reasons": []} for key, row in master.items()}
    return selected, master, len(quoted)


def _missing(name, reason, effect):
    return {"input": name, "reason": reason, "effect": effect}


def _wait_reasons(card, missing, limit=6):
    """A WAIT must say WHY. The decision's own list only counts candidate refusals, so with no candidates (no artifact,
    no states) it is empty; merge in the stated missing inputs and per-expiry horizon refusals, most specific first."""
    out = [m["reason"] for m in missing]
    counts = card.get("binding_refusal_counts") or {}
    # A policy exclusion is the actual binding cause when the old rank had an
    # eligible candidate; unrelated rejected rows must not obscure that fact.
    out += [k for k in (experimental.MENU_REFUSAL, experimental.RISK_REFUSAL) if k in counts]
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



def legs_signature(structure, expiry, units, legs):
    """Identity of the EXACT trade shown: structure, expiry, quantity, and each (contract, side). Entry prices and the
    decision id are deliberately not part of it: a later poll of the SAME legs re-prices, a different trade changes it."""
    canon = [structure, expiry, int(units), sorted([lg["instrument_key"], lg["side"]] for lg in legs)]
    return "bnfls1_" + hashlib.sha256(json.dumps(canon, separators=(",", ":")).encode()).hexdigest()[:16]


def decision_legs_signature(decision):
    ec = decision["exit_contract"]
    return legs_signature(ec["structure"], ec["expiry"], ec["units"], ec["legs"])


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _atomic_write(path, text):
    """Durable atomic replace with a UNIQUE temp file: the poll thread and a tap/close worker may write the same file."""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def persist_decision(files_dir, decision):
    d = os.path.join(files_dir, DECISIONS_DIR)
    _atomic_write(os.path.join(d, decision["decision_id"] + ".json"), scenarios.strict_dumps(decision))
    files = sorted((os.path.getmtime(os.path.join(d, f)), f) for f in os.listdir(d) if f.endswith(".json"))
    for _, f in files[:-KEEP_DECISIONS]:
        try:
            os.remove(os.path.join(d, f))
        except OSError:
            pass


def load_decision(files_dir, decision_id):
    if not isinstance(decision_id, str) or not _DECISION_ID.match(decision_id):
        return None
    doc = _read_json(os.path.join(files_dir, DECISIONS_DIR, decision_id + ".json"))
    if not isinstance(doc, dict):
        return None
    try:
        plans.verify_decision(doc)
    except (plans.PlanError, KeyError, TypeError, ValueError):
        return None
    return doc if doc.get("decision_id") == decision_id else None


def _finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def margin_evidence_for(files_dir, settings, now_ms):
    """{candidate_id: {required_margin_rupees, includes_debit, as_of_ms}} = fresh broker margin quotes the app stored
    (bnf_margin_evidence_v1.json) overlaid by any explicit settings['margin_evidence']. Staleness is judged by the
    selector/admission, which refuse evidence older than MARGIN_MAX_AGE_MS."""
    doc = _read_json(os.path.join(files_dir, MARGIN_EVIDENCE_FILE))
    out = dict((doc or {}).get("evidence") or {}) if isinstance(doc, dict) else {}
    if isinstance(settings.get("margin_evidence"), dict):
        out.update(settings["margin_evidence"])
    return out


def _margin_components(ev):
    """Audit-only extras, separate from policy; no raw response or auth secrets."""
    from bnf_margin_identity_v1 import requires_identity, LIVE_SOURCE, BASIS
    if not requires_identity(ev):
        return {}
    if ev.get("basis") != BASIS or ev.get("source") != LIVE_SOURCE:
        return None
    starts, ends = ev.get("request_started_ms"), ev.get("response_received_ms")
    if (type(starts) is not int or type(ends) is not int or not 0 < starts <= ends == ev.get("as_of_ms")
            or ev.get("includes_debit") is not False):
        return None
    values = [ev.get(k) for k in ("initial_required_margin", "post_benefit_final_margin")]
    if any(v is not None and (not _finite(v) or v < 0) for v in values):
        return None
    observed = [v for v in values if v is not None]
    if not observed or max(observed) != ev.get("required_margin_rupees"):
        return None
    for k in ("request_utf8_sha256", "response_utf8_sha256"):
        if not isinstance(ev.get(k), str) or not re.fullmatch("[a-f0-9]{64}", ev[k]):
            return None
    req = ev.get("request")
    instruments = req.get("instruments") if isinstance(req, dict) else None
    if not isinstance(instruments, list) or not 2 <= len(instruments) <= 20:
        return None
    exact = []
    for item in instruments:
        if (not isinstance(item, dict) or not isinstance(item.get("instrument_key"), str)
                or not re.fullmatch(r"NSE_FO\|[1-9][0-9]*", item["instrument_key"])
                or type(item.get("quantity")) is not int or item["quantity"] <= 0
                or item.get("product") != "D" or item.get("transaction_type") not in ("BUY", "SELL")):
            return None
        exact.append({k: item[k] for k in ("instrument_key", "quantity", "product", "transaction_type")})
    if len({i["instrument_key"] for i in exact}) != len(exact):
        return None
    components = []
    rows = ev.get("reported_components")
    if not isinstance(rows, list) or len(rows) > 20:
        return None
    for row in rows:
        if not isinstance(row, dict) or type(row.get("response_index")) is not int or not 0 <= row["response_index"] < 20:
            return None
        components.append(dict(response_index=row["response_index"], **{k: row[k] for k in
            ("net_buy_premium", "span_margin", "exposure_margin", "required_margin", "final_margin")
            if _finite(row.get(k)) and row[k] >= 0}))
    return {"basis": ev["basis"], "component_status": "BOTH_TOTALS_REPORTED" if len(observed)==2 else "INCOMPLETE_TOTALS",
            "initial_required_margin": values[0], "post_benefit_final_margin": values[1],
            "request_started_ms": starts, "response_received_ms": ends, "request": {"instruments": exact},
            "request_utf8_sha256": ev["request_utf8_sha256"], "response_utf8_sha256": ev["response_utf8_sha256"],
            "reported_components": components}


def ingest_margin_evidence_json(files_dir, evidence_json, now_ms):
    """Store broker margin quotes fetched by the app. Each row must be causal (as_of <= now), finite and declare whether
    the figure includes the debit; anything else is dropped and counted, never stored."""
    try:
        rows = json.loads(evidence_json)
    except (TypeError, ValueError):
        rows = None
    if not isinstance(rows, dict):
        return scenarios.strict_dumps({"stored": 0, "dropped": 0, "error": "EVIDENCE_NOT_AN_OBJECT"})
    doc = _read_json(os.path.join(files_dir, MARGIN_EVIDENCE_FILE))
    kept = dict((doc or {}).get("evidence") or {}) if isinstance(doc, dict) else {}
    stored = dropped = 0
    for cid, ev in rows.items():
        ok = (isinstance(cid, str) and isinstance(ev, dict) and _finite(ev.get("required_margin_rupees"))
              and ev["required_margin_rupees"] >= 0 and isinstance(ev.get("as_of_ms"), int)
              and not isinstance(ev.get("as_of_ms"), bool) and ev["as_of_ms"] <= now_ms
              and isinstance(ev.get("includes_debit"), bool))
        extras = _margin_components(ev) if ok else None
        if ok and extras is not None:
            if cid in kept and kept[cid].get("as_of_ms", 0) > ev["as_of_ms"]:
                dropped += 1
                continue
            kept[cid] = {"required_margin_rupees": float(ev["required_margin_rupees"]),
                         "includes_debit": ev["includes_debit"], "as_of_ms": ev["as_of_ms"],
                         "source": str(ev.get("source", "UPSTOX_CHARGES_MARGIN"))[:80], **extras}
            stored += 1
        else:
            dropped += 1
    kept = {k: v for k, v in kept.items() if now_ms - v["as_of_ms"] <= 2 * MARGIN_MAX_AGE_MS}
    _atomic_write(os.path.join(files_dir, MARGIN_EVIDENCE_FILE),
                  scenarios.strict_dumps({"version": VERSION, "evidence": kept}))
    return scenarios.strict_dumps({"stored": stored, "dropped": dropped})


def margin_targets(files_dir):
    """Hedged candidates the previous poll could not price for lack of a broker margin quote (so the app can fetch them
    BEFORE the next poll). Each: {candidate_id, legs:[{instrument_key, side}], quantity}."""
    doc = _read_json(os.path.join(files_dir, MARGIN_TARGETS_FILE))
    return list((doc or {}).get("targets") or []) if isinstance(doc, dict) else []


def margin_target_for_decision_json(files_dir, decision_id):
    """The margin quote the app must refresh before admitting this decision ('null' when it has no short leg)."""
    dec = load_decision(files_dir, decision_id)
    if dec is None or not any(lg["side"] == "SHORT" for lg in dec["exit_contract"]["legs"]):
        return "null"
    ec = dec["exit_contract"]
    return scenarios.strict_dumps({"candidate_id": dec["entry_provenance"]["candidate_id"], "quantity": ec["units"],
                                   "legs": [{"instrument_key": lg["instrument_key"], "side": lg["side"]}
                                            for lg in ec["legs"]]})


def _fresh_margin(files_dir, settings, decision, now_ms):
    if not any(lg["side"] == "SHORT" for lg in decision["exit_contract"]["legs"]):
        return None
    ev = margin_evidence_for(files_dir, settings, now_ms).get(decision["entry_provenance"]["candidate_id"])
    if (isinstance(ev, dict) and _finite(ev.get("required_margin_rupees")) and ev["required_margin_rupees"] >= 0
            and isinstance(ev.get("as_of_ms"), int) and not isinstance(ev.get("as_of_ms"), bool)
            and isinstance(ev.get("includes_debit"), bool) and 0 <= now_ms - ev["as_of_ms"] <= MARGIN_MAX_AGE_MS):
        from bnf_margin_identity_v1 import matches
        if matches(ev, decision["exit_contract"]["legs"], decision["exit_contract"]["units"]):
            return {"required_margin_rupees": float(ev["required_margin_rupees"]), "includes_debit": ev["includes_debit"]}
    return None


def capital_state(settings, overview, now_ms):
    """Authoritative AVAILABLE paper capital, or the exact reason there is none.
    Basis 1 (explicit): settings['paper_account'] = {balance_rupees, source[, as_of_ms]} -- the owner's stated Paper account
      balance; realized net P&L of closed BNF plans after as_of_ms is added.
    Basis 2: fresh broker funds settings['funds'] = {available_rupees, as_of_ms, source}; Paper never touches the broker, so the
      broker figure contains NONE of our reservations and they are subtracted once (no double counting). A stale or missing
      figure is reported (AVAILABLE_FUNDS_STALE / AVAILABLE_FUNDS_UNAVAILABLE); it is never treated as unlimited.
    Reservations = capital held by open / exit-pending / settlement-pending plans (see plans.capital_reserved). A per-trade
    LOSS limit is a budget, a different thing from this balance."""
    reserved = math.fsum(p.get("reserved_capital_rupees") or 0.0 for p in overview
                         if p["status"] in plans.RESERVING_STATES or (p["status"] == "CLOSED" and (p.get("close_confirmation") or {}).get("state") in ("PENDING", "CONFLICT")))
    # A server acknowledgement proves the lifecycle event, not the completeness of
    # its charges. Do not credit provisional settlement proceeds or make the
    # account spendable until all outstanding settlement costs are reconciled.
    incomplete = [p for p in overview if p["status"] == "CLOSED" and
                  isinstance(p.get("close"), dict) and p["close"].get("mode") == "OFFICIAL_SETTLEMENT"
                  and p["close"].get("costs_basis") != "COMPLETE"]
    if incomplete:
        return {"status": "SETTLEMENT_COSTS_UNRESOLVED", "basis": None,
                "available_rupees": None, "reserved_rupees": reserved, "free_rupees": None,
                "unresolved_settlements": len(incomplete), "source": None, "as_of_ms": None}
    acct = settings.get("paper_account")
    if isinstance(acct, dict) and _finite(acct.get("balance_rupees")) and acct["balance_rupees"] >= 0:
        asof = acct.get("as_of_ms") if isinstance(acct.get("as_of_ms"), int) and not isinstance(acct.get("as_of_ms"), bool) else None
        realized = math.fsum((p["close"].get("net_rupees") or 0.0) for p in overview
                             if p["status"] == "CLOSED" and isinstance(p.get("close"), dict)
                             and (p.get("close_confirmation") or {}).get("state") not in ("PENDING", "CONFLICT")        # provisional P&L is not realized
                             and (asof is None or (p["close"].get("closed_ms") or 0) > asof)) if asof is not None else 0.0
        avail = float(acct["balance_rupees"]) + realized
        return {"status": "OK", "basis": "PAPER_ACCOUNT_BALANCE", "available_rupees": avail, "reserved_rupees": reserved,
                "free_rupees": avail - reserved, "source": str(acct.get("source", "OWNER_CONFIGURED_PAPER_ACCOUNT"))[:80],
                "as_of_ms": asof, "realized_since_rupees": realized}
    funds = settings.get("funds")
    if not isinstance(funds, dict) or not _finite(funds.get("available_rupees")) or funds["available_rupees"] < 0:
        return {"status": "AVAILABLE_FUNDS_UNAVAILABLE", "basis": None, "available_rupees": None, "reserved_rupees": reserved,
                "free_rupees": None, "source": None, "as_of_ms": None}
    asof = funds.get("as_of_ms")
    base = {"basis": "BROKER_FUNDS", "available_rupees": float(funds["available_rupees"]), "reserved_rupees": reserved,
            "free_rupees": float(funds["available_rupees"]) - reserved, "source": str(funds.get("source", ""))[:80], "as_of_ms": asof}
    if not isinstance(asof, int) or isinstance(asof, bool) or asof > now_ms or now_ms - asof > FUNDS_MAX_AGE_MS:
        return dict(base, status="AVAILABLE_FUNDS_STALE")
    return dict(base, status="OK")


def _owner_budgets(raw):
    """The owner's risk limits with every REMOVED key dropped, whatever stored or restored setting carried it (an older saved per-trade cap
    must never silently reinstate a restriction the owner removed). -> (budgets, [removed keys that were present])."""
    if not isinstance(raw, dict):
        return selector.unset_budgets(), []
    dropped = [k for k in selector.REMOVED_OWNER_KEYS if k in raw]
    kept = {k: v for k, v in raw.items() if k not in selector.REMOVED_OWNER_KEYS and k not in selector.DERIVED_LIMIT_KEYS}
    for k in selector.BUDGET_KEYS:
        kept.setdefault(k, None)
    return kept, dropped


def _capital_clamp(budgets, cap):
    """The only capital limit on a single trade is what is actually AVAILABLE: free capital (balance + booked P&L - reservations, or fresh
    broker funds). It is a derived limit for the entry gate, not an owner setting. The guarantee is enforced again at ADMISSION
    (plans.admit under the store lock)."""
    if cap["status"] == "OK" and _finite(cap.get("free_rupees")):
        return dict(budgets, available_capital_rupees=max(0.0, float(cap["free_rupees"]))), True
    return budgets, False


def _margin_target_rows(selection_candidates):
    best = {}
    margin_refresh = {"MARGIN_EVIDENCE_MISSING", "MARGIN_EVIDENCE_STALE_OR_NONCAUSAL", "MARGIN_EVIDENCE_IDENTITY_MISMATCH"}
    for rec in selection_candidates:
        refusals = rec.get("refusals", [])
        needs_margin = bool(margin_refresh.intersection(refusals))
        if needs_margin and isinstance(rec.get("economics"), dict):
            ev = rec["economics"]
            mean = (rec.get("stats") or {}).get("mean")
            row = {"candidate_id": rec["candidate_id"], "quantity": ev["units"],
                   "legs": [{"instrument_key": lg["instrument_key"], "side": lg["side"]} for lg in ev["legs"]],
                   # A prefetch priority only: do not discard blocked rows when slots remain.
                   "_other_refusals": len(set(refusals) - margin_refresh),
                   "_rank": mean if _finite(mean) else float("-inf")}
            old = best.get(rec["candidate_id"])
            if old is None or (row["_other_refusals"], -row["_rank"]) < (old["_other_refusals"], -old["_rank"]):
                best[rec["candidate_id"]] = row
    rows = sorted(best.values(), key=lambda r: (r["_other_refusals"], -r["_rank"], r["candidate_id"]))[:MARGIN_TARGETS_MAX]
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def _spread_margin_coverage_status(not_evaluated, fresh_count, pending_candidates, spread_evaluated_count):
    if not_evaluated or (spread_evaluated_count == 0 and pending_candidates == 0 and fresh_count == 0):
        return "NOT_EVALUATED"
    if fresh_count == 0 and (pending_candidates > 0 or spread_evaluated_count > 0):
        return "EMPTY_CACHE"
    if pending_candidates == 0:
        return "COMPLETE_CACHE"
    return "PARTIAL_CACHE"


def _binding_reason(why, card):
    if not why:
        return None
    code = why[0]
    base = code.split(":")[0]
    counts = card.get("binding_refusal_counts") or {}
    # `count` is the number of CANDIDATES refused for this reason. A missing INPUT (restore, artifact, ...) refuses no candidate because none was
    # evaluated, so it carries no count (it used to show a meaningless "1 candidates").
    evaluated = card.get("candidates_evaluated") or 0
    meaning = _reason_text(code)
    rs = card.get("restore")
    if base == "REMOTE_RESTORE_NOT_COMPLETED" and isinstance(rs, dict) and rs.get("message"):
        meaning = rs["message"]                      # the CAUSE (not signed in / session refused / unreachable), not just "restore pending"
    return {"code": code, "count": counts.get(code) if evaluated else None, "meaning": meaning,
            "unit": "candidate_horizon_rows", "total_evaluated": evaluated,
            "only_refusal_count": (card.get("exclusive_refusal_counts") or {}).get(code)}


def close_cashflow(px, legs, net_debit_points):
    """Label what CLOSING at a stop/target does to cash, with a positive magnitude. net_exit_premium_points is the close value in
    points: sells of long legs minus buybacks of short legs. Positive -> the close RECEIVES a credit; negative -> it PAYS (buys back)
    a debit. `verified` re-derives the sign convention from the leg sides and entry prices (entry debit = long entries - short
    entries) and refuses to label if the entry cashflow does not match the stored net debit."""
    if not isinstance(px, dict) or px.get("net_exit_premium_points") is None:
        return None
    v = float(px["net_exit_premium_points"])
    entry_debit = math.fsum((lg["entry_px"] if lg["side"] == "LONG" else -lg["entry_px"]) for lg in legs)
    verified = abs(entry_debit - float(net_debit_points)) < 1e-6
    direction = "CREDIT" if v > 0 else ("DEBIT" if v < 0 else "FLAT")
    text = {"CREDIT": "close and RECEIVE %.2f points" % abs(v), "DEBIT": "close by PAYING (buying back) %.2f points" % abs(v),
            "FLAT": "close for nothing"}[direction]
    return {"direction": direction, "magnitude_points": abs(v), "net_exit_premium_points": v, "verified": verified,
            "text": text if verified else "UNVERIFIED_SIGN_CONVENTION", "basis": px.get("basis")}


def thesis_text(ec, prov):
    t = ec.get("thesis") or {}
    move = t.get("expected_forward_move_pts")
    if _finite(move):
        side = "rise" if move > 0 else ("fall" if move < 0 else "remain unchanged")
        parts = ["Bank Nifty is expected to %s" % side]
        if move != 0:
            parts[0] += " about %.1f points" % abs(move)
    else:
        parts = ["Bank Nifty expected forward move is unavailable"]
    parts[0] += " over the %s outlook (supported until %s)" % (prov.get("horizon"), market.ms_to_ist(ec["initial_outlook_ms"]).strftime("%d %b %H:%M"))
    if t.get("initial_prob_target_first") is not None:
        parts.append("%.0f%% of forecast paths reach the target before the stop" % (100 * t["initial_prob_target_first"]))
    parts.append("The position is held past that outlook while the thesis stands and exits on the stop, the target, a confirmed thesis "
                 "failure, or by %s" % ec["deadline_ist"][:16].replace("T", " "))
    return ". ".join(parts) + "."


def _enrich_enter_card(card, decision, projections):
    prov, ec = decision["entry_provenance"], decision["exit_contract"]
    sig = decision_legs_signature(decision)
    proj = next((p for p in projections if p["candidate_id"] == prov["candidate_id"]
                 and p["horizon"] == prov["horizon"]), None)
    stats = prov["forecast_stats"]
    legs = []
    for lg in ec["legs"]:
        row = {"instrument_key": lg["instrument_key"], "side": lg["side"], "strike": lg["strike"],
               "option_type": lg["option_type"], "executable_entry_px": lg["entry_px"],
               "entry_basis": "ASK" if lg["side"] == "LONG" else "BID"}
        fe = next((x for x in (proj or {}).get("forecast_exit_legs", []) if x["instrument_key"] == lg["instrument_key"]), None)
        row["exit_action"] = "SELL_TO_CLOSE" if lg["side"] == "LONG" else "BUY_BACK"      # positive premium either way
        if fe:
            row.update(exit_p10_px=fe["forecast_exit_p10_points"], exit_p50_px=fe["forecast_exit_p50_points"],
                       exit_p90_px=fe["forecast_exit_p90_points"], exit_mean_px=fe["forecast_exit_mean_points"],
                       exit_basis="TERMINAL_VALUE_IF_HELD_TO_HORIZON_NOT_AN_EXIT_TARGET")
        legs.append(row)
    card["legs_signature"] = sig
    card["units"] = ec["units"]
    card["legs_detail"] = legs
    managed = dict((proj or {}).get("managed_policy") or {})
    card["projection"] = {
        "horizon": prov["horizon"], "supported_until_ist": card.get("initial_outlook_ist"),
        # What the owner is actually being offered is the MANAGED policy (stop / target / thesis exits); its mean and its
        # confidence bound come from the same policy statistics and are shown together.
        "managed_policy": managed,
        # Terminal values are what the legs would be worth, and what the structure would net, IF HELD UNMANAGED to the horizon.
        "held_to_horizon": {"basis": "IF_HELD_TO_HORIZON_NO_STOP_NO_TARGET_NET_RUPEES_AFTER_COSTS",
                            "mean": stats.get("mean"), "p10": stats.get("p10_var10"), "p50": stats.get("median"),
                            "p90": stats.get("p90"), "prob_positive": stats.get("prob_positive")},
        "entry_fee_rupees": prov["entry_fee_rupees"], "stop_rupees": ec["planned_stop_rupees"],
        "target_rupees": ec["planned_target_rupees"],
        "stop_close": close_cashflow(ec.get("stop_px"), ec["legs"], prov["economics_basis"]["net_debit_points"]),
        "target_close": close_cashflow(ec.get("target_px"), ec["legs"], prov["economics_basis"]["net_debit_points"]),
        "model_id": prov["model_id"], "artifact_id": prov["artifact_id"],
        "n_independent_sessions": prov["economics_basis"]["n_independent_sessions"]}
    eb = prov["economics_basis"]
    card["margin"] = {"required_margin_rupees": eb.get("required_margin_rupees"), "includes_debit": eb.get("margin_includes_debit"),
                      "capital_rupees": ec.get("affordability_capital_rupees"),
                      "worst_case_loss_rupees": ec.get("worst_case_loss_rupees"), "worst_case_basis": ec.get("worst_case_basis")}
    card["thesis_text"] = thesis_text(ec, prov)
    first_tick = plans._policy_ticks(decision)[0]
    card["admit_valid_until_ms"] = min(prov["cutoff_ms"] + plans.ADMIT_MAX_DECISION_AGE_S * 1000, first_tick)
    card["admit_valid_until_ist"] = market.ms_to_ist(card["admit_valid_until_ms"]).isoformat()


def _decision_captures(cap, receipt, now_ms):
    """Bind primary and isolated late-session receipts independently.
    Late batches are never put in the primary decision receipt. Missing cash
    spot may refuse admission while synchronized derivative research proceeds.
    """
    listing, quotes = "/v2/option/contract", device.QUOTE_ENDPOINT
    refs = [r for r in cap["records"] if r["meta"]["endpoint"] not in (listing, quotes)]
    late = {}

    def refused(reason="CAPTURE_MISMATCH"):
        return dict(cap, records=refs, capture_status=reason, **late)

    try:
        data = json.loads(receipt)
        status = data["status"]
        known_status = status if status in DECISION_CAPTURE_REFUSALS else "CAPTURE_FAILED"
        if status!="READY" and (status not in ("SPOT_QUOTE_UNAVAILABLE","OPTION_QUOTES_UNAVAILABLE")
                or not data.get("late_batch_ids")):
            return refused(known_status)
        ids, start = data["ids"], data["started_ms"]
        if (not isinstance(ids, list) or len(ids) < 3 or len(set(ids)) != len(ids)
                or type(start) is not int or not 0 < start <= now_ms):
            return refused(known_status if status!="READY" else "CAPTURE_MISMATCH")
        by_id = {r["meta"]["capture_id"]: r for r in cap["records"]}
        rows = [by_id[key] for key in ids]
        def valid(row, endpoint):
            meta=row["meta"]
            return (meta["endpoint"]==endpoint and row["body"].get("status")=="success"
                    and start<=market.parse_db_ts_ms(meta["request_started_at"])
                    <=market.parse_db_ts_ms(meta["response_received_at"])<=now_ms)
        if not all(valid(row,listing if i==0 else quotes) for i,row in enumerate(rows)):
            return refused()
        listed = {r["instrument_key"] for r in rows[0]["body"]["data"]}
        if not listed:
            return refused("OPTION_MASTER_UNAVAILABLE")
        # Validate separately: a corrupt/missing late batch does not poison the
        # pre-existing normal receipt, and cannot be substituted with another.
        smap=data.get("late_batch_ids",{})
        if isinstance(smap,dict) and len(smap)<=4:
            late_rows={}; failures={}
            for expiry,cid in smap.items():
                try:
                    if (not isinstance(expiry,str) or len(expiry)!=10 or not isinstance(cid,str)
                        or cid in ids or list(smap.values()).count(cid)!=1):
                        raise ValueError("LATE_RECEIPT_IDENTITY")
                    row=by_id[cid]
                    if not valid(row,quotes):
                        raise ValueError("LATE_RECEIPT_CLOCK_OR_BODY")
                    late_rows[expiry]=row
                except (KeyError,TypeError,ValueError,AttributeError):
                    failures[str(expiry)[:10]]="LATE_RECEIPT_UNVERIFIED"
            late={"late_input":{"refs":[r for r in refs if r["meta"]["endpoint"]=="/instrument-master"
                                             and r["meta"]["capture_id"]==data.get("late_reference_id")],
                               "listing":rows[0],"context":rows[-1],"batches":late_rows,
                               "receipt_failures":failures,"started_ms":start}}
        if status!="READY":
            return refused(known_status)
        tokens = [{r.get("instrument_token") for r in row["body"]["data"].values()
                   if isinstance(r, dict)} for row in rows[1:]]
        if not listed.issubset(set().union(*tokens[:-1])):
            return refused("OPTION_QUOTES_UNAVAILABLE")
        if market.INDEX_KEY not in tokens[-1]:
            return refused("SPOT_QUOTE_UNAVAILABLE")
        return dict(cap, records=refs + rows, capture_status="READY", capture_ids=ids, capture_started_ms=start, **late)
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return refused()


def poll(files_dir, settings, now_ms, *, calendar=None, cap=None, quote_capture=None):
    """One decision from the app's actual inputs. Returns {decision, card, missing_inputs, counts}.
    Work is bounded by a cooperative budget (settings['work_budget_s'], default DEFAULT_WORK_BUDGET_S). If it is
    exhausted the poll stops itself and returns a stated WAIT (WORK_BUDGET_EXCEEDED); it never returns a partial
    selection and never leaves a computation running."""
    settings = settings if isinstance(settings, dict) else {}
    held = restore.gate(files_dir, settings)
    restore_held = None
    if held:
        # No recommendation while an empty cache has not verified what the owner already holds remotely (duplicate exposure). The poll still reads
        # the REAL inputs (captures, contract states, forecast artifact, rate, limits) so the card reports what is actually missing, and says
        # plainly that candidates were not evaluated; it does not pretend the market data is absent. That reading is real work, so it runs under
        # the SAME cooperative budget as a normal poll (a gated poll must not be able to hold the phone for an unbounded time).
        rst = restore.read_state(files_dir)
        cause, cause_text = _restore_cause(rst)
        msg = (cause_text or "This phone has no Paper record yet and the owner-scoped readback of the remote record has not completed, so a "
               "recommendation could duplicate a position already held. It retries automatically; the owner may start fresh explicitly in settings.")
        restore_held = {"reason": held, "message": msg, "cause": cause, "state": rst.get("status", "NOT_ATTEMPTED"),
                        "attempts": int(rst.get("attempts") or 0), "next_attempt_ms": int(rst.get("next_attempt_ms") or 0)}
    b = settings.get("work_budget_s", DEFAULT_WORK_BUDGET_S)
    b = float(b) if isinstance(b, (int, float)) and not isinstance(b, bool) and 0 < b < 3600 else DEFAULT_WORK_BUDGET_S
    poll_started = time.monotonic()
    reason = None
    try:
        with budget.work_budget(b) as progress:
            progress["native_pricing"] = {"status": scenarios._kernel.STATUS, "grid_rows": 0, "economics_rows": 0}
            if cap is None:
                cap = device.read_records(files_dir, now_ms, checkpoint=budget.check)
            if quote_capture is not None:
                cap = _decision_captures(cap, quote_capture, now_ms)
            reason = cap.get("capture_status")
            capture_refusal = None
            if reason and reason != "READY":
                capture_refusal = [_missing("broker_captures", "DECISION_QUOTE_CAPTURE:" + reason,
                                            DECISION_CAPTURE_REFUSALS[reason])]
            res = _poll_impl(files_dir, settings, now_ms, calendar, cap, capture_refusal, restore_held=restore_held)
    except budget.BudgetExceeded as exceeded:
        # Never repeat an interrupted capture scan outside its budget. An incomplete
        # inventory is not evidence of missing quotes or permission to rank/admit.
        if cap is None:
            cap = {"records": [], "skipped": {"CAPTURE_SCAN_INCOMPLETE": 1}, "considered": 0}
        res = _poll_impl(files_dir, settings, now_ms, calendar, cap,
                         [_missing("work_budget", str(exceeded),
                                   "The poll's compute budget ran out before every structure was priced, so no "
                                   "recommendation is made this poll (nothing partial is selected).")],
                         restore_held=restore_held)
        res["counts"]["budget_exceeded"] = {"stage": exceeded.stage, "elapsed_s": round(exceeded.elapsed_s, 1), "budget_s": b}
        res["counts"]["fallback_ms"] = res["counts"]["elapsed_ms"]
    res["counts"]["poll_progress"] = progress
    if reason:
        res["counts"]["decision_quote_capture"] = reason
        if reason == "READY":
            res["counts"]["decision_capture_ids"] = cap["capture_ids"]
            res["counts"]["decision_capture_started_ms"] = cap["capture_started_ms"]
    res["counts"]["elapsed_ms"] = int((time.monotonic() - poll_started) * 1000)
    return res


def _poll_impl(files_dir, settings, now_ms, calendar, cap, forced_missing, restore_held=None):
    started = time.monotonic()
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    settings = settings if isinstance(settings, dict) else {}
    missing = []
    session_date = market.ms_to_ist(now_ms).date().isoformat()

    cap = cap if cap is not None else device.read_records(files_dir, now_ms, checkpoint=budget.check)
    captures = []
    for rec in cap["records"]:
        budget.check("normalize_capture")                 # cooperative: a very large capture set cannot outrun the budget (no-op outside a budget)
        try:
            captures.append(market.normalize_capture(rec["meta"], rec["body"]))
        except (KeyError, TypeError, ValueError):
            cap["skipped"]["CAPTURE_NORMALIZE_FAILED"] = cap["skipped"].get("CAPTURE_NORMALIZE_FAILED", 0) + 1
    counts = {"captures_read": len(captures), "captures_skipped": cap["skipped"], "states_built": 0,
              "states_refused": {}, "quoted_contracts": 0, "expiry_state_coverage": {}}

    if "metadata_index" in cap:
        counts["capture_metadata_index"] = cap["metadata_index"]

    states = {}
    # Explicit review gate: ordinary device polls do not create this sidecar.
    audit_enabled = (os.environ.get("BNF_ALLOW_REVIEW_CANDIDATE") == "1"
                     and settings.get("review_candidate_audit") is True)
    audit = {} if audit_enabled else None
    if restore_held is not None:
        missing.append(_missing("remote_restore", restore_held["reason"], restore_held["message"]))
    if forced_missing is not None:
        missing.extend(forced_missing)
    elif not captures:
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
            keys, master, quoted = _state_keys(captures, now_ms, max(STRIKES_MIN, min(STRIKES_MAX, per_side)),
                                               **({"audit": audit} if audit_enabled else {}))
            counts["quoted_contracts"] = quoted
            counts["states_selected_for_build"] = len(keys)
            counts["quoted_outside_state_selection"] = quoted-len(keys)
            counts["state_selection_policy"] = "BALANCED_COMPLETE_GROUP_ROUNDS_V1"
            expiry_coverage = counts["expiry_state_coverage"]
            for ident in master.values():
                expiry = ident.get("expiry")
                if isinstance(expiry, str):
                    info = expiry_coverage.setdefault(expiry, {"master_contracts": 0, "selected": 0, "built": 0, "refusals": {}})
                    info["master_contracts"] += 1
            if not keys:
                if quoted:
                    missing.append(_missing("state_budget", "BALANCED_STATE_ROUND_EXCEEDS_BUDGET",
                                            "The state budget cannot cover a full expiry/side round; no arbitrary partial universe is selected."))
                else:
                    missing.append(_missing("executable_v3_quotes", "NO_FRESH_V3_QUOTES_IN_WINDOW",
                                            "Paper needs fresh exact-contract V3 bid/ask; none were captured recently."))
            for key in keys:
                budget.check("build_state")
                expiry = master[key]["expiry"]
                info = expiry_coverage[expiry]
                info["selected"] += 1
                st = market.build_state(captures, instrument_key=key, cutoff_ms=now_ms, rate=rate,
                                        rate_provenance=rate_prov, calendar=calendar)
                if audit is not None and key in audit.get("states", {}):
                    audit["states"][key].update(status=st.get("status"), reasons=st.get("reasons", []))
                if st.get("status") == "OK":
                    ident = st["identity"]
                    states[(ident["expiry"], float(ident["strike"]), ident["option_type"])] = st
                    info["built"] += 1
                else:
                    for reason in st.get("reasons", ["STATE_REFUSED"]):
                        counts["states_refused"][reason] = counts["states_refused"].get(reason, 0) + 1
                        info["refusals"][reason] = info["refusals"].get(reason, 0) + 1
        except market.StateRefused as error:
            missing.append(_missing("option_master", str(error),
                                    "Exact contract identity (strike, expiry, lot) is unavailable."))
    counts["states_built"] = len(states)
    from bnf_late_slot_review_v1 import evaluate as late_evaluate
    if forced_missing is None or ("late_input" in cap and forced_missing and
            all(m.get("input")=="broker_captures" or m.get("reason","").startswith("DECISION_QUOTE_CAPTURE:") for m in forced_missing)):
        late_review=late_evaluate(cap.get("late_input"),settings,now_ms,checkpoint=budget.check)
        if late_review is not None:
            counts["late_session_research"]=late_review
    if states:
        times = [state["quote"]["times"] for state in states.values()]
        counts["contract_quote_window"] = {
            "oldest_feed_age_ms": now_ms - min(row["feed_server_ts_ms"] for row in times),
            "latest_receipt_ms": max(row["http_receipt_ms"] for row in times),
            "spot_receipt_ms": next(iter(states.values()))["spot"]["times"]["http_receipt_ms"],
        }
    if not states and not missing:
        missing.append(_missing("contract_states", "NO_USABLE_CONTRACT_STATES",
                                "Captured market data did not produce a usable exact-contract state for pricing."))

    artifacts, why, art_meta = load_artifacts_with_meta(files_dir, session_date, calendar, now_ms=now_ms)
    if why:
        missing.append(_missing("forecast_artifacts", why,
                                "No causal forecast is available, so no horizon can be priced; every candidate "
                                "is refused FORECAST_ARTIFACT_UNAVAILABLE."))

    budgets, removed_cap = _owner_budgets(settings.get("budgets"))
    store_ = store_dir(files_dir)
    overview_ = plans.plan_overview(store_) if os.path.isdir(store_) else []
    cap_state = capital_state(settings, overview_, now_ms)
    budgets, cap_applied = _capital_clamp(budgets, cap_state)
    funds_info = dict(cap_state, applied_as_cap=cap_applied, guarantee="ENFORCED_AT_ADMISSION_NOT_AT_RECOMMENDATION",
                      owner_per_trade_cap="REMOVED_BY_OWNER_2026_12_07", legacy_per_trade_cap_value_ignored=bool(removed_cap))
    for name, value in budgets.items():
        if name != "settings_source" and value is None:
            missing.append(_missing("budget:" + name, "LOSS_BUDGET_UNSET:" + name,
                                    "An unset owner risk limit refuses every candidate; the entry gate has no "
                                    "default and ₹2.5 lakh is not a fallback balance."))
    external = settings.get("external_open_risk_rupees")
    if not isinstance(external, (int, float)) or isinstance(external, bool) or external < 0:
        missing.append(_missing("external_open_risk_rupees", "OPEN_RISK_INVALID",
                                "Worst-case exposure of legacy/manual Paper positions must be stated explicitly."))

    if cap_state["status"] == "SETTLEMENT_COSTS_UNRESOLVED":
        budgets = dict(budgets, available_capital_rupees=0.)
        missing.append(_missing("available_funds", cap_state["status"],
                                "Settlement charges remain unresolved. Managed capital cannot be established."))
    candidate_mode = _candidate_mode(settings)
    experimental_mode = not candidate_mode and not _joint_review_mode(settings)
    memory = None
    if candidate_mode and states and restore_held is None:
        memory, memory_status = _candidate_context(files_dir,settings,captures,now_ms,states)
        counts['candidate_memory'] = {'status':memory_status, 'expiries':sorted(memory)}
        if cap_state['status'] != 'OK':
            # A candidate with an unknown account balance cannot be eligible at entry.
            budgets = dict(budgets,available_capital_rupees=0.)
            missing.append(_missing('available_funds',cap_state['status'],'Available Paper capital must be known before a candidate can qualify.'))
    if not states or restore_held is not None:
        # Nothing priceable, or evaluation deliberately skipped while the restore gate is closed: still ONE decision identity, an explicit WAIT
        # carrying the reasons.
        selection = {"version": projection.VERSION, "authority": "RESEARCH_ONLY", "action": "WAIT", "chosen": None,
                     "n_candidates": 0, "n_eligible": 0, "candidates": [],
                     "binding_refusal_counts": {m["reason"]: 1 for m in missing},
                     "horizon_refusals": {}, "omitted_structures": [], "expiry_eligibility": {},
                     "policy": dict(selector.POLICY), "budgets": selector.budgets_record(budgets),
                     "model_notes": {"entry": VERSION, "state_count": len(states),
                                     "evaluation": "SKIPPED_PENDING_RESTORE" if restore_held is not None else "NOTHING_PRICEABLE"}}
        if experimental_mode:
            selection["version"] = experimental.VERSION
            selection["model_notes"]["recommendation_policy"] = experimental.provenance()
        if candidate_mode:
            selection['model_notes']['candidate_version']='BNF_EXPIRY_MEMORY_RANGE_V1'
        decision = plans.build_decision(selection, cutoff_ms=now_ms, session_date=session_date,
                                        input_provenance={"entry": VERSION, "missing_inputs": missing})
        result = {"decision": decision, "premium_projections": []}
    elif _joint_review_mode(settings):
        from bnf_joint_cache_v1 import project as joint_project
        result = joint_project(files_dir, states, session_date, now_ms, ev_v12_fees.one_side_fee, budgets,
            margin_evidence_for(files_dir, settings, now_ms), external)
    else:
        with scenarios.pricing_cache() as _pc:
          result = projection.project(
            states, artifacts, cutoff_ms=now_ms, calendar=calendar, fee_fn=ev_v12_fees.one_side_fee,
            budgets=budgets, margin_evidence=margin_evidence_for(files_dir, settings, now_ms),
            open_worst_case_rupees=external if isinstance(external, (int, float)) and not isinstance(external, bool)
            else None,
            allow_research_clock_forecast_artifacts=bool(settings.get("allow_research_clock_forecast_artifacts", True)),
            paper_experimental=experimental_mode,
            **({'memory':memory} if candidate_mode else {}))
        counts["pricing_cache"] = dict(_pc["stats"])

    decision = result["decision"]
    if COMPACT_DECISION_WRITER_ENABLED and decision["action"] == "ENTER":
        try:
            decision = plans.compact_for_outbox(decision, outbox.MAX_BODY_BYTES)
        except (ValueError, plans.PlanError):
            # No managed recommendation can depend on a decision the server cannot store.
            # Existing managed positions and the manual Paper path are separate.
            refused = dict(result["selection"], action="WAIT", chosen=None, n_eligible=0)
            refused["binding_refusal_counts"] = dict(refused["binding_refusal_counts"],
                                                      DECISION_COMPACT_OUTBOX_OVERSIZE=1)
            decision = plans.build_decision(refused, cutoff_ms=now_ms, session_date=session_date)
    card = dict(decision["trade_card"], as_of_ms=now_ms, as_of_ist=market.ms_to_ist(now_ms).isoformat(),
                authority=decision["authority"], activation=decision["activation"],
                decision_hash=decision["decision_hash"], missing_inputs=missing,
                forecast_clock_authorization=(decision["entry_provenance"].get("model_notes") or {})
                .get("forecast_clock_authorization"),
                horizon_refusals=decision["review"]["horizon_refusals"],
                binding_refusal_counts=decision["review"]["binding_refusal_counts"])
    if experimental_mode:
        card["recommendation_policy"] = experimental.provenance()
        if result.get("selection", {}).get("policy_review") and result["selection"].get("experimental_review"):
            try:
                comparison = experimental.comparison_evidence(result["selection"], states, now_ms)
            except (ValueError, TypeError, KeyError, ArithmeticError) as error:
                comparison = {"status": "EVIDENCE_UNAVAILABLE_" + type(error).__name__,
                              "version": experimental.VERSION, "cutoff_ms": now_ms}
        else:
            comparison = {"status": "NOT_EVALUATED", "version": experimental.VERSION, "cutoff_ms": now_ms}
        comparison["committed_recommendation"] = {"action": decision["action"],
            "decision_id": decision["decision_id"], "decision_hash": decision["decision_hash"]}
        counts["experimental_paper_comparison"] = comparison
    if candidate_mode:
        card['forecast_candidate'] = {
            'version':'BNF_EXPIRY_MEMORY_RANGE_V1',
            'scope':'ISOLATED_REVIEW',
            'memory_by_expiry':memory or {},
            'chosen_forecast':decision['entry_provenance'].get('candidate_forecast')}
    card["exclusive_refusal_counts"] = (result.get("selection") or {}).get("exclusive_refusal_counts", {})
    card["candidates_evaluated"] = int(decision["review"].get("n_candidates") or 0)
    # A candidate, card or contract state is not a premium forecast. Count
    # actual numerical projection rows emitted by pricing, before selection.
    projections = result.get("premium_projections", [])
    projected = len(projections)
    from bnf_forecast_coverage_v1 import summarize as summarize_coverage
    counts["forecast_coverage"] = summarize_coverage(projections, result.get("selection", {}), counts["expiry_state_coverage"])
    if result.get("selection", {}).get("policy_review"):
        counts["selection_policy_review"] = result["selection"]["policy_review"]
    counts["premium_projections"] = projected
    card["evaluation"] = ({"status": "SKIPPED_PENDING_RESTORE", "reason": restore_held["reason"], "candidates_evaluated": 0,
                           "contract_states_built": len(states),
                           "note": "Candidates were not evaluated; the inputs below are the real ones read this poll."}
                          if restore_held is not None else
                          {"status": "EVALUATED" if projected else ("NO_FORECAST_GENERATED" if states else "NOTHING_PRICEABLE"),
                           "candidates_evaluated": card["candidates_evaluated"], "contract_states_built": len(states)})
    card["evaluation"]["premium_projections"] = projected
    if "late_session_research" in counts:
        from bnf_late_slot_review_v1 import summary as late_summary
        card["late_session_research"]=late_summary(counts["late_session_research"])
    if restore_held is not None:
        card["restore"] = {"gating": True, "state": restore_held["state"], "cause": restore_held["cause"], "attempts": restore_held["attempts"],
                           "next_attempt_ms": restore_held["next_attempt_ms"], "message": restore_held["message"]}
    if card["action"] == "WAIT":
        card["why"] = _wait_reasons(card, missing)
        card["binding_reason"] = _binding_reason(card["why"], card)
    else:
        _enrich_enter_card(card, decision, result.get("premium_projections", []))
    sel_cands = (result.get("selection") or {}).get("candidates", [])
    targets = _margin_target_rows(sel_cands)
    ext_ok = _finite(external) and external >= 0
    card["disclosures"] = _session_disclosures(now_ms, calendar)
    card["capital_basis"] = {k: settings[k] for k in ("paper_account", "funds") if k in settings}      # lets a later state change refresh the capital line
    card["inputs"] = {
        "broker_captures": {"status": "OK" if states else ("NOT_EVALUATED" if forced_missing is not None and captures else "UNUSABLE" if captures else "MISSING"),
                            "captures": len(captures),
                            "contract_states": len(states), "quoted_contracts": counts["quoted_contracts"],
                            "states_refused": counts["states_refused"],
                            "source": "ON_DEVICE_BNF_RAW_CAPTURE_V3_QUOTES_CHAIN_CONTRACT_MASTER"},
        "forecast_artifacts": {"status": "MISSING" if why else "OK", "reason": why,
                               "session": session_date, "source": "bnf_artifacts_v1/<session>.json",
                               "own": art_meta["own"], "reused": art_meta["reused"], "bundles": art_meta["bundles"],
                               "not_yet_installed": art_meta["not_yet_installed"],
                               "mixed_vintage": bool(art_meta["own"] and art_meta["reused"]),
                               "reuse_policy": "DATED_PREFERRED_ELIGIBLE_OLDER_GAPS_WITH_ORIGINAL_IDENTITY",
                               "refused": dict(list(art_meta["refused"].items())[:8]),
                               "research_projection": art_meta.get("research_projection", {"status": "MISSING"})},
        "discount_rate": {"status": "OK" if (settings.get("rate") is not None and settings.get("rate_provenance")) else "MISSING",
                          "provenance": settings.get("rate_provenance")},
        "loss_limits": {"status": "MISSING" if any(v is None for k, v in budgets.items() if k != "settings_source") else "OK",
                        "source": budgets.get("settings_source")},
        "available_funds": dict(funds_info, status=cap_state["status"]),
        "existing_paper_exposure": {"status": "OK" if ext_ok else "MISSING",
                                    "worst_case_rupees": external if ext_ok else None,
                                    "source": settings.get("external_open_risk_source")},
        # When the restore gate skipped candidate evaluation there are no candidates to quote: "OK" would be a green claim about nothing.
        "hedged_margin": {"status": ("NOT_EVALUATED" if restore_held is not None or forced_missing is not None else "OK" if not targets else "NEEDS_BROKER_QUOTE"),
                          "pending_candidates": len(targets),
                          "source": "UPSTOX_POST_/v2/charges/margin_MULTI_LEG"}}
    short_selected = any(l.get("side") == "SHORT" for l in (decision.get("exit_contract") or {}).get("legs", []))
    not_evaluated = restore_held is not None or forced_missing is not None
    fresh_margin = margin_evidence_for(files_dir, settings, now_ms)
    fresh_rows = [r for r in fresh_margin.values() if isinstance(r, dict) and
                  isinstance(r.get("as_of_ms"), int) and 0 <= now_ms - r["as_of_ms"] <= MARGIN_MAX_AGE_MS]
    card["inputs"]["selected_trade_margin"] = {"status": "NOT_EVALUATED" if not_evaluated else
        "NO_TRADE_SELECTED" if decision.get("action") != "ENTER" else
        "OK" if short_selected else "NOT_REQUIRED_LONG_OPTION", "source": "SELECTED_BNF_DECISION"}
    spread_evaluated_count = sum(
        1 for r in sel_cands
        if isinstance(r, dict) and any(
            isinstance(lg, dict) and lg.get("side") == "SHORT"
            for lg in (r.get("candidate_legs") or [])
        )
    )
    margin_cov_status = _spread_margin_coverage_status(
        not_evaluated, len(fresh_rows), len(targets), spread_evaluated_count
    )
    card["inputs"]["spread_margin_coverage"] = {"status": margin_cov_status,
        "fresh_count": len(fresh_rows), "pending_candidates": len(targets),
        "spread_evaluated_count": spread_evaluated_count,
        "oldest_age_s": max([int((now_ms - r["as_of_ms"]) / 1000) for r in fresh_rows], default=None),
        "source": "UPSTOX_POST_/v2/charges/margin_MULTI_LEG"}
    candidates = [{"candidate_id": r["candidate_id"], "kind": r["kind"], "horizon": r.get("horizon"),
                   "eligible": r["eligible"], "refusals": r["refusals"]}
                  for r in (result.get("selection") or {}).get("candidates", [])]
    counts["candidates"] = len(candidates)
    # Always retain a complete-menu attribution. Review-only sidecars and the
    # three replay alternatives cannot explain why every ordinary poll waited.
    try:
        from bnf_wait_diagnostics_v1 import summarize as summarize_wait
        counts["wait_diagnostics"] = summarize_wait(result.get("selection") or {})
    except (ValueError, TypeError, KeyError, ArithmeticError) as error:
        counts["wait_diagnostics"] = {"status": "UNAVAILABLE_" + type(error).__name__}
    try:
        alternatives = poll_evidence.alternatives(sel_cands, states)
    except (ValueError, TypeError, KeyError, ArithmeticError) as error:
        alternatives = {"status": "UNAVAILABLE_" + type(error).__name__}
    audit_doc = None
    if audit_enabled:
        try:
            from bnf_candidate_audit_v2 import build as build_audit
            if audit.get("status"):
                counts["candidate_audit_review"] = audit["status"]
            elif forced_missing is not None:
                counts["candidate_audit_review"] = "SCAN_NOT_EVALUATED"
            else:
                audit_doc = build_audit(decision=decision,
                    selection=result.get("selection") or {"candidates": [], "n_candidates": 0},
                    states=states, pre_states=list(audit.get("states", {}).values()), cutoff_ms=now_ms)
                counts["candidate_audit_review"] = "PREPARED_NOT_PERSISTED"
        except Exception as exc:
            counts["candidate_audit_review"] = "FAILED_" + type(exc).__name__
    counts["elapsed_ms"] = int((time.monotonic() - started) * 1000)          # real phone cost shows up in the logs
    output = {"version": VERSION, "decision": decision, "card": card, "missing_inputs": missing, "counts": counts,
            "premium_projections": result.get("premium_projections", []), "candidates": candidates,
            "margin_targets": targets, "alternatives": alternatives}
    if audit_doc is not None:
        output["_candidate_audit_review"] = audit_doc
    return output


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
MANAGED_TRIGGERS = ("EXIT_STOP", "EXIT_TARGET", "EXIT_THESIS_INVALIDATED", "EXIT_DEADLINE", "EXIT_MANUAL")


def store_dir(files_dir):
    return os.path.join(files_dir, plans.STATE_DIR_NAME)


def _continuation_artifact_choice(artifacts, plan, now_ms, calendar, allow_research_clock=True, *, match_outlook_ms=None, shortest=False):
    """Metadata-only choice shared by full continuation and hard-protection diagnostics."""
    horizons = forecast.projection_horizons(now_ms, plan["expiry"], calendar)
    best = None
    for name, h in horizons.items():
        if h.get("status") != "OK" or h["t1_ms"] > plan["deadline_ms"]:
            continue
        if match_outlook_ms is not None:
            end = h["t1_ms"]
            if not 0 <= match_outlook_ms - end <= 60_000:
                continue
            if market.ms_to_ist(end).date() != market.ms_to_ist(match_outlook_ms).date():
                continue
        art = (artifacts.get(plan["expiry"]) or {}).get(name)
        if isinstance(art, dict) and art.get("status") == "OK" and (best is None or (h["t1_ms"] < best[1]["t1_ms"] if shortest else h["t1_ms"] > best[1]["t1_ms"])):
            if projection.is_research_clock(art) and not allow_research_clock:
                blocked = "FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED"       # continuation only; exits keep working
                continue
            best = (name, h, art)
    if best is None:
        return None, locals().get("blocked") or ("NO_SUPPORTED_CONTINUATION_HORIZON" if match_outlook_ms is None
                                               else "NO_SUPPORTED_MATCHING_OUTLOOK")
    return best, None


def _continuation_scenario(artifacts, plan, now_ms, calendar, allow_research_clock=True, *, match_outlook_ms=None, shortest=False):
    """Select a supported horizon and price scenarios only when continuation is actually required."""
    best, reason = _continuation_artifact_choice(artifacts, plan, now_ms, calendar, allow_research_clock,
                                                match_outlook_ms=match_outlook_ms, shortest=shortest)
    if best is None:
        return None, reason
    name, h, art = best
    try:
        return scenarios.scenario_set(art, cutoff_ms=now_ms, horizon=dict(h, name=name), calendar=calendar), None
    except forecast.EvidenceError as error:
        return None, str(error)


def _settlement_costs(ec, iv, rules=None):
    return expiry.settlement_costs(ec, iv, rules or expiry.PRODUCTION_RULES)


def _reconcile_settlement(files_dir, plan, now_ms, events):
    """A position awaiting the exchange's official value: book it exactly once when the value is known, otherwise keep
    waiting (delayed publication, restart and replay are all safe: the plan store and the value file are durable)."""
    store = store_dir(files_dir)
    row = {"plan_id": plan["plan_id"], "structure": plan["structure"], "plan_status": "SETTLEMENT_PENDING"}
    since = (plan.get("settlement") or {}).get("entered_ms")
    value = expiry.read_values(files_dir).get(plan["expiry"])
    if value is None:
        return dict(row, action="SETTLEMENT_PENDING", reason="AWAITING_OFFICIAL_SETTLEMENT_VALUE", since_ms=since,
                    mode=(plan.get("settlement") or {}).get("mode"),
                    needs="official final settlement value for %s (enter it from NSE's publication)" % plan["expiry"])
    try:
        decided_under = ((plan.get("settlement") or {}).get("decision") or {}).get("rules")
        rules = expiry.rules_for_label(decided_under)
        res = plans.settle(store, plan["plan_id"], official=value, now_ms=now_ms, cost_fn=lambda ec, iv: _settlement_costs(ec, iv, rules),
                           expiry_close_ms=expiry.expiry_close_ms(plan["expiry"]))
    except plans.PlanError as error:
        return dict(row, action="SETTLEMENT_ERROR", error=str(error))
    c = res["close"]
    _enqueue_close(files_dir, plan["plan_id"], c, now_ms)
    if res["status"] == "CLOSED":
        events.append("close:" + plan["plan_id"])
    return dict(row, action="SETTLED", plan_status="CLOSED", close={"status": "CLOSED", "net_rupees": c["net_rupees"],
                "trigger": "SETTLEMENT", "closed_ms": c["closed_ms"], "costs_basis": c["costs_basis"],
                "settlement_value": c["settlement_value"]})


def _test_overrides_enabled(settings):
    """Labelled TEST inputs/rules are honoured only when the PROCESS opted in (BNF_ALLOW_TEST_RULES=1, set by the test harness only)
    AND the settings carry the flag; a settings file alone can never switch them on."""
    return os.environ.get("BNF_ALLOW_TEST_RULES") == "1" and isinstance(settings, dict) and settings.get("test_rules_all_verified") is True


def _joint_review_mode(settings):
    """Only an isolated research process can route Paper evaluation to joint paths."""
    return (os.environ.get("BNF_ALLOW_JOINT_RESEARCH") == "1"
            and isinstance(settings, dict) and settings.get("joint_path_candidate") is True)


def _candidate_mode(settings):
    """A review harness must opt in at both process and request boundaries."""
    return (os.environ.get("BNF_ALLOW_REVIEW_CANDIDATE") == "1"
            and isinstance(settings,dict) and settings.get("forecast_candidate_review") is True
            and settings.get("forecast_candidate_version") == "BNF_EXPIRY_MEMORY_RANGE_V1")


def _candidate_context(files_dir, settings, captures, now, states):
    import bnf_memory_candidate_v1 as candidate
    return candidate.prepare(files_dir,captures,now,states,settings.get('memory_archive_sha256'))


def _settlement_context(files_dir, expiry_date, artifacts, settings, now_ms, calendar):
    """(settlement distribution, None) or (None, named reason): the decision-time inputs for HOLD_TO_SETTLEMENT, traced through the
    same caller the lifecycle uses.
      1. a fitted forecast artifact whose duration reaches the end of the settlement window from NOW (alignment within
         ALIGNMENT_TOL_MS; the shortfall/overshoot is recorded) -- the horizon list used for entries never covers 15:30;
      2. a fresh causal BNF spot; 3. the observed constituent window information; 4. provenance for each.
    Anything absent -> a named reason and the lifecycle market-exits / keeps the pending reconciliation."""
    close_ms = expiry.expiry_close_ms(expiry_date)
    if now_ms >= close_ms:
        return None, "SETTLEMENT_WINDOW_ALREADY_ENDED"
    rem = close_ms - now_ms
    mins = int(round(rem / 60000.0))
    if not 1 <= mins <= settle_in.WINDOW_MINUTES or abs(rem - mins * 60000) > settle_in.ALIGNMENT_TOL_MS:
        return None, "NO_SETTLEMENT_WINDOW_HORIZON:REMAINING_%ds_NOT_ALIGNED_TO_A_WHOLE_MINUTE_DURATION" % (rem // 1000)
    name = "settlement_%dm" % mins
    art = (artifacts.get(expiry_date) or {}).get(name)
    if not (isinstance(art, dict) and art.get("status") == "OK"):
        return None, "NO_FORECAST_HORIZON_COVERS_SETTLEMENT_WINDOW:ARTIFACT_%s_UNAVAILABLE" % name
    if projection.is_research_clock(art) and not bool(settings.get("allow_research_clock_forecast_artifacts", True)):
        return None, "FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED"
    t1 = now_ms + mins * 60000
    horizon = {"status": "OK", "name": name, "t1_ms": t1, "t1_ist": market.ms_to_ist(t1).isoformat(),
               "trading_minutes": float(mins), "crosses_close": False}
    try:
        sset = scenarios.scenario_set(art, cutoff_ms=now_ms, horizon=horizon, calendar=calendar)
    except forecast.EvidenceError as error:
        return None, "SETTLEMENT_SCENARIO_SET_REFUSED:" + str(error)
    override = settings.get("settlement_window_inputs_test") if _test_overrides_enabled(settings) else None
    # The ordinary poll view keeps only the last few minutes of quotes; the observed window starts 15+ minutes back, so this (rare:
    # expiry hour only) read widens the lookback to cover the whole window.
    captures = _quotes_source(device.read_records(files_dir, now_ms, quote_window_ms=settle_in.CAPTURE_LOOKBACK_MS))
    out, why = settle_in.build(files_dir, captures, expiry_date, now_ms, sset, window_override=override)
    if out is None:
        return None, why
    out["provenance"]["alignment_error_ms"] = t1 - close_ms
    out["provenance"]["horizon"] = name
    return out, None


def _manage_plan(files_dir, plan, settings, records, quotes_source, artifacts, now_ms, calendar, events, *, protection_only=False, yield_forecast_lock=False, execution_clock=None):
    store = store_dir(files_dir)
    close_ms = expiry.expiry_close_ms(plan["expiry"])
    if plan["status"] in plans.OPEN_STATES and now_ms >= close_ms:
        # Expiring index contracts ceased trading at 15:30 and this position was never exited: the exchange settles it.
        plans.to_settlement(store, plan["plan_id"], now_ms=now_ms, voluntary=False, expiry_close_ms=close_ms)
        events.append("settlement_pending:" + plan["plan_id"])
        plan = dict(plan, status="SETTLEMENT_PENDING", settlement={"mode": "EXPIRED_WITHOUT_EXIT", "entered_ms": now_ms})
    if plan["status"] == "SETTLEMENT_PENDING":
        close_req.mark(files_dir, plan["plan_id"], "REJECTED_NOT_CLOSABLE", now_ms, reason="SETTLEMENT_PENDING") \
            if (close_req.get(files_dir, plan["plan_id"]) or {}).get("status") in close_req.ACTIVE else None
        return _reconcile_settlement(files_dir, plan, now_ms, events)
    manual = _process_manual_close(files_dir, plan, quotes_source, now_ms, calendar, events)
    if manual is not None:                      # handled BEFORE the monitor, so a HOLD verdict can never swallow a close request
        return manual
    # Candidate positions carry their own original horizon and model in the sealed decision.
    # Control positions keep the installed monitor behavior.
    pdoc = plans.get_plan(store,plan['plan_id'])
    candidate_entry = pdoc["decision"]["entry_provenance"].get("candidate_forecast")
    original = pdoc['admission']['exit_contract'].get('initial_outlook_ms')
    active_outlook = plans.candidate_outlook_end(pdoc) if candidate_entry else original
    def prepare():
        if candidate_entry and not _candidate_mode(settings):
            scenario,scenario_why=None,'CANDIDATE_ROLLED_BACK_HARD_EXITS_ACTIVE'
        elif protection_only:
            scenario, scenario_why = None, "TARGETED_PROTECTION_ONLY"
            # A full scan's hard-exit pass can report explicit withdrawal of
            # research-clock authorization from already available metadata,
            # without constructing scenarios or delaying protection. A targeted
            # quote-only tick with no artifacts still reports protection-only.
            if artifacts and not bool(settings.get("allow_research_clock_forecast_artifacts", True)):
                try:
                    _, why = _continuation_artifact_choice(
                        artifacts, plan, now_ms, calendar, False,
                        match_outlook_ms=active_outlook if candidate_entry and now_ms<active_outlook else None,
                        shortest=bool(candidate_entry and now_ms>=active_outlook))
                    if why == "FORECAST_ARTIFACT_RESEARCH_CLOCK_NOT_AUTHORIZED":
                        scenario_why = why
                except Exception:  # optional diagnostic must never block hard protection
                    scenario_why = "PROTECTION_DIAGNOSTIC_UNAVAILABLE"
        elif _joint_review_mode(settings) and pdoc["decision"]["entry_provenance"].get("model_id") == "bnf_joint_path_v1_unqualified":
            from bnf_joint_cache_v1 import continuation as joint_continuation
            scenario, scenario_why = joint_continuation(files_dir, pdoc, market.ms_to_ist(now_ms).date().isoformat(), now_ms)
        else:
            scenario, scenario_why = _continuation_scenario(
                artifacts,plan,now_ms,calendar,
                allow_research_clock=bool(settings.get("allow_research_clock_forecast_artifacts", True)),
                match_outlook_ms=active_outlook if candidate_entry and now_ms<active_outlook else None,
                shortest=bool(candidate_entry and now_ms>=active_outlook))
            if candidate_entry and scenario is not None:
                from bnf_memory_candidate_v1 import condition, exact_clocks
                states={}
                for key in plan['instrument_keys']:
                    st=market.build_state(quotes_source,instrument_key=key,cutoff_ms=now_ms,
                        rate=settings.get('rate'),rate_provenance=settings.get('rate_provenance'),calendar=calendar)
                    if st['status']=='OK' and exact_clocks(st,now_ms):
                        ident=st['identity']
                        states[(ident['expiry'],ident['strike'],ident['option_type'])]=st
                # Use the same nearest eligible paired strike basis as entry, from the current quote state menu.
                if len(states)!=len(plan['instrument_keys']):
                    scenario,scenario_why=None,'CANDIDATE_CONTINUATION_STATE_UNAVAILABLE'
                else:
                    keys,_,_= _state_keys(quotes_source,now_ms)
                    for key in keys:
                        st=market.build_state(quotes_source,instrument_key=key,cutoff_ms=now_ms,
                            rate=settings.get('rate'),rate_provenance=settings.get('rate_provenance'),calendar=calendar)
                        if st['status']=='OK' and exact_clocks(st,now_ms) and st['identity']['expiry']==plan['expiry']:
                            ident=st['identity']
                            states[(ident['expiry'],ident['strike'],ident['option_type'])]=st
                    memory,_=_candidate_context(files_dir,settings,quotes_source,now_ms,states)
                    scenario=condition(scenario,memory.get(plan['expiry']))

        request = {"plan_id": plan["plan_id"], "captures": records}
        if scenario_why:
            request['continuation_refusal']=scenario_why
        if settings.get("rate") is not None and settings.get("rate_provenance"):
            request["rate"], request["rate_provenance"] = settings["rate"], settings["rate_provenance"]
        if scenario is not None:
            request["scenario_set"] = scenario
        row = {"plan_id": plan["plan_id"], "structure": plan["structure"], "continuation_unavailable": scenario_why}
        if not protection_only and plan["expiry"] == market.ms_to_ist(now_ms).date().isoformat() and close_ms - now_ms <= 3600_000:
            # Final hour of an EXPIRING contract: show both endpoints on every poll, each with its named reason when unsupported.
            # Read-only; the decision itself is still taken once, at the deadline, before any exit is committed.
            try:
                expiry_doc = plans.get_plan(store, plan["plan_id"])
                q_e = plans._exec_quotes_from_captures(quotes_source, plan["instrument_keys"], now_ms, calendar)
                sc_e, why_e = _settlement_context(files_dir, plan["expiry"], artifacts, settings, now_ms, calendar)
                row["expiry_evaluation"] = {
                    "market_exit": expiry.evaluate_market_exit(expiry_doc, q_e, now_ms, fee_fn=ev_v12_fees.one_side_fee),
                    "settlement": expiry.evaluate_settlement(expiry_doc, q_e, now_ms, fee_fn=ev_v12_fees.one_side_fee, rules=expiry.active_rules(settings),
                                                             settlement=sc_e, settlement_reason=why_e)}
            except Exception as error:                                # evidence only: never blocks stop/target/manual exits
                row["expiry_evaluation"] = {"error": type(error).__name__}
        prepared, refusals = (None, None) if protection_only else plans.prepare_monitor_captures(
            store, scenarios.strict_dumps(request), now_ms)
        return row, scenario, scenario_why, prepared, refusals

    try:
        if yield_forecast_lock and not protection_only:
            import bnf_owner_scope_v1 as scope
            # Execute hard exits NOW; only a still-open position needs repricing.
            hard = _manage_plan(files_dir, plan, settings, records, quotes_source, artifacts,
                                now_ms, calendar, events, protection_only=True, execution_clock=execution_clock)
            if hard.get("action") != "HOLD" or hard.get("plan_status") != "OPEN":
                return hard
            before_owner = scope._read(files_dir)
            before = plans.get_plan(store, plan["plan_id"])
            preparation_error = None
            _lifecycle_cycle_lock.release()
            try:
                row, scenario, scenario_why, prepared, refusals = prepare()
            except (plans.PlanError, forecast.EvidenceError) as error:
                preparation_error = error
            finally:
                _lifecycle_cycle_lock.acquire()
            if scope._read(files_dir) != before_owner:
                return {"plan_id":plan["plan_id"], "action":"SUPERSEDED", "reason":"OWNER_CHANGED_DURING_CONTINUATION"}
            after = plans.get_plan(store, plan["plan_id"])
            if after != before:
                return {"plan_id":plan["plan_id"], "action":"SUPERSEDED", "plan_status":after["status"],
                        "reason":"POSITION_CHANGED_DURING_CONTINUATION"}
            if preparation_error is not None:
                raise preparation_error
            # Even when no other protection tick arrived, an aged book cannot
            # execute a thesis-triggered exit. Revalidate at actual commit time.
            commit_ms = max(now_ms, int(execution_clock())) if execution_clock else now_ms
            _, why = plans._fills(plans._ec(after), prepared["leg_quotes"], commit_ms, plans.EXIT_ORDER_SIDE)
            if why or commit_ms >= plan["deadline_ms"]:
                return {"plan_id":plan["plan_id"], "action":"SUPERSEDED", "plan_status":after["status"],
                        "reason":"CONTINUATION_EXPIRED_BEFORE_COMMIT", "quote_issue":why}
        else:
            row, scenario, scenario_why, prepared, refusals = prepare()
    except (plans.PlanError, forecast.EvidenceError) as error:
        return {"plan_id":plan["plan_id"], "action":"MONITOR_ERROR", "error":str(error)}
    try:
        if protection_only:
            mon = plans.monitor(store, plan["plan_id"], now_ms=now_ms,
                                leg_quotes=plans._exec_quotes_from_captures(quotes_source, plan["instrument_keys"], now_ms, calendar),
                                fee_fn=ev_v12_fees.one_side_fee, continuation_refusal=scenario_why, protection_only=True)
        else:
            mon = plans.commit_continuation(store, plan["plan_id"], now_ms=now_ms,
                                            fee_fn=ev_v12_fees.one_side_fee, prepared=prepared)
            mon["state_refusals"] = refusals
    except (plans.PlanError, forecast.EvidenceError) as error:
        row.update(action="MONITOR_ERROR", error=str(error))
        return row
    row.update(action=mon.get("action"), trigger=mon.get("trigger"), plan_status=mon.get("plan_status"),
               close_now_net_rupees=(mon.get("close_now") or {}).get("net_rupees"),
               quote_issue=mon.get("reason"),
               continuation_refusal=(scenario_why if scenario is None else mon.get("continuation_refusal")),
               state_refusals=mon.get("state_refusals"))
    continuation = mon.get("continuation") or {}
    row["outlook_evidence"] = {
        "initial_outlook_ms": original,
        **{k: continuation.get(k) for k in ("as_of_ms", "horizon_end_ms", "scenario_set_id", "artifact_id",
                                            "mean", "lcb_rupees", "var10_rupees", "exit_fills_hash")}}
    if candidate_entry:
        row["outlook_evidence"].update(model_version=candidate_entry["model_version"],
            memory_candidate=(scenario or {}).get("memory_candidate"),
            extension_policy=mon.get("extension_policy"), active_outlook_ms=mon.get("active_outlook_ms"))
    trigger = mon.get("trigger")
    if mon.get("action") not in ("EXIT", "EXIT_PENDING") or (trigger not in MANAGED_TRIGGERS
            and not (candidate_entry and trigger == "EXIT_FORECAST_DECAY")):
        return row
    quotes = plans._exec_quotes_from_captures(quotes_source, plan["instrument_keys"], now_ms, calendar)
    unattended = settings.get("unattended_exits_enabled", True) is True
    confirmed = settings.get("confirm_close_plan_id") == plan["plan_id"]
    ed = None
    if trigger == "EXIT_DEADLINE":
        # The one place the blueprint's choice is made: close at an executable price, or hold to official settlement when
        # verified AND better after costs. It is decided BEFORE any exit intent or notification is committed, so a hold never
        # emits an "exit triggered" notice and a market exit is committed with the decision that justified it.
        # The settlement distribution needs a forecast horizon that covers the 15:00-15:30 window plus constituent-VWAP window
        # inputs; neither exists in production today, so the builder names what is missing and the decision is a market exit.
        settle_sc, settle_why = _settlement_context(files_dir, plan["expiry"], artifacts, settings, now_ms, calendar)
        ed = expiry.decide(plans.get_plan(store, plan["plan_id"]), quotes, now_ms, fee_fn=ev_v12_fees.one_side_fee,
                           rules=expiry.active_rules(settings), settlement=settle_sc, settlement_reason=settle_why)
        row["expiry_decision"] = {k: ed.get(k) for k in (
            "action", "reasons", "close_now_net_rupees", "hold_gross_estimate_rupees", "hold_net_rupees",
            "advantage_rupees", "unverified_items", "hold_value_basis", "hold_value_method", "settlement_scenarios",
            "hold_advantage_lcb_rupees", "hold_p10_rupees", "rules", "settlement_method_grade", "settlement_provenance",
            "settlement_costs")}
        if ed["action"] == "HOLD_TO_SETTLEMENT" and (unattended or confirmed):
            plans.to_settlement(store, plan["plan_id"], now_ms=now_ms, voluntary=True, expiry_close_ms=close_ms,
                                decision_record=row["expiry_decision"])
            outbox.enqueue_once(files_dir, "exit_intent", plan["plan_id"],
                           {"plan_id": plan["plan_id"], "trigger": "EXIT_DEADLINE", "resolution": "HOLD_TO_SETTLEMENT",
                            "as_of_ms": now_ms, "expiry_decision": row["expiry_decision"]}, now_ms)
            events.append("settlement_hold:" + plan["plan_id"])
            return dict(row, action="SETTLEMENT_PENDING", plan_status="SETTLEMENT_PENDING", reason="HOLD_TO_OFFICIAL_SETTLEMENT")
    # The server's events are IMMUTABLE and the first exit intent is the durable one (the plan keeps its first trigger/time): re-sending a
    # fresh as_of_ms / close-now value on every tick would be refused as a payload conflict once the first copy was delivered.
    outbox.enqueue_once(files_dir, "exit_intent", plan["plan_id"],
                   {"plan_id": plan["plan_id"], "trigger": trigger, "as_of_ms": now_ms,
                    "close_now_net_rupees": row["close_now_net_rupees"],
                    **({"expiry_decision": row["expiry_decision"]} if ed else {})}, now_ms)
    events.append("exit_intent:" + plan["plan_id"])
    if not (unattended or confirmed or trigger == "EXIT_MANUAL"):
        row["exit_awaiting"] = "UNATTENDED_EXITS_DISABLED_OWNER_CONFIRMATION_REQUIRED"
        return row
    close_ms_actual = max(now_ms, int(execution_clock())) if execution_clock else now_ms
    closed = plans.close(store, plan["plan_id"], close_id="auto_" + plan["plan_id"], now_ms=close_ms_actual, leg_quotes=quotes,
                         fee_fn=ev_v12_fees.one_side_fee, trigger=trigger)
    row["close"] = {"status": closed["status"], "reason": closed.get("reason")}
    if closed["status"] == "CLOSED":
        c = closed["close"]
        row["close"].update(net_rupees=c["net_rupees"], trigger=c["trigger"], closed_ms=c["closed_ms"])
        _enqueue_close(files_dir, plan["plan_id"], c, close_ms_actual)
        events.append("close:" + plan["plan_id"])
    return row



def _enqueue_close(files_dir, plan_id, close, now_ms):
    """The remote close event is the SEALED close: identity (plan, decision, admission hashes) + the close record + a hash over both."""
    adm = plans.get_plan(store_dir(files_dir), plan_id)["admission"]
    outbox.enqueue(files_dir, "close", plan_id, restore.seal_close(plan_id, adm, close), now_ms)


def sync_lifecycle_events(files_dir, now_ms):
    """Every SETTLEMENT_PENDING transition reaches the owner's remote record exactly once, whichever path produced it (the cessation
    branch of a manual close, the expiry branch of the monitor, a hold decision, a late poll after a restart): derived from the durable
    plan state, so it cannot be missed by a code path that forgot to enqueue it. enqueue_once makes retries and re-polls no-ops."""
    store = store_dir(files_dir)
    if not os.path.isdir(store):
        return 0
    n = 0
    for plan in plans.plan_overview(store):
        st = plan.get("settlement")
        if isinstance(st, dict) and st.get("entered_ms") is not None:
            body = restore.seal_settlement(plan["plan_id"], plan["admission"], st)
            if outbox.enqueue_once(files_dir, "settlement", plan["plan_id"], body, now_ms):
                n += 1
    return n


def _process_manual_close(files_dir, plan, quotes_source, now_ms, calendar, events):
    """Act on a durable 'Close now' request for an OPEN / EXIT_PENDING plan. Idempotent: the plan store closes at most once
    (deterministic close_id), the ledger records PENDING -> CONSUMED (exit intent durable) -> CLOSED. A spread whose leg has no
    executable quote stays EXIT_PENDING and is retried every tick; it is never closed one leg at a time."""
    req = close_req.get(files_dir, plan["plan_id"])
    if not req or req["status"] not in close_req.ACTIVE:
        return None
    store = store_dir(files_dir)
    quotes = plans._exec_quotes_from_captures(quotes_source, plan["instrument_keys"], now_ms, calendar)
    res = plans.close(store, plan["plan_id"], close_id="auto_" + plan["plan_id"], now_ms=now_ms, leg_quotes=quotes,
                      fee_fn=ev_v12_fees.one_side_fee, trigger="EXIT_MANUAL")
    row = {"plan_id": plan["plan_id"], "structure": plan["structure"], "trigger": "EXIT_MANUAL"}
    if res["status"] == "SETTLEMENT_PENDING":
        # The contract ceased trading before this request could be filled (decided inside plans.close under the store lock).
        # No fill, no P&L: the request is closed out as not closable and the position waits for the official settlement.
        close_req.mark(files_dir, plan["plan_id"], "REJECTED_NOT_CLOSABLE", now_ms, reason=res.get("reason") or "SETTLEMENT_PENDING")
        if res.get("reason") == "CONTRACT_CEASED_TRADING":
            events.append("settlement_pending:" + plan["plan_id"])
        return dict(row, action="SETTLEMENT_PENDING", plan_status="SETTLEMENT_PENDING", reason=res.get("reason"),
                    close={"status": "SETTLEMENT_PENDING", "reason": res.get("reason")})
    if res["status"] in ("CLOSED", "ALREADY_CLOSED"):
        c = res["close"]
        close_req.mark(files_dir, plan["plan_id"], "CLOSED", now_ms, close_id=c.get("close_id"))
        if res["status"] == "CLOSED":
            _enqueue_close(files_dir, plan["plan_id"], c, now_ms)
            events.append("close:" + plan["plan_id"])
        return dict(row, action="EXIT", plan_status="CLOSED", close={"status": "CLOSED", "net_rupees": c["net_rupees"],
                    "trigger": c["trigger"], "closed_ms": c["closed_ms"]})
    if req["status"] == "PENDING":              # first durable consumption: record the intent once, notify once
        close_req.mark(files_dir, plan["plan_id"], "CONSUMED", now_ms)
        outbox.enqueue_once(files_dir, "exit_intent", plan["plan_id"],
                       {"plan_id": plan["plan_id"], "trigger": "EXIT_MANUAL", "as_of_ms": now_ms}, now_ms)
        events.append("exit_intent:" + plan["plan_id"])
    return dict(row, action="EXIT_PENDING", plan_status="EXIT_PENDING", reason=res.get("reason"), close={"status": "EXIT_PENDING",
                "reason": res.get("reason")})


REVIEW_POLICY_ID = "bnf_paper_entry_v1"
REVIEW_NET_BASIS = "NET_RUPEES_AFTER_ENTRY_AND_EXIT_COSTS_ACTUAL_PAPER_FILLS"


def _ist_day_end_ms(session_date):
    d = datetime.strptime(str(session_date)[:10], "%Y-%m-%d")
    return market.ist_to_ms(datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=ev_v12_calendar.IST))


def review_outcomes(files_dir, session_date):
    """The evening review's view of the BNF Paper plan store: ({rows}, status), one row per ADMITTED plan, as of the END of
    `session_date`. The plan store is the only source (a recommendation that was not admitted is not a position and never a row; an
    unchosen candidate carries no realized P&L).

    * closed ON session_date  -> a resolved row: net P&L and costs exactly as the close recorded them. A market close nets entry and
      exit fees; an OFFICIAL_SETTLEMENT close whose settlement costs are not fully verified keeps its net but reports fees as unknown,
      so the review's total becomes UNKNOWN instead of an invented figure (daily_review_v1._summ).
    * admitted on/before session_date and not closed by its end -> an UNRESOLVED row (OPEN, EXIT_PENDING or SETTLEMENT_PENDING as it
      stood then), carrying `review_session = session_date`. It is a resolved row of the LATER session in which it closes, so a
      multi-day position counts once, in its exit session, and is visible-but-unresolved in every session before.
    * closed on an earlier session, or admitted after session_date -> no row (it belongs to another session's review).
    Deterministic in the store; rerunning, duplicate close events, an interrupted upload or a restart cannot change it, because
    nothing here reads the sync outbox or any event."""
    store = store_dir(files_dir)
    if not os.path.isdir(store):
        return [], "NO_STORE"
    try:
        overview = plans.plan_overview(store)
    except Exception as error:                                    # hash-chain failure / unreadable store: said, never guessed
        return [], "UNREADABLE:" + type(error).__name__
    end_ms = _ist_day_end_ms(session_date)
    sess = str(session_date)[:10]
    rows = []
    for p in overview:
        if p["status"] in (plans.ADMISSION_REJECTED, plans.ADMISSION_PENDING, plans.ADMISSION_EXPIRED):
            continue                                              # refused / still a request / expired: never a position, never an outcome (yet)
        adm = p.get("admission") or {}
        admitted_ms = adm.get("admitted_ms")
        if not isinstance(admitted_ms, int) or admitted_ms > end_ms:
            continue
        close = p.get("close")
        closed_ms = (close or {}).get("closed_ms")
        closed_by_end = isinstance(closed_ms, int) and closed_ms <= end_ms
        if closed_by_end and market.ms_to_ist(closed_ms).date().isoformat() != sess:
            continue                                               # closed in an earlier session: that session's row
        ec = adm.get("exit_contract") or {}
        entry_ist = market.ms_to_ist(admitted_ms)
        base = {"id": p["plan_id"], "position_id": p["plan_id"], "entry_decision_id": p["plan_id"], "index_key": "BNF",
                "policy_id": REVIEW_POLICY_ID, "policy_version": REVIEW_POLICY_ID, "decision_schema": (adm.get("schema") or None),
                "strategy_type": p["structure"], "action": p["structure"], "source": "ACTUAL_PAPER",
                "provenance": "BNF_PAPER_PLAN_STORE", "review_session": sess,
                "entry_ts": entry_ist.isoformat(), "entry_session_date": entry_ist.date().isoformat(),
                "capital_required": ec.get("affordability_capital_rupees"), "capital_basis": "BNF_PAPER_AFFORDABILITY_CAPITAL",
                "units": p["units"], "expiry": p["expiry"]}
        if closed_by_end:
            exit_ist = market.ms_to_ist(closed_ms)
            net = close.get("net_rupees")
            entry_fee, exit_fee = ec.get("entry_fee_rupees"), close.get("exit_fee_rupees")
            complete = close.get("mode") != "OFFICIAL_SETTLEMENT" or close.get("costs_basis") == "COMPLETE"
            fees = (entry_fee + exit_fee) if (complete and isinstance(entry_fee, (int, float)) and isinstance(exit_fee, (int, float))) else None
            cstate = (p.get("close_confirmation") or {}).get("state")
            if cstate in ("PENDING", "CONFLICT"):
                # NOT a realized outcome yet: the server has not confirmed this exact close (offline, or another device's close won). It is
                # shown, with the provisional figures kept apart, and becomes ONE realized row in its fill session once confirmed.
                rows.append(dict(base, status="CLOSE_PENDING_CONFIRMATION" if cstate == "PENDING" else "CLOSE_CONFLICT",
                                 exit_ts=exit_ist.isoformat(), exit_date=exit_ist.date().isoformat(),
                                 cross_day_exit=exit_ist.date().isoformat() != entry_ist.date().isoformat(),
                                 net_pnl=None, fees=None, provisional_net_pnl=net, provisional_fees=fees, exit_reason=close.get("trigger"),
                                 net_basis=None, close_mode=close.get("mode") or "MARKET_EXIT",
                                 close_confirmation=(p.get("close_confirmation") or {}).get("reason") or cstate))
                continue
            rows.append(dict(base, status="CLOSED", exit_ts=exit_ist.isoformat(), exit_date=exit_ist.date().isoformat(),
                             cross_day_exit=exit_ist.date().isoformat() != entry_ist.date().isoformat(),
                             net_pnl=net, fees=fees, exit_reason=close.get("trigger"),
                             net_basis=REVIEW_NET_BASIS if complete else "NET_WITH_UNVERIFIED_SETTLEMENT_COSTS",
                             close_mode=close.get("mode") or "MARKET_EXIT"))
            continue
        # open at the end of the session: what it was THEN (a later state does not rewrite an earlier session's picture)
        status = "OPEN"
        st = p.get("settlement") or {}
        xi = p.get("exit_intent") or {}
        if isinstance(st.get("entered_ms"), int) and st["entered_ms"] <= end_ms:
            status = "SETTLEMENT_PENDING"
        elif isinstance(xi.get("first_ms"), int) and xi["first_ms"] <= end_ms:
            status = "EXIT_PENDING"
        rows.append(dict(base, status=status, net_pnl=None, fees=None, exit_reason=None, net_basis=None))
    rows.sort(key=lambda r: (r["entry_ts"], r["id"]))
    return rows, ("READ" if rows else "READ_EMPTY")


def original_outlooks(files_dir, session_date):
    """Diagnostic-only original horizon outcomes, assigned by original maturity rather than actual close date.
    Phone cache may be incomplete; backend replay can use the same routine with the verified archive.
    Never creates an ACTUAL_PAPER row, alters the ledger or imputes missing quotes.
    """
    from bnf_original_outlook_v1 import replay
    store = store_dir(files_dir)
    if not os.path.isdir(store):
        return []
    end_ms = _ist_day_end_ms(session_date)
    reports = []
    for row in plans.plan_overview(store):
        ec = (row.get("admission") or {}).get("exit_contract") or {}
        end = ec.get("initial_outlook_ms")
        if not isinstance(end,int) or market.ms_to_ist(end).date().isoformat()!=session_date:
            continue
        try:
            p = plans.get_plan(store,row["plan_id"])
            if not p["decision"]["entry_provenance"].get("candidate_forecast"):
                continue
            start = p["admission"]["admitted_ms"]
            records = device.read_records(files_dir,end,quote_window_ms=max(0,end-start)+60_000)["records"]
            captures = [market.normalize_capture(r["meta"],r["body"]) for r in records]
            report = replay(p,captures,end_ms)
            reports.append({k:v for k,v in report.items() if k!="observations"} |
                           {"observation_count":len(report["observations"]),
                            "source":"LOCAL_CACHE_ONLY_BACKEND_REPLAY_IF_MISSING"})
        except (OSError, KeyError, ValueError, plans.PlanError) as exc:
            reports.append({"plan_id":row["plan_id"],"status":"ORIGINAL_REPLAY_UNAVAILABLE",
                            "reason":str(exc),"original_outlook_ms":end,
                            "basis":"SAMPLED_COUNTERFACTUAL_NOT_REALIZED_PNL"})
    return reports


def review_outcomes_json(files_dir, session_date):
    rows, status = review_outcomes(files_dir, session_date)
    return scenarios.strict_dumps({"status": status, "rows": rows,
                                   "original_outlooks":original_outlooks(files_dir,session_date)})


def expiry_evaluation_json(files_dir, settings_json, plan_id, now_ms):
    """Expiry-day evaluation for an open position: the MARKET-EXIT endpoint and the SETTLEMENT endpoint side by side, each with
    its named reason when unsupported. Read-only: decides nothing, books nothing."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    store = store_dir(files_dir)
    try:
        plan = plans.get_plan(store, plan_id)
    except Exception as error:                                   # unknown plan / no store
        return json.dumps({"plan_id": plan_id, "error": "PLAN_UNAVAILABLE:" + type(error).__name__})
    ec = plans._ec(plan)
    keys = [lg["instrument_key"] for lg in ec["legs"]]
    view = {"plan_id": plan_id, "expiry": ec["expiry"], "deadline_ms": ec["deadline_ms"]}
    calendar = ev_v12_calendar.DEFAULT_CALENDAR
    records = device.read_records(files_dir, now_ms)
    quotes = plans._exec_quotes_from_captures(_quotes_source(records), keys, now_ms, calendar)
    session_date = market.ms_to_ist(now_ms).date().isoformat()
    artifacts, _why0, _meta = load_artifacts_with_meta(files_dir, session_date, calendar, now_ms=now_ms)
    scenario, _why = _continuation_scenario(artifacts, view, now_ms, calendar,
                                            allow_research_clock=bool(settings.get("allow_research_clock_forecast_artifacts", True)))
    settle_sc, settle_why = _settlement_context(files_dir, ec["expiry"], artifacts, settings, now_ms, calendar)
    fee = ev_v12_fees.one_side_fee
    return json.dumps({"plan_id": plan_id, "as_of_ms": now_ms, "status": plan["status"],
                       "market_exit": expiry.evaluate_market_exit(plan, quotes, now_ms, fee_fn=fee),
                       "settlement": expiry.evaluate_settlement(plan, quotes, now_ms, fee_fn=fee, rules=expiry.active_rules(settings),
                                                                settlement=settle_sc, settlement_reason=settle_why)}, sort_keys=True)


def request_close_json(files_dir, settings_json, plan_id, now_ms, capture_ids_json=None):
    """'Close now' from the Trade card. Registers the request durably (once per plan) and acts on it immediately with the quotes
    on hand (the app refreshes them first); whatever cannot fill yet is retried by every later poll."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    store = store_dir(files_dir)
    overview = plans.plan_overview(store) if os.path.isdir(store) else []
    plan = next((p for p in overview if p["plan_id"] == plan_id), None)
    ent = close_req.request(files_dir, plan_id, now_ms, plan_status=plan["status"] if plan else None)
    replayed = bool(ent.get("replayed"))
    events, row = [], None
    if plan is not None and ent["status"] in close_req.ACTIVE:
        quotes_source = _quotes_source(device.read_records(files_dir, now_ms, capture_ids=(None if capture_ids_json is None else json.loads(capture_ids_json))))
        row = _process_manual_close(files_dir, plan, quotes_source, now_ms, ev_v12_calendar.DEFAULT_CALENDAR, events)
        sync_lifecycle_events(files_dir, now_ms)
        ent = dict(close_req.get(files_dir, plan_id) or ent, replayed=replayed)
    card = _read_json(card_path(files_dir))
    if card:
        after, positions = _positions_view(files_dir)
        card["positions"] = positions
        if row is not None:
            card["position_actions"] = [row]
            if row.get("plan_status") == "EXIT_PENDING":
                card["state"], card["state_reason"] = "EXIT", "EXIT_MANUAL"
            elif row.get("plan_status") == "CLOSED" and not [p for p in after if p["status"] in plans.HELD_STATES]:
                card["state"], card["state_reason"] = card.get("action", "WAIT"), None
        _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
    return scenarios.strict_dumps({"request": ent, "action": row, "events": events})


def _quotes_source(cap):
    out = []
    for rec in cap["records"]:
        try:
            out.append(market.normalize_capture(rec["meta"], rec["body"]))
        except (KeyError, TypeError, ValueError):
            pass
    return out


def _sealed_admission_event(plan):
    decision, adm = plan["decision"], plan["admission"]
    return {"decision_id": plan["plan_id"], "decision_hash": decision["decision_hash"],
            "plan_id": plan["plan_id"], "admitted_ms": adm["admitted_ms"],
            "legs_signature": decision_legs_signature(decision), "admission_id": adm["admission_id"],
            "admission": adm}


def _admission_transport_blocked(files_dir, decision_id):
    return any(outbox.row_blocked(files_dir, k, decision_id) for k in ("decision", "admission"))


def _check_pending_event_transport(plan):
    if not outbox.body_fits(_sealed_admission_event(plan)):
        raise plans.PlanError("ADMISSION_EVENT_OVERSIZE")


def _absence_only_admission_event(plan):
    adm = plan["admission"]
    return {"admission": {"admission_id": adm["admission_id"],
                          "entry_decision_id": plan["plan_id"], "request": adm["request"]}}


def pending_blocked_reconciliations_json(files_dir, now_ms):
    """Read-only reconciliation work for expired plans with missing or blocked
    delivery evidence. Never reconstruct a SEND row from quarantine. For an
    oversized admission the compact request can prove absence/tombstone only;
    it must never confirm a reservation or a close.
    """
    store = store_dir(files_dir)
    rows = []
    if os.path.isdir(store):
        for item in plans.plan_overview(store):
            if item["status"] != plans.ADMISSION_PENDING:
                continue
            did = item["plan_id"]
            gate = admission_gate(files_dir, did, 0, int(now_ms))
            if gate["action"] != "LOOKUP":
                continue
            key = outbox.row_key("admission", did)
            path = os.path.join(files_dir, outbox.DIRECTORY, key + ".json")
            plan = plans.get_plan(store, did)
            full = _sealed_admission_event(plan)
            if os.path.exists(path) and not _admission_transport_blocked(files_dir, did):
                queued = outbox._read(path)
                if outbox._valid(queued) and outbox._canon(queued.get("body")) == outbox._canon(full):
                    continue  # ordinary outbox lookup
                # A valid file hash with mismatched immutable evidence cannot
                # authorize a send. Reconcile only the verified plan instead.

            absence_only = not outbox.body_fits(full)
            body = full
            if absence_only:
                body = _absence_only_admission_event(plan)
            rows.append({"key": key, "kind": "admission", "decision_id": did,
                         "operation_id": gate["operation_id"], "body_json": outbox._canon(body),
                         "absence_only": absence_only})
    return scenarios.strict_dumps({"rows": rows[:25]})


def recover_pending_admission_outbox(files_dir, now_ms):
    """Repair missing admission rows after a plan was saved but enqueue was interrupted.

    Never replace a queued or quarantined file. Decision evidence is enqueued
    first, and immutable server delivery remains idempotent. This routine does
    not confirm, reject or expire an admission.
    """
    store = store_dir(files_dir)
    if not os.path.isdir(store):
        return {"recovered": [], "blocked": []}
    result = {"recovered": [], "blocked": []}
    for item in plans.plan_overview(store):
        if item["status"] != plans.ADMISSION_PENDING:
            continue
        did = item["plan_id"]
        key = outbox.row_key("admission", did)
        pending_path = os.path.join(files_dir, outbox.DIRECTORY, key + ".json")
        if _admission_transport_blocked(files_dir, did):
            result["blocked"].append(did)
            continue
        if os.path.exists(pending_path):
            continue
        plan = plans.get_plan(store, did)
        decision_key = outbox.row_key("decision", did)
        decision_path = os.path.join(files_dir, outbox.DIRECTORY, decision_key + ".json")
        if not os.path.exists(decision_path):
            outbox.enqueue(files_dir, "decision", did, plan["decision"], now_ms)
        if _admission_transport_blocked(files_dir, did):
            result["blocked"].append(did)
            continue
        outbox.enqueue(files_dir, "admission", did, _sealed_admission_event(plan), now_ms)
        if _admission_transport_blocked(files_dir, did):
            result["blocked"].append(did)
        else:
            result["recovered"].append(did)
    return result


def _admit_decision(files_dir, settings, decision, quotes_source, now_ms, calendar, events):
    """The ONE admission path (auto-admit, tap, retry). Idempotent by decision id; refuses duplicates and over-limit
    exposure; re-validates fresh exact-contract V3 fills, affordability, risk and (for hedged legs) a fresh broker
    margin inside plans.admit at the moment it runs."""
    if decision.get('entry_provenance',{}).get('candidate_forecast') and not _candidate_mode(settings):
        return {'status':'REFUSED','reason':'CANDIDATE_VERSION_NOT_AUTHORIZED'}
    held = restore.gate(files_dir, settings)
    if held:
        return {"status": "REFUSED", "reason": held}
    store = store_dir(files_dir)
    overview = plans.plan_overview(store) if os.path.isdir(store) else []
    for p in overview:
        if p["plan_id"] == decision["decision_id"]:
            # The same decision: report what it REALLY is. A request still waiting for the server is not an admission; a refused or
            # expired one is terminal (the tap ledger maps these to EXPIRED / REFUSED); only a confirmed position is "already admitted".
            if p["status"] == plans.ADMISSION_PENDING:
                return {"status": "ADMISSION_PENDING", "plan_id": p["plan_id"], "reason": "AWAITING_SERVER_ADMISSION"}
            if p["status"] == plans.ADMISSION_EXPIRED:
                return {"status": "REFUSED", "reason": "DECISION_ADMISSION_REQUEST_EXPIRED", "plan_id": p["plan_id"]}
            if p["status"] == plans.ADMISSION_REJECTED:
                return {"status": "REFUSED", "reason": "SERVER_REJECTED_ADMISSION:" + str((p.get("server_admission") or {}).get("reason")), "plan_id": p["plan_id"]}
            return {"status": "ALREADY_ADMITTED", "plan_id": p["plan_id"]}
    if not outbox.body_fits(decision):
        return {"status": "REFUSED", "reason": "DECISION_EVENT_OVERSIZE"}
    if _admission_transport_blocked(files_dir, decision["decision_id"]):
        return {"status": "REFUSED", "reason": "ADMISSION_DELIVERY_EVIDENCE_BLOCKED"}
    open_now = [p for p in overview if p["status"] in plans.RESERVING_STATES]
    sig = decision_legs_signature(decision)
    if any(legs_signature(p["structure"], p["expiry"], p["units"], p["legs"]) == sig for p in open_now):
        return {"status": "REFUSED", "reason": "DUPLICATE_OPEN_LEGS"}
    limit = settings.get("max_open_positions", 1)
    if len(open_now) >= limit:
        return {"status": "REFUSED", "reason": "MAX_OPEN_POSITIONS:%d" % limit}
    keys = [leg["instrument_key"] for leg in decision["exit_contract"]["legs"]]
    cap = capital_state(settings, overview, now_ms)
    if cap["status"] != "OK":
        return {"status": "REFUSED", "reason": cap["status"]}
    quotes = plans._exec_quotes_from_captures(quotes_source, keys, now_ms, calendar)
    try:
        admission = plans.admit(store, decision, now_ms=now_ms, admission_quotes=quotes, require_capital=True,
                                capital={"available_rupees": cap["available_rupees"], "as_of_ms": cap["as_of_ms"],
                                         "source": cap["source"], "basis": cap["basis"]},
                                fee_fn=ev_v12_fees.one_side_fee,
                                external_open_risk_rupees=settings.get("external_open_risk_rupees"),
                                paper_mode=True, real_enabled=False, current_budgets=settings.get("budgets"),
                                fresh_margin=_fresh_margin(files_dir, settings, decision, now_ms),
                                require_fresh_margin=True, pending=True, pending_event_check=_check_pending_event_transport)
    except plans.PlanError as error:
        return {"status": "REFUSED", "reason": str(error), "detail": error.detail}
    if admission.get("status") == "ADMISSION_PENDING":
        # The remote event must be SUFFICIENT to rebuild the plan (review 2026-12-07 item 4): besides the ids it carries the SEALED
        # admission record (actual fills, entry fee, economics, effective exit contract). Before this, only ids/hashes were synced and
        # a restore into an empty cache could not know the fills, fees or capital.
        plan = plans.get_plan(store_dir(files_dir), admission["plan_id"])
        sealed = plan["admission"]
        outbox.enqueue(files_dir, "admission", decision["decision_id"], _sealed_admission_event(plan), now_ms)
        events.append("admission_requested:" + decision["decision_id"])        # NOT "position opened": the server has not accepted it yet
        if ADMISSION_SERVER is not None:
            # TEST-ONLY seam: an in-process stand-in for the reachable server so the pre-existing single-device tests keep their meaning. It
            # goes through the SAME verdict function the app uses (apply_admission_result). Production leaves it None.
            verdict = ADMISSION_SERVER(files_dir, decision["decision_id"], sealed)
            res = apply_admission_result(files_dir, decision["decision_id"], verdict, now_ms)
            events.extend(res.get("events") or [])
            if res.get("state") == "CONFIRMED":
                return dict(admission, status="ADMITTED")
    return admission


def _last_request(files_dir):
    ents = admit_req.all_entries(files_dir)
    if not ents:
        return None
    e = max(ents, key=lambda x: (x["updated_ms"], x["requested_ms"]))
    return {"decision_id": e["decision_id"], "status": e["status"], "reason": e.get("reason"),
            "requested_ms": e["requested_ms"], "updated_ms": e["updated_ms"], "detail": e.get("detail")}


def _apply_request_display(card, ent):
    if not ent or ent.get("decision_id") != card.get("decision_id"):
        return
    if card.get("state") in ("HOLD", "EXIT", "SETTLEMENT") or any(
            p.get("status") in plans.HELD_STATES for p in card.get("positions", [])):
        return
    if admit_req.is_terminal(ent.get("status")) and ent.get("status") != admit_req.ADMITTED:
        card["state"] = "ENTRY_EXPIRED" if str(ent["status"]).startswith("EXPIRED") else "ENTRY_REFUSED"
        card["state_reason"] = ent.get("reason")
        card["admission"] = {"status": ent["status"], "reason": ent.get("reason"), "detail": ent.get("detail")}


def admission_request_json(files_dir, decision_id):
    return scenarios.strict_dumps({"request": admit_req.get(files_dir, decision_id)})


def _positions_view(files_dir):
    store = store_dir(files_dir)
    after = plans.plan_overview(store) if os.path.isdir(store) else []
    return after, [{"plan_id": p["plan_id"], "structure": p["structure"], "status": p["status"],
                    "expiry": p["expiry"], "deadline_ms": p["deadline_ms"], "state_note": _state_note(p),
                    "units": p["units"], "legs": p["legs"], "entry_fee_rupees": p.get("entry_fee_rupees"),
                    "stop_rupees": p.get("planned_stop_rupees"), "target_rupees": p.get("planned_target_rupees"),
                    "reserved_capital_rupees": p.get("reserved_capital_rupees"),
                    "close": p.get("close"), "thesis": p.get("thesis"), "latest_monitor": p.get("latest_monitor"),
                    "close_confirmation": (p.get("close_confirmation") or {}).get("state"),
                    "server_admission": (p.get("server_admission") or {}).get("state"), "server_conflict": p.get("server_conflict")}
                   for p in after]


def _session_disclosures(now_ms, calendar):
    """Plain statements about what the brain can and cannot do RIGHT NOW (owner 2026-12-07): the post-15:30 forecast limitation is disclosed,
    not hidden behind a bare reason code. Evidence: from 2026-12-07 non-expiring BNF contracts trade until 15:45 while the cash index that
    drives the variance clock stops at 15:30 (closing auction after it); no cash-index observation is synthesized."""
    out = []
    try:
        t = market.ms_to_ist(now_ms)
        cal = calendar or ev_v12_calendar.DEFAULT_CALENDAR
        if not cal.is_session(t.date()):
            return out
        tod = t.hour * 3600 + t.minute * 60 + t.second
        if ev_v12_calendar.SESSION_CLOSE_S <= tod < 15 * 3600 + 45 * 60:
            out.append({"code": "POST_1530_NO_NEW_FORECAST",
                        "text": "15:30-15:45: Bank Nifty contracts still trade but the cash index has closed, so no new forecast or recommendation is made. "
                                "Open positions are still managed on executable option quotes; manual Paper stays available."})
    except Exception:
        return out
    return out


def _state_note(p):
    """The plain sentence the owner sees for a state that is NOT final -- accurate about what is and is not settled."""
    cs = (p.get("close_confirmation") or {}).get("state")
    if p["status"] == plans.ADMISSION_PENDING:
        return "ENTRY REQUESTED, NOT YET A POSITION: waiting for the server to accept it (capital is held; it expires if not accepted in time)"
    if p["status"] == plans.ADMISSION_EXPIRED:
        return "NOT A POSITION: the entry request expired before the server accepted it; no capital is held"
    if p["status"] == plans.ADMISSION_REJECTED:
        return "NOT A POSITION: the server refused this admission (%s); no capital is held" % ((p.get("server_admission") or {}).get("reason") or "shared account limits")
    if p["status"] == "CLOSED" and cs == "PENDING":
        err = (p.get("close_confirmation") or {}).get("last_error")
        return "closed on this phone, awaiting server confirmation: capital stays reserved and P&L is provisional" + \
               ("; the server refused it: " + err if err else "")
    if p["status"] == "CLOSED" and cs == "CONFLICT":
        return "CONFLICT: another device's close reached the server first; capital stays reserved until this is reconciled"
    if p.get("server_conflict"):
        return "server conflict: " + str(p["server_conflict"])
    return None


def decision_keys_json(files_dir, decision_id):
    """Instrument keys of a stored decision's legs (what the app must fetch FRESH executable quotes for before admission)."""
    dec = load_decision(files_dir, decision_id)
    if dec is None:
        return "[]"
    return scenarios.strict_dumps([lg["instrument_key"] for lg in dec["exit_contract"]["legs"]])


def plan_keys_json(files_dir, plan_id):
    store = store_dir(files_dir)
    plan = next((p for p in (plans.plan_overview(store) if os.path.isdir(store) else []) if p["plan_id"] == plan_id), None)
    return scenarios.strict_dumps(plan["instrument_keys"] if plan else [])


def close_register_json(files_dir, plan_id, now_ms):
    """FAST, no network: durably register 'Close now' (once per plan) so the bridge can answer at once. The close itself is
    attempted by request_close_json on a background worker (which first refreshes the quotes) and by every later poll."""
    store = store_dir(files_dir)
    plan = next((p for p in (plans.plan_overview(store) if os.path.isdir(store) else []) if p["plan_id"] == plan_id), None)
    ent = close_req.request(files_dir, plan_id, now_ms, plan_status=plan["status"] if plan else None)
    return scenarios.strict_dumps({"request": ent, "events": []})


ADMISSION_SERVER = None            # test seam only (see _admit_decision); the app never sets it
RETRYABLE_ADMISSION_REASONS = ("DECISION_EVENT_NOT_UPLOADED", "PAPER_ACCOUNT_NOT_SET")


def apply_admission_result(files_dir, decision_id, result, now_ms):
    """The app delivers an admission event through the server's atomic bnf_admit(); this classifies its answer.
    -> {action: ACK | RETRY, ...}. ACK means the outbox row may be removed (ADMITTED / ALREADY_ADMITTED = confirmed; a terminal REJECTED or
    CONFLICT is recorded on the plan -- visibly, never silently dropped -- and then also ACKed so it is not retried forever).
    RETRY keeps the row: the recommendation or account had not reached the server yet (ordering), or the answer is unusable."""
    status = (result or {}).get("status") if isinstance(result, dict) else None
    reason = (result or {}).get("reason") if isinstance(result, dict) else None
    d = store_dir(files_dir)
    # A retry may find a reservation already closed on another device. The
    # original admission succeeded, but reopening it locally would resurrect a
    # closed position. Leave reconciliation and the pending reservation intact.
    if status == "ALREADY_ADMITTED" and (result or {}).get("reservation_status") == "RELEASED":
        return {"action": "RETRY", "reason": "RELEASED_RESERVATION_REQUIRES_CLOSE_RECONCILIATION"}
    if status in ("ADMITTED", "ALREADY_ADMITTED"):
        before = next((p["status"] for p in plans.plan_overview(d) if p["plan_id"] == decision_id), None)
        out = plans.record_server_admission(d, decision_id, "CONFIRMED", status, now_ms)
        opened = before in (plans.ADMISSION_PENDING, plans.ADMISSION_EXPIRED) and out.get("status") == "OPENED"
        return {"action": "ACK", "state": "CONFIRMED", **out, "events": (["admission:" + decision_id] if opened else [])}
    if status == "REJECTED" and reason == "ADMISSION_REQUEST_EXPIRED":
        out = plans.expire_admission(d, decision_id, now_ms, "SERVER_CLOCK_REFUSED_EXPIRED_REQUEST")
        return {"action": "ACK", "state": "EXPIRED", **out, "events": []}
    if status == "REJECTED" and reason in RETRYABLE_ADMISSION_REASONS:
        return {"action": "RETRY", "reason": reason}
    if status in ("REJECTED", "CONFLICT"):
        out = plans.record_server_admission(d, decision_id, "REJECTED" if status == "REJECTED" else "CONFLICT", reason or status, now_ms,
                                            detail={k: v for k, v in result.items() if k in ("need_rupees", "available_rupees", "reserved_rupees",
                                                                                           "operation_id", "limit_rupees", "open_worst_case_rupees")})
        return {"action": "ACK", "state": status, **out}
    return {"action": "RETRY", "reason": "ADMISSION_RESULT_UNUSABLE"}


def record_close_confirmation(files_dir, decision_id, state, reason, now_ms):
    return plans.record_close_confirmation(store_dir(files_dir), decision_id, state, reason, now_ms)


def record_close_confirmation_json(files_dir, decision_id, state, reason, now_ms):
    """The app calls this after the server CONFIRMED a close row (state CONFIRMED) or refused it for good (CONFLICT). Never raises."""
    try:
        out = record_close_confirmation(files_dir, decision_id, state, reason, int(now_ms))
        if state == "CONFLICT":
            restore.request_recheck(files_dir)          # re-read the owner's events: the server's close is the one that counts
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps(out)
    except plans.PlanError as error:
        return scenarios.strict_dumps({"status": "UNAVAILABLE", "reason": str(error)[:80]})


def validate_admission_recovery_json(files_dir, decision_id, operation_id, body_json, absence_only=False):
    """Bind the queued immutable event to the locally verified plan before recovery."""
    try:
        plan = plans.get_plan(store_dir(files_dir), decision_id)
        event = json.loads(body_json)
        admission = plan["admission"]
        full = _sealed_admission_event(plan)
        expected = _absence_only_admission_event(plan) if absence_only is True and not outbox.body_fits(full) else full
        if (not isinstance(event, dict) or outbox._canon(event) != outbox._canon(expected)
                or admission.get("admission_id") != operation_id
                or admission.get("entry_decision_id") != decision_id):
            return scenarios.strict_dumps({"valid": False, "reason": "ADMISSION_EVIDENCE_MISMATCH"})
        return scenarios.strict_dumps({"valid": True})
    except (plans.PlanError, TypeError, ValueError, KeyError):
        return scenarios.strict_dumps({"valid": False, "reason": "ADMISSION_EVIDENCE_UNREADABLE"})


def reconcile_released_admission_json(files_dir, decision_id, admission_body, response_body, now_ms):
    """Restore an already-closed server position only after all sealed evidence verifies."""
    try:
        plan = plans.get_plan(store_dir(files_dir), decision_id)
        admission = json.loads(admission_body)
        response = json.loads(response_body)
        if (not isinstance(response, dict) or response.get("status") != "RELEASED_IDENTICAL"
                or response.get("decision_id") != decision_id or response.get("operation_id") != plan["admission"]["admission_id"]):
            return scenarios.strict_dumps({"action": "RETRY", "reason": "RELEASED_IDENTITY_MISMATCH"})
        close = response.get("close")
        if not isinstance(admission, dict) or admission.get("admission") != plan["admission"] or not isinstance(close, dict):
            return scenarios.strict_dumps({"action": "RETRY", "reason": "RELEASED_EVIDENCE_MISMATCH"})
        rows = [{"decision_id": decision_id, "kind": k, "payload": payload} for k, payload in
                (("decision", plan["decision"]), ("admission", admission), ("close", close))]
        result = restore.restore(store_dir(files_dir), rows, int(now_ms))
        if result["refused"] or result["conflicts"]:
            return scenarios.strict_dumps({"action": "RETRY", "reason": "RELEASED_CLOSE_VERIFICATION_FAILED"})
        current = plans.get_plan(store_dir(files_dir), decision_id)
        if current.get("status") != "CLOSED" or current.get("close") != close.get("close"):
            return scenarios.strict_dumps({"action": "RETRY", "reason": "RELEASED_CLOSE_NOT_RECONCILED"})
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps({"action": "ACK", "state": "CLOSED"})
    except (plans.PlanError, TypeError, ValueError, KeyError):
        return scenarios.strict_dumps({"action": "RETRY", "reason": "RELEASED_CLOSE_UNREADABLE"})


def admission_gate(files_dir, decision_id, attempts, now_ms):
    """Decide, BEFORE an admission row is (re)sent, whether it may still become a position (owner 2026-12-07: fresh executable quotes at entry;
    a stale offline request must not become a new managed trade on reconnect).
      SEND         the request is inside its expiry: deliver it.
      WAIT         past expiry: a send may have committed even when attempts is zero; wait out clock skew, then look it up.
      LOOKUP       skew elapsed: ask the server whether THIS operation committed (found -> it IS a position; not found -> expired).
      DROP         the plan is already confirmed/rejected/expired by another path (restore, verdict): the queued row is obsolete."""
    d = store_dir(files_dir)
    plan = next((p for p in (plans.plan_overview(d) if os.path.isdir(d) else []) if p["plan_id"] == decision_id), None)
    if plan is None or plan["status"] != plans.ADMISSION_PENDING:
        return {"action": "DROP", "plan_status": plan["status"] if plan else None}
    adm = plan["admission"]
    exp = (adm.get("request") or {}).get("expires_ms")
    if _admission_transport_blocked(files_dir, decision_id):
        if not isinstance(exp, int) or now_ms <= exp + plans.ADMISSION_CLOCK_SKEW_MS:
            return {"action": "WAIT", "reason": "ADMISSION_DELIVERY_EVIDENCE_BLOCKED", "expires_ms": exp}
        return {"action": "LOOKUP", "operation_id": adm["admission_id"], "expires_ms": exp,
                "blocked_delivery": True}
    if not isinstance(exp, int) or now_ms <= exp:
        return {"action": "SEND", "expires_ms": exp}
    if now_ms <= exp + plans.ADMISSION_CLOCK_SKEW_MS:
        return {"action": "WAIT", "expires_ms": exp}
    return {"action": "LOOKUP", "operation_id": adm["admission_id"], "expires_ms": exp}


def admission_gate_json(files_dir, decision_id, attempts, now_ms):
    try:
        return scenarios.strict_dumps(admission_gate(files_dir, decision_id, int(attempts or 0), int(now_ms)))
    except plans.PlanError as error:
        return scenarios.strict_dumps({"action": "WAIT", "reason": "PLAN_UNAVAILABLE:" + str(error)[:80]})


def apply_admission_lookup(files_dir, decision_id, found, now_ms):
    """The answer to 'did operation <admission_id> commit?'. found=True -> the server HOLDS this admission (capital reserved there): the plan
    opens even if the request has expired locally. found=False -> it did not commit, and (past expiry + skew) it never can: expired."""
    d = store_dir(files_dir)
    if found:
        res = plans.record_server_admission(d, decision_id, "CONFIRMED", "LOOKUP_BY_OPERATION_ID", now_ms)
        return {"action": "ACK", "state": "CONFIRMED", **res, "events": (["admission:" + decision_id] if res.get("status") == "OPENED" else [])}
    res = plans.expire_admission(d, decision_id, now_ms, "NOT_COMMITTED_AT_EXPIRY")
    return {"action": "ACK", "state": "EXPIRED", **res, "events": []}


def apply_admission_lookup_json(files_dir, decision_id, found, now_ms):
    try:
        out = apply_admission_lookup(files_dir, decision_id, bool(found), int(now_ms))
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps(out)
    except plans.PlanError as error:
        return scenarios.strict_dumps({"action": "RETRY", "reason": "PLAN_UNAVAILABLE:" + str(error)[:80]})


def close_row_outcome(files_dir, decision_id, event, detail, now_ms):
    """What to do with ONE close row after the transport reported `event` (STORED | REFUSED). The local verdict is written HERE, before the
    caller removes the retry row, so a process death anywhere leaves the row queued and the next flush repeats an idempotent send.
    -> {action: ACK | RETRY | RECONCILE | QUARANTINE, ...}."""
    d = store_dir(files_dir)
    if event == "STORED":
        try:
            out = plans.record_close_confirmation(d, decision_id, "CONFIRMED", "SERVER_STORED", now_ms)
        except plans.PlanError as error:
            return {"action": "RETRY", "reason": "CLOSE_CONFIRMATION_UNAVAILABLE:" + str(error)[:80]}
        return {"action": "ACK", "state": "CONFIRMED", "status": out["status"]}
    if event == "REFUSED":
        if "BNF_EVENT_PAYLOAD_IMMUTABLE" in str(detail):
            return {"action": "RECONCILE", "reason": "IMMUTABLE_CLOSE_ALREADY_STORED"}      # compare against what the server actually holds
        try:
            plans.note_close_error(d, decision_id, str(detail), now_ms)                        # the ACTUAL cause, visible on the plan; not a "conflict"
        except plans.PlanError:
            pass
        return {"action": "QUARANTINE", "reason": str(detail)[:200]}
    return {"action": "RETRY", "reason": "CLOSE_EVENT_UNKNOWN"}


def reconcile_close_conflict(files_dir, decision_id, stored_page_text, now_ms):
    """The server refused our close as an immutable-payload conflict. Read what the owner's stored `close` event for this decision really
    is (`stored_page_text` = the raw PostgREST page `[{"payload": {...}}]`): IDENTICAL to ours (e.g. a lost response after the first send
    committed) -> confirmed; DIFFERENT -> another device's close won: CONFLICT, and the owner's record is re-read so it is adopted.
    Unreadable/absent -> RETRY (nothing is decided on a guess)."""
    try:
        page = json.loads(stored_page_text)
        stored = page[0]["payload"] if isinstance(page, list) and page else None
    except (TypeError, ValueError, KeyError, IndexError):
        stored = None
    if not isinstance(stored, dict):
        return {"action": "RETRY", "reason": "STORED_CLOSE_UNREADABLE"}
    d = store_dir(files_dir)
    plan = plans.get_plan(d, decision_id)
    mine = restore.seal_close(decision_id, plan["admission"], plan["close"]) if plan.get("close") else None
    if mine is not None and scenarios_canon(mine) == scenarios_canon(stored):
        out = plans.record_close_confirmation(d, decision_id, "CONFIRMED", "SERVER_STORED_IDENTICAL", now_ms)
        return {"action": "ACK", "state": "CONFIRMED", "status": out["status"]}
    out = plans.record_close_confirmation(d, decision_id, "CONFLICT", "ANOTHER_CLOSE_STORED_FOR_THIS_POSITION", now_ms)
    restore.request_recheck(files_dir)
    return {"action": "QUARANTINE", "state": "CONFLICT", "status": out["status"], "reason": "ANOTHER_CLOSE_STORED_FOR_THIS_POSITION"}


def scenarios_canon(obj):
    return scenarios.canon_hash(obj)


def close_row_outcome_json(files_dir, decision_id, event, detail, now_ms):
    try:
        out = close_row_outcome(files_dir, decision_id, event, detail, int(now_ms))
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps(out)
    except plans.PlanError as error:
        return scenarios.strict_dumps({"action": "RETRY", "reason": "PLAN_UNAVAILABLE:" + str(error)[:80]})


def reconcile_close_conflict_json(files_dir, decision_id, stored_page_text, now_ms):
    try:
        out = reconcile_close_conflict(files_dir, decision_id, stored_page_text, int(now_ms))
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps(out)
    except plans.PlanError as error:
        return scenarios.strict_dumps({"action": "RETRY", "reason": "PLAN_UNAVAILABLE:" + str(error)[:80]})


def refresh_card_after_transition(files_dir, now_ms):
    """A server verdict (accepted / refused / expired / close confirmed) changes what the screen must say NOW, not at the next 5-minute poll. This
    rewrites the card's positions, admission line, state and capital from the durable plan store. Never raises."""
    try:
        card = _read_json(card_path(files_dir))
        if not card:
            return
        after, positions = _positions_view(files_dir)
        card["positions"] = positions
        basis = card.get("capital_basis")
        if isinstance(basis, dict) and basis:
            card["capital"] = capital_state(basis, after, now_ms)
        adm = card.get("admission") if isinstance(card.get("admission"), dict) else None
        did = card.get("decision_id")
        plan = next((p for p in after if p["plan_id"] == did), None)
        if adm is not None and plan is not None:
            if plan["status"] in plans.HELD_STATES or plan["status"] == "CLOSED":
                card["admission"] = {"status": "ADMITTED", "reason": None}
            elif plan["status"] == plans.ADMISSION_PENDING:
                card["admission"] = {"status": "ADMISSION_PENDING", "reason": "AWAITING_SERVER_ADMISSION"}
            elif plan["status"] in (plans.ADMISSION_EXPIRED, plans.ADMISSION_REJECTED):
                card["admission"] = {"status": "REFUSED", "reason": "ENTRY_REQUEST_" + plan["status"].split("_")[1]}
        if any(p["status"] in plans.HELD_STATES for p in after) and card.get("state") not in ("SETTLEMENT", "EXIT"):
            card["state"], card["state_reason"] = "HOLD", "POSITION_OPEN_STOP_TARGET_AND_THESIS_MONITORED"
        elif card.get("state") == "HOLD" and not any(p["status"] in plans.HELD_STATES for p in after):
            card["state"], card["state_reason"] = "WAIT" if card.get("action") != "ENTER" else "ENTER", None
        card["sync"] = outbox.status(files_dir, now_ms)
        _apply_request_display(card, admit_req.get(files_dir, did))
        _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
    except Exception:
        return


def refresh_card_json(files_dir, now_ms):
    """Refresh the card from the durable plan store (after a restore). Never raises."""
    refresh_card_after_transition(files_dir, int(now_ms))
    return scenarios.strict_dumps({"refreshed": True})


def apply_admission_result_json(files_dir, decision_id, result_json, now_ms):
    try:
        result = json.loads(result_json)
    except (TypeError, ValueError):
        result = None
    try:
        out = apply_admission_result(files_dir, decision_id, result, int(now_ms))
        refresh_card_after_transition(files_dir, int(now_ms))
        return scenarios.strict_dumps(out)
    except plans.PlanError as error:                                  # e.g. the plan is not in this store (another owner's, or never admitted here)
        return scenarios.strict_dumps({"action": "RETRY", "reason": "PLAN_UNAVAILABLE:" + str(error)[:80]})


def admit_register_json(files_dir, request_json, now_ms, source="MANUAL"):
    """FAST, no network, no admission: durably register the tap (PENDING) so the bridge can return immediately. The decision
    is then processed by admit_process_json on a background worker; the UI follows the persisted request state."""
    try:
        req = json.loads(request_json)
    except (TypeError, ValueError):
        return scenarios.strict_dumps({"request": {"status": "REJECTED_MALFORMED_REQUEST"}, "events": []})
    card = _read_json(card_path(files_dir)) or {}
    cur = card.get("legs_signature") if card.get("action") == "ENTER" else None
    ent = admit_req.request(files_dir, req, now_ms, load_decision=lambda d: load_decision(files_dir, d), current_signature=cur,
                            decision_signature=decision_legs_signature, admit_fn=None, attempt=False, source=source)
    if card:
        card["last_request"] = _last_request(files_dir)
        _apply_request_display(card, ent)
        _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
    return scenarios.strict_dumps({"request": ent, "events": []})


def admit_process_json(files_dir, settings_json, decision_id, now_ms, capture_ids_json=None):
    """Background half of the tap: with FRESH quotes / margin / funds already stored by the app, attempt the one admission for
    this decision. Same checks as the synchronous path; a changed recommendation or an elapsed decision ends the request."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    settings = settings if isinstance(settings, dict) else {}
    calendar = ev_v12_calendar.DEFAULT_CALENDAR
    quotes_source = _quotes_source(device.read_records(files_dir, now_ms, capture_ids=(None if capture_ids_json is None else json.loads(capture_ids_json))))
    events = []
    card = _read_json(card_path(files_dir)) or {}
    cur = card.get("legs_signature") if card.get("action") == "ENTER" and card.get("state") not in ("EXIT","SETTLEMENT") else None
    existing = admit_req.get(files_dir, decision_id) or {}
    if existing.get("source") == "AUTO" and settings.get("auto_admit_paper_entries") is not True:
        # Do not admit automatically after the owner disables the option.
        # Pending status permits a later explicit tap to take over.
        return scenarios.strict_dumps({"request":dict(existing, reason="AUTO_ADMIT_DISABLED"),"events":[]})
    changed = admit_req.process_pending(
        files_dir, now_ms, load_decision=lambda d: load_decision(files_dir, d), current_signature=cur, only=decision_id,
        admit_fn=lambda dec, now: _admit_decision(files_dir, settings, dec, quotes_source, now, calendar, events))
    ent = admit_req.get(files_dir, decision_id)
    if (changed and ent and ent.get("decision_id") and ent.get("status")
            and ent.get("status") not in (admit_req.PENDING, admit_req.ADMITTED)):
        ev = "admit_request:%s:%s" % (ent["decision_id"], ent["status"])
        if ev not in events:
            events.append(ev)
    card = _read_json(card_path(files_dir)) or {}
    if card:
        after, positions = _positions_view(files_dir)
        card["positions"] = positions
        card["last_request"] = _last_request(files_dir)
        card["capital"] = capital_state(settings, after, now_ms)
        if ent and ent.get("status") == admit_req.ADMITTED:
            card["admission"] = {"status": "ADMITTED", "reason": None}
            if [p for p in after if p["status"] in plans.HELD_STATES]:
                card["state"], card["state_reason"] = "HOLD", "POSITION_OPEN_STOP_TARGET_AND_THESIS_MONITORED"
        _apply_request_display(card, ent)
        _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
    return scenarios.strict_dumps({"request": ent, "events": events, "changed": len(changed)})


def admit_request_json(files_dir, settings_json, request_json, now_ms):
    """The Trade-card tap. Bound to the decision id and legs signature the owner saw; consumed once, durably (see
    bnf_admit_request_v1). Returns {request, events}; the card file is refreshed so the screen shows the outcome."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
        req = json.loads(request_json)
    except (TypeError, ValueError):
        return scenarios.strict_dumps({"request": {"status": "REJECTED_MALFORMED_REQUEST"}, "events": []})
    settings = settings if isinstance(settings, dict) else {}
    calendar = ev_v12_calendar.DEFAULT_CALENDAR
    quotes_source = _quotes_source(device.read_records(files_dir, now_ms))
    events = []
    card = _read_json(card_path(files_dir)) or {}
    current_sig = card.get("legs_signature") if card.get("action") == "ENTER" else None
    ent = admit_req.request(
        files_dir, req, now_ms, load_decision=lambda d: load_decision(files_dir, d), current_signature=current_sig,
        decision_signature=decision_legs_signature,
        admit_fn=lambda dec, now: _admit_decision(files_dir, settings, dec, quotes_source, now, calendar, events))
    if (isinstance(ent, dict) and not ent.get("replayed")
            and ent.get("decision_id") and ent.get("status")
            and ent.get("status") not in (admit_req.PENDING, admit_req.ADMITTED)):
        ev = "admit_request:%s:%s" % (ent["decision_id"], ent["status"])
        if ev not in events:
            events.append(ev)
    if card:
        after, positions = _positions_view(files_dir)
        open_now = [p for p in after if p["status"] in plans.HELD_STATES]
        card["positions"] = positions
        card["last_request"] = _last_request(files_dir)
        if ent.get("status") == admit_req.ADMITTED:
            card["admission"] = {"status": "ADMITTED", "reason": None}
            if open_now:
                card["state"], card["state_reason"] = "HOLD", "POSITION_OPEN_STOP_TARGET_AND_THESIS_MONITORED"
        _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
    return scenarios.strict_dumps({"request": ent, "events": events})


def _cycle_state(files_dir):
    try:
        with open(os.path.join(files_dir, CYCLE_STATE_FILE), "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) and isinstance(doc.get("last_now_ms"), int) else None
    except (OSError, ValueError):
        return None


def _safe_diagnostic_alternatives(value):
    """Display-only evidence must never prevent the decision card from saving."""
    if not isinstance(value, dict):
        return None
    try:
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=True)
        if len(encoded) > 32768:
            return None
        return json.loads(encoded)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None


def cycle(files_dir, settings, now_ms, *, calendar=None, quote_capture=None, execution_clock=None, yield_scan_lock=False, defer_live_admission=False):
    """One poll tick for the whole BNF Paper lifecycle: recover, manage open plans (closing paired when a managed
    trigger fires and valid quotes exist), take ONE fresh decision, optionally admit it, journal every state change to
    the durable outbox, and write the single card the Trade screen renders."""
    calendar = calendar or ev_v12_calendar.DEFAULT_CALENDAR
    settings = settings if isinstance(settings, dict) else {}
    recover_pending_admission_outbox(files_dir, now_ms)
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
    if yield_scan_lock:
        import bnf_owner_scope_v1 as scope
        # No plan, request or card read before this snapshot may be committed if
        # a newer independent monitor/admission or account transition occurred.
        def authority_stamp():
            return tuple(device.file_stamp(os.path.join(files_dir, name)) for name in (
                os.path.join(plans.STATE_DIR_NAME, plans.DOC), CARD_FILE, CYCLE_STATE_FILE,
                "bnf_admit_requests_v1.json", "bnf_close_requests_v1.json"))
        def owner_stamp():
            return (scope._read(files_dir), device.file_stamp(os.path.join(files_dir, scope.BINDING)),
                    os.path.lexists(os.path.join(files_dir, scope.JOURNAL)))
        before_owner, before_authority = owner_stamp(), authority_stamp()
        if before_owner[2]:
            return {"status": "OWNER_SWITCH_PENDING", "events": []}
        _lifecycle_cycle_lock.release()
        try:
            with budget.work_budget(CAPTURE_SCAN_BUDGET_S):
                cap = device.read_records(files_dir, now_ms, checkpoint=budget.check)
        except budget.BudgetExceeded as exceeded:
            return {"status": "CAPTURE_SCAN_BUDGET_EXCEEDED", "stage": exceeded.stage, "events": []}
        finally:
            _lifecycle_cycle_lock.acquire()
        if owner_stamp() != before_owner:
            return {"status": "OWNER_CHANGED_DURING_CAPTURE_SCAN", "events": []}
        if authority_stamp() != before_authority:
            return {"status": "POSITION_CHANGED_DURING_CAPTURE_SCAN", "events": []}
    else:
        cap = device.read_records(files_dir, now_ms)
    quotes_source = _quotes_source(cap)
    artifacts, _ = (load_artifacts_with_meta(files_dir,session_date,calendar,now_ms=now_ms)[:2]
                    if _candidate_mode(settings) else load_artifacts(files_dir,session_date))

    overview = plans.plan_overview(store) if os.path.isdir(store) else []
    recovered = plans.recover(store, now_ms=now_ms) if overview else None
    continuation_superseded = False
    if yield_scan_lock:
        import bnf_owner_scope_v1 as scope
        initial_owner = scope._read(files_dir)
    for plan in overview:
        if plan["status"] in plans.HELD_STATES:
            action = _manage_plan(files_dir, plan, settings, cap["records"], quotes_source, artifacts,
                                  now_ms, calendar, events, yield_forecast_lock=yield_scan_lock, execution_clock=execution_clock)
            if yield_scan_lock and scope._read(files_dir) != initial_owner:
                return {"status":"OWNER_CHANGED_DURING_CONTINUATION","events":[]}
            continuation_superseded |= action.get("action") == "SUPERSEDED"
            actions.append(action)


    # Existing positions above retain independent exit monitoring. New decisions, their
    # admission checks and their evidence share the same immutable poll inputs.
    if quote_capture is not None:
        cap = _decision_captures(cap, quote_capture, now_ms)
        quotes_source = _quotes_source(cap)
    if yield_scan_lock:
        # The single scan mutex remains held by the bridge. Only release the
        # lifecycle mutex across the read-only recommendation computation.
        # A concurrent protection tick may close a position while we price.
        import bnf_owner_scope_v1 as scope
        def exposure():
            overview = plans.plan_overview(store) if os.path.isdir(store) else []
            return [(p["plan_id"], p["status"], p["reserved_capital_rupees"])
                    for p in overview]
        before_owner, before_exposure = scope._read(files_dir), exposure()
        _lifecycle_cycle_lock.release()
        try:
            result = poll(files_dir, settings, now_ms, calendar=calendar, cap=cap)
        finally:
            _lifecycle_cycle_lock.acquire()
        if scope._read(files_dir) != before_owner:
            return {"status": "OWNER_CHANGED_DURING_SCAN", "events": []}
        if exposure() != before_exposure or continuation_superseded:
            # Discard stale ranking/admission inputs but preserve the fact that
            # pricing was attempted. No pending requests are processed against
            # a signature from the obsolete exposure snapshot.
            why = "POSITION_CHANGED_DURING_SCAN"
            rejected = plans.build_decision(
                {"version": projection.VERSION, "authority": "RESEARCH_ONLY",
                 "action": "WAIT", "chosen": None,
                 "n_candidates": result["decision"]["review"].get("n_candidates", 0),
                 "n_eligible": 0, "candidates": [], "binding_refusal_counts": {why: 1},
                 "horizon_refusals": {}, "omitted_structures": [], "expiry_eligibility": {},
                 "policy": dict(selector.POLICY), "budgets": selector.unset_budgets(),
                 "model_notes": dict({"evaluation": why}, **(
                     {"recommendation_policy": experimental.provenance()}
                     if "experimental_paper_comparison" in result["counts"] else {}))},
                cutoff_ms=now_ms, session_date=session_date)
            result["decision"] = rejected
            result["card"] = dict(rejected["trade_card"], as_of_ms=now_ms,
                                  decision_hash=rejected["decision_hash"], why=[why],
                                  binding_reason=why)
            comparison = result["counts"].get("experimental_paper_comparison")
            if comparison is not None:
                comparison["status"] = "SUPERSEDED_SCAN_COUNTERFACTUAL_ONLY"
                comparison["committed_recommendation"] = {"action": "WAIT",
                    "decision_id": rejected["decision_id"], "decision_hash": rejected["decision_hash"]}
                result["card"]["recommendation_policy"] = experimental.provenance()
            result["counts"]["scan_commit_refusal"] = why
            # Retain latest protection result for presentation.
            latest = _read_json(card_path(files_dir)) or {}
            superseded = [a for a in actions if a.get("action") == "SUPERSEDED"]
            actions = latest.get("position_actions") or actions
            result["margin_targets"] = []
            # Retain the forecast alternatives for counterfactual scoring on
            # a WAIT day. Evidence tags them as diagnostic, not admission.
            result["counts"]["alternatives_diagnostic_only"] = True
            result["counts"]["superseded_continuation"] = superseded
            stale_scan = True
        else:
            stale_scan = False
    else:
        result = poll(files_dir, settings, now_ms, calendar=calendar, cap=cap)
        stale_scan = False
    decision = result["decision"]
    closing = [a for a in actions if a.get("action") in ("EXIT", "EXIT_PENDING")]
    enter = decision["action"] == "ENTER"
    current_sig = decision_legs_signature(decision) if enter else None
    admission = None
    if enter:
        persist_decision(files_dir, decision)
        outbox.enqueue(files_dir, "decision", decision["decision_id"], decision, now_ms)
        events.append("decision:" + decision["decision_id"])
    # A forecast cutoff is not an execution timestamp. The live bridge rechecks freshness and
    # decision expiry at the actual admission time, not the earlier pricing timestamp.
    admit_ms = max(now_ms, int(execution_clock())) if execution_clock else now_ms
    # A pending tap is retried only while the recommendation still has the tapped legs; otherwise it expires. It can
    # never admit any decision other than the one it was bound to.
    pending_refresh = []
    def retry_admission(dec, now):
        if defer_live_admission:
            return {"status":"REFUSED","reason":"ADMISSION_EVIDENCE_INVALID:POST_SCAN_EXACT_QUOTES_REQUIRED"}
        return _admit_decision(files_dir, settings, dec, quotes_source, now, calendar, events)
    for ent in ([] if stale_scan else admit_req.process_pending(
            files_dir, admit_ms, load_decision=lambda d: load_decision(files_dir, d), current_signature=current_sig,
            admit_fn=retry_admission, allow_automatic=settings.get("auto_admit_paper_entries") is True)):
        if (defer_live_admission and ent["status"] == admit_req.PENDING
                and (ent.get("source") != "AUTO" or settings.get("auto_admit_paper_entries") is True)):
            pending_refresh.append(ent["decision_id"])
        events.append("admit_request:%s:%s" % (ent["decision_id"], ent["status"]))
    if enter:
        wants = settings.get("auto_admit_paper_entries") is True
        if closing:
            # The decision was priced on the same quotes that just triggered an exit; the next fresh poll decides.
            admission = {"status": "REFUSED", "reason": "EXIT_IN_PROGRESS_THIS_CYCLE"}
        elif not wants:
            admission = {"status": "NOT_REQUESTED", "reason": "AUTO_ADMIT_OFF_TAP_REQUIRED"}
        elif defer_live_admission:
            admission = {"status":"FRESH_QUOTE_REQUIRED","reason":"POST_SCAN_EXACT_CONTRACT_REFRESH"}
        else:
            admission = _admit_decision(files_dir, settings, decision, quotes_source, admit_ms, calendar, events)
    sync_lifecycle_events(files_dir, now_ms)            # every settlement transition reaches the remote record (derived from durable state)
    after, positions = _positions_view(files_dir)
    # Read-only research outlook after the authoritative lifecycle management.
    from bnf_held_projection_view_v1 import held_view
    for position in positions:
        if position.get("status") != "OPEN":
            continue
        try:
            position["research_projection"] = held_view(files_dir, position, session_date, now_ms)
        except Exception:
            position["research_projection"] = {"status":"UNAVAILABLE","scope":"RESEARCH_ONLY"}
    open_now = [p for p in after if p["status"] in plans.HELD_STATES]

    exiting = [a for a in actions if a.get("action") in ("EXIT", "EXIT_PENDING")]
    awaiting = [p for p in after if p["status"] == "SETTLEMENT_PENDING"]
    if awaiting:
        state, reason = "SETTLEMENT", "AWAITING_OFFICIAL_SETTLEMENT_VALUE"
    elif exiting:
        state, reason = "EXIT", exiting[0].get("trigger") or exiting[0].get("action")
    elif open_now:
        state, reason = "HOLD", "POSITION_OPEN_STOP_TARGET_AND_THESIS_MONITORED"
    else:
        state, reason = decision["action"], None
    card = dict(result["card"], state=state, state_reason=reason, admission=admission, positions=positions,
                position_actions=actions, last_request=_last_request(files_dir),
                capital=capital_state(settings, after, now_ms), sync=outbox.status(files_dir, now_ms))
    # At most three existing journal alternatives are shown as diagnostics,
    # never as admissions. Do not present an obsolete scan as this decision.
    if decision['action'] == 'WAIT' and not stale_scan:
        alternatives = _safe_diagnostic_alternatives(result.get('alternatives'))
        if alternatives is not None:
            card['diagnostic_alternatives'] = alternatives
    latest = _read_json(card_path(files_dir)) or {}
    latest_monitor = latest.get("position_monitor")
    if isinstance(latest_monitor, dict) and latest_monitor.get("as_of_ms", 0) > now_ms:
        card["position_monitor"] = latest_monitor
        card["position_actions"] = latest.get("position_actions") or actions
    _atomic_write(os.path.join(files_dir, MARGIN_TARGETS_FILE),
                  scenarios.strict_dumps({"version": VERSION, "as_of_ms": now_ms, "targets": result.get("margin_targets", [])}))
    # Keep actual origin, completion, and priced rows independently of the
    # displayed WAIT/ENTER/HOLD state, replay and admission refresh.
    predicted = result.get("premium_projections", [])
    by_expiry = {}
    for row in predicted:
        expiry, horizon = row.get("expiry"), row.get("horizon")
        if isinstance(expiry, str) and isinstance(horizon, str):
            hs = by_expiry.setdefault(expiry, {})
            hs[horizon] = hs.get(horizon, 0) + 1
    finished_ms = max(now_ms, int(execution_clock())) if execution_clock else now_ms
    reason = (card.get("why") or ["NO_PRICEABLE_PROJECTION"])[0] if not predicted else None
    late_receipt=None
    if "late_session_research" in result["counts"]:
        from bnf_late_slot_review_v1 import finalize as late_finalize, summary as late_summary
        late_receipt=late_finalize(result["counts"]["late_session_research"],finished_ms)
        card["late_session_research"]=late_summary(late_receipt)
        result["counts"]["late_session_research"]=late_receipt
    tmp = card_path(files_dir) + ".tmp"
    os.makedirs(files_dir, exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps(card))
    os.replace(tmp, card_path(files_dir))
    forecast_evidence = {"origin_ms": now_ms, "completed_ms": finished_ms,
                         "projected": len(predicted), "by_expiry_horizon": by_expiry,
                         "coverage": result["counts"].get("forecast_coverage"),
                         "status": "SUPERSEDED" if stale_scan else ("GENERATED" if predicted else "REFUSED"),
                         "reason": reason}
    # Retain the receipt in the immutable poll evidence even if Android dies
    # before its separate scheduled-slot observation can be staged.
    if late_receipt is not None:
        forecast_evidence["late_research"]=late_summary(late_receipt)
    result["counts"]["forecast_evidence"] = forecast_evidence
    out = {"version": VERSION, "card": card, "decision_id": decision["decision_id"], "events": events,
           "actions": actions, "recovered": recovered, "counts": result["counts"],
           "missing_inputs": result["missing_inputs"], "outbox_pending": len(outbox.pending(files_dir)["rows"]),
           "forecast_evidence": forecast_evidence}
    if defer_live_admission:
        import bnf_owner_scope_v1 as scope
        out["admission_refresh"] = {"owner":scope.current_owner(files_dir),
            "pending_ids": pending_refresh if not stale_scan and not closing else [],
            "auto_decision_id": decision["decision_id"] if (admission or {}).get("status")=="FRESH_QUOTE_REQUIRED" else None}
    if "_candidate_audit_review" in result:
        try:
            from bnf_candidate_audit_v2 import record as record_review_audit
            import bnf_owner_scope_v1 as audit_scope
            receipt = record_review_audit(files_dir, result["_candidate_audit_review"],
                committed_decision_id=decision["decision_id"], superseded=stale_scan,
                owner_id=audit_scope.current_owner(files_dir))
            result["counts"]["candidate_audit_review"] = receipt
        except Exception as exc:
            result["counts"]["candidate_audit_review"] = "FAILED_" + type(exc).__name__
    try:
        poll_evidence.record(files_dir, session_date, now_ms, card, result['counts'], decision,
                             alternatives=result.get("alternatives"), captures=quotes_source)
        out['evidence_status'] = 'RECORDED'
    except Exception as exc:
        out['evidence_status'] = 'FAILED_' + type(exc).__name__
        print('BNF_POLL_EVIDENCE_FAILED:', type(exc).__name__)
    try:
        import bnf_display_v1
        bnf_display_v1.write_status(files_dir, session_date, now_ms, card, result["counts"], out["evidence_status"],
                                    admit_req.all_entries(files_dir), review_outcomes(files_dir, session_date))
    except Exception as exc:
        print("BNF_DISPLAY_STATUS_FAILED:", type(exc).__name__)
    state_tmp = os.path.join(files_dir, CYCLE_STATE_FILE + ".tmp")
    with open(state_tmp, "w", encoding="utf-8") as fh:
        fh.write(scenarios.strict_dumps({"last_now_ms": now_ms, "result": out}))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(state_tmp, os.path.join(files_dir, CYCLE_STATE_FILE))
    return out


# Only this native authority may commit the five-minute cycle and fast position check.
# No new recommendation or admission is generated by a targeted tick.
import threading as _authority_threading
_lifecycle_cycle_lock = _authority_threading.Lock()
_market_scan_lock = _authority_threading.Lock()


def position_monitor_targets_json(files_dir):
    import bnf_owner_scope_v1 as scope
    store = store_dir(files_dir)
    overview = plans.plan_overview(store) if os.path.isdir(store) else []
    held = [p for p in overview if p["status"] in plans.HELD_STATES]
    keys = sorted({k for p in held if p["status"] in plans.OPEN_STATES for k in p["instrument_keys"]})
    return scenarios.strict_dumps({"owner": scope.current_owner(files_dir), "keys": keys, "held": len(held),
                                   "plan_ids": [p["plan_id"] for p in held if p["status"] in plans.OPEN_STATES]})


def position_monitor_stream_targets_json(files_dir, requested_ms):
    """Read-only hints for native streaming. Fee coefficients are derived from the
    current canonical dated calculation; no copied rate table or new authority.
    A missing/unpriceable descriptor does NOT suppress exact-REST protection."""
    import time
    import bnf_owner_scope_v1 as scope
    now_ms = time.time_ns() // 1_000_000
    if now_ms < int(requested_ms):
        raise ValueError("LIVE_CLOCK_REGRESSED")
    store = store_dir(files_dir)
    held = [p for p in (plans.plan_overview(store) if os.path.isdir(store) else [])
            if p["status"] in plans.HELD_STATES]
    keys = sorted({k for p in held if p["status"] in plans.OPEN_STATES for k in p["instrument_keys"]})
    day = market.ms_to_ist(now_ms).date().isoformat()
    stream_plans, unavailable = [], []
    for p in held:
        if p["status"] not in plans.OPEN_STATES:
            continue
        if market.execution_window_refusal(p["expiry"], now_ms):
            unavailable.append({"plan_id": p["plan_id"], "reason": "OUTSIDE_EXECUTION_WINDOW"})
            continue
        try:
            count, units = len(p["legs"]), p["units"]
            fee = ev_v12_fees.prepare_one_side_fee(count, units, day)
            fixed = fee(0., 0.)
            sell, buy = fee(1., 0.) - fixed, fee(0., 1.) - fixed
            stream_plans.append({k: p[k] for k in ("plan_id", "units", "legs", "entry_fee_rupees",
                                "planned_stop_rupees", "planned_target_rupees")} |
                                {"fee_fixed": fixed, "fee_sell_per_point": sell, "fee_buy_per_point": buy})
        except (ValueError, TypeError, KeyError) as exc:
            unavailable.append({"plan_id": p["plan_id"], "reason": "STREAM_FEE_OR_PLAN_UNAVAILABLE:" + type(exc).__name__})
    return scenarios.strict_dumps({"owner": scope.current_owner(files_dir), "keys": keys, "held": len(held),
        "stream_plans": stream_plans, "unavailable": unavailable, "as_of_ms": now_ms,
        "basis": "STREAM_HINT_ONLY_REST_CONFIRMATION_REQUIRED"})


def position_monitor_json(files_dir, settings_json, now_ms, capture_ids_json, expected_owner_json):
    """Exact receipt-only, protection-only; does not scan, rank, train or admit.
    Missing fresh quotes leave exits pending, never substitute an older book.
    """
    import bnf_owner_scope_v1 as scope
    if not _lifecycle_cycle_lock.acquire(blocking=False):
        return scenarios.strict_dumps({"status": "AUTHORITY_BUSY_RETRY", "events": []})
    try:
        if scope.current_owner(files_dir) != json.loads(expected_owner_json):
            return scenarios.strict_dumps({"status": "OWNER_CHANGED", "events": []})
        settings = json.loads(settings_json or "{}")
        ids = json.loads(capture_ids_json)
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ValueError("TARGET_CAPTURE_IDS_INVALID")
        store = store_dir(files_dir)
        overview = plans.plan_overview(store) if os.path.isdir(store) else []
        held = [p for p in overview if p["status"] in plans.HELD_STATES]
        if not held:
            return scenarios.strict_dumps({"status": "NO_POSITION", "events": []})
        cap = device.read_records(files_dir, now_ms, capture_ids=ids)
        records = [r for r in cap["records"] if r["meta"]["endpoint"] == device.QUOTE_ENDPOINT]
        qs = _quotes_source({"records": records})
        calendar = ev_v12_calendar.DEFAULT_CALENDAR
        events, actions = [], []
        # Only at a due deadline does the existing settlement choice need its forecast inputs.
        artifacts = {}
        if any(p["status"] in plans.OPEN_STATES and now_ms >= p["deadline_ms"] for p in held):
            day = market.ms_to_ist(now_ms).date().isoformat()
            artifacts, _ = (load_artifacts_with_meta(files_dir, day, calendar, now_ms=now_ms)[:2]
                            if _candidate_mode(settings) else load_artifacts(files_dir, day))
        for plan in held:
            actions.append(_manage_plan(files_dir, plan, settings, records, qs, artifacts,
                                        now_ms, calendar, events, protection_only=True))
        sync_lifecycle_events(files_dir, now_ms)
        refresh_card_after_transition(files_dir, now_ms)
        # A HOLD without executable quotes is an unobserved position, not a
        # successful protection check. Owner-requested manual confirmation is
        # separate from quote failure. Do not retry closed/settlement-only plans.
        failures = [a for a in actions if
                    a.get("action") == "MONITOR_ERROR" or
                    (a.get("action") in ("HOLD", "EXIT_PENDING") and
                     a.get("close_now_net_rupees") is None) or
                    (a.get("action") == "EXIT" and
                     a.get("close", {}).get("status") not in ("CLOSED", "ALREADY_CLOSED") and
                     not a.get("exit_awaiting"))]
        monitor_status = "MONITOR_FAILED_RETRY" if failures else "MONITORED"
        card = _read_json(card_path(files_dir))
        if isinstance(card, dict) and card:
            card["position_actions"] = actions
            card["position_monitor"] = {"as_of_ms": now_ms, "capture_ids": [r["meta"]["capture_id"] for r in records],
                                        "mode": "TARGETED_PROTECTION_ONLY", "status": monitor_status,
                                        "failed_plan_ids": [a["plan_id"] for a in failures]}
            if any(a.get("action") == "SETTLEMENT_PENDING" for a in actions):
                card["state"], card["state_reason"] = "SETTLEMENT", "AWAITING_OFFICIAL_SETTLEMENT_VALUE"
            elif any(a.get("action") in ("EXIT", "EXIT_PENDING") for a in actions):
                card["state"], card["state_reason"] = "EXIT", next(a.get("trigger") or a.get("action") for a in actions
                    if a.get("action") in ("EXIT", "EXIT_PENDING"))
            _atomic_write(card_path(files_dir), scenarios.strict_dumps(card))
        return scenarios.strict_dumps({"status": monitor_status, "actions": actions, "events": events,
            "capture_ids": [r["meta"]["capture_id"] for r in records], "capture_skips": cap["skipped"]})
    finally:
        _lifecycle_cycle_lock.release()


def position_monitor_live_json(files_dir, settings_json, requested_ms, capture_ids_json, expected_owner_json):
    import time
    now = time.time_ns() // 1_000_000
    if now < int(requested_ms):
        raise ValueError("LIVE_CLOCK_REGRESSED")
    return position_monitor_json(files_dir, settings_json, now, capture_ids_json, expected_owner_json)


def cycle_json(files_dir, settings_json, now_ms, quote_capture=None):
    """JSON bridge the Android poll calls once per tick. A malformed settings string is treated as no settings."""
    try:
        settings = json.loads(settings_json) if settings_json else {}
    except (TypeError, ValueError):
        settings = {}
    with _market_scan_lock, _lifecycle_cycle_lock:
        return scenarios.strict_dumps(cycle(files_dir, settings, now_ms, quote_capture=quote_capture,
                                            yield_scan_lock=True))


def cycle_live_json(files_dir, settings_json, requested_ms, quote_capture,
                    slot_start_ms=None, slot_end_ms=None):
    """Live cutoff is acquired after waiting for authority. A bounded native
    slot cannot issue from another slot. A durable generated result can be
    recovered without pricing/admitting/notifying again after process death."""
    import time
    wall = lambda: time.time_ns() // 1_000_000
    bounded = slot_start_ms is not None or slot_end_ms is not None
    with _market_scan_lock, _lifecycle_cycle_lock:
        now_ms = wall()
        if now_ms < int(requested_ms):
            raise ValueError("LIVE_CLOCK_REGRESSED")
        settings = json.loads(settings_json or "{}")
        if bounded:
            if (type(slot_start_ms) is not int or type(slot_end_ms) is not int
                    or not 0 < slot_end_ms-slot_start_ms <= 300_000
                    or not slot_start_ms <= now_ms < slot_end_ms):
                return scenarios.strict_dumps({"status": "ORIGIN_OUTSIDE_DISPATCH_SLOT", "events": []})
            previous = _cycle_state(files_dir)
            last = (previous or {}).get("result", {})
            ev = last.get("forecast_evidence", {})
            if (ev.get("status") == "GENERATED" and type(ev.get("origin_ms")) is int
                    and slot_start_ms <= ev["origin_ms"] < slot_end_ms
                    and type(ev.get("projected")) is int and ev["projected"] > 0) or (
                    ev.get("status")=="REFUSED" and type(ev.get("origin_ms")) is int
                    and slot_start_ms<=ev["origin_ms"]<slot_end_ms
                    and (ev.get("late_research") or {}).get("status")=="BASELINE_GENERATED"
                    and last.get("evidence_status")=="RECORDED"):
                # Owner switch moves the cycle journal with the owner's state.
                return scenarios.strict_dumps(dict(last, events=[], replayed=True, stale_tick=False))
            # Reserve the broad capture-scan deadline and a small commit margin;
            # cooperative budgets cannot preempt a blocked system call.
            headroom = (slot_end_ms - now_ms) / 1000 - CAPTURE_SCAN_BUDGET_S - 1
            if headroom <= 0:
                return scenarios.strict_dumps({"status": "SLOT_HEADROOM_EXHAUSTED", "events": []})
            b = settings.get("work_budget_s", DEFAULT_WORK_BUDGET_S)
            if not isinstance(b, (int, float)) or isinstance(b, bool) or not 0 < b < 3600:
                b = DEFAULT_WORK_BUDGET_S
            settings["work_budget_s"] = min(b, headroom)
        result = cycle(files_dir, settings, now_ms, quote_capture=quote_capture,
                       execution_clock=wall, yield_scan_lock=True, defer_live_admission=True)
        if bounded and wall() >= slot_end_ms:
            # Never auto-admit a new recommendation delivered after its slot.
            # Independent position protection/manual Paper are not gated.
            refresh = result.get("admission_refresh")
            if isinstance(refresh, dict):
                refresh["auto_decision_id"] = None
        return scenarios.strict_dumps(result)


def auto_admit_register_live_json(files_dir, settings_json, decision_id, legs_signature, expected_owner_json, requested_ms):
    import bnf_owner_scope_v1 as scope
    import time
    with _lifecycle_cycle_lock:
        now = time.time_ns() // 1_000_000
        settings = json.loads(settings_json or "{}")
        card = _read_json(card_path(files_dir)) or {}
        if (now < int(requested_ms) or scope.current_owner(files_dir) != json.loads(expected_owner_json)
                or settings.get("auto_admit_paper_entries") is not True
                or card.get("action") != "ENTER" or card.get("decision_id") != decision_id
                or card.get("state") in ("EXIT","SETTLEMENT")
                or card.get("legs_signature") != legs_signature):
            return scenarios.strict_dumps({"request":{"status":"SKIPPED","reason":"AUTO_ADMIT_CONTEXT_CHANGED"}})
        return admit_register_json(files_dir, scenarios.strict_dumps(
            {"decision_id":decision_id,"legs_signature":legs_signature}), now, source="AUTO")


def admit_process_live_json(files_dir, settings_json, decision_id, requested_ms, capture_ids_json, expected_owner_json):
    import bnf_owner_scope_v1 as scope
    import time
    with _lifecycle_cycle_lock:
        now = time.time_ns() // 1_000_000
        if now < int(requested_ms) or scope.current_owner(files_dir) != json.loads(expected_owner_json):
            return scenarios.strict_dumps({"request":{"status":"SKIPPED","reason":"ADMISSION_CONTEXT_CHANGED"},"events":[]})
        return admit_process_json(files_dir, settings_json, decision_id, now, capture_ids_json)


def margin_targets_json(files_dir):
    """Candidates the app should fetch a hedged broker margin quote for before the next poll."""
    return scenarios.strict_dumps(margin_targets(files_dir))


# ----------------------------------------------------------------------------- artifact installation (phone side)
BUNDLE_FORMAT = "bnf_artifact_bundle_v1"
BUNDLE_FORMAT_V2 = "bnf_artifact_bundle_v2"


def _bundle_canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def install_artifact_bundle_json(files_dir, bundle_json, now_ms, expected_session=None):
    """Install a dated forecast artifact bundle produced off-phone (tools/bnf_artifact_producer.py). Everything is
    re-verified HERE, on the device. Two formats:
      bnf_artifact_bundle_v2: the artifacts travel as a raw JSON string `payload` whose SHA-256 `payload_sha256` is
        checked over its exact bytes (no parse-and-reserialise step can alter it), then each artifact's own seal
        (v2 numeric-normalised, or legacy v1) and causality are verified.
      bnf_artifact_bundle_v1: legacy; `artifacts_sha256` over a re-serialised canonical form (only valid when the bytes
        reached Python unmodified).
    A dated publication request validates its requested session and every artifact before changing the file.
    The legacy import path still supports importing the valid subset of a bundle."""
    def out(**kw):
        return scenarios.strict_dumps(dict({"installed": [], "rejected": {}}, **kw))
    try:
        b = json.loads(bundle_json)
    except (TypeError, ValueError):
        return out(error="BUNDLE_NOT_JSON")
    fmt = b.get("format") if isinstance(b, dict) else None
    if fmt not in (BUNDLE_FORMAT, BUNDLE_FORMAT_V2):
        return out(error="BUNDLE_FORMAT_UNSUPPORTED")
    session = b.get("session_date")
    if not isinstance(session, str):
        return out(error="BUNDLE_FIELDS_INVALID")
    if expected_session is not None and session != expected_session:
        return out(error="BUNDLE_SESSION_MISMATCH")
    if fmt == BUNDLE_FORMAT_V2:
        payload = b.get("payload")
        if not isinstance(payload, str) or hashlib.sha256(payload.encode()).hexdigest() != b.get("payload_sha256"):
            return out(error="BUNDLE_HASH_MISMATCH")
        try:
            decoded_payload = json.loads(payload)
            arts = decoded_payload["artifacts"]
        except (ValueError, KeyError, TypeError):
            return out(error="BUNDLE_PAYLOAD_INVALID")
        sha = b["payload_sha256"]
    else:
        arts = b.get("artifacts")
        if not isinstance(arts, dict):
            return out(error="BUNDLE_FIELDS_INVALID")
        if hashlib.sha256(_bundle_canon(arts).encode()).hexdigest() != b.get("artifacts_sha256"):
            return out(error="BUNDLE_HASH_MISMATCH")
        sha = b.get("artifacts_sha256")
    if not isinstance(arts, dict):
        return out(error="BUNDLE_FIELDS_INVALID")
    try:
        day = datetime.fromisoformat(session).date()
        if day.isoformat() != session:
            return out(error="BUNDLE_SESSION_INVALID")
        today = market.ms_to_ist(now_ms).date()
        open_ms = market.ist_to_ms(market.ms_to_ist(now_ms).replace(
            year=day.year, month=day.month, day=day.day, hour=9, minute=15, second=0, microsecond=0))
    except (ValueError, TypeError):
        return out(error="BUNDLE_SESSION_INVALID")
    if day < today:
        return out(error="BUNDLE_SESSION_IN_THE_PAST")
    produced = b.get("produced_ms")
    if not isinstance(produced, int) or isinstance(produced, bool) or produced > now_ms:
        return out(error="BUNDLE_PRODUCED_IN_THE_FUTURE_OR_UNDATED")
    good, rejected = {}, {}
    for expiry, horizons in arts.items():
        if not isinstance(horizons, dict):
            rejected[str(expiry)] = "EXPIRY_BLOCK_INVALID"
            continue
        for name, art in horizons.items():
            try:
                if art.get("status") != "OK":
                    raise ValueError("ARTIFACT_STATUS_" + str(art.get("status")))
                if art.get("expiry") not in (None, expiry):
                    raise ValueError("ARTIFACT_EXPIRY_MISMATCH")
                if art.get("session_date") not in (None, session):
                    raise ValueError("ARTIFACT_SESSION_MISMATCH")
                scenarios.validate_artifact(art, cutoff_ms=open_ms, horizon_name=name)
                good.setdefault(expiry, {})[name] = art
            except (forecast.EvidenceError, ValueError, KeyError, TypeError, AttributeError) as error:
                rejected["%s/%s" % (expiry, name)] = str(error)[:120]
    if not good:
        return out(error="NO_VALID_ARTIFACT", rejected=rejected)
    if expected_session is not None and rejected:
        return out(error="BUNDLE_REJECTED_ARTIFACTS", rejected=rejected)
    meta = {"bundle_format": fmt, "payload_sha256": sha, "produced_ms": produced, "producer": b.get("producer"),
            "has_rejected_artifacts": bool(rejected),
            "training_cutoff_ms": b.get("training_cutoff_ms"), "installed_ms": now_ms,
            "overnight": b.get("overnight")}
    if fmt == BUNDLE_FORMAT_V2 and "research_forecast" in decoded_payload:
        from bnf_research_forecast_view import validate
        try:
            meta["research_forecast"] = validate(decoded_payload["research_forecast"], session, produced)
        except (TypeError, KeyError, OverflowError, ValueError, OSError):
            meta["research_forecast_status"] = "INVALID_OPTIONAL_PROJECTION"
    write_artifacts(files_dir, session, good,
                    provenance="BUNDLE:%s:%s:produced_ms=%d:installed_ms=%d" % (b.get("producer"), str(sha)[:16], produced, now_ms),
                    meta=meta)
    return out(installed=sorted("%s/%s" % (e, n) for e, hs in good.items() for n in hs), rejected=rejected,
               session_date=session, artifacts_sha256=sha)


def artifacts_installed(files_dir, session_date):
    """Whether a complete bundle dated for this session is installed. Pricing can still use older fits."""
    try:
        if datetime.fromisoformat(session_date).date().isoformat() != session_date:
            return False
    except (TypeError, ValueError):
        return False
    doc = _read_artifact_doc(artifact_path(files_dir, session_date))
    if doc is None or doc["session_date"] != session_date:
        return False
    meta = doc.get("meta")
    if isinstance(meta, dict) and meta.get("has_rejected_artifacts"):
        return False
    return any(isinstance(models, dict) and models for models in doc["artifacts"].values())


def ingest_settlement_value_json(files_dir, value_json, now_ms):
    """Record the exchange's OFFICIAL final settlement value (see bnf_expiry_v1). Booking happens on the next poll."""
    return expiry.ingest_settlement_value_json(files_dir, value_json, now_ms)


def install_research_projection_json(files_dir, projection_json, now_ms, expected_session):
    from bnf_rolling_projection_v1 import install
    return scenarios.strict_dumps(install(files_dir, projection_json, now_ms, expected_session))


def install_joint_projection_json(files_dir, projection_json, now_ms, expected_session):
    from bnf_joint_cache_v1 import install
    return json.dumps(install(files_dir, projection_json, expected_session, now_ms), allow_nan=False)
