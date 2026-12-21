"""Summarise the saved opening-poll screen; no execution or training labels.

The input is the aggregate output of the archived opentime2.sql query. Its
counts cannot establish feed clocks, depth, price quality, or exact fills.
"""
import argparse
import datetime as dt
import json
from pathlib import Path


def summarize(rows):
    if not isinstance(rows, list):
        raise ValueError("expected a list of session summaries")
    keys = ("eligible_starts", "first_15min", "in_window", "first_15min_in_window",
            "outside_with_early", "outside_with_late")
    seen, totals, groups = set(), {k: 0 for k in keys}, {}
    for row in rows:
        day = dt.date.fromisoformat(row["session"])
        if day in seen:
            raise ValueError("duplicate session")
        seen.add(day)
        v = {k: row[k] for k in keys}
        if any(type(x) is not int or x < 0 for x in v.values()):
            raise ValueError("invalid count")
        if (v["first_15min"] > v["eligible_starts"] or v["in_window"] > v["eligible_starts"]
                or v["first_15min_in_window"] > min(v["first_15min"], v["in_window"])
                or v["outside_with_early"] > v["eligible_starts"] - v["in_window"]
                or v["outside_with_late"] > v["eligible_starts"] - v["in_window"]):
            raise ValueError("inconsistent counts")
        # Period describes the saved SQL input, not a claim that later books
        # have independently verified clocks, depth, or executable fills.
        period = "jun_aug_legacy" if day.month in (6, 7, 8) and day.year == 2026 else "other"
        group = groups.setdefault(period, {"sessions": 0, "in_window": 0})
        group["sessions"] += 1
        group["in_window"] += v["in_window"]
        for k in keys:
            totals[k] += v[k]
    return {"sessions": len(seen), **totals, "periods": groups,
            "executable_labels_verified": 0,
            "qualification": "aggregate screen only; individual books, clocks, depth and contract provenance remain unverified"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary_json", type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(json.loads(args.summary_json.read_text())), indent=2))
