"""Historical-draw weights for offline comparisons. One context vector per draw start."""
import math
from collections import Counter, defaultdict
from bisect import bisect_left, bisect_right


def aligned_point(item, identity):
    if not item or item.get('instrument_key') != identity['instrument_key'] or item.get('cutoff_ms') != identity['t0_ms']:
        return None
    receipts = item.get('source_receipts_ms')
    point = item.get('features')
    if (not isinstance(receipts,list) or not receipts or
            any(type(t) is not int or not 0 < t <= identity['t0_ms'] for t in receipts)):
        return None
    if not isinstance(point,list) or len(point)!=3 or any(type(v) not in (float,int) or not math.isfinite(v) for v in point):
        return None
    return point


def weights(identities, sessions, paths_per_draw, history, current):
    """Return mass per path, effective session count and the applied E0 shrinkage."""
    if not identities or len(identities)!=len(sessions) or len(sessions)!=len(paths_per_draw):
        raise ValueError('Incomplete draw identities or path counts')
    if any(type(n) is not int or n<1 for n in paths_per_draw):
        raise ValueError('Invalid path count')
    counts=Counter(sessions)
    total_days=len(counts)
    base=[1/(total_days*counts[d]) for d in sessions]
    floor=min(total_days,max(12,.45*total_days))
    def result(mass, shrink, status):
        by_day=defaultdict(float)
        for day,v in zip(sessions,mass):
            by_day[day]+=v
        if min(mass)<0 or abs(math.fsum(mass)-1)>1e-12:
            raise ValueError('Invalid probability mass')
        return dict(per_path=[v/n for v,n in zip(mass,paths_per_draw)],
                    effective_sessions=1/math.fsum(v*v for v in by_day.values()), shrinkage=shrink,status=status)
    points=[aligned_point(history.get((i['instrument_key'],i['t0_ms'])),i) for i in identities]
    if total_days<12 or any(p is None for p in points) or current is None:
        return result(base,1,'E0_INSUFFICIENT_CONTEXT')
    if len(current)!=3 or any(not math.isfinite(x) for x in current):
        raise ValueError('Invalid current context')
    axes=[sorted(p[j] for p in points) for j in range(3)]
    def percentile(p):
        return [(bisect_left(a,v)+bisect_right(a,v))/(2*len(a)) for a,v in zip(axes,p)]
    q=percentile(current)
    raw=[b*math.exp(-math.fsum(abs(a-z) for a,z in zip(q,percentile(p)))) for b,p in zip(base,points)]
    norm=math.fsum(raw)
    raw=[v/norm for v in raw]
    def at(g):
        return result([(1-g)*v+g*b for v,b in zip(raw,base)],g,'CONTEXT_WEIGHTED')
    if at(0)['effective_sessions']>=floor:
        return at(0)
    lo,hi=0.,1.
    for _ in range(52):
        mid=(lo+hi)/2
        if at(mid)['effective_sessions']>=floor:
            hi=mid
        else:
            lo=mid
    return at(hi)
