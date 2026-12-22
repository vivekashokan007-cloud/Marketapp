"""BANKNIFTY fixed-holding-period test. usage: hold.py plan | fetch | analyze"""
import bisect, collections, csv, datetime as dt, json, os, random, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "range_signal_option_pnl_20261222"))
import analyze as A, common as C, fetch as U
P = json.load(open(os.path.join(HERE, "protocol.json")))
HOLDS, W = P["holds"], 500
MINUTES = "bnf_hold_minutes.jsonl"
CELLS = [(s, h) for s in ("condor", "credit", "debit") for h in HOLDS]


def legs_for(structure, up, k):
    """[(sign, strike, type)]; sign -1 sold, +1 bought at entry."""
    put, call = [(-1, k["SP"], "PE"), (1, k["LP"], "PE")], [(-1, k["SC"], "CE"), (1, k["LC"], "CE")]
    if structure == "condor":
        return call + put
    if structure == "credit":
        return put if up else call
    return [(1, k["ATM"], "CE"), (-1, k["ATM"] + W, "CE")] if up else [(1, k["ATM"], "PE"), (-1, k["ATM"] - W, "PE")]


def month_ends(expiries):
    last = {}
    for e in sorted(expiries):
        last[e[:7]] = e
    return sorted(last.values())


def plan(days=None, vix=None, contracts=None):
    days = days or C.sessions("BNF"); vix = vix or C.sessions("VIX")
    contracts = contracts or json.load(open(C.path("contracts.json")))["BNF"]
    ds = list(days); ends = month_ends(contracts); out = []; n = P["trend_lookback"]
    for i, d in enumerate(ds):
        if d < P["sessions"]["first"] or i < n or i + max(HOLDS) >= len(ds) or d not in vix:
            continue
        exits = {h: ds[i + h] for h in HOLDS}
        if exits[max(HOLDS)] > P["sessions"]["last"]:
            continue
        j = bisect.bisect_right(ends, exits[max(HOLDS)])
        if j == len(ends):
            continue
        spot, v, e = days[d][3][3], vix[d][3][3], ends[j]
        k = {a: b[0] for a, b in C.strikes("BNF", spot, v).items()}; k["ATM"] = k["AC"]
        up = spot > sum(days[x][24][3] for x in ds[i - n:i]) / n
        legs = {s: legs_for(s, up, k) for s in ("condor", "credit", "debit")}
        out.append({"day": d, "expiry": e, "up": up, "spot": spot, "vix": v, "exits": exits, "legs": legs,
                    "keys": {"%d%s" % (q, t): contracts[e].get("%d%s" % (q, t)) for l in legs.values() for _, q, t in l}})
    return out


def fetch():
    need = collections.defaultdict(set)
    for r in plan():
        for c in r["keys"].values():
            if c:
                need[c[0]].update([r["day"], *r["exits"].values()])
    f = C.path(MINUTES); done = {json.loads(x)["key"] for x in open(f) if x.endswith("\n")} if os.path.exists(f) else set()
    todo = sorted(k for k in need if k not in done); print("contracts", len(need), "todo", len(todo), flush=True)
    with open(f, "a") as fh:
        for i, k in enumerate(todo):
            ds = need[k]; q = k.replace("|", "%7C"); a, b = min(ds), max(ds)
            if k.count("|") == 2:
                rows = U.get("v2/expired-instruments/historical-candle/%s/1minute/%s/%s" % (q, b, a))["candles"]
            else:
                rows, lo, end = [], dt.date.fromisoformat(a), dt.date.fromisoformat(b)
                while lo <= end:                    # live contracts: one-minute history is limited to a month per call
                    hi = min(end, lo + dt.timedelta(days=27))
                    rows += U.get("v3/historical-candle/%s/minutes/1/%s/%s" % (q, hi, lo))["candles"]; lo = hi + dt.timedelta(days=1)
            w = U.windows(rows); fh.write(json.dumps({"key": k, "days": {d: w[d] for d in sorted(ds) if d in w}}) + "\n"); fh.flush()
            if i % 200 == 0:
                print(i, len(todo), time.strftime("%H:%M:%S"), flush=True)
    print("DONE", flush=True)


def clamp(legs, px):
    """Force each vertical's exit value into [0, W] by moving its long leg. Returns prices and whether it moved."""
    px = list(px); hit = False
    for a in range(0, len(legs), 2):
        s, l = (a, a + 1) if legs[a][0] < 0 else (a + 1, a)
        # credit vertical: the sold leg is worth more; debit vertical: the bought leg is worth more
        rich, cheap = (s, l) if legs[a][0] < 0 else (l, s)
        gap = px[rich] - px[cheap]; new = min(W, max(0.0, gap))
        if new != gap:
            px[rich] = px[cheap] + new; hit = True
    return px, hit


def pnl(legs, ein, eout, lot, din, dout, mode):
    cash = 0.0; tot = {"in": [0.0, 0.0], "out": [0.0, 0.0]}
    for (sg, _, _), a, b in zip(legs, ein, eout):
        for side, px, s in (("in", a, sg), ("out", b, -sg)):
            p = max(0.0, px + s * A.half_spread("BNF", px, mode)); cash -= s * p; tot[side][0 if s < 0 else 1] += p
    fi = fo = 0.0
    if mode != "zero":
        fi, fo = A.fee(*tot["in"], len(legs), lot, din), A.fee(*tot["out"], len(legs), lot, dout)
    credit = tot["in"][0] - tot["in"][1]
    risk = ((W - credit) if credit > 0 else -credit) * lot + fi
    return cash * lot - fi - fo, risk, fi + fo


def build():
    mins = {}
    for x in open(C.path(MINUTES)):
        r = json.loads(x); mins[r["key"]] = r["days"]
    rows, st = [], collections.Counter()
    for r in plan():
        for s, legs in r["legs"].items():
            cs = [r["keys"]["%d%s" % (k, t)] for _, k, t in legs]; ids = list(range(len(legs)))
            if not all(cs):
                st[s, "NO_CONTRACT"] += 1; continue
            bars = lambda d: {i: mins.get(cs[i][0], {}).get(d, {}) for i in ids}
            ein, _ = A.fill(bars(r["day"]), ids, "10:16", "10:30")
            if not ein:
                st[s, "NO_ENTRY"] += 1; continue
            ein = [ein[i] for i in ids]
            if clamp(legs, ein)[1] or not 0 < abs(sum(-l[0] * p for l, p in zip(legs, ein))) < W:
                st[s, "BAD_ENTRY"] += 1; continue
            outs = {h: A.fill(bars(d), ids, "15:10", "15:20", "15:00")[0] for h, d in r["exits"].items()}
            if not all(outs.values()):
                st[s, "UNRESOLVED"] += 1; continue
            st[s, "RESOLVED"] += 1
            for h, o in outs.items():
                px, hit = clamp(legs, [o[i] for i in ids]); st[s, "CLAMPED"] += hit
                q = {"structure": s, "hold": h, "day": r["day"], "expiry": r["expiry"], "up": r["up"], "lot": cs[0][1]}
                for m in ("median", "p75", "zero"):
                    a, risk, f = pnl(legs, ein, px, cs[0][1], r["day"], r["exits"][h], m)
                    q[m + "_R"], q[m + "_rs"] = a / risk, a
                    if m == "median":
                        q["risk"], q["fees"] = risk, f
                rows.append(q)
    return rows, st


def infer(rows, n=None):
    """Cell means with max-t adjusted cluster-bootstrap bounds, clustering on expiry month."""
    n = n or P["inference"]["resamples"]; rng = random.Random(P["inference"]["seed"])
    ex = sorted({r["expiry"] for r in rows}); ix = {c: i for i, c in enumerate(CELLS)}; K = len(CELLS)
    cl = {e: [0.0] * (2 * K) for e in ex}
    for r in rows:
        i = ix[r["structure"], r["hold"]]; cl[r["expiry"]][i] += r["median_R"]; cl[r["expiry"]][K + i] += 1
    cl = list(cl.values())
    def means(sample):
        t = [sum(c) for c in zip(*sample)]; return [t[i] / t[K + i] if t[K + i] else 0.0 for i in range(K)]
    m = means(cl); draws = [means(rng.choices(cl, k=len(cl))) for _ in range(n)]
    se = [(sum((d[i] - m[i]) ** 2 for d in draws) / n) ** .5 or 1e-12 for i in range(K)]
    mx = sorted(max(abs(d[i] - m[i]) / se[i] for i in range(K)) for d in draws)
    crit = mx[int(P["inference"]["level"] * n)]
    out = {}
    for c, i in ix.items():
        q = [r for r in rows if (r["structure"], r["hold"]) == c]
        if not q:
            continue
        by = collections.defaultdict(float)
        for r in q:
            by[r["expiry"]] += r["median_R"]
        best = max(by, key=by.get); rest = [r["median_R"] for r in q if r["expiry"] != best]; avg = lambda f: sum(r[f] for r in q) / len(q)
        o = {"n": len(q), "R": m[i], "se": se[i], "lo": m[i] - crit * se[i], "hi": m[i] + crit * se[i], "R_without_best_month": sum(rest) / max(1, len(rest)),
             "p75_R": avg("p75_R"), "gross_R": avg("zero_R"), "rs": avg("median_rs"), "gross_rs": avg("zero_rs"), "fees": avg("fees"), "risk": avg("risk"),
             "win": sum(r["median_rs"] > 0 for r in q) / len(q), "worst_rs": min(r["median_rs"] for r in q), "months_up": sum(v > 0 for v in by.values()), "months": len(by)}
        o["verdict"] = "SUPPORTED" if o["lo"] > 0 and o["R_without_best_month"] > 0 and o["p75_R"] > 0 else "REJECTED" if o["hi"] <= 0 else "NOT_PROVEN"
        out[c] = o
    return out, crit


def analyze():
    rows, st = build(); res, crit = infer(rows)
    for (s, h), o in res.items():                   # protocol max_unresolved_share: every planned entry that produced no trade counts
        bad = sum(v for (x, k), v in st.items() if x == s and k not in ("RESOLVED", "CLAMPED"))
        o["missing_share"] = bad / (bad + st[s, "RESOLVED"])
        if o["missing_share"] > P["max_unresolved_share"]:
            o["bounds_only_verdict"], o["verdict"] = o["verdict"], "INSUFFICIENT_COVERAGE"
    with open(os.path.join(HERE, "trades.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, list(rows[0])); w.writeheader(); w.writerows({k: round(v, 5) if isinstance(v, float) else v for k, v in r.items()} for r in rows)
    status = {"%s/%s" % k: v for k, v in sorted(st.items())}
    json.dump({"protocol": P["id"], "status": status, "critical_t": crit, "cells": {"%s/%d" % c: o for c, o in res.items()}}, open(os.path.join(HERE, "result.json"), "w"), indent=1)
    print(status, "critical t %.2f" % crit)
    for c, o in res.items():
        print("%-7s hold%d %-21s n%d R %+.4f [%+.4f,%+.4f] exbest %+.4f p75 %+.4f gross %+.4f | Rs %+.0f gross %+.0f fees %.0f risk %.0f win %.0f%% worst %.0f months %d/%d" % (
            c[0], c[1], o["verdict"], o["n"], o["R"], o["lo"], o["hi"], o["R_without_best_month"], o["p75_R"], o["gross_R"], o["rs"], o["gross_rs"], o["fees"], o["risk"], 100 * o["win"], o["worst_rs"], o["months_up"], o["months"]))


if __name__ == "__main__":
    if sys.argv[1] == "plan":
        p = plan(); print(len(p), p[0]["day"], p[-1]["day"], "expiries", len({r["expiry"] for r in p}), "up", sum(r["up"] for r in p),
                          "missing", sum(not c for r in p for c in r["keys"].values()), "contracts", len({c[0] for r in p for c in r["keys"].values() if c}))
    else:
        {"fetch": fetch, "analyze": analyze}[sys.argv[1]]()
