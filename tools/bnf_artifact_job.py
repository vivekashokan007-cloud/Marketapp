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
  6. publish        = insert the dated row, or repair an invalid row with --publish --ensure if it still matches
                      what was inspected, then verify the date, payload hash and installed artifact list on readback.
The credential is read from an environment variable and never printed. See docs/bnf_paper_candidate/ARTIFACT_PUBLICATION_CONTRACT.md.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import urllib.error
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
CHUNK = 10                                            # bodies per request: each body is a ~0.8 MB jsonb that PostgREST must detoast (~55 ms/row measured 8 Dec 2026)
CTX_PAGE = 10                                         # polls per expiry/now_ms request (stage B of fetch_panel)
LIST_PAGE = 500                                       # cheap listing rows per request (stage A; no jsonb column)
KEY_PREFIX = "bnf_artifacts_"


class Rest:
    def __init__(self, base, key):
        self.base, self._key = base.rstrip("/"), key
        self.errors = []                                  # (table, http code, request kind) of every HTTP error, for the run report

    def _req(self, method, path, body=None, headers=None):
        h = {"apikey": self._key, "Authorization": "Bearer " + self._key, "Accept": "application/json"}
        h.update(headers or {})
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + "/rest/v1/" + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            # The server's error body (PostgREST JSON: code/message, e.g. 57014 statement timeout) is what a failed run needs; the request headers
            # (which hold the key) are never printed. Only the path's table name and the first 300 body characters are.
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                detail = ""
            kind = "other"
            if "id=in." in path:
                n = len(path.split("id=in.(", 1)[1].split(")", 1)[0].split(","))
                kind = "heavy_by_id:%s:n=%d" % ("body" if "chain:context_json" in path else "expiry_now_ms", n)
            elif "ml_option_chain_snapshots" in path:
                kind = "table_slot_window"
            elif "ml_brain_snapshots" in path:
                kind = "listing"
            elif path.startswith("app_config"):
                kind = "app_config"
            self.errors.append((path.split("?")[0], e.code, kind))
            print("HTTP %s from %s [%s]: %s" % (e.code, path.split("?")[0], kind, detail), file=sys.stderr)
            raise

    def get(self, path):
        return self._req("GET", path)

    def insert(self, table, row):
        # PostgreSQL's unique key is the authority under concurrent publishers.
        return self._req("POST", table, row, {"Prefer": "return=minimal"})

    def repair_bundle(self, session, previous_value, bundle):
        return self._req("POST", "rpc/bnf_repair_artifact_bundle", {
            "p_session": session, "p_previous_value": previous_value, "p_bundle": bundle,
        }) is True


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


def _opt_iv(v):
    """None when the vendor iv is absent/null; else the number rounded as before. Raises ValueError/TypeError on a malformed value (leg dropped)."""
    return None if v is None else round(float(v), 2)


def _tok(key):
    """Integer NSE token from 'NSE_FO|<token>' / <token>, or None when absent or not a number. Production `ml_option_chain_snapshots.instrument_key` is
    NULL for 100% of rows 2026-08-17..2026-11-26 (then populated from 2026-11-27); a missing key is passed on as None so the adapter counts it as
    `leg_missing_key` and drops the leg (the exact-contract identity is never invented), instead of this job crashing on int('None')."""
    if key is None or isinstance(key, bool):
        return None
    try:
        return int(str(key).replace("NSE_FO|", ""))
    except ValueError:
        return None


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
            # The vendor iv is optional (absent, i.e. null, for every production poll 2026-08-15..2026-11-26): the engine re-solves IV from the
            # executable mid, so only bid/ask/instrument_key are required here. An absent iv stays None; a present one is kept as sent.
            all_legs.append((float(s), round(float(ce["bid"]), 2), round(float(ce["ask"]), 2), _opt_iv(ce.get("iv")), ce["instrument_key"],
                             round(float(pe["bid"]), 2), round(float(pe["ask"]), 2), _opt_iv(pe.get("iv")), pe["instrument_key"]))
        except (KeyError, TypeError, ValueError):
            continue
    f = parity_forward([(k, cb, ca, pb, pa) for (k, cb, ca, _, _, pb, pa, _, _) in all_legs])
    if f is None:
        return row
    legs = [[k, cb, ca, ci, _tok(ck), pb, pa, pi, _tok(pk)]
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


def _get_ids_splitting(rest, select, ids):
    """GET ml_brain_snapshots?select=...&id=in.(ids) for a list of ids; on a 5xx (statement timeout 57014 on a run of unusually heavy rows) the list is
    split in half and each half retried, down to a single id. Never skips an id: a single id that still fails raises."""
    try:
        return rest.get("ml_brain_snapshots?select=%s&id=in.(%s)" % (select, ",".join(str(i) for i in ids))) or []
    except urllib.error.HTTPError as e:
        if e.code >= 500 and len(ids) > 1:
            h = len(ids) // 2
            return _get_ids_splitting(rest, select, ids[:h]) + _get_ids_splitting(rest, select, ids[h:])
        raise


def fetch_panel(rest, sessions_from, sessions_to):
    # STAGE A -- cheap listing, NO jsonb column: (id, session_date, poll_ts, created_at). Pages by the unique poll_ts cursor.
    # STAGE B -- expiry/now_ms (two paths inside context_json) only for the polls that can matter: those within the slot tolerance of one of the
    # six slots (pick_slots ignores every other poll, so the choice is identical to listing them all).
    # Why not one query with the paths in the select: ml_brain_snapshots rows average ~0.8 MB of jsonb (max ~2 MB) and must be fully detoasted
    # (~55 ms/row). The earlier one-query forms hit PostgREST's 8 s statement_timeout (57014, HTTP 500) on 8 Dec 2026 -- at 1000 rows, 40 rows and
    # even 10/5/2/1 rows, because after a few executions Postgres reuses a generic plan that projects the jsonb paths for EVERY matching row
    # before ordering. Keeping jsonb out of any listing/ordering query removes that failure mode.
    lst = []
    d0, d1 = date.fromisoformat(sessions_from), date.fromisoformat(sessions_to)
    while d0 <= d1:                                          # bounded windows keep each response small
        d2 = min(d0 + timedelta(days=44), d1)
        after = None
        while True:
            page = rest.get("ml_brain_snapshots?select=id,session_date,poll_ts,created_at"
                            "&session_date=gte.%s&session_date=lte.%s%s&order=poll_ts.asc&limit=%d"
                            % (d0.isoformat(), d2.isoformat(),
                               "" if after is None else "&poll_ts=gt." + urllib.parse.quote(after, safe=""), LIST_PAGE)) or []
            lst += page
            if len(page) < LIST_PAGE:
                break
            after = page[-1]["poll_ts"]
        d0 = d2 + timedelta(days=1)
    cand = []
    for r in lst:
        pm = _epoch_ms(r["poll_ts"])
        if any(abs(pm - slot_ms(r["session_date"], h, m)) <= SLOT_TOLERANCE_MS for h, m in SLOTS):
            cand.append((r, pm))
    meta = {}
    for i in range(0, len(cand), CTX_PAGE):
        for m in _get_ids_splitting(rest, "id,expiry:context_json->bnfChain->>expiry,now_ms:context_json->>now_ms", [r["id"] for r, _ in cand[i:i + CTX_PAGE]]):
            meta[m["id"]] = m
    usable = []
    for r, pm in cand:
        mt = meta.get(r["id"]) or {}
        if mt.get("expiry") is None:                 # no nested chain at all. An EMPTY expiry ('') is a degraded capture:
            continue                                 # kept (as the research SQL keeps it) so slot ranking and refusals match
        am = _epoch_ms(r["created_at"]) if r.get("created_at") else None
        usable.append({"id": r["id"], "session_date": r["session_date"], "poll_ms": pm, "db_arrival_ms": am,
                       "saved_now_ms": int(mt["now_ms"]) if str(mt.get("now_ms") or "").isdigit() else None})
    lst = [dict(r, expiry=(meta.get(r["id"]) or {}).get("expiry")) for r, _ in cand]
    picked = pick_slots(usable)
    rows = []
    for i in range(0, len(picked), CHUNK):
        part = picked[i:i + CHUNK]
        bodies = {b["id"]: b["chain"] for b in _get_ids_splitting(rest, "id,chain:context_json->bnfChain", [r["id"] for r, _ in part])}
        for snap, tgt in part:
            rows.append(extract_row(snap, bodies.get(snap["id"]) or {}, tgt))
    rows.sort(key=lambda r: (r["session_date"], r["poll_ms"]))
    return rows, [r["expiry"] for r in lst if r.get("expiry")]


# ----------------------------------------------------------------------------- production source: ml_option_chain_snapshots
# Verified read-only against the production project on 2026-12-07: since 2026-08-14 `ml_brain_snapshots.context_json` carries NO
# bnfChain (0 of 77 polls on 2026-12-04), while `ml_option_chain_snapshots` holds one row per (poll, expiry, strike, CE/PE) with bid, ask,
# instrument_key and option_greeks_json.iv (percent). The table is therefore the live source; the context path above remains for the
# older sessions it still covers (they are preferred where both exist).
TABLE = "ml_option_chain_snapshots"
CLOCK_TABLE = "TABLE_DEVICE_POLL_CLOCK_COPIED_AS_SAVED_NOW"      # poll_ts == source_received_at == the phone's wall clock at fetch; the adapter's poll-vs-saved check is VACUOUS here
CLOCK_CONTEXT = "CONTEXT_POLL_TS_AND_SAVED_NOW_MS"
PAGE = 1000                                           # Supabase's default max-rows
CTX_CHAIN_LAST_SESSION = "2026-08-14"                 # last session whose ml_brain_snapshots.context_json still carries bnfChain (verified)
TABLE_SELECT = ("poll_ts,expiry,strike,option_type,bid,ask,instrument_key,iv:option_greeks_json->iv")   # NOT source_received_at: the app writes it as a copy of poll_ts (MarketWatchService.appendFullChainSlice), so it is no independent clock


def _utc_z(ms_):
    return datetime.utcfromtimestamp(ms_ / 1000).strftime("%Y-%m-%dT%H:%M:%SZ")


def _table_get_all(rest, session, lo_ms, hi_ms):
    out, offset = [], 0
    while True:
        page = rest.get("%s?select=%s&index_key=eq.BNF&session_date=eq.%s&poll_ts=gte.%s&poll_ts=lte.%s"
                        "&order=poll_ts.asc,expiry.asc,strike.asc,option_type.asc&limit=%d&offset=%d"
                        % (TABLE, TABLE_SELECT, session, _utc_z(lo_ms), _utc_z(hi_ms), PAGE, offset)) or []
        out += page
        if len(page) < PAGE:
            return out
        offset += PAGE


def rows_from_table_slot(session, target_ms, table_rows, resolver=None):
    """One extract_row per expiry present at the poll NEAREST the slot (ties: the earlier poll), from per-leg table rows."""
    by_poll = {}
    for r in table_rows:
        by_poll.setdefault(_epoch_ms(r["poll_ts"]), []).append(r)
    if not by_poll:
        return []
    poll_ms = min(by_poll, key=lambda t: (abs(t - target_ms), t))
    if abs(poll_ms - target_ms) > SLOT_TOLERANCE_MS:
        return []
    by_exp = {}
    for r in by_poll[poll_ms]:
        by_exp.setdefault(str(r["expiry"]), []).append(r)
    out = []
    for expiry, legs in sorted(by_exp.items()):
        strikes, recovered = {}, set()
        for r in legs:
            if r.get("option_type") not in ("CE", "PE") or r.get("strike") is None:
                continue
            ikey = r.get("instrument_key")
            if ikey is None and resolver is not None:
                tok = resolver.resolve(session, expiry, r["strike"], r["option_type"])
                if tok is not None:
                    ikey = "NSE_FO|%d" % tok
                    recovered.add((str(int(r["strike"])), r["option_type"]))
            strikes.setdefault(str(int(r["strike"])), {})[r["option_type"]] = {
                "bid": r.get("bid"), "ask": r.get("ask"), "iv": r.get("iv"), "instrument_key": ikey}
        # The table row's poll_ts / source_received_at is the DEVICE's own poll stamp (the app writes the chain at fetch time), which is
        # the clock the adapter's availability rule calls saved_now_ms (context now_ms is null in recent brain snapshots). No DB arrival
        # time exists on these rows, so none is claimed.
        snap = {"id": "TBL%d_%s" % (poll_ms, expiry), "session_date": session, "poll_ms": poll_ms, "db_arrival_ms": None,
                "saved_now_ms": poll_ms}
        row = extract_row(snap, {"expiry": expiry, "strikes": strikes}, target_ms)
        row["clock_source"] = CLOCK_TABLE
        row["identity_recovered_legs"] = len(recovered) if resolver is not None else 0
        row["recovered"] = {(float(k), t) for (k, t) in recovered}
        out.append(row)
    return out


def fetch_panel_table(rest, sessions_from, sessions_to, skip_sessions=(), resolver=None):
    rows = []
    d0, d1 = date.fromisoformat(sessions_from), date.fromisoformat(sessions_to)
    while d0 <= d1:
        sd = d0.isoformat()
        d0 += timedelta(days=1)
        try:
            if sd in skip_sessions or not cal.DEFAULT_CALENDAR.is_session(date.fromisoformat(sd)):
                continue
        except cal.CalendarUnavailable:
            continue
        for h, m in SLOTS:
            target = slot_ms(sd, h, m)
            rows += rows_from_table_slot(sd, target, _table_get_all(rest, sd, target - SLOT_TOLERANCE_MS, target + SLOT_TOLERANCE_MS), resolver)
    return rows


def drop_reused_recovered(rows):
    """NSE re-issues an exchange token to a NEW contract after the old one expires (production masters: 279 tokens, 558 contracts, 8 Dec 2026), and the
    adapter pairs observations by instrument key. A token seen under two expiries in one panel would pair different contracts, so every RECOVERED leg whose
    token appears under more than one expiry is dropped (set back to no key -> the adapter counts it as leg_missing_key). Natively captured keys are never
    touched. Returns counts."""
    exp_of = {}
    for r in rows:
        for lg in r.get("legs") or []:
            for key in (lg[4], lg[8]):
                if key is not None:
                    exp_of.setdefault(key, set()).add(r.get("expiry"))
    reused = {k for k, e in exp_of.items() if len(e) > 1}
    dropped = 0
    for r in rows:
        rec = r.get("recovered") or set()
        if not rec or not r.get("legs"):
            continue
        for lg in r["legs"]:
            if (lg[0], "CE") in rec and lg[4] in reused:
                lg[4] = None; dropped += 1
            if (lg[0], "PE") in rec and lg[8] in reused:
                lg[8] = None; dropped += 1
    return {"tokens_reused_across_expiries": len(reused), "recovered_legs_dropped_for_token_reuse": dropped}


def fetch_panel_all(rest, sessions_from, sessions_to, resolver=None):
    """Context-chain sessions first (research-panel parity), then every other session from the production table."""
    last_ctx = min(sessions_to, CTX_CHAIN_LAST_SESSION)
    ctx_rows, ctx_expiries = fetch_panel(rest, sessions_from, last_ctx) if sessions_from <= last_ctx else ([], [])
    covered = {r["session_date"] for r in ctx_rows if r.get("legs")}
    tbl_rows = fetch_panel_table(rest, sessions_from, sessions_to, skip_sessions=covered, resolver=resolver)
    rows = sorted(ctx_rows + tbl_rows, key=lambda r: (r["session_date"], r["poll_ms"], str(r.get("expiry"))))
    return rows, ctx_expiries + [r["expiry"] for r in tbl_rows if r.get("expiry")]


# -------------------------------------------------------------------------------------------------------------- job
def next_session(now_ms, calendar=None):
    calendar = calendar or cal.DEFAULT_CALENDAR
    t = ms.ms_to_ist(now_ms)
    d = t.date()
    # A session is over for THIS purpose when its (non-expiring) derivatives stop trading -- 15:45 from 2026-12-07 under CAS 2.0, 15:30 before --
    # not at the cash close: BNF options still trade for 15 minutes after it, so the day is not yet "behind us".
    close_s, _rule = cal.derivative_close_s(d)
    if not calendar.is_session(d) or (t.hour * 3600 + t.minute * 60 + t.second) >= close_s:
        d = calendar.next_session(d)
    return d.isoformat()


def upcoming_monthly_expiries(session, n=3, calendar=None):
    """The next `n` dated BNF monthly expiries on/after `session`, from the NSE calendar (never day arithmetic). The production chain table stores
    only the FRONT monthly per poll, so deriving the target list from the expiries seen in the data would yield a single expiry; the live chain
    lists several. A month the calendar does not cover ends the list (fail closed; the report says so) instead of being guessed."""
    import bnf_legacy_evidence_v1 as leg
    d = date.fromisoformat(session)
    y, m = d.year, d.month
    out = []
    for _ in range(n + 3):
        try:
            e = leg.month_monthly_expiry(y, m, calendar=calendar)
        except cal.CalendarUnavailable:
            break
        if e >= d:
            out.append(e.isoformat())
            if len(out) == n:
                break
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def coverage_of(bundle):
    """Per expiry, per horizon: what the fit actually produced (status, pairs, independent sessions, reasons). Nothing is implied for a horizon
    that is absent: an expiry with no OK horizon is reported as such and the phone will refuse to forecast it rather than borrow another's."""
    out = {}
    for expiry, horizons in sorted((bundle.get("fit_report") or {}).items()):
        row = {name: {k: rep.get(k) for k in ("status", "n_pairs_available", "n_pairs_used", "n_independent_sessions", "pair_stats", "dependence", "reasons", "reason")
                      if rep.get(k) is not None} for name, rep in sorted(horizons.items())}
        ok = sorted(n for n, r in row.items() if r.get("status") == "OK")
        out[expiry] = {"ok_horizons": ok, "n_ok": len(ok), "n_total": len(row), "horizons": row}
    return out


def load_obs_and_summary(rows):
    """(observations, evidence_summary). The summary is the ADAPTER's own accounting -- what actually became evidence after every refusal/drop
    (missing keys, quotes, crossed markets ...), not the job's pre-adapter row counts."""
    import bnf_legacy_evidence_v1 as leg
    snaps = [leg.normalize_snapshot({k: r.get(k) for k in ("snapshot_id", "session_date", "poll_ms", "saved_now_ms",
                                                          "db_arrival_ms", "expiry", "atm", "spot", "legs")}) for r in rows]
    verdict = leg.iv_unit_verdict(snaps, calendar=cal.DEFAULT_CALENDAR)
    if verdict["status"] != "VERIFIED":
        raise SystemExit("IV unit unverified: %r" % verdict)
    obs, _ = leg.observations(snaps, iv_verdict=verdict)
    usable = [x for x in snaps if x.get("legs")]
    totals = {}
    for x in snaps:
        for k, v in (x.get("diagnostics") or {}).items():
            totals[k] = totals.get(k, 0) + v
    reasons = {}
    for x in snaps:
        for rr in x.get("reasons") or []:
            key = str(rr).split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    by_month = {}
    for sd in {x["session_date"] for x in usable}:
        by_month[sd[:7]] = by_month.get(sd[:7], 0) + 1
    obs_sessions = sorted({o["session_date"] for o in obs})
    src = {}
    by_id = {str(r.get("snapshot_id")): r.get("clock_source", CLOCK_CONTEXT) for r in rows}
    for x in usable:
        c = by_id.get(str(x.get("snapshot_id")), CLOCK_CONTEXT)
        src[c] = src.get(c, 0) + 1
    summary = {"clock_provenance": {"usable_snapshots_by_clock_source": src,
                                    "note": "No exchange timestamp and no independent receipt time exist on any row; table rows copy the device poll clock into saved_now_ms, so the "
                                            "poll-vs-saved disagreement check cannot detect clock faults there.",
                                    "availability_rule": "device poll clock (DEVICE_POLL_CLOCK_RESEARCH_PROXY)"},
               "snapshots_in": len(snaps), "snapshots_with_usable_legs": len(usable),
               "usable_session_dates": sorted({x["session_date"] for x in usable}), "usable_sessions_by_month": dict(sorted(by_month.items())),
               "observations": len(obs), "observation_session_dates": obs_sessions,
               "observation_expiries": sorted({str(o["expiry"]) for o in obs}),
               "leg_diagnostic_totals": totals, "snapshot_refusal_reasons": reasons, "iv_unit_verdict": verdict.get("status")}
    return obs, summary


def load_obs_from_rows(rows):
    return load_obs_and_summary(rows)[0]


def published_row(rest, session):
    key = KEY_PREFIX + session
    rows = rest.get("app_config?key=eq.%s&select=value" % urllib.parse.quote(key)) or []
    return rows[0] if rows else None


def verify_publication(value, session, now_ms):
    text = value if isinstance(value, str) else json.dumps(value)
    with tempfile.TemporaryDirectory(prefix="bnf_job_verify_") as scratch:
        return json.loads(entry.install_artifact_bundle_json(scratch, text, now_ms, session))


def valid_publication(proof, session):
    return (proof.get("session_date") == session and bool(proof.get("installed"))
            and not proof.get("error") and not proof.get("rejected"))


def already_published(rest, session, now_ms):
    row = published_row(rest, session)
    return row is not None and valid_publication(verify_publication(row["value"], session, now_ms), session)


def existing_publication(session):
    return {"session": session, "published": False, "skipped": "ALREADY_PUBLISHED_AND_VALID", "key": KEY_PREFIX + session}


_ISO_DATE = __import__("re").compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def validate_session(session, now_ms):
    """`auto`, or a REAL ISO date that is an NSE session and not already past. Anything else is refused BEFORE any read or write (the value reaches
    a Supabase service-role context, so it is never trusted: no whitespace, no shell/URL metacharacters, no impossible date)."""
    if session == "auto":
        return session
    if not isinstance(session, str) or not _ISO_DATE.match(session):
        raise SystemExit("SESSION_INVALID: must be 'auto' or YYYY-MM-DD")
    try:
        d = date.fromisoformat(session)
    except ValueError:
        raise SystemExit("SESSION_INVALID: not a real calendar date")
    try:
        if not cal.DEFAULT_CALENDAR.is_session(d):
            raise SystemExit("SESSION_NOT_AN_NSE_SESSION")
    except cal.CalendarUnavailable:
        raise SystemExit("SESSION_CALENDAR_UNAVAILABLE: the NSE calendar does not cover this date")
    if d < ms.ms_to_ist(now_ms).date():
        raise SystemExit("SESSION_IN_THE_PAST: a bundle for a finished session is never produced")
    return session


def bind_raw_availability(obs, rows):
    """Only the verified original path supplies independent arrival times.
    Preserve the exact snapshot link through the legacy parity/IV adapter;
    no availability is invented for its ordinary production input.
    """
    by_id = {r["snapshot_id"]: r for r in rows}
    for o in obs:
        row = by_id.get(o["snapshot_id"])
        if (row is None or row["expiry"] != o["expiry"] or row["poll_ms"] != o["t_ms"]
                or type(row.get("db_arrival_ms")) is not int or row["db_arrival_ms"] < o["t_ms"]):
            raise ValueError("RAW_OBSERVATION_PROVENANCE_MISMATCH")
        o.update(known_at_ms=row["db_arrival_ms"], original_receipt_sha256=row["receipt_sha256"],
                 clock_basis="SERVER_STAMPED_RAW_RECEIPT_RESEARCH_ONLY")


def run(rest, *, now_ms, session, expiries, lookback_days, daily_overnight_share, publish, dte_half=5, ensure=False, overnight_provenance=None,
        identity_resolver=None, verified_raw_input=None):
    if verified_raw_input is not None and (publish or ensure or identity_resolver is not None):
        raise SystemExit("VERIFIED_RAW_INPUT_REVIEW_ONLY")
    session = validate_session(session, now_ms)
    session = next_session(now_ms) if session == "auto" else session
    previous = published_row(rest, session) if ensure and publish else None
    if previous is not None and valid_publication(verify_publication(previous["value"], session, now_ms), session):
        return existing_publication(session)
    start = (date.fromisoformat(session) - timedelta(days=lookback_days)).isoformat()
    end = (date.fromisoformat(session) - timedelta(days=1)).isoformat()
    raw_manifest = None
    if verified_raw_input is None:
        rows, seen_expiries = fetch_panel_all(rest, start, end, resolver=identity_resolver)
    else:
        # Explicit offline source: no REST fallback, never allowed to publish.
        from bnf_verified_publisher_input import prepare as prepare_verified_raw
        originals, owner = verified_raw_input
        rows, raw_manifest = prepare_verified_raw(originals, owner=owner, session=session, start_session=start, cutoff=_utc_z(now_ms), full_regular_grid=True)
        seen_expiries = raw_manifest["expiries"]
    identity_report = None
    if identity_resolver is not None:
        identity_report = dict(drop_reused_recovered(rows), resolver=dict(identity_resolver.counts),
                               recovered_legs_in_panel=sum(r.get("identity_recovered_legs", 0) for r in rows),
                               master_files={"ok": sum(1 for s in identity_resolver.files.values() if s == 200),
                                             "missing": {d: s for d, s in sorted(identity_resolver.files.items()) if s != 200}},
                               source="NSE dated F&O contract master (NSE_FO_contract_DDMMYYYY.csv.gz), as-of-session-date file only")
    if not rows:
        if raw_manifest is not None:
            return {"session": session, "published": False, "status": "NO_VERIFIED_PANEL_ROWS",
                    "authority": "RESEARCH_ONLY_NO_PUBLICATION", "verified_original_input": raw_manifest}
        raise SystemExit("NO_PANEL_ROWS")
    if expiries == ["auto"]:
        expiries = upcoming_monthly_expiries(session, 3) or sorted({e for e in seen_expiries if e >= session})[:3]
    obs, evidence = load_obs_and_summary(rows)
    if raw_manifest is not None:
        bind_raw_availability(obs, rows)
        evidence["verified_original_input"] = raw_manifest
        evidence["clock_provenance"]["availability_rule"] = "max(origin,target independent server arrival)"
        evidence["clock_provenance"]["note"] = (
            "Owner-scoped original HTTP receipt plus server-stamped arrival marker; "
            "receipt is still a research quote proxy, not an exchange clock. "
            "Marker trust requires authorized export and verified DB guard.")
    bundle = producer.produce(obs, session=session, expiries=expiries, daily_overnight_share=daily_overnight_share,
                              dte_half=dte_half, now_ms=now_ms, overnight_provenance=overnight_provenance,
                              **({"min_sessions": 15} if raw_manifest is not None else {}))
    if raw_manifest is not None:
        # Never return a publishable bundle or call the installer for this
        # research fit. Producer checks each sealed artifact independently.
        coverage = coverage_of(bundle)
        return {"session": session, "published": False, "authority": "RESEARCH_ONLY_NO_PUBLICATION",
                "status": "RESEARCH_FIT_AVAILABLE" if any(r["n_ok"] for r in coverage.values()) else "NO_QUALIFIED_RESEARCH_FITS",
                "minimum_prior_sessions": 15, "coverage": coverage,
                "adapter_evidence": evidence, "payload_sha256": bundle["payload_sha256"],
                "training_cutoff_ms": bundle["training_cutoff_ms"]}
    got = verify_publication(bundle, session, now_ms)
    if not valid_publication(got, session) or got.get("artifacts_sha256") != bundle["payload_sha256"]:
        raise SystemExit("SELF_CHECK_FAILED: %s" % json.dumps(got)[:400])
    # Causality evidence: every panel row is strictly BEFORE the target session, and every model cutoff precedes its open. A bundle produced after the
    # open is stamped with its true production time and applies only to decisions made after the phone installs it (see
    # bnf_paper_entry_v1.load_artifacts_with_meta).
    open_ms = producer.session_open_ms(session)
    evidence_through = max(r["session_date"] for r in rows)
    assert evidence_through < session, "PANEL_HAS_ROWS_FROM_THE_TARGET_SESSION_OR_LATER"
    tc = bundle.get("training_cutoff_ms") or {}
    assert tc.get("max") is None or tc["max"] < open_ms, "MODEL_CUTOFF_NOT_BEFORE_SESSION_OPEN"
    sessions_used = sorted({r["session_date"] for r in rows if r.get("legs")})
    sessions_without = sorted({r["session_date"] for r in rows} - set(sessions_used))
    report = {"session": session, "expiries": expiries, "panel_rows": len(rows), "panel_sessions_with_legs": len(sessions_used),
              "panel_session_dates_with_legs": sessions_used, "panel_session_dates_without_legs": sessions_without,
              "panel_rows_with_legs": sum(1 for r in rows if r.get("legs")), "adapter_evidence": evidence,
              "evidence_through_session": evidence_through, "session_open_ms": open_ms,
              "training_cutoff_ms": tc, "installed": got["installed"],
              "rejected": got.get("rejected") or {}, "coverage": coverage_of(bundle), "produced_ms": bundle["produced_ms"],
              "published_after_session_open": bundle["produced_ms"] > open_ms,
              "applies_from": "each phone's own installation time (decisions made after it); never earlier decisions",
              "http_errors": {"total": len(getattr(rest, "errors", [])),
                              "by_kind": {k: sum(1 for e in rest.errors if e[2].split(":n=")[0] == k) for k in sorted({e[2].split(":n=")[0] for e in rest.errors})}
                              if getattr(rest, "errors", None) else {}},
              "identity_recovery": identity_report, "overnight": bundle.get("overnight"), "payload_sha256": bundle["payload_sha256"], "published": False}
    if publish:
        key = KEY_PREFIX + session
        if previous is None:
            try:
                rest.insert("app_config", {"key": key, "value": bundle, "updated_at": ms.ms_to_ist(now_ms).isoformat()})
            except urllib.error.HTTPError as error:
                if ensure and error.code == 409 and already_published(rest, session, now_ms):
                    return existing_publication(session)
                raise
        elif not rest.repair_bundle(session, previous["value"], bundle):
            if already_published(rest, session, now_ms):
                return existing_publication(session)
            raise SystemExit("PUBLICATION_REPAIR_CONFLICT: the stored row changed during validation")

        row = published_row(rest, session)
        check = verify_publication(row["value"], session, now_ms) if row is not None else {}
        if (not valid_publication(check, session) or check.get("artifacts_sha256") != bundle["payload_sha256"]
                or check["installed"] != got["installed"]):
            observed_hash = check.get("artifacts_sha256")
            raise SystemExit("READBACK_VERIFY_FAILED: %s" % (check.get("error") or observed_hash or "ROW_MISSING"))
        report.update(published=True, key=key, readback_installed=len(check["installed"]), repaired=previous is not None)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--supabase-url")
    ap.add_argument("--authorized-raw-ndjson", help="OFFLINE REVIEW ONLY: exact authorized original rows")
    ap.add_argument("--raw-owner", help="Exact owner UUID for authorized originals")
    ap.add_argument("--key-env", default="SUPABASE_SERVICE_ROLE_KEY")
    ap.add_argument("--session", default="auto", help="auto, or YYYY-MM-DD (validated: a real NSE session, not in the past)")
    ap.add_argument("--expiry", action="append", default=None)
    ap.add_argument("--lookback-days", type=int, default=400)
    ap.add_argument("--overnight-json", required=True)
    ap.add_argument("--identity-recovery", action="store_true",
                    help="DRY-RUN ONLY research mode: recover missing BNF instrument keys from the dated NSE masters (refused with --publish)")
    ap.add_argument("--overnight-provenance", default=None, help="sidecar (default: <overnight-json minus .json>.provenance.json); required, fail-closed")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--ensure", action="store_true", help="with --publish: skip when a valid bundle for the session is already published")
    ap.add_argument("--now-ms", type=int, default=None)
    a = ap.parse_args()
    if a.identity_recovery and a.publish:                # first, before any read or credential use
        raise SystemExit("IDENTITY_RECOVERY_IS_DRY_RUN_ONLY: the recovered-identity model is not production-ready on coverage alone")
    if a.authorized_raw_ndjson and (a.publish or a.ensure or a.identity_recovery or not a.raw_owner):
        raise SystemExit("VERIFIED_RAW_INPUT_REVIEW_ONLY: owner required; publication, ensure and identity recovery forbidden")
    key = os.environ.get(a.key_env)
    if not a.authorized_raw_ndjson and not a.supabase_url:
        raise SystemExit("supabase-url required for legacy mode")
    if not a.authorized_raw_ndjson and not key:
        raise SystemExit("credential environment variable %s is not set" % a.key_env)
    now = a.now_ms if a.now_ms is not None else int(datetime.now().timestamp() * 1000)
    target_session = next_session(now) if a.session == "auto" else validate_session(a.session, now)
    try:
        share, prov = producer.overnight_input(a.overnight_json, session=target_session, as_of_ms=now,
                                               provenance_path=a.overnight_provenance)
    except ValueError as exc:
        raise SystemExit("OVERNIGHT_INPUT_REFUSED: %s" % exc)
    resolver = None
    if a.identity_recovery:
        import bnf_contract_master_recovery as _rec
        resolver = _rec.IdentityResolver()
    kwargs = dict(now_ms=now, session=target_session, expiries=a.expiry or ["auto"],
                  lookback_days=a.lookback_days, daily_overnight_share=share, publish=a.publish,
                  ensure=a.ensure, overnight_provenance=prov, identity_resolver=resolver)
    if a.authorized_raw_ndjson:
        from pathlib import Path
        from bnf_raw_panel_audit import rows
        report = run(None, verified_raw_input=(rows(Path(a.authorized_raw_ndjson)), a.raw_owner), **kwargs)
    else:
        report = run(Rest(a.supabase_url, key), **kwargs)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
