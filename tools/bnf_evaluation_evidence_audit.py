"""Offline audit of owner-authorized immutable evaluation checkpoint exports.

Cloud receipt integrity is not proof that outcome rows exist or that a model was
trained, validated or profitable. Never infer completion from missing receipts.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/src/main/python"))
import bnf_raw_training_panel_v1 as raw
import evaluation_run_ledger as ledger
import ev_v12_calendar as cal

SCHEMA = "mr.evaluation_run_receipt.v1"
ENDPOINT = "/evaluation-run"
require = raw.require


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verified_checkpoint(row, owner, cutoff):
    day, start, received, seen, doc = raw.verify_envelope(row, owner, cutoff, final_report=True)
    require(row.get("source") == "market_radar" and row.get("endpoint") == ENDPOINT, "ENDPOINT_INVALID")
    require(row.get("first_seen_authority") == raw.SERVER_CLOCK_MARKER, "SERVER_CLOCK_UNVERIFIED")
    require(doc.get("schema") == SCHEMA and doc.get("event") == "evaluation_run_checkpoint" and
            doc.get("owner_id") == owner and doc.get("session_date") == day.isoformat(), "CHECKPOINT_IDENTITY")
    require(type(doc.get("observed_ms")) is int and doc["observed_ms"] == int(start.timestamp()*1000)
            and start == received, "CHECKPOINT_CLOCK")
    text = doc.get("run_text")
    require(isinstance(text, str) and len(text.encode("utf-8")) <= 2*1024*1024, "CHECKPOINT_BODY")
    require(doc.get("run_sha256") == digest(text), "CHECKPOINT_HASH")
    prev = doc.get("previous_run_sha256")
    require("previous_run_sha256" in doc and (prev is None or isinstance(prev, str) and raw.SHA.fullmatch(prev))
            and prev != doc["run_sha256"], "CHECKPOINT_LINEAGE")
    run = raw.json_object(text.encode("utf-8"))
    require(run.get("evidence_owner_id") == owner and run.get("session_date") == day.isoformat()
            and run.get("ledger_contract_version") == ledger.LEDGER_CONTRACT_VERSION, "RUN_IDENTITY")
    keys = ("scope", "policy_label_contract", "input_manifest_hash", "evaluator_version")
    require(all(isinstance(run.get(k), str) and run[k] for k in keys) and
            raw.SHA.fullmatch(run["input_manifest_hash"]), "RUN_IDENTITY")
    manifest_text = doc.get("manifest_text")
    require(isinstance(manifest_text,str) and digest(manifest_text)==run["input_manifest_hash"] and
            raw.json_object(manifest_text.encode("utf-8"))==run.get("input_manifest"), "INPUT_MANIFEST_HASH")
    expected_id = ledger.build_run_identity(session_date=day.isoformat(), **{k: run[k] for k in keys})
    require(run.get("run_id") == doc.get("run_id") == expected_id, "RUN_IDENTITY")
    stages = run.get("stages")
    require(isinstance(stages, dict) and all(isinstance(stages.get(k), dict) and
            stages[k].get("state") in ledger.STAGE_STATES for k in ledger.STAGE_ORDER), "RUN_STAGES")
    sets = {}
    for k in ("expected", "persisted", "nonlabelable", "missing"):
        ids = run.get(k+"_identity_ids")
        require(isinstance(ids, list) and all(isinstance(x, str) and x for x in ids)
                and len(ids) == len(set(ids)) and type(run.get(k+"_identity_count")) is int
                and run[k+"_identity_count"] == len(ids), "RUN_IDENTITY_SET")
        sets[k] = set(ids)
    require(sets["missing"] == sets["expected"]-sets["persisted"]-sets["nonlabelable"], "RUN_MISSING_SET")
    labels = bool(sets["expected"]) and not sets["missing"] and stages["outcome_persistence"]["state"] == "verified"
    ready = labels and all(stages[k]["state"] in ledger.COMPLETION_OK_STATES for k in ledger.STAGE_ORDER)
    for key, value in (("labels_saved", labels), ("evidence_ready", ready)):
        require(run.get(key) is value, "RUN_COMPLETION_FLAG_MISMATCH")
    # These fields are claims only. They cannot confer training or publishing authority.
    return dict(session_date=day.isoformat(), run_id=expected_id, sha=doc["run_sha256"], previous=prev,
                observed_ms=doc["observed_ms"], first_seen=seen.isoformat(), labels_claim=labels,
                evidence_ready_claim=ready, expected_count=len(sets["expected"]),
                missing_count=len(sets["missing"]), stage_states={k:stages[k]["state"] for k in ledger.STAGE_ORDER})


def audit(rows, *, owner, cutoff, expected_sessions=()):
    cutoff = raw.timestamp(cutoff)
    grouped = defaultdict(dict)
    rejected = Counter()
    bad_days = set()
    capture_ids = set()
    for row in rows:
        require(isinstance(row, dict) and row.get("owner_id") == owner, "OWNER_MISMATCH")
        try:
            cid = row.get("capture_id")
            require(isinstance(cid, str) and cid not in capture_ids, "CAPTURE_ID_DUPLICATE")
            capture_ids.add(cid)
            item = verified_checkpoint(row, owner, cutoff)
            nodes = grouped[(item["session_date"],item["run_id"])]
            old = nodes.get(item["sha"])
            if old:
                require(all(old[k]==item[k] for k in old if k != "first_seen"), "CHECKPOINT_CONFLICT")
                if item["first_seen"] < old["first_seen"]:
                    nodes[item["sha"]] = item
            else:
                nodes[item["sha"]] = item
        except raw.Refused as exc:
            rejected[str(exc)] += 1
            # Future receipts are not evidence known at the requested cutoff.
            if str(exc) != "NOT_KNOWN_AT_CUTOFF":
                bad_days.add(str(row.get("session_date")))
    runs = {}
    for (day, rid), nodes in grouped.items():
        roots = [n for n in nodes.values() if n["previous"] is None]
        latest = roots[0] if len(roots)==1 else None
        visited = set()
        while latest and latest["sha"] not in visited:
            visited.add(latest["sha"])
            children = [n for n in nodes.values() if n["previous"]==latest["sha"]]
            if not children:
                break
            if len(children)!=1 or children[0]["observed_ms"] < latest["observed_ms"]:
                latest = None
                break
            latest = children[0]
        valid = latest is not None and len(visited)==len(nodes) and day not in bad_days
        runs.setdefault(day,{})[rid] = dict(status="VERIFIED_RECEIPT_CHAIN" if valid else "CHECKPOINT_LINEAGE_UNRESOLVED",
            checkpoints=len(nodes), latest=latest if valid else None,
            outcome_rows_verified=False, model_training_verified=False)
    expected = {}
    for value in expected_sessions:
        day = raw.exact_day(value)
        key = day.isoformat()
        require(key not in expected, "EXPECTED_SESSION_DUPLICATE")
        try:
            known = cal.DEFAULT_CALENDAR.is_session(day)
            close = cal.session_rule_for(day).get("non_expiring_close_s") if known else None
        except cal.CalendarUnavailable:
            known, close = None, None
        if known is False:
            status = "NOT_A_TRADING_SESSION"
        elif close is None:
            status = "CALENDAR_UNVERIFIED"
        elif cutoff < cal.ist_dt(day,close//3600,(close%3600)//60)+timedelta(minutes=1):
            status = "SESSION_NOT_MATURE"
        elif key in bad_days:
            status = "CHECKPOINT_REJECTED"
        elif key not in runs:
            status = "CHECKPOINT_MISSING"
        elif not all(r["status"]=="VERIFIED_RECEIPT_CHAIN" for r in runs[key].values()):
            status = "CHECKPOINT_LINEAGE_UNRESOLVED"
        else:
            status = "RECEIPTS_VERIFIED_OUTCOMES_UNVERIFIED"
        expected[key] = status
    return dict(authority="OFFLINE_OWNER_EXPORT_ONLY", runs=runs, rejected=dict(rejected), expected_sessions=expected)


if __name__ == "__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("jsonl"); p.add_argument("--owner", required=True); p.add_argument("--cutoff", required=True)
    p.add_argument("--expected-session", action="append", default=[])
    a=p.parse_args()
    with open(a.jsonl,encoding="utf-8") as f:
        print(json.dumps(audit((raw.json_object(line.encode()) for line in f if line.strip()),
            owner=a.owner,cutoff=a.cutoff,expected_sessions=a.expected_session),indent=2,sort_keys=True))
