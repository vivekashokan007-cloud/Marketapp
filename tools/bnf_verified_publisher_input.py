"""Review-only raw-original input for the artifact publisher. No REST credentials
or write capability. A server marker is only trusted when this file was obtained
through an authorized original-body database export after the guard is verified.
No legacy-table values, joins, or reconstructed IDs are accepted.
"""
import argparse
from collections import Counter
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
import bnf_raw_training_panel_v1 as raw
import bnf_artifact_job as job
import ev_v12_calendar as cal

VERSION = "verified_original_publisher_input_review_v1"

def prepare(rows, *, owner, session, cutoff, start_session=None, calendar=cal.DEFAULT_CALENDAR):
    day = raw.exact_day(session)
    when = raw.timestamp(cutoff)
    # For fitting, restrict knowledge to the earlier of cutoff / target open.
    opening = cal.ist_dt(day, 9, 15).astimezone(when.tzinfo)
    when = min(when, opening - timedelta(microseconds=1))
    accepted, refused = raw.read_panel(rows, owner=owner, cutoff=raw.utc_text(when), calendar=calendar)
    reasons = Counter(refused)
    candidates = {}
    for s in accepted:
        if s["known_at_authority"] != raw.SERVER_CLOCK_MARKER:
            reasons["SERVER_CLOCK_UNVERIFIED"] += 1
            continue
        if start_session is not None and s["session_date"] < start_session:
            reasons["BEFORE_LOOKBACK_WINDOW"] += 1
            continue
        if s["session_date"] >= session:
            reasons["TARGET_OR_FUTURE_SESSION"] += 1
            continue
        if not s["expiry_calendar_covered"]:
            reasons["EXPIRY_CALENDAR_UNVERIFIED"] += 1
            continue
        poll_ms = int(s["receipt"].timestamp() * 1000)
        for h,m in job.SLOTS:
            target = job.slot_ms(s["session_date"], h, m)
            diff = abs(poll_ms - target)
            if diff > job.SLOT_TOLERANCE_MS:
                continue
            key = (s["session_date"], s["expiry"], target)
            order = (diff, poll_ms, s["known_at"], s["capture_id"])
            if key not in candidates or order < candidates[key][0]:
                candidates[key] = (order, s)
    result, receipts = [], []
    for (_, _, target), (_, s) in sorted(candidates.items()):
        poll_ms = int(s["receipt"].timestamp() * 1000)
        snap = {"id": s["capture_id"], "session_date": s["session_date"], "poll_ms": poll_ms,
                # Legacy adapter still labels this as a receipt-clock proxy; no
                # exchange- or independently authenticated quote-time claim.
                "saved_now_ms": poll_ms, "db_arrival_ms": int(s["known_at"].timestamp() * 1000)}
        strikes = {str(k): {side: dict(leg) for side,leg in pair.items()} for k,pair in s["pairs"].items()}
        fitted_input = job.extract_row(snap, {"expiry": s["expiry"], "strikes": strikes}, target)
        if not fitted_input["legs"]:
            reasons["NO_PRICEABLE_PARITY_BAND"] += 1
            continue
        fitted_input.update(clock_source="SERVER_STAMPED_RAW_RECEIPT_RESEARCH_ONLY",
                            receipt_sha256=s["sha256"], known_at=raw.utc_text(s["known_at"]))
        receipts.append({"capture_id":s["capture_id"],"sha256":s["sha256"],"session_date":s["session_date"],
                         "expiry":s["expiry"],"slot_ms":target,"receipt_ms":poll_ms,
                         "known_at":raw.utc_text(s["known_at"])})
        result.append(fitted_input)
    # Bind the actual projected input, not just matching IDs; reproducible on
    # the identical authorized originals and selection policy.
    encoded = json.dumps({"records": result, "receipts": receipts}, ensure_ascii=True,
                         sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    report = {"version":VERSION,"authority":"RESEARCH_ONLY_NO_PUBLICATION",
              "target_session":session,"cutoff":raw.utc_text(when),"selected_rows":len(result),
              "sessions":sorted({r["session_date"] for r in result}),
              "expiries":sorted({r["expiry"] for r in result}),
              "refusals":dict(sorted(reasons.items())),"manifest_sha256":hashlib.sha256(encoded).hexdigest(),
              "receipts":receipts}
    return result, report

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--authorized-originals-ndjson", required=True)
    ap.add_argument("--owner", required=True)
    ap.add_argument("--target-session", required=True)
    ap.add_argument("--cutoff", required=True)
    args = ap.parse_args()
    with open(args.authorized_originals_ndjson, encoding="utf8") as file:
        _, report = prepare((raw.json_object(line.encode()) for line in file if line.strip()),
                            owner=args.owner, session=args.target_session, cutoff=args.cutoff)
    print(json.dumps(report, indent=2, sort_keys=True))
if __name__ == "__main__":
    main()
