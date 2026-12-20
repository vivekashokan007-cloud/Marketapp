#!/usr/bin/env python3
"""Read authorized owner-export NDJSON locally; aggregate only. Never fetch, write, or publish."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/src/main/python"))
import bnf_raw_training_panel_v1 as panel


def rows(path):
    # Bytea hex plus bounded metadata; do not read unlimited attacker-controlled lines.
    limit = 2 * panel.MAX_STORED + 128 * 1024
    with path.open("rb") as f:
        while True:
            line = f.readline(limit + 1)
            if not line:
                return
            panel.require(len(line) <= limit, "INPUT_LINE_TOO_LARGE")
            yield panel.json_object(line)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--owner", required=True)
    p.add_argument("--cutoff", required=True)
    p.add_argument("--authorized-export", required=True, type=Path)
    p.add_argument("--max-receipts", type=int, default=panel.MAX_RECEIPTS)
    a = p.parse_args()
    try:
        report = panel.coverage([], {})
        rejected = Counter()
        dates = set()
        for day, surfaces, refused in panel.read_session_panels(
                rows(a.authorized_export), owner=a.owner, cutoff=a.cutoff, max_receipts=a.max_receipts):
            report["accepted_receipts"] += len(surfaces)
            report["observed_groups_only"].extend(panel.coverage(surfaces, refused)["observed_groups_only"])
            rejected.update(refused)
            if surfaces:
                dates.add(day)
        report.update(rejected=dict(sorted(rejected.items())), independent_session_count=len(dates))
        print(json.dumps(report, indent=2))
        return 0 if dates and not rejected else 2
    except panel.Refused as e:
        print(json.dumps({"status": "REFUSED", "reason": str(e)}))
        return 2
    except OSError:
        print(json.dumps({"status": "REFUSED", "reason": "INPUT_UNAVAILABLE"}))
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
