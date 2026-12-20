"""Review-only raw-original input for the artifact publisher. No REST credentials
or write capability. A server marker is only trusted when this file was obtained
through an authorized original-body database export after the guard is verified.
No legacy-table values, joins, or reconstructed IDs are accepted.
"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app/src/main/python'))
import bnf_raw_training_panel_v1 as raw
import bnf_artifact_job as job
import ev_v12_calendar as cal

VERSION = "verified_original_publisher_input_review_v2"

def known_ms(dt):
    # Round independent availability upward, never backdate a fractional ms.
    delta = dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400000000 + delta.seconds * 1000000 + delta.microseconds + 999) // 1000

def prepare(rows, *, owner, session, cutoff, start_session=None,
            calendar=cal.DEFAULT_CALENDAR, full_regular_grid=False):
    day = raw.exact_day(session)
    when = raw.timestamp(cutoff)
    opening = cal.ist_dt(day, 9, 15).astimezone(when.tzinfo)
    when = min(when, opening - timedelta(microseconds=1))
    reasons, result, receipts, coverage = Counter(), [], [], []
    for _, accepted, refused in raw.read_session_panels(
            rows, owner=owner, cutoff=raw.utc_text(when), calendar=calendar):
        reasons.update(refused)
        coverage.extend(raw.coverage(accepted, refused)["observed_groups_only"])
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
            if full_regular_grid:
                # Retain the entire regular grid, including 09:15–09:45. The
                # separate late fitter requires matching-expiry futures seals;
                # do not feed post-cash-close chain parity into a cash model.
                t = s["receipt"].astimezone(cal.IST)
                if t.hour*3600+t.minute*60+t.second > cal.SESSION_CLOSE_S or (
                        t.hour*3600+t.minute*60+t.second == cal.SESSION_CLOSE_S and t.microsecond):
                    reasons["LATE_REQUIRES_SYNCHRONIZED_FUTURES_SEAL"] += 1
                    continue
                targets = [int(s["slot"].timestamp()*1000)]
            else:
                targets = [job.slot_ms(s["session_date"], h, m) for h,m in job.SLOTS]
            for target in targets:
                diff = abs(poll_ms - target)
                if not full_regular_grid and diff > job.SLOT_TOLERANCE_MS:
                    continue
                key = (s["session_date"], s["expiry"], target)
                order = (diff, poll_ms, s["known_at"], s["capture_id"])
                if key not in candidates or order < candidates[key][0]:
                    candidates[key] = (order, s)
        for (_, _, target), (_, s) in sorted(candidates.items()):
            poll_ms = int(s["receipt"].timestamp() * 1000)
            snap = {"id": s["capture_id"], "session_date": s["session_date"], "poll_ms": poll_ms,
                    "saved_now_ms": poll_ms, "db_arrival_ms": known_ms(s["known_at"])}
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
    # The entire export is validated before any compact input is returned.
    encoded = json.dumps({"records": result, "receipts": receipts}, ensure_ascii=True,
                         sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    report = {"version":VERSION,"authority":"RESEARCH_ONLY_NO_PUBLICATION",
              "target_session":session,"cutoff":raw.utc_text(when),"selected_rows":len(result),
              "grid":"FULL_REGULAR_5_MINUTE" if full_regular_grid else "LEGACY_SIX_SLOT_COMPARATOR",
              "sessions":sorted({r["session_date"] for r in result}),
              "expiries":sorted({r["expiry"] for r in result}),
              "refusals":dict(sorted(reasons.items())),"manifest_sha256":hashlib.sha256(encoded).hexdigest(),
              "observed_group_coverage":coverage,"receipts":receipts}
    return result, report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--authorized-originals-ndjson", required=True)
    ap.add_argument("--owner", required=True)
    ap.add_argument("--target-session", required=True)
    ap.add_argument("--cutoff", required=True)
    args = ap.parse_args()
    from bnf_raw_panel_audit import rows
    _, report = prepare(rows(Path(args.authorized_originals_ndjson)), owner=args.owner,
                        session=args.target_session, cutoff=args.cutoff, full_regular_grid=True)
    print(json.dumps(report, indent=2, sort_keys=True))
if __name__ == "__main__":
    main()
