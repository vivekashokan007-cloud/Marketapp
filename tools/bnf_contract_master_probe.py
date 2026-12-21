#!/usr/bin/env python3
"""READ-ONLY probe of the dated NSE F&O contract master (NSE_FO_contract_DDMMYYYY.csv.gz). No credentials, no writes, nothing uploaded.

    python3 -I tools/bnf_contract_master_probe.py DDMMYYYY [DDMMYYYY ...]

Prints, per date: HTTP status, bytes, header, a few raw rows, how many BANKNIFTY option rows exist and which expiries/strikes they cover.
Purpose: establish what the file actually contains (fields, token semantics, expiry encoding) before any identity-recovery mapping is built.
"""
import csv, gzip, io, sys, time, urllib.request, urllib.error

BASES = ("https://nsearchives.nseindia.com/content/fo/", "https://archives.nseindia.com/content/fo/")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def fetch(ddmmyyyy):
    last = None
    for base in BASES:
        url = "%sNSE_FO_contract_%s.csv.gz" % (base, ddmmyyyy)
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": "https://www.nseindia.com/"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return url, r.status, r.read()
            except urllib.error.HTTPError as e:
                last = (url, e.code, b"")
                if e.code in (403, 404):
                    break
            except Exception as e:                                   # noqa: BLE001
                last = (url, "ERR:" + type(e).__name__, b"")
            time.sleep(2 + attempt * 3)
    return last


def main():
    for d in sys.argv[1:]:
        url, status, raw = fetch(d)
        print("== %s status=%s bytes=%d" % (url, status, len(raw)))
        if status != 200 or not raw:
            continue
        try:
            text = gzip.decompress(raw).decode("utf-8", "replace")
        except Exception as e:                                       # noqa: BLE001
            print("gunzip failed:", type(e).__name__); continue
        lines = text.splitlines()
        print("lines=%d" % len(lines))
        print("HEADER:", lines[0][:600])
        for ln in lines[1:4]:
            print("ROW:", ln[:400])
        rows = list(csv.reader(io.StringIO(text)))
        hdr = rows[0]
        bn = [r for r in rows[1:] if any("BANKNIFTY" == c.strip().upper() or c.strip().upper().startswith("BANKNIFTY") for c in r)]
        print("banknifty_rows=%d" % len(bn))
        for r in bn[:3]:
            print("BN:", r[:30])
        # distinct values of every low-cardinality column over banknifty rows (shows type/option/expiry encodings)
        for i, name in enumerate(hdr):
            vals = sorted({r[i] for r in bn if i < len(r)})
            if 0 < len(vals) <= 12:
                print("COL[%d] %s -> %s" % (i, name, vals))
            else:
                print("COL[%d] %s -> %d distinct, sample %s" % (i, name, len(vals), vals[:4]))


if __name__ == "__main__":
    main()
