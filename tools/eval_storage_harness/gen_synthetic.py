"""SYNTHETIC day_evaluation-shaped JSON arrays, streamed (never held in memory)."""
import json, os, random, sys
out, spec = sys.argv[1], sys.argv[2:]  # spec items: family:date:MiB
os.makedirs(out, exist_ok=True)
for item in spec:
    fam, date, mib = item.split(':')
    target = int(float(mib) * 1024 * 1024)
    rnd = random.Random(hash(item) & 0xffffffff)
    path = os.path.join(out, f"{fam}_{date}.json")
    n = 0
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write('[')
        written = 1
        while written < target:
            row = {"id": n + 1, "session_date": date, "symbol": rnd.choice(["NIFTY", "BANKNIFTY"]),
                   "strike": 20000 + 50 * rnd.randint(0, 400), "ltp": round(rnd.uniform(1, 900), 2),
                   "iv": round(rnd.uniform(0.08, 0.45), 4), "oi": rnd.randint(0, 9_000_000),
                   "ts": f"{date}T{9 + rnd.randint(0, 6):02d}:{rnd.randint(0, 59):02d}:{rnd.randint(0, 59):02d}+05:30",
                   "is_labelable": rnd.random() < 0.7, "features": [round(rnd.gauss(0, 1), 5) for _ in range(12)]}
            s = (',' if n else '') + json.dumps(row, separators=(',', ':'))
            fh.write(s); written += len(s); n += 1
        fh.write(']')
    old = 1_700_000_000
    os.utime(path, (old, old))
    print(f"GEN {os.path.basename(path)} bytes={os.path.getsize(path)} rows={n}")
