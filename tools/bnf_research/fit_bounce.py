"""Fit the frozen ATM comparison from the owner's dated development CSV."""
import argparse
import bisect
import csv
import hashlib
import json
import math
from collections import Counter
from pathlib import Path

ARCHIVE_SHA256 = 'f03e0b2c532cb86efa5ca25e0a90f3c88c718081704ad01b75b4cf16a7adb932'


def fit(source):
    if hashlib.sha256(source.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError('Frozen training source mismatch')
    rows = []
    with source.open() as stream:
        for row in csv.DictReader(stream):
            if row['day'] > '2026-12-14':
                raise ValueError('Training cutoff exceeded')
            required = ('futures', 'recent_move', 'since_open', 'up', 'down', 'n', 'CE_net', 'PE_net')
            if any(not row[k] for k in required):
                continue
            f, recent, opening, up, down, n, ce, pe = map(float, (row[k] for k in required))
            if n == 14 and f > 0 and all(map(math.isfinite, (f,recent,opening,up,down,ce,pe))):
                rows.append((row['day'], (10000*opening/f,10000*recent/f,(up-down)/n), ce, pe))
    axes = [sorted(p[j] for _,p,_,_ in rows) for j in range(3)]
    counts = Counter(day for day,_,_,_ in rows)
    coefficients = []
    for day, point, ce, pe in rows:
        ranks = [(bisect.bisect_left(a,v)+bisect.bisect_right(a,v))/(2*len(a)) for a,v in zip(axes,point)]
        w = 1/counts[day]
        coefficients.append([ranks,w,w*ce,w*pe])
    return dict(axes=axes, coefficients=coefficients, training_sha256=ARCHIVE_SHA256)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('csv', type=Path)
    parser.add_argument('model', type=Path)
    args = parser.parse_args()
    args.model.write_text(json.dumps(fit(args.csv), separators=(',',':'), allow_nan=False)+'\n')
