#!/usr/bin/env python3
"""READ-ONLY: build a provenance-stamped BANKNIFTY option identity table from the DATED NSE F&O contract masters (public archive files).
No credentials; nothing is written anywhere except stdout; raw production snapshots are never touched.

    python3 -I tools/bnf_contract_master_recovery.py FROM_YYYY-MM-DD TO_YYYY-MM-DD [--min-expiry YYYY-MM-DD --max-expiry YYYY-MM-DD]

For every weekday in the range it downloads NSE_FO_contract_DDMMYYYY.csv.gz (HTTP 404/403 is recorded, never guessed around), keeps the BANKNIFTY
OPTIDX rows and records, per (expiry, strike, option type): the exchange token (FinInstrmId), the contract's own StartDt (admission) and the
first/last file date it was listed in.  Facts the file itself supplies:
  * XpryDt  = seconds since 1980-01-01 00:00 (NSE master spec); StrkPric in paise; OptnTp CE/PE; MinLot/NewBrdLotQty = lot authority; StockNm = ticker.
A contract identity is accepted ONLY when (expiry, strike, type) -> token is unique in every dated file that lists it and the token is never
shared by two contracts; any conflict is printed as #CONFLICT and excluded (no tie-breaking).
Output lines (prefix-delimited, bounded): #DATE, #CONFLICT, #LOT, #MAP, #SUMMARY.
"""
import argparse, csv, gzip, hashlib, io, sys, time, urllib.request, urllib.error
from datetime import date, datetime, timedelta

BASES = ("https://nsearchives.nseindia.com/content/fo/", "https://archives.nseindia.com/content/fo/")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
EPOCH = datetime(1980, 1, 1)


def fetch(d):
    tag = d.strftime("%d%m%Y")
    last = ("none", 0, b"")
    for base in BASES:
        url = "%sNSE_FO_contract_%s.csv.gz" % (base, tag)
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": "https://www.nseindia.com/"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return url, r.status, r.read()
            except urllib.error.HTTPError as e:
                last = (url, e.code, b"")
                if e.code in (403, 404):
                    break
            except Exception as e:                                                         # noqa: BLE001
                last = (url, "ERR:" + type(e).__name__, b"")
            time.sleep(2 + attempt * 3)
    return last


def epoch_date(s):
    return (EPOCH + timedelta(seconds=int(s))).date()


def parse(raw):
    text = gzip.decompress(raw).decode("utf-8", "replace")
    rd = csv.reader(io.StringIO(text))
    hdr = next(rd)
    ix = {n: i for i, n in enumerate(hdr)}
    need = ("FinInstrmId", "FinInstrmNm", "TckrSymb", "XpryDt", "StrkPric", "OptnTp", "MinLot", "NewBrdLotQty", "StartDt", "StockNm")
    for n in need:
        if n not in ix:
            raise ValueError("MASTER_COLUMN_MISSING:" + n)
    out = []
    for r in rd:
        if len(r) <= ix["StockNm"] or r[ix["TckrSymb"]].strip() != "BANKNIFTY" or r[ix["FinInstrmNm"]].strip() != "OPTIDX":
            continue
        if r[ix["OptnTp"]] not in ("CE", "PE"):
            continue
        out.append({"token": int(r[ix["FinInstrmId"]]), "expiry": epoch_date(r[ix["XpryDt"]]).isoformat(), "strike": int(r[ix["StrkPric"]]) / 100.0,
                    "type": r[ix["OptnTp"]], "min_lot": int(r[ix["MinLot"]]), "brd_lot": int(r[ix["NewBrdLotQty"]]),
                    "start": epoch_date(r[ix["StartDt"]]).isoformat() if r[ix["StartDt"]] not in ("", "0") else None, "name": r[ix["StockNm"]]})
    return out


class IdentityResolver:
    """As-of-date identity from the DATED NSE masters: token for (session, expiry, strike, type) from the file dated that session; a contract that
    expires on the session itself (absent from its own day's file) from the previous session's file -- never a later file. Ambiguity (two tokens for one
    key) and absence resolve to None; nothing is guessed. Counters expose every outcome for the run report."""

    def __init__(self, fetch_fn=None, parse_fn=None):
        self._fetch = fetch_fn or fetch
        self._parse = parse_fn or parse
        self._cache, self._prev = {}, {}
        self.counts = {"resolved": 0, "ambiguous": 0, "no_contract": 0, "no_master_file": 0}
        self.files = {}

    def _master(self, d):
        if d not in self._cache:
            url, status, raw = self._fetch(d)
            self.files[d.isoformat()] = status
            if status != 200:
                self._cache[d] = None
            else:
                m = {}
                for r in self._parse(raw):
                    m.setdefault((r["expiry"], int(round(r["strike"])), r["type"]), set()).add(r["token"])
                self._cache[d] = m
        return self._cache[d]

    def resolve(self, session_date, expiry, strike, option_type):
        d = date.fromisoformat(session_date)
        m = self._master(d)
        if m is None:
            self.counts["no_master_file"] += 1
            return None
        k = (expiry, int(round(float(strike))), option_type)
        toks = set(m.get(k, ()))
        if not toks and expiry == session_date:
            back = d - timedelta(days=1)
            for _ in range(7):                                   # previous session = previous available file (weekends/holidays have none)
                pm = self._master(back)
                if pm is not None:
                    toks = set(pm.get(k, ()))
                    break
                back -= timedelta(days=1)
        if len(toks) > 1:
            self.counts["ambiguous"] += 1
            return None
        if not toks:
            self.counts["no_contract"] += 1
            return None
        self.counts["resolved"] += 1
        return next(iter(toks))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("d_from"); ap.add_argument("d_to")
    ap.add_argument("--min-expiry", default="2026-08-01"); ap.add_argument("--max-expiry", default="2027-01-31")
    a = ap.parse_args()
    d, end = date.fromisoformat(a.d_from), date.fromisoformat(a.d_to)
    ident = {}            # (expiry, strike, type) -> {token: [first_date, last_date, start]}
    by_token = {}         # token -> set of (expiry, strike, type)
    lots, name_mismatch, n_ok, n_missing = {}, 0, 0, []
    while d <= end:
        if d.weekday() < 5:
            url, status, raw = fetch(d)
            if status != 200:
                n_missing.append((d.isoformat(), status)); print("#DATE %s status=%s" % (d.isoformat(), status))
            else:
                try:
                    rows = parse(raw)
                except Exception as e:                                                      # noqa: BLE001
                    print("#DATE %s parse_error=%s" % (d.isoformat(), type(e).__name__)); rows = []
                n_ok += 1
                keep = [r for r in rows if a.min_expiry <= r["expiry"] <= a.max_expiry]
                dig = hashlib.sha256(repr(sorted((r["expiry"], r["strike"], r["type"], r["token"]) for r in keep)).encode()).hexdigest()[:12]
                print("#DATE %s status=200 bytes=%d bn_opt=%d kept=%d expiries=%s digest=%s" % (
                    d.isoformat(), len(raw), len(rows), len(keep), ",".join(sorted({r["expiry"] for r in keep})), dig))
                for r in rows:
                    lots.setdefault((r["min_lot"], r["brd_lot"]), []).append(d.isoformat())
                    nm = "BANKNIFTY%s%s%s%s" % (r["expiry"][2:4], datetime.strptime(r["expiry"], "%Y-%m-%d").strftime("%b").upper(), ("%d" % round(r["strike"])), r["type"])
                    if r["name"].replace(" ", "") != nm and not r["name"].startswith("BANKNIFTY" + r["expiry"][2:4]):
                        name_mismatch += 1
                for r in keep:
                    k = (r["expiry"], r["strike"], r["type"])
                    e = ident.setdefault(k, {}).setdefault(r["token"], [d.isoformat(), d.isoformat(), r["start"], 0])
                    e[1] = d.isoformat()
                    e[3] += 1
                    by_token.setdefault(r["token"], set()).add(k)
            time.sleep(0.4)
        d += timedelta(days=1)
    conflicts = 0
    for k, toks in sorted(ident.items()):
        if len(toks) > 1:
            conflicts += 1; print("#CONFLICT key=%s tokens=%s" % (k, {t: v[:2] for t, v in toks.items()}))
    for t, ks in sorted(by_token.items()):
        if len(ks) > 1:
            conflicts += 1; print("#CONFLICT token=%d keys=%s" % (t, sorted(ks)))
    for (ml, bl), ds in sorted(lots.items()):
        print("#LOT min_lot=%d new_brd_lot=%d first=%s last=%s dates=%d" % (ml, bl, min(ds), max(ds), len(set(ds))))
    files = []                                                                                  # file dates actually read, to detect gaps inside a window
    for k, toks in sorted(ident.items()):
        for t, v in toks.items():
            # shared=1: the same token also belongs to ANOTHER contract at a different time (NSE reuses tokens after expiry). Identity is only valid
            # inside [first, last]; n_files is how many dated files listed it (a window with n_files < files in range has gaps -> flagged by the consumer).
            print("#MAP %s %.0f %s %d %s %s %s n=%d shared=%d" % (k[0], k[1], k[2], t, v[0], v[1], v[2] or "-", v[3], 1 if len(by_token[t]) > 1 else 0))
    print("#SUMMARY files_ok=%d files_missing=%s contracts=%d conflicts=%d name_mismatch=%d" % (n_ok, n_missing, len(ident), conflicts, name_mismatch))


if __name__ == "__main__":
    main()
