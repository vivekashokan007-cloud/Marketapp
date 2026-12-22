"""Trade selector test. Protocol: docs/research/TRADE_SELECTOR_TEST_PROTOCOL_20261222.md"""
import sys, os, random, statistics as st
import multiprocessing as mp
import numpy as np
W_ = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [W_, W_ + '/../pylib2']
import joint as J

def walk(D):
    exps = sorted({z['ex'] for z in D}); out = []
    X = np.array([z['x'] for z in D], float)
    for ex in exps[8:]:
        te = [j for j, z in enumerate(D) if z['ex'] == ex]
        start = min(D[j]['d'] for j in te)
        tr = [j for j, z in enumerate(D) if z['exit'] < start]
        if len(tr) < 120: continue
        med = np.nanmedian(X[tr], 0); A = np.where(np.isnan(X[tr]), med, X[tr]); B = np.where(np.isnan(X[te]), med, X[te])
        ev = {}
        for side in ('ce', 'pe'):
            net = np.array([D[j][side] for j in tr]); y = net > 0
            p = J.model('B').fit(A, y).predict_proba(B)[:, 1]
            ev[side] = p * net[y].mean() + (1 - p) * net[~y].mean()
        for j, c, q in zip(te, ev['ce'], ev['pe']):
            out.append((D[j], float(c), float(q)))
    return out

def score(res):
    T = []
    for z, c, q in res:
        if z['ratio'] == z['ratio'] and z['ratio'] > 1.4: continue
        if max(c, q) > 0:
            side = 'ce' if c >= q else 'pe'; T.append((side, z[side]))
    net = [v for _, v in T]; n = len(T)
    return dict(rows=len(res), n=n, calls=sum(s == 'ce' for s, _ in T), mean=st.mean(net) if n else 0, total=sum(net),
                ex_best=sum(net) - max(net) if n else 0, win=100 * st.mean(v > 0 for v in net) if n else 0, net=net)

def procedure(D):
    res = walk(D)
    a = score([r for r in res if r[0]['ex'] < '2026-06-01']); b = score([r for r in res if r[0]['ex'] >= '2026-06-01'])
    lines = [s['n'] >= need and s['mean'] > 0 and s['ex_best'] > 0 for s, need in ((a, 30), (b, 20))]
    pooled = a['net'] + b['net']
    return a, b, lines, st.mean(pooled) if pooled else -1e9

BASE = None
def shuffled(seed):
    rng = random.Random(seed); n = len(BASE)
    blocks = [list(range(i, min(i + 10, n))) for i in range(0, n, 10)]; rng.shuffle(blocks)
    order = [j for b in blocks for j in b]
    D = [dict(z, ce=BASE[j]['ce'], pe=BASE[j]['pe']) for z, j in zip(BASE, order)]
    a, b, lines, pooled = procedure(D)
    return pooled, all(lines)

def show(tag, s):
    print(f"{tag:10s} sessions {s['rows']:3d} | trades {s['n']:3d} (CALL {s['calls']}) winners {s['win']:4.1f}% | "
          f"avg {s['mean']:7.0f} total {s['total']:8.0f} without best {s['ex_best']:8.0f}")

if __name__ == '__main__':
    BASE = J.dataset('1d')
    v = [z[s] for z in BASE for s in ('ce', 'pe')]; w = [x for x in v if x > 0]; l = [x for x in v if x <= 0]
    print(f"ALL 1-day trades {len(v)}: winners {100*len(w)/len(v):.1f}% avg win {st.mean(w):.0f} avg loss {st.mean(l):.0f} "
          f"need {100*-st.mean(l)/(st.mean(w)-st.mean(l)):.1f}% winners to break even; median win {st.median(w):.0f}")
    best = [max(z['ce'], z['pe']) for z in BASE]; print(f"perfect picker: a winner exists on {100*st.mean(x>0 for x in best):.0f}% of days, avg {st.mean([x for x in best if x>0]):.0f}")
    a, b, lines, pooled = procedure(BASE)
    show('learning', a); show('FINAL', b); print('pass lines:', lines, 'pooled avg', round(pooled))
    for h in ('1h', '3d'):
        x, y, _, _ = procedure(J.dataset(h)); show(h + ' L', x); show(h + ' F', y)
    sys.stdout.flush()
    with mp.get_context('fork').Pool(4) as pool:
        S = pool.map(shuffled, range(200))
    beat = 100 * sum(pooled > s for s, _ in S) / len(S)
    print(f'LUCK CHECK: real beats {beat:.0f}% of 200 shuffled runs; shuffled runs passing all lines: {sum(p for _, p in S)}/200')
    print('OVERALL:', 'PASS' if all(lines) and beat >= 90 else 'FAIL')
