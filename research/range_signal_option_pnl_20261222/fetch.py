"""Read-only Upstox download into DATA. Resumable; throttled below the 2000-requests/30-min account limit.
usage: fetch.py index | contracts | options"""
import calendar, collections, json, os, subprocess, sys, time
import common as C
BASE = "https://api.upstox.com/"
GAP = 0.95                                   # about 1890 requests per 30 min at most
_last = [0.0]


def get(url):
    for attempt in range(5):
        time.sleep(max(0, _last[0] + GAP - time.time())); _last[0] = time.time()
        r = subprocess.run(["curl", "-s", "-m", "60", BASE + url], capture_output=True, text=True).stdout
        try:
            d = json.loads(r)
            if d.get("status") == "success":
                return d["data"]
        except ValueError:
            pass
        time.sleep(5 * 2 ** attempt)
    raise RuntimeError("failed %s: %s" % (url, r[:200]))


def save(name, obj):
    tmp = C.path(name) + ".tmp"; json.dump(obj, open(tmp, "w")); os.replace(tmp, C.path(name))


def index():
    for n, k in C.KEYS.items():
        if os.path.exists(C.path(n + ".json")):
            continue
        rows = {}
        for y in range(2022, 2027):
            for m in range(1, 13):
                b = min("%d-%02d-%d" % (y, m, calendar.monthrange(y, m)[1]), C.P["sessions"]["last"])
                for c in get("v3/historical-candle/%s/minutes/15/%s/%d-%02d-01" % (k, b, y, m))["candles"]:
                    rows[c[0]] = c[:5]
        save(n + ".json", [rows[t] for t in sorted(rows)])


def contracts():
    out = {}
    for n in ("NF", "BNF"):
        out[n] = {}
        for e in get("v2/expired-instruments/expiries?instrument_key=" + C.KEYS[n]):
            if e > C.P["sessions"]["first"]:
                rows = get("v2/expired-instruments/option/contract?instrument_key=%s&expiry_date=%s" % (C.KEYS[n], e))
                out[n][e] = {"%d%s" % (r["strike_price"], r["instrument_type"]): [r["instrument_key"], r["lot_size"]] for r in rows}
        for r in get("v2/option/contract?instrument_key=" + C.KEYS[n]):
            out[n].setdefault(r["expiry"], {}).setdefault("%d%s" % (r["strike_price"], r["instrument_type"]), [r["instrument_key"], r["lot_size"]])
        out[n] = {e: v for e, v in out[n].items() if v}
    save("contracts.json", out)


def windows(day_rows):
    """Keep only the minutes the protocol can use."""
    out = collections.defaultdict(dict)
    for c in day_rows:
        hm = c[0][11:16]
        if "10:16" <= hm <= "10:30" or "15:00" <= hm <= "15:20":
            out[c[0][:10]][hm] = [c[4], c[5]]
    return out


def options():
    need = collections.defaultdict(set)
    for r in C.plan():
        for l in r["legs"].values():
            need[l["key"]].add(r["day"])
    f = C.path("minutes.jsonl"); done = set()
    if os.path.exists(f):
        done = {json.loads(x)["key"] for x in open(f) if x.endswith("\n")}
    todo = [k for k in sorted(need) if k not in done]
    print("contracts", len(need), "todo", len(todo), flush=True)
    with open(f, "a") as fh:
        for i, k in enumerate(todo):
            ds = need[k]; q = k.replace("|", "%7C")
            if k.count("|") == 2:            # expired contract: NSE_FO|token|dd-mm-yyyy
                rows = get("v2/expired-instruments/historical-candle/%s/1minute/%s/%s" % (q, max(ds), min(ds)))["candles"]
            else:
                rows = get("v3/historical-candle/%s/minutes/1/%s/%s" % (q, max(ds), min(ds)))["candles"]
            w = windows(rows)
            fh.write(json.dumps({"key": k, "days": {d: w[d] for d in sorted(ds) if d in w}}) + "\n"); fh.flush()
            if i % 200 == 0:
                print(i, len(todo), time.strftime("%H:%M:%S"), flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    os.makedirs(C.DATA, exist_ok=True)
    {"index": index, "contracts": contracts, "options": options}[sys.argv[1]]()
