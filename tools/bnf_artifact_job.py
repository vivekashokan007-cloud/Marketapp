#!/usr/bin/env python3
"""Evening job: build and PUBLISH the next session's BNF forecast artifact bundle (no owner upload).

    python3 -I tools/bnf_artifact_job.py --supabase-url URL --key-env SUPABASE_SERVICE_ROLE_KEY \
        [--session auto|YYYY-MM-DD] [--expiry E ...|auto] [--lookback-days 140] [--publish] [--now-ms N]

Flow (all reads are SELECT-only through PostgREST on the table the phone already writes every poll):
  1. target session = next NSE session after `now` (calendar-aware)            [auto]
  2. expiries       = distinct expiries seen in recent bnfChain snapshots, >= session  [auto] or repeated --expiry
  3. panel          = ml_brain_snapshots (id, session_date, poll_ts) -> six hourly entry slots per session (same slot rule as
                      research/.../sql/extract_legacy_panel_v2.sql) -> bodies of the picked rows only -> forward-centred strike
                      band -> rows in the exact shape bnf_artifact_producer.load_obs consumes
  4. fit + seal     = tools/bnf_artifact_producer.produce (v2 bundle, one raw payload string + sha256)
  5. self-check     = the PHONE's own installer (bnf_paper_entry_v1.install_artifact_bundle_json) in a scratch dir
  6. publish        = upsert app_config key  bnf_artifacts_<session>  (only with --publish), then read it back through the same
                      codec the app uses and re-run the installer on what came back. Nothing is published if any step fails.
The credential is read from an environment variable and never printed. See docs/bnf_paper_candidate/ARTIFACT_PUBLICATION_CONTRACT.md.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE))
sys.path.insert(0, os.environ.get("BNF_PY", os.path.join(HERE, "..", "app", "src", "main", "python")))

import bnf_artifact_producer as producer  # noqa: E402
import bnf_market_state_v1 as ms          # noqa: E402
import bnf_paper_entry_v1 as entry        # noqa: E402
import ev_v12_calendar as cal             # noqa: E402

SLOTS = ((9, 45), (10, 45), (11, 45), (12, 45), (13, 45), (14, 45))
SLOT_TOLERANCE_MS = 240_000
BAND_POINTS = 700.0
CHUNK = 20
KEY_PREFIX = "bnf_artifacts_"


class Rest:
    def __init__(self, base, key):
        self.base, self._key = base.rstrip("/"), key

    def _req(self, method, path, body=None, headers=None):
        h = {"apikey": self._key, "Authorization": "Bearer " + self._key, "Accept": "application/json"}
        h.update(headers or {})
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + "/rest/v1/" + path, data=data, method=method, headers=h)
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw else None

    def get(self, path):
        return self._req("GET", path)

    def upsert(self, table, row, on_conflict):
        return self._req("POST", "%s?on_conflict=%s" % (table, on_conflict), row,
                         {"Prefer": "resolution=merge-duplicates,return=minimal"})


# ---------------------------------------------------------------------------------------------------- panel extraction
def slot_ms(session, h, m):
    y, mo, d = (int(x) for x in session.split("-"))
    return ms.ist_to_ms(datetime(y, mo, d, h, m, tzinfo=ms.IST))


def pick_slots(rows):
    """rows: [{id, session_date, poll_ms, ...}] usable polls. One per (session, slot): nearest within tolerance,
    ties by id (same rule as the research SQL)."""
    picked = {}
    for r in rows:
        for h, m in SLOTS:
            target = slot_ms(r["session_date"], h, m)
            dist = abs(r["poll_ms"] - target)
            if dist <= SLOT_TOLERANCE_MS:
                k = (r["session_date"], h, m)
                if k not in picked or (dist, r["id"]) < (picked[k][0], picked[k][1]["id"]):
                    picked[k] = (dist, r, target)
    return [(r, tgt) for (_, r, tgt) in (picked[k] for k in sorted(picked))]


def _mid(b, a):
    return (b + a) / 2.0


def parity_forward(legs):
    """Median of K + C_mid - P_mid over the 3 two-sided strikes with the smallest |C_mid - P_mid| (the adapter's convention)."""
    ok = [(k, cb, ca, pb, pa) for (k, cb, ca, pb, pa) in legs if cb > 0 and ca > cb and pb > 0 and pa > pb]
    ok.sort(key=lambda t: (abs(_mid(t[1], t[2]) - _mid(t[3], t[4])), t[0]))
    top = ok[:3]
    if len(top) < 3:
        return None
    return statistics.median(k + _mid(cb, ca) - _mid(pb, pa) for (k, cb, ca, pb, pa) in top)


def extract_row(snap, chain, slot):
    strikes = chain.get("strikes") if isinstance(chain, dict) else None
    row = {"snapshot_id": snap["id"], "session_date": snap["session_date"], "poll_ms": snap["poll_ms"], "slot_ms": slot,
           "slot_offset_ms": snap["poll_ms"] - slot, "db_arrival_ms": snap.get("db_arrival_ms"),
           "saved_now_ms": snap.get("saved_now_ms"), "expiry": (chain or {}).get("expiry"),
           "atm": (chain or {}).get("atm"), "spot": (chain or {}).get("bnf_spot"), "legs": None}
    if not isinstance(strikes, dict) or not strikes:
        return row                                   # degraded capture: emitted so the adapter refuses it explicitly
    all_legs = []
    for s, v in strikes.items():
        ce, pe = v.get("CE") or {}, v.get("PE") or {}
        try:
            all_legs.append((float(s), round(float(ce["bid"]), 2), round(float(ce["ask"]), 2), round(float(ce["iv"]), 2), ce["instrument_key"],
                             round(float(pe["bid"]), 2), round(float(pe["ask"]), 2), round(float(pe["iv"]), 2), pe["instrument_key"]))
        except (KeyError, TypeError, ValueError):
            continue
    f = parity_forward([(k, cb, ca, pb, pa) for (k, cb, ca, _, _, pb, pa, _, _) in all_legs])
    if f is None:
        return row
    legs = [[k, cb, ca, ci, int(str(ck).replace("NSE_FO|", "")), pb, pa, pi, int(str(pk).replace("NSE_FO|", ""))]
            for (k, cb, ca, ci, ck, pb, pa, pi, pk) in sorted(all_legs) if abs(k - f) <= BAND_POINTS]
    row["legs"] = legs
    row["sql_forward"] = round(f, 4)
    return row


def _epoch_ms(ts):
    """Exact integer epoch milliseconds from an ISO timestamp (no float round-trip: a 1 ms error would move a poll across
    the engine's exact label-availability and tolerance comparisons)."""
    from datetime import timezone
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def fetch_panel(rest, sessions_from, sessions_to):
    lst = []
    d0, d1 = date.fromisoformat(sessions_from), date.fromisoformat(sessions_to)
    while d0 <= d1:                                          # bounded windows keep each response small
        d2 = min(d0 + timedelta(days=44), d1)
        lst += rest.get("ml_brain_snapshots?select=id,session_date,poll_ts,created_at,expiry:context_json->bnfChain->>expiry,now_ms:context_json->>now_ms"
                        "&session_date=gte.%s&session_date=lte.%s&order=poll_ts.asc" % (d0.isoformat(), d2.isoformat())) or []
        d0 = d2 + timedelta(days=1)
    usable = []
    for r in lst:
        if r.get("expiry") is None:                  # no nested chain at all. An EMPTY expiry ('') is a degraded capture:
            continue                                 # kept (as the research SQL keeps it) so slot ranking and refusals match
        pm = _epoch_ms(r["poll_ts"])
        am = _epoch_ms(r["created_at"]) if r.get("created_at") else None
        usable.append({"id": r["id"], "session_date": r["session_date"], "poll_ms": pm, "db_arrival_ms": am,
                       "saved_now_ms": int(r["now_ms"]) if str(r.get("now_ms") or "").isdigit() else None})
    picked = pick_slots(usable)
    rows = []
    for i in range(0, len(picked), CHUNK):
        part = picked[i:i + CHUNK]
        ids = ",".join(str(r["id"]) for r, _ in part)
        bodies = {b["id"]: b["chain"] for b in rest.get("ml_brain_snapshots?select=id,chain:context_json->bnfChain&id=in.(%s)" % ids) or []}
        for snap, tgt in part:
            rows.append(extract_row(snap, bodies.get(snap["id"]) or {}, tgt))
    rows.sort(key=lambda r: (r["session_date"], r["poll_ms"]))
    return rows, [r["expiry"] for r in lst if r.get("expiry")]


# -------------------------------------------------------------------------------------------------------------- job
def next_session(now_ms, calendar=None):
    calendar = calendar or cal.DEFAULT_CALENDAR
    t = ms.ms_to_ist(now_ms)
    d = t.date()
    if not calendar.is_session(d) or (t.hour, t.minute) >= (15, 30):
        d = calendar.next_session(d)
    return d.isoformat()


def load_obs_from_rows(rows):
    import bnf_legacy_evidence_v1 as leg
    snaps = [leg.normalize_snapshot({k: r.get(k) for k in ("snapshot_id", "session_date", "poll_ms", "saved_now_ms",
                                                          "db_arrival_ms", "expiry", "atm", "spot", "legs")}) for r in rows]
    verdict = leg.iv_unit_verdict(snaps, calendar=cal.DEFAULT_CALENDAR)
    if verdict["status"] != "VERIFIED":
        raise SystemExit("IV unit unverified: %r" % verdict)
    obs, _ = leg.observations(snaps, iv_verdict=verdict)
    return obs


def run(rest, *, now_ms, session, expiries, lookback_days, daily_overnight_share, publish, dte_half=5):
    session = next_session(now_ms) if session == "auto" else session
    start = (date.fromisoformat(session) - timedelta(days=lookback_days)).isoformat()
    end = (date.fromisoformat(session) - timedelta(days=1)).isoformat()
    rows, seen_expiries = fetch_panel(rest, start, end)
    if not rows:
        raise SystemExit("NO_PANEL_ROWS")
    if expiries == ["auto"]:
        expiries = sorted({e for e in seen_expiries if e >= session})[:3]
    obs = load_obs_from_rows(rows)
    bundle = producer.produce(obs, session=session, expiries=expiries, daily_overnight_share=daily_overnight_share,
                              dte_half=dte_half, now_ms=now_ms)
    text = json.dumps(bundle, sort_keys=True, separators=(",", ":"))
    scratch = tempfile.mkdtemp(prefix="bnf_job_selfcheck_")
    got = json.loads(entry.install_artifact_bundle_json(scratch, text, now_ms))
    if got.get("error") or not got.get("installed") or got.get("rejected"):
        raise SystemExit("SELF_CHECK_FAILED: %s" % json.dumps(got)[:400])
    report = {"session": session, "expiries": expiries, "panel_rows": len(rows), "installed": got["installed"],
              "payload_sha256": bundle["payload_sha256"], "published": False}
    if publish:
        key = KEY_PREFIX + session
        rest.upsert("app_config", {"key": key, "value": bundle, "updated_at": ms.ms_to_ist(now_ms).isoformat()}, "key")
        back = rest.get("app_config?key=eq.%s&select=value" % urllib.parse.quote(key))
        sys.path.insert(0, os.path.join(HERE, ".."))
        delivered = back[0]["value"]
        delivered_text = delivered if isinstance(delivered, str) else json.dumps(delivered)
        check = json.loads(entry.install_artifact_bundle_json(tempfile.mkdtemp(prefix="bnf_job_readback_"), delivered_text, now_ms))
        if check.get("error") or check.get("rejected") or len(check["installed"]) != len(got["installed"]):
            raise SystemExit("READBACK_VERIFY_FAILED: %s" % json.dumps(check)[:400])
        report.update(published=True, key=key, readback_installed=len(check["installed"]))
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--supabase-url", required=True)
    ap.add_argument("--key-env", default="SUPABASE_SERVICE_ROLE_KEY")
    ap.add_argument("--session", default="auto")
    ap.add_argument("--expiry", action="append", default=None)
    ap.add_argument("--lookback-days", type=int, default=400)
    ap.add_argument("--overnight-json", required=True)
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--now-ms", type=int, default=None)
    a = ap.parse_args()
    key = os.environ.get(a.key_env)
    if not key:
        raise SystemExit("credential environment variable %s is not set" % a.key_env)
    with open(a.overnight_json) as fh:
        share = json.load(fh)["overnight_variance_share"]["r"]
    now = a.now_ms if a.now_ms is not None else int(datetime.now().timestamp() * 1000)
    print(json.dumps(run(Rest(a.supabase_url, key), now_ms=now, session=a.session, expiries=a.expiry or ["auto"],
                         lookback_days=a.lookback_days, daily_overnight_share=share, publish=a.publish), indent=1))


if __name__ == "__main__":
    main()
