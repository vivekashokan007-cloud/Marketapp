"""Range-signal option P&L. Everything decided by protocol.json; writes trades.csv and result.json."""
import collections, csv, datetime as dt, json, os, random, sys
import common as C
sys.path.insert(0, os.path.join(C.HERE, "..", "..", "app", "src", "main", "python"))
import ev_v12_fees as F
SLIP = json.load(open(os.path.join(C.HERE, "slippage.json")))
SIGN = {"SC": -1, "SP": -1, "LC": 1, "LP": 1, "AC": -1, "AP": -1}     # -1 = sold at entry
IC, CALL, PUT, STR = ("SC", "LC", "SP", "LP"), ("SC", "LC"), ("SP", "LP"), ("AC", "AP")


def half_spread(index, price, mode):
    if mode == "zero":
        return 0.0
    row = [r for r in SLIP[index] if price >= r[0]][-1]
    return row[1 if mode == "median" else 2]


def fee(sell, buy, orders, lot, day):
    return F.one_side_fee(sell, buy, orders, lot, max(day, "2026-01-01"))


def fill(bars, legs, lo, hi, fallback_from=None):
    """Prices at the first minute in [lo, hi] when every leg traded, else the optional last-trade fallback."""
    traded = {l: {m: v[0] for m, v in bars.get(l, {}).items() if v[1] > 0} for l in legs}
    common = sorted(m for m in set.intersection(*(set(t) for t in traded.values())) if lo <= m <= hi)
    if common:
        return {l: traded[l][common[0]] for l in legs}, common[0]
    if fallback_from:
        out = {}
        for l in legs:
            ms = [m for m in traded[l] if fallback_from <= m <= hi]
            if not ms:
                return None, None
            out[l] = traded[l][max(ms)]
        return out, "fallback"
    return None, None


def price_trade(index, day, lot, legs, ein, eout, width, mode):
    """Net result of one lot. Entry sells at trade-half-spread and buys at trade+half-spread; exit reverses."""
    cash = 0.0; sides = {"in": [0.0, 0.0], "out": [0.0, 0.0]}
    for l in legs:
        for side, px, sg in (("in", ein[l], SIGN[l]), ("out", eout[l], -SIGN[l])):
            p = max(0.0, px + sg * half_spread(index, px, mode))
            cash -= sg * p; sides[side][0 if sg < 0 else 1] += p
    fi, fo = (0.0, 0.0) if mode == "zero" else (fee(*sides[s], len(legs), lot, day) for s in ("in", "out"))
    credit = sides["in"][0] - sides["in"][1]
    risk = (width - credit) * lot + fi if width else None
    return {"credit": credit, "pnl": cash * lot - fi - fo, "fees": fi + fo, "risk": risk}


def build():
    minutes = {}
    for line in open(C.path("minutes.jsonl")):
        r = json.loads(line); minutes[r["key"]] = r["days"]
    rows, status = [], collections.Counter()
    for t in C.plan():
        ix, d = t["index"], t["day"]; w = C.P["structure"]["width"][ix]
        def note(s): status[(ix, t["bucket"], s)] += 1
        if any(l in t["missing"] for l in IC) or not t["expiry"]:
            note("NO_CONTRACT"); continue
        bars = {l: minutes.get(c["key"], {}).get(d, {}) for l, c in t["legs"].items()}
        ein, m0 = fill(bars, IC, "10:16", "10:30")
        if not ein:
            note("NO_ENTRY"); continue
        if not 0 < ein["SC"] - ein["LC"] + ein["SP"] - ein["LP"] < w:
            note("BAD_ENTRY_CREDIT"); continue
        eout, m1 = fill(bars, IC, "15:10", "15:20", "15:00")
        if not eout:
            note("UNRESOLVED"); continue
        note("RESOLVED"); lot = t["legs"]["SC"]["lot"]
        r = {k: t[k] for k in ("index", "day", "expiry", "dte", "bucket", "pct", "value", "spot", "vix")}
        r.update(entry=m0, exit=m1, lot=lot)
        for l in IC:
            r[l + "_strike"], r[l + "_in"], r[l + "_out"] = t["legs"][l]["strike"], ein[l], eout[l]
        for name, legs in (("ic", IC), ("call", CALL), ("put", PUT)):
            for mode in ("median", "p75", "zero"):
                q = price_trade(ix, d, lot, legs, ein, eout, w, mode)
                r["%s_%s_R" % (name, mode)] = q["pnl"] / q["risk"]
                if name == "ic":
                    r["ic_%s_pnl" % mode] = q["pnl"]
                    if mode == "median":
                        r["ic_credit"], r["ic_fees"], r["ic_risk"] = q["credit"], q["fees"], q["risk"]
        if all(l in bars for l in STR):
            sin, _ = fill(bars, STR, "10:16", "10:30"); sout, _ = fill(bars, STR, "15:10", "15:20", "15:00")
            if sin and sout:
                a, b = sum(sin.values()), sum(sout.values())
                r["straddle_ret"] = 1 - b / a
                r["straddle_rel_vix"] = a / (t["spot"] * t["vix"] / 100 * (t["dte"] / 365) ** .5)
        rows.append(r)
    return rows, status


def week(d):
    return dt.date.fromisoformat(d).isocalendar()[:2]


def boot(rows, field, ci, n=None):
    """Mean by bucket and quiet-minus-wide with ISO-week cluster bootstrap intervals."""
    n = n or C.P["inference"]["resamples"]; rng = random.Random(C.P["inference"]["seed"])
    names = ("quiet", "mid", "wide", "all"); wk = collections.defaultdict(lambda: [0.0] * 8)
    for r in rows:
        if r.get(field) is None:
            continue
        for g in (r["bucket"], "all"):
            i = names.index(g); a = wk[week(r["day"])]; a[i] += r[field]; a[i + 4] += 1
    cl = list(wk.values())
    def stats(sample):
        s = [sum(c) for c in zip(*sample)]
        m = [s[i] / s[i + 4] if s[i + 4] else float("nan") for i in range(4)]
        return m + [m[0] - m[2]]
    point = stats(cl); draws = [stats(rng.choices(cl, k=len(cl))) for _ in range(n)]
    out = {"weeks": len(cl)}
    for i, g in enumerate(names + ("quiet_minus_wide",)):
        v = sorted(x[i] for x in draws if x[i] == x[i]); q = (1 - ci) / 2
        out[g] = {"mean": point[i], "lo": v[int(q * len(v))], "hi": v[min(len(v) - 1, int((1 - q) * len(v)))]}
        if i < 4:
            out[g]["n"] = int(sum(c[i + 4] for c in cl))
    return out


def verdict(b, unresolved_share):
    if unresolved_share > C.P["integrity"]["max_unresolved_share"]:
        return "INSUFFICIENT_COVERAGE"
    if b["quiet"]["lo"] > 0 and b["quiet_minus_wide"]["lo"] > 0:
        return "SUPPORTED"
    return "REJECTED" if b["quiet"]["hi"] <= 0 else "NOT_SUPPORTED"


def main():
    rows, status = build(); ci = C.P["inference"]["ci"]
    res = {"protocol": C.P["id"], "indices": {}}
    fields = []
    for r in rows:
        fields += [k for k in r if k not in fields]
    with open(os.path.join(C.HERE, "trades.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fields); w.writeheader()
        w.writerows({k: round(v, 6) if isinstance(v, float) else v for k, v in r.items()} for r in rows)
    for ix in ("NF", "BNF"):
        q = [r for r in rows if r["index"] == ix]
        st = {"%s/%s" % (k[1], k[2]): v for k, v in sorted(status.items()) if k[0] == ix}
        total = sum(st.values()); bad = 1 - len(q) / total
        prim = boot(q, "ic_median_R", ci); o = {"status": st, "unresolved_share": bad, "primary": prim, "verdict": verdict(prim, bad)}
        o["rupees_per_lot"] = boot(q, "ic_median_pnl", ci, 2000)
        o["win_rate"] = {g: sum(r["ic_median_pnl"] > 0 for r in q if r["bucket"] == g) / max(1, sum(r["bucket"] == g for r in q)) for g in ("quiet", "mid", "wide")}
        o["avg"] = {k: sum(r[k] for r in q) / len(q) for k in ("ic_credit", "ic_fees", "ic_risk", "dte")}
        o["secondary"] = {f: boot(q, f, .95, 2000) for f in ("ic_zero_R", "ic_p75_R", "call_median_R", "put_median_R", "straddle_ret", "straddle_rel_vix")}
        cuts = {"2024-25": lambda r: r["day"] < "2026", "2026": lambda r: r["day"] >= "2026"}
        cuts.update({"dte<=2": lambda r: r["dte"] <= 2, "dte 3-7": lambda r: 3 <= r["dte"] <= 7, "dte>7": lambda r: r["dte"] > 7})
        o["splits"] = {}
        for k, f in cuts.items():
            s = [r for r in q if f(r)]
            if len(s) >= 40:
                o["splits"][k] = boot(s, "ic_median_R", .95, 2000)
        res["indices"][ix] = o
    json.dump(res, open(os.path.join(C.HERE, "result.json"), "w"), indent=1)
    show = lambda b: " | ".join("%s %+.4f [%+.4f,%+.4f]%s" % (g, b[g]["mean"], b[g]["lo"], b[g]["hi"], " n%d" % b[g]["n"] if "n" in b[g] else "") for g in ("quiet", "mid", "wide", "all", "quiet_minus_wide"))
    for ix, o in res["indices"].items():
        print("=====", ix, o["verdict"], "unresolved %.1f%%" % (100 * o["unresolved_share"]), o["status"]); print(o["avg"], "win", o["win_rate"])
        print("PRIMARY R  ", show(o["primary"])); print("RUPEES     ", show(o["rupees_per_lot"]))
        for k, b in list(o["secondary"].items()) + list(o["splits"].items()):
            print("%-17s" % k, show(b))


if __name__ == "__main__":
    main()
