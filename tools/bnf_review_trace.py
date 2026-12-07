"""Concrete decision -> admission -> plan -> close -> outbox -> evening review trace on the real Dec-4 captures (clock/forecast SYNTHETIC).
Usage: PYTHONPATH=app/src/main/python:app/src/main/python/tests python3 tools/bnf_review_trace.py > out.json"""
import json, os, shutil, sys, tempfile
from datetime import datetime
import bnf_paper_entry_v1 as entry, bnf_decision_plan_v1 as plans, bnf_sync_outbox_v1 as outbox, bnf_market_state_v1 as ms, brain
from bnf_device_fixture import fixture_records, shifted_quote_records, write_device_files
from bnf_cp2_testlib import T0
from test_bnf_paper_cycle_v1 import SESSION, artifacts, settings
from ev_v12_calendar import IST


def main():
    root = tempfile.mkdtemp(prefix="bnf_trace_")
    try:
        write_device_files(root)
        entry.write_artifacts(root, SESSION, artifacts(), provenance="SYNTHETIC_TEST_ARTIFACTS")
        s = settings()
        cyc = json.loads(entry.cycle_json(root, json.dumps(s), T0))
        did = cyc["decision_id"]
        plan = plans.get_plan(entry.store_dir(root), did)
        close_ms = T0 + 300_000
        write_device_files(root, shifted_quote_records(fixture_records(), T0, close_ms - 1000))
        closed = json.loads(entry.request_close_json(root, json.dumps(s), did, close_ms))
        plan2 = plans.get_plan(entry.store_dir(root), did)
        rows, status = entry.review_outcomes(root, "2026-12-04")
        out = json.loads(brain.daily_review_run(os.path.join(root, "index_authority_v1"), os.path.join(root, "self_study_v1"), "2026-12-04",
                                               "[]", None, None, 30, None, "prefs.closed_trades", "MISSING"))
        with open(os.path.join(root, "self_study_v1", "2026-12-04.json")) as fh:
            rep = json.load(fh).get("latest")
        bnf = rep["by_index"]["BNF"]
        trace = {"1_recommendation": {"decision_id": did, "action": cyc["card"]["action"], "structure": cyc["card"].get("structure")},
                 "2_admission": {"plan_id": plan["plan_id"], "admission_id": plan["admission"]["admission_id"],
                                 "admitted_ist": plan["admission"]["admitted_ist"], "entry_fee_rupees": plan["admission"]["exit_contract"]["entry_fee_rupees"]},
                 "3_close": {"request_status": closed["request"]["status"], "trigger": plan2["close"]["trigger"], "closed_ist": plan2["close"]["closed_ist"],
                             "exit_fee_rupees": plan2["close"]["exit_fee_rupees"], "net_rupees": plan2["close"]["net_rupees"]},
                 "4_outbox_keys": sorted(x["key"] for x in outbox.pending(root)["rows"]),
                 "5_review_rows": {"status": status, "rows": rows},
                 "6_review_run": {"status": out.get("status")},
                 "7_report": {"inputs": {k: rep["inputs"][k] for k in ("bnf_plan_store_status", "bnf_plan_rows", "bnf_manual_duplicates_dropped", "authority_history_status")},
                              "bnf_groups": bnf["paper_outcome_groups"], "learning_status": rep["learning_status"]}}
        print(json.dumps(trace, indent=1, sort_keys=True, default=str))
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
