#!/usr/bin/env python3
"""READ-ONLY validation of NSE-master-derived BANKNIFTY option identity against production `ml_option_chain_snapshots` (SELECT only).

    SUPABASE_SERVICE_ROLE_KEY=... python3 -I tools/bnf_identity_validate.py --supabase-url URL FROM TO

For every session in FROM..TO that has a dated NSE master file, this takes ONE production poll (nearest 10:45 IST, +-4 min) and classifies every BNF
option row against the AS-OF-DATE master (the file dated that very day; for a contract that expires that day and is therefore absent from its own
day's file, the previous session's file -- never a later one):
  MATCH        production instrument_key == NSE token                   (independent confirmation; only possible where the key was captured)
  MISMATCH     production key present but different from the NSE token  (identity conflict -> would block recovery)
  RECOVERED    production key NULL, NSE gives exactly one token         (identity recoverable; quote fields unchanged and never invented)
  NO_CONTRACT  no contract with that (expiry, strike, type) listed as of that date
Quote usability (bid>0, ask>bid) is reported separately: recovered identity does not create quotes that were never captured.
Prints only counts. The key is read from the environment and never printed.
"""
import argparse, os, sys, urllib.parse
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))
import bnf_contract_master_recovery as R      # noqa: E402
import bnf_artifact_job as job                 # noqa: E402
import bnf_market_state_v1 as ms               # noqa: E402


def master_for(d, cache):
    if d in cache:
        return cache[d]
    url, status, raw = R.fetch(d)
    if status != 200:
        cache[d] = None
        return None
    m = {}
    for r in R.parse(raw):
        k = (r["expiry"], int(round(r["strike"])), r["type"])
        m.setdefault(k, set()).add(r["token"])
    cache[d] = m
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--supabase-url", required=True)
    ap.add_argument("d_from"); ap.add_argument("d_to")
    a = ap.parse_args()
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not key:
        raise SystemExit("credential environment variable SUPABASE_SERVICE_ROLE_KEY is not set")
    rest = job.Rest(a.supabase_url, key)
    cache, tot = {}, {}
    d, end = date.fromisoformat(a.d_from), date.fromisoformat(a.d_to)
    prev_master = None
    while d <= end:
        if d.weekday() < 5:
            m = master_for(d, cache)
            if m is None:
                print("#IDV %s NO_MASTER_FILE" % d.isoformat())
            else:
                target = ms.ist_to_ms(datetime(d.year, d.month, d.day, 10, 45, tzinfo=ms.IST))
                rows = job._table_get_all(rest, d.isoformat(), target - 240_000, target + 240_000)
                polls = {}
                for r in rows:
                    polls.setdefault(r["poll_ts"], []).append(r)
                if not polls:
                    print("#IDV %s NO_PRODUCTION_POLL" % d.isoformat())
                else:
                    pt = min(polls, key=lambda t: abs(job._epoch_ms(t) - target))
                    c = {"rows": 0, "MATCH": 0, "MISMATCH": 0, "RECOVERED": 0, "NO_CONTRACT": 0, "AMBIGUOUS": 0, "keyed": 0, "null_key": 0,
                         "recovered_two_sided": 0, "null_key_two_sided": 0}
                    for r in polls[pt]:
                        if r.get("option_type") not in ("CE", "PE") or r.get("strike") is None:
                            continue
                        c["rows"] += 1
                        k = (str(r["expiry"]), int(r["strike"]), r["option_type"])
                        toks = set(m.get(k, ()))
                        if not toks and prev_master and k[0] == d.isoformat():            # expires today: absent from its own day's file
                            toks = set(prev_master.get(k, ()))
                        pk = r.get("instrument_key")
                        two = (r.get("bid") or 0) > 0 and (r.get("ask") or 0) > (r.get("bid") or 0)
                        if pk is None:
                            c["null_key"] += 1; c["null_key_two_sided"] += 1 if two else 0
                        else:
                            c["keyed"] += 1
                        if len(toks) > 1:
                            c["AMBIGUOUS"] += 1
                        elif not toks:
                            c["NO_CONTRACT"] += 1
                        elif pk is None:
                            c["RECOVERED"] += 1; c["recovered_two_sided"] += 1 if two else 0
                        else:
                            tok = str(pk).replace("NSE_FO|", "")
                            c["MATCH" if tok == str(next(iter(toks))) else "MISMATCH"] += 1
                    print("#IDV %s poll=%s %s" % (d.isoformat(), pt, " ".join("%s=%d" % kv for kv in c.items())))
                    for k2, v in c.items():
                        tot[k2] = tot.get(k2, 0) + v
                prev_master = m
        d += timedelta(days=1)
    print("#IDVSUM " + " ".join("%s=%d" % kv for kv in sorted(tot.items())))


if __name__ == "__main__":
    main()
