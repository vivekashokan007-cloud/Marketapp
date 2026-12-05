#!/usr/bin/env python3
"""Recompute the SELECT-only batch checksum from a locally saved raw/batch_NN.json.

The extraction query returns its rows through a tool result, so the saved batch file is a copy.
This recomputes the same eight aggregates that sql/verify_legacy_panel_checksum.sql produces
server-side; all eight must match for the saved batch to be treated as faithful evidence.

Order-independent sums are used rather than a byte-level hash on purpose: jsonb key ordering and
numeric rendering are not reproduced byte-for-byte by the local JSON, so an md5 would compare
formatting rather than content.

This script performs no network or database access.

Usage:
    python3 -I tools/verify_batch_checksum.py raw/batch_01.json
    python3 -I tools/verify_batch_checksum.py raw/batch_01.json --expect expected.json
"""
from __future__ import annotations

import argparse
import json
import sys

FIELDS = (
    "n_snapshots",
    "n_legrows",
    "sum_snapshot_id",
    "sum_poll_ms",
    "sum_strike",
    "sum_prices",
    "sum_iv",
    "sum_tokens",
)


def checksum(rows: list[dict]) -> dict:
    n_legrows = 0
    sum_snapshot_id = 0
    sum_poll_ms = 0
    sum_strike = 0
    sum_prices = 0.0
    sum_iv = 0.0
    sum_tokens = 0
    for row in rows:
        sum_snapshot_id += int(row["snapshot_id"])
        sum_poll_ms += int(row["poll_ms"])
        # A degraded capture (empty bnfChain.strikes) carries legs = null and contributes no leg
        # rows server-side either, so it counts as a snapshot but adds nothing to the leg sums.
        for leg in (row["legs"] or ()):
            n_legrows += 1
            sum_strike += int(leg[0])
            sum_prices += leg[1] + leg[2] + leg[5] + leg[6]
            sum_iv += leg[3] + leg[7]
            sum_tokens += int(leg[4]) + int(leg[8])
    return {
        "n_snapshots": len(rows),
        "n_legrows": n_legrows,
        "sum_snapshot_id": sum_snapshot_id,
        "sum_poll_ms": sum_poll_ms,
        "sum_strike": sum_strike,
        "sum_prices": round(sum_prices, 2),
        "sum_iv": round(sum_iv, 2),
        "sum_tokens": sum_tokens,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("batch")
    ap.add_argument(
        "--expect",
        help="JSON file or inline JSON object holding the server-side checksum row to compare against.",
    )
    args = ap.parse_args()

    with open(args.batch) as fh:
        rows = json.load(fh)
    got = checksum(rows)

    for field in FIELDS:
        print(f"{field} {got[field]}")

    if not args.expect:
        return 0

    try:
        with open(args.expect) as fh:
            want = json.load(fh)
    except OSError:
        want = json.loads(args.expect)
    if isinstance(want, list):
        want = want[0]

    bad = []
    for field in FIELDS:
        if field not in want:
            continue
        # the server returns bigint sums as strings; compare numerically
        a, b = got[field], want[field]
        if isinstance(b, str):
            b = float(b) if "." in b else int(b)
        if abs(float(a) - float(b)) > 1e-6:
            bad.append((field, a, b))

    if bad:
        print("\nCHECKSUM MISMATCH")
        for field, a, b in bad:
            print(f"  {field}: local={a} server={b}")
        return 1
    print("\nCHECKSUM OK (all compared fields match the server)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
