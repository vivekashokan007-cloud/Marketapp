"""Joint direction test. Protocol: docs/research/JOINT_DIRECTION_TEST_PROTOCOL_20261222.md
Entry = close of the 10:15 candle (10:30); inputs use only candles up to that one and earlier days' closes."""
import sys, os, json, math, random, glob, statistics as st
import multiprocessing as mp
import numpy as np
W_ = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, W_)
from an import E, R, I, days, ix, DY, V  # panel: one ATM CALL/PUT per session, net of costs

def cl(d):
    x = I.get(d + 'T15:15') or I.get(d + 'T15:00'); return x[3] if x else None

C = {d: cl(d) for d in days}
# option OI known at each day's close (500-point strikes)
G = {}; prev = '2024-10-01'
for ex in sorted(DY):
    last = None
    for d in [x for x in days if prev <= x < ex]:
        co = sum(v[d][1] for (k, t), v in DY[ex].items() if t == 'CE' and d in v)
        po = sum(v[d][1] for (k, t), v in DY[ex].items() if t == 'PE' and d in v)
        if co <= 0 or not C[d]: continue
        ks = sorted({k for k, _ in DY[ex]}); oi = lambda k, t: DY[ex].get((k, t), {}).get(d, (0, 0))[1]
        pain = min(ks, key=lambda s: sum(max(0, s - k) * oi(k, 'CE') + max(0, k - s) * oi(k, 'PE') for k in ks))
        cw = max(ks, key=lambda k: oi(k, 'CE')); pw = max(ks, key=lambda k: oi(k, 'PE'))
        G[d] = dict(pcr=po / co, doi=((po - last[1]) - (co - last[0])) / (co + po) if last else np.nan,
                    pain=(pain - C[d]) / C[d], room=((cw - C[d]) - (C[d] - pw)) / C[d])
        last = (co, po)
    prev = ex
FU = {}
for f in glob.glob(W_ + '/c/fu_*.json'):
    ex = f.split('fu_')[1][:-5]
    for z in (json.load(open(f)).get('data') or {}).get('candles', []):
        FU.setdefault(ex, {}).setdefault(z[0][:10], {})[z[0][11:16]] = z[1:7]
P = {}
for f in glob.glob(W_ + '/c/st_*.json'):
    n = os.path.basename(f).split('_')[1]
    for z in json.load(open(f)).get('data', {}).get('candles', []):
        P.setdefault(n, {})[z[0][:16]] = z[4]

def features(e):
    d = e['d']; i = ix[d]; s = e['s0']
    nan = np.nan
    if i < 21: return None
    p = days[i - 1]; o = I[d + 'T09:15'][0]; pc = C[p]
    if not pc: return None
    c = [C[x] for x in days[i - 20:i]]; c = [x for x in c if x]
    ret = [math.log(b / a) for a, b in zip(c[-11:], c[-10:])]
    rv = st.pstdev(ret) * math.sqrt(252) if len(ret) > 7 else nan
    lr = lambda k: math.log(pc / C[days[i - 1 - k]]) if C[days[i - 1 - k]] else nan
    g = G.get(p, {})
    f = [math.log(o / pc), math.log(s / o), lr(1), lr(5), lr(20), (s - min(c)) / (max(c) - min(c) + 1e-9),
         V.get(p, nan), V.get(p, nan) - V.get(days[i - 6], nan), e['iv'], e['iv'] / rv if rv else nan, e['dte'],
         g.get('pcr', nan), g.get('doi', nan), g.get('pain', nan), g.get('room', nan)]
    fu = FU.get(e['ex'], {}); t = fu.get(d, {}); y = fu.get(p, {})
    if '10:15' in t:
        bars = [t[k] for k in sorted(t) if k <= '10:15']; vol = sum(b[4] for b in bars)
        atp = sum((b[1] + b[2] + b[3]) / 3 * b[4] for b in bars) / vol if vol else nan
        first = t[min(t)]; px_ = t['10:15'][3]
        f += [math.log(px_ / s) - .06 * e['dte'] / 365, math.log(px_ / atp), t['10:15'][5] / first[5] - 1 if first[5] else nan]
    else:
        f += [nan] * 3
    y2 = fu.get(days[i - 2], {})
    if y and y2:
        a, b = y[max(y)], y2[max(y2)]
        f += [math.log(a[3] / b[3]), a[5] / b[5] - 1 if b[5] else nan]
    else:
        f += [nan] * 2
    mv = []
    for n in P:
        x, z = P[n].get(d + 'T10:15'), P[n].get(p + 'T15:15')
        if x and z and abs(x / z - 1) < .15: mv.append(math.log(x / z))
    f += [st.mean(mv) - math.log(s / pc), sum(v > 0 for v in mv)] if len(mv) == 4 else [nan, nan]
    return f

def dataset(h):
    out = []
    for r in R[h]:
        f = features(r)
        if f is None: continue
        k = int(h[:-1]); i = ix[r['d']]
        rv = f[8] / f[9] if f[9] == f[9] and f[9] else None
        out.append(dict(ex=r['ex'], d=r['d'], exit=days[i + k], x=f, y=int(r['mv'] > 0), ce=r['ce'], pe=r['pe'],
                        ratio=f[9]))
    out.sort(key=lambda z: z['d'])
    return out

def model(name):
    from sklearn.linear_model import LogisticRegression
    from sklearn.ensemble import RandomForestClassifier
    if name == 'A': return LogisticRegression(C=0.1, max_iter=2000)
    return RandomForestClassifier(n_estimators=300, max_depth=3, min_samples_leaf=20, random_state=7, n_jobs=1)

def walk(D, name):
    exps = sorted({z['ex'] for z in D}); out = []
    X = np.array([z['x'] for z in D], float)
    for ex in exps[8:]:
        te = [j for j, z in enumerate(D) if z['ex'] == ex]
        start = min(D[j]['d'] for j in te)
        tr = [j for j, z in enumerate(D) if z['exit'] < start]
        if len(tr) < 120: continue
        med = np.nanmedian(X[tr], 0); A = np.where(np.isnan(X[tr]), med, X[tr]); B = np.where(np.isnan(X[te]), med, X[te])
        mu, sd = A.mean(0), A.std(0) + 1e-9
        ytr = np.array([D[j]['y'] for j in tr])
        m = model(name).fit((A - mu) / sd, ytr)
        for j, pr in zip(te, m.predict_proba((B - mu) / sd)[:, 1]):
            out.append((D[j], float(pr), float(ytr.mean())))
    return out

def score(res, gate=True):
    brier = st.mean((p - z['y']) ** 2 for z, p, b in res); base = st.mean((b - z['y']) ** 2 for z, p, b in res)
    T = []
    for z, p, b in res:
        if gate and z['ratio'] == z['ratio'] and z['ratio'] > 1.4: continue
        if p >= .55: T.append(('CALL', z['ce'], z['y'] == 1, z['d']))
        elif p <= .45: T.append(('PUT', z['pe'], z['y'] == 0, z['d']))
    n = len(T); net = [t[1] for t in T]
    return dict(rows=len(res), brier=brier, base=base, n=n, mean=st.mean(net) if n else 0, total=sum(net),
                ex_best=sum(net) - max(net) if n else 0, right=100 * st.mean(t[2] for t in T) if n else 0,
                calls=sum(t[0] == 'CALL' for t in T), net=net)

def procedure(D):
    old, new = {}, {}
    for name in 'AB':
        res = walk(D, name)
        old[name] = [r for r in res if r[0]['ex'] < '2026-06-01']
        new[name] = [r for r in res if r[0]['ex'] >= '2026-06-01']
    pick = min('AB', key=lambda n: st.mean((p - z['y']) ** 2 for z, p, b in old[n]))
    a, b = score(old[pick]), score(new[pick])
    lines = [s['brier'] < s['base'] and s['n'] >= need and s['mean'] > 0 and s['ex_best'] > 0 for s, need in ((a, 30), (b, 20))]
    pooled = a['net'] + b['net']
    return pick, a, b, lines, st.mean(pooled) if pooled else -1e9

BASE = None
def shuffled(seed):
    rng = random.Random(seed); n = len(BASE)
    blocks = [list(range(i, min(i + 10, n))) for i in range(0, n, 10)]; rng.shuffle(blocks)
    order = [j for b in blocks for j in b]
    D = [dict(z, y=BASE[j]['y'], ce=BASE[j]['ce'], pe=BASE[j]['pe']) for z, j in zip(BASE, order)]
    _, a, b, lines, pooled = procedure(D)
    return pooled, all(lines)

def show(tag, s):
    print(f"{tag:10s} sessions {s['rows']:3d} | Brier {s['brier']:.4f} vs base {s['base']:.4f} | trades {s['n']:3d} (CALL {s['calls']}) "
          f"right {s['right']:4.1f}% | avg {s['mean']:7.0f} total {s['total']:8.0f} without best {s['ex_best']:8.0f}")

if __name__ == '__main__':
    BASE = dataset('1d')
    print('rows', len(BASE), BASE[0]['d'], BASE[-1]['d'], 'inputs', len(BASE[0]['x']))
    miss = np.isnan(np.array([z['x'] for z in BASE], float)).mean(0)
    print('share missing per input', [round(float(m), 2) for m in miss])
    pick, a, b, lines, pooled = procedure(BASE)
    print('chosen model', pick)
    show('learning', a); show('FINAL', b)
    print('pass lines learning/final:', lines, 'pooled avg per trade', round(pooled))
    other = 'A' if pick == 'B' else 'B'
    res = walk(BASE, other); show('(other) L', score([r for r in res if r[0]['ex'] < '2026-06-01']))
    res = walk(BASE, pick); show('no gate L', score([r for r in res if r[0]['ex'] < '2026-06-01'], False))
    show('no gate F', score([r for r in res if r[0]['ex'] >= '2026-06-01'], False))
    D3 = dataset('3d'); res = walk(D3, pick)
    show('3day L', score([r for r in res if r[0]['ex'] < '2026-06-01'])); show('3day F', score([r for r in res if r[0]['ex'] >= '2026-06-01']))
    sys.stdout.flush()
    with mp.get_context('fork').Pool(4) as pool:
        S = pool.map(shuffled, range(200))
    beat = 100 * sum(pooled > s for s, _ in S) / len(S)
    print(f'LUCK CHECK: real beats {beat:.0f}% of 200 shuffled runs; shuffled runs passing all lines: {sum(p for _, p in S)}/200')
    print('OVERALL:', 'PASS' if all(lines) and beat >= 90 else 'FAIL')
