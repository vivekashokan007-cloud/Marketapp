"""Versioned Phase 2 return/IV challenger. Historical controls remain unchanged."""
import math
from collections import Counter

VERSION = "BNF_EXPIRY_MEMORY_RANGE_V1"

def scenarios(base, signals, arm):
    draws = base['scenarios']
    counts = Counter(x['session'] for x in draws)
    # Every training session carries equal initial mass, regardless of draw count.
    mass = [1/counts[x['session']] for x in draws]
    if arm not in ('control','prior','weight','range','no_positioning'):
        raise ValueError('unknown experiment')
    direction = signals['prior' if arm == 'prior' else 'direction']
    if arm == 'control' or direction is None:
        return draws, mass, 'CONTROL' if arm=='control' else 'FALLBACK'
    iv = signals['iv'] if arm != 'prior' and signals['iv'] is not None else 0.
    pos = signals['positioning'] if arm not in ('prior','no_positioning') else 0.
    means, scales = {}, {}
    for k in ('r','div'):
        mu = sum(w*x[k] for w,x in zip(mass,draws))/sum(mass)
        means[k] = mu
        scales[k] = math.sqrt(sum(w*(x[k]-mu)**2 for w,x in zip(mass,draws))/sum(mass))
    if not all(scales.values()):
        return draws,mass,'FALLBACK'
    if arm == 'weight':
        for i,x in enumerate(draws):
            z = [math.tanh((x[k]-means[k])/scales[k]) for k in ('r','div')]
            mass[i] *= math.exp(.5*(direction*z[0]+iv*z[1]+pos*abs(z[0])))
        return draws,mass,'WEIGHT'
    # Prespecified shrinkage. Coordinates retain their original pairing and rank.
    # The dispersion increment is positive for stronger positioning movement.
    out = []
    for x in draws:
        y = dict(x)
        for k,score in [('r',direction),('div',iv)]:
            dispersion = 1 + .20*iv + .15*pos
            y[k] = means[k] + .35*scales[k]*score + dispersion*(x[k]-means[k])
        out.append(y)
    return out,mass,'PRIOR' if arm=='prior' else 'RANGE'
