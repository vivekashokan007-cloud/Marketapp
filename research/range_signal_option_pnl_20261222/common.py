"""Shared, outcome-free logic: sessions, signal, expiry and strike selection."""
import collections, datetime as dt, json, math, os
HERE = os.path.dirname(os.path.abspath(__file__))
P = json.load(open(os.path.join(HERE, "protocol.json")))
DATA = os.environ.get("RANGE_SIGNAL_DATA", os.path.join(HERE, "data"))
KEYS = {"NF": "NSE_INDEX%7CNifty%2050", "BNF": "NSE_INDEX%7CNifty%20Bank", "VIX": "NSE_INDEX%7CIndia%20VIX"}


def path(name):
    return os.path.join(DATA, name)


def sessions(name):
    """{date: 25 fifteen-minute bars [open, high, low, close]}, full regular sessions only."""
    by = collections.OrderedDict()
    for ts, o, h, l, c in json.load(open(path(name + ".json"))):
        if "09:15" <= ts[11:16] <= "15:15":
            by.setdefault(ts[:10], []).append((o, h, l, c))
    return collections.OrderedDict((d, b) for d, b in by.items() if len(b) == P["sessions"]["require_full_15m_bars"])


def buckets(index_days, vix_days):
    """Causal signal: value at 10:15 and its percentile among the previous LOOKBACK sessions only."""
    look = P["signal"]["lookback"]; hist = []; out = {}
    for d, b in index_days.items():
        if d not in vix_days:
            continue
        first = b[:4]
        x = (max(q[1] for q in first) - min(q[2] for q in first)) / first[0][0] * 1e4 / vix_days[d][3][3]
        if len(hist) >= look:
            pct = sum(h < x for h in hist[-look:]) / look
            out[d] = {"value": x, "pct": pct, "spot": b[3][3], "vix": vix_days[d][3][3],
                      "bucket": "quiet" if pct < P["signal"]["quiet_below"] else "wide" if pct >= P["signal"]["wide_from"] else "mid"}
        hist.append(x)
    return out


def pick_expiry(index, day, expiries):
    es = sorted(expiries)
    if index == "BNF":
        last = {}
        for e in es:
            last[e[:7]] = e
        es = sorted(last.values())
    return next((e for e in es if e > day), None)


def strikes(index, spot, vix):
    s = P["structure"]; g = s["grid"][index]; w = s["width"][index]
    dist = s["sigma_otm"] * spot * vix / 100 / math.sqrt(252)
    rnd = lambda v: int(math.floor(v / g + 0.5) * g)
    sc, sp = rnd(spot + dist), rnd(spot - dist)
    return {"SC": (sc, "CE"), "LC": (sc + w, "CE"), "SP": (sp, "PE"), "LP": (sp - w, "PE"),
            "AC": (rnd(spot), "CE"), "AP": (rnd(spot), "PE")}


def plan():
    """Every trade the protocol asks for, decided without reading any option price."""
    vix = sessions("VIX"); contracts = json.load(open(path("contracts.json"))); out = []
    for index in ("NF", "BNF"):
        for d, sig in buckets(sessions(index), vix).items():
            if not P["sessions"]["first"] <= d <= P["sessions"]["last"]:
                continue
            e = pick_expiry(index, d, contracts[index])
            row = dict(sig, index=index, day=d, expiry=e, legs={}, missing=[])
            if e:
                row["dte"] = (dt.date.fromisoformat(e) - dt.date.fromisoformat(d)).days
                for leg, (k, t) in strikes(index, sig["spot"], sig["vix"]).items():
                    c = contracts[index][e].get("%d%s" % (k, t))
                    if c:
                        row["legs"][leg] = {"strike": k, "type": t, "key": c[0], "lot": c[1]}
                    else:
                        row["missing"].append(leg)
            out.append(row)
    return out
