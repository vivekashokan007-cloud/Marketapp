"""Offline evaluator for exact owner-exported archive seals, never a training/activation command."""
import argparse
import collections
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app/src/main/python"))
from bnf_shadow_labels_v1 import read_seal, mature


def run(directory, owner, asof_ms):
    seals = {}
    refused = collections.Counter()
    for path in sorted(Path(directory).glob("*.json.gz")):
        try:
            doc = read_seal(path, owner)
            seals[doc["seal_sha256"]] = doc
        except (ValueError, OSError, EOFError, TypeError) as exc:
            refused[type(exc).__name__] += 1
    results = [mature(d, seals.values(), asof_ms=asof_ms) for d in seals.values()]
    return {"authority": "NONE_RESEARCH_ONLY", "asof_ms": asof_ms,
            "verified_seals": len(seals), "refused_seals": dict(refused),
            "origin_outcomes": dict(collections.Counter(r["status"] for r in results)),
            "expected_pairs": sum(r.get("expected_pairs", 0) for r in results),
            "matched_pairs": sum(r.get("matched_pairs", 0) for r in results), "results": results}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory")
    p.add_argument("--owner", required=True)
    p.add_argument("--asof-ms", required=True, type=int)
    a = p.parse_args()
    print(json.dumps(run(a.directory, a.owner, a.asof_ms), sort_keys=True, allow_nan=False))
