"""F1: overnight variance allocation for the `next_session` horizon, estimated ONLY from
observed close/open intervals in the legacy panel.

The `next_session` leg of the panel runs 14:45 (session d) -> 09:45 (session d+1). In the
engine's trading-time clock that interval carries ~75 trading minutes, but the realised move
also contains the non-trading gap. This script decomposes the leg into three OBSERVED
sub-intervals and reports how much of its variance trading time does not explain:

  A  14:45(d)      -> CLOSE(d)            ~40 trading min   (observed)
  B  CLOSE(d)      -> OPEN_RELIABLE(d+1)  ~5-10 trading min + the gap   (observed)
  C  OPEN_RELIABLE(d+1) -> 09:45(d+1)     ~25-30 trading min (observed)

Explicit treatment of the open-to-09:45 move (C): it is measured, not assumed, and the
open-side mark is the first poll at/after 09:16 IST, NOT the 09:15 poll. The 09:15 poll is
the opening-auction state: measured over the 27 panel sessions its near-ATM relative spread
averages 0.1473 with zero valid vendor IVs, against 0.0030 from 09:16 onward. The
09:15:00-09:16 window and the auction print itself are therefore NOT observable in this
source and are absorbed into leg B, which is stated rather than modelled.

No fixed clamp is imported from any review proposal. The output is an estimate with its own
support count and a refusal when support is short.

Usage: overnight_variance_share.py <panel_raw_dir> <boundary_legs.json> <out_json>
SELECT-only upstream; this script performs no network or database access.
"""
import sys, os, json, glob, math, collections, argparse

sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                         '..', '..', '..', 'app', 'src', 'main', 'python')))
import bnf_legacy_evidence_v1 as leg
import bnf_market_state_v1 as ms
import ev_v12_calendar as cal

MIN_SESSION_PAIRS = 10          # below this the estimate is reported as unsupported
PROVISIONAL_BELOW = 15          # Gemini F9 / owner: treat short panels as provisional
VERSION = 'overnight_variance_share_v1_observed_close_open_only'
OPEN_MARK_RULE = 'FIRST_POLL_AT_OR_AFTER_0916_IST_AUCTION_PRINT_EXCLUDED'

ap = argparse.ArgumentParser()
ap.add_argument('panel_raw_dir'); ap.add_argument('boundary_legs'); ap.add_argument('out_json')
a = ap.parse_args()
C = cal.DEFAULT_CALENDAR


def _norm(rows):
    """Run raw rows through the shared adapter; keep only snapshots it accepts."""
    out = []
    for r in rows:
        s = leg.normalize_snapshot({'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'],
                                    'poll_ms': r['poll_ms'], 'saved_now_ms': r.get('saved_now_ms'),
                                    'db_arrival_ms': r.get('db_arrival_ms'), 'expiry': r.get('expiry'),
                                    'atm': r.get('atm'), 'spot': r.get('spot'), 'legs': r.get('legs')},
                                   calendar=C)
        if s['status'] == 'OK':
            s['_boundary'] = r.get('boundary')
            out.append(s)
    return out


def _atm_iv(obs_for_snap):
    """Resolved ATM IV: least-squares line of iv on ln(K/F), evaluated at the forward.

    The IV is the engine-convention re-solve (F2), never the vendor value, because the
    overnight question is exactly where the two conventions disagree."""
    xs = [math.log(o['strike'] / o['forward']) for o in obs_for_snap]
    ys = [o['iv'] for o in obs_for_snap]
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    my = sum(ys) / n
    if sxx <= 0:
        return my
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx          # value of the line at ln(K/F) = 0


def marks(snaps, verdict):
    """snapshot -> (forward, resolved ATM IV, t_ms, expiry) keyed by (session_date, tag)."""
    obs, _ = leg.observations(snaps, iv_verdict=verdict, repeated_mark_scan=False, calendar=C)
    by_snap = collections.defaultdict(list)
    for o in obs:
        by_snap[o['snapshot_id']].append(o)
    res = {}
    for s in snaps:
        rows = by_snap.get(s['snapshot_id'])
        if not rows:
            continue
        res[s['snapshot_id']] = {'session_date': s['session_date'], 'expiry': s['expiry'],
                                 't_ms': s['t_ms'], 'forward': rows[0]['forward'],
                                 'atm_iv': _atm_iv(rows), 'n_legs': len(rows),
                                 'boundary': s.get('_boundary')}
    return res


# ---- load the 6-slot panel and the two boundary marks ------------------------------------
panel_rows = []
for f in sorted(glob.glob(os.path.join(a.panel_raw_dir, 'batch_*.json'))):
    panel_rows += json.load(open(f))
bnd_rows = json.load(open(a.boundary_legs))

panel_snaps = _norm(panel_rows)
bnd_snaps = _norm(bnd_rows)

# One unit verdict over the union, so every mark is scaled identically.
verdict = leg.iv_unit_verdict(panel_snaps + bnd_snaps, calendar=C)
if verdict['status'] != 'VERIFIED':
    json.dump({'version': VERSION, 'status': 'REFUSED_IV_UNIT_UNVERIFIED',
               'iv_unit_verdict': verdict}, open(a.out_json, 'w'), indent=1, sort_keys=True)
    print('REFUSED_IV_UNIT_UNVERIFIED'); sys.exit(0)

pm = marks(panel_snaps, verdict)
bm = marks(bnd_snaps, verdict)


def ist_secs(t_ms):
    d = ms.ms_to_ist(t_ms)
    return d.hour * 3600 + d.minute * 60 + d.second


# Panel slots: nearest to 09:45 and 14:45 within each session.
slot = {}
for v in pm.values():
    s = ist_secs(v['t_ms'])
    for tag, target in (('T0945', 9 * 3600 + 45 * 60), ('T1445', 14 * 3600 + 45 * 60)):
        if abs(s - target) <= 300:
            key = (v['session_date'], tag)
            if key not in slot or abs(s - target) < abs(ist_secs(slot[key]['t_ms']) - target):
                slot[key] = v
for v in bm.values():
    slot[(v['session_date'], v['boundary'])] = v

# Intraday 60m moves inside each session, for the trading-time variance reference.
intraday = collections.defaultdict(list)
by_sess = collections.defaultdict(list)
for v in pm.values():
    by_sess[v['session_date']].append(v)
for sd, vs in by_sess.items():
    vs.sort(key=lambda x: x['t_ms'])
    for x, y in zip(vs, vs[1:]):
        if x['expiry'] != y['expiry']:
            continue
        dt = (ist_secs(y['t_ms']) - ist_secs(x['t_ms']))
        if not 3000 <= dt <= 4200:                       # consecutive hourly slots only
            continue
        intraday[sd].append({'r': math.log(y['forward'] / x['forward']),
                             'div': (y['atm_iv'] - x['atm_iv'])
                                    if (y['atm_iv'] is not None and x['atm_iv'] is not None) else None,
                             'sec': dt})

YTS = ms.YEAR_TRADING_SECONDS if hasattr(ms, 'YEAR_TRADING_SECONDS') else 252 * 22500


def trading_secs(t0, t1, expiry):
    """Trading seconds between two instants, taken from the engine's own tau clock."""
    try:
        return (ms.tau_years(t0, expiry, C) - ms.tau_years(t1, expiry, C)) * YTS
    except Exception:
        return None


sessions = sorted(by_sess)
pairs, skipped = [], collections.Counter()
for i, sd in enumerate(sessions):
    nxt = [s for s in sessions[i + 1:]]
    if not nxt:
        continue
    nd = nxt[0]
    # adjacency is the calendar's, not the panel's: the next panel session must be the next
    # trading session, or the interval spans days the panel never observed.
    try:
        probe, steps = sd, 0
        from datetime import date as _date, timedelta as _td
        d = _date.fromisoformat(sd)
        while steps < 10:
            d = d + _td(days=1); steps += 1
            if C.is_session(d):
                break
        if d.isoformat() != nd:
            skipped['NOT_CONSECUTIVE_TRADING_SESSIONS'] += 1
            continue
    except Exception as exc:
        skipped['CALENDAR_UNAVAILABLE'] += 1
        continue

    need = [(sd, 'T1445'), (sd, 'CLOSE'), (nd, 'OPEN_RELIABLE'), (nd, 'T0945')]
    got = [slot.get(k) for k in need]
    if any(g is None for g in got):
        for k, g in zip(need, got):
            if g is None:
                skipped['MARK_MISSING:' + k[1]] += 1
        continue
    m1445, mclose, mopen, m0945 = got
    exps = {g['expiry'] for g in got}
    if len(exps) != 1:
        skipped['EXPIRY_ROLLED_WITHIN_LEG'] += 1
        continue
    if any(g['atm_iv'] is None for g in got):
        skipped['ATM_IV_UNRESOLVED'] += 1
        continue
    e = got[0]['expiry']
    legA = trading_secs(m1445['t_ms'], mclose['t_ms'], e)
    legB = trading_secs(mclose['t_ms'], mopen['t_ms'], e)
    legC = trading_secs(mopen['t_ms'], m0945['t_ms'], e)
    if None in (legA, legB, legC):
        skipped['TAU_REFUSED'] += 1
        continue
    pairs.append({
        'd': sd, 'd_next': nd, 'expiry': e,
        'r_A': math.log(mclose['forward'] / m1445['forward']),
        'r_B': math.log(mopen['forward'] / mclose['forward']),
        'r_C': math.log(m0945['forward'] / mopen['forward']),
        'div_A': mclose['atm_iv'] - m1445['atm_iv'],
        'div_B': mopen['atm_iv'] - mclose['atm_iv'],
        'div_C': m0945['atm_iv'] - mopen['atm_iv'],
        'sec_A': legA, 'sec_B': legB, 'sec_C': legC,
        'sec_total': legA + legB + legC,
        'intraday_moves': len(intraday.get(sd, [])),
    })
    pairs[-1]['r_total'] = pairs[-1]['r_A'] + pairs[-1]['r_B'] + pairs[-1]['r_C']
    pairs[-1]['div_total'] = pairs[-1]['div_A'] + pairs[-1]['div_B'] + pairs[-1]['div_C']

out = {'version': VERSION, 'open_mark_rule': OPEN_MARK_RULE,
       'clock_basis': leg.CLOCK_BASIS if hasattr(leg, 'CLOCK_BASIS') else 'DEVICE_POLL_CLOCK_RESEARCH_PROXY',
       'iv_basis': leg.IV_BASIS_RESOLVED,
       'unobservable_window': {'what': 'OPENING_AUCTION_AND_0915_TO_0916',
                               'treatment': 'ABSORBED_INTO_LEG_B_NOT_MODELLED',
                               'evidence': 'near-ATM mean relative spread 0.1473 and zero valid vendor IV '
                                           'at the 09:15 poll vs 0.0030 from 09:16 onward'},
       'support': {'session_pairs': len(pairs), 'skipped': dict(skipped),
                   'min_required': MIN_SESSION_PAIRS, 'provisional_below': PROVISIONAL_BELOW},
       'pairs': pairs}

if len(pairs) < MIN_SESSION_PAIRS:
    out['status'] = 'INSUFFICIENT_SUPPORT'
    out['overnight_variance_share'] = None
    json.dump(out, open(a.out_json, 'w'), indent=1, sort_keys=True, default=str)
    print('INSUFFICIENT_SUPPORT pairs=%d' % len(pairs)); sys.exit(0)


def mean(v):
    return sum(v) / len(v)


# Per-session trading-time variance reference, then equal weight per session (F9).
per_sec_r, per_sec_div = [], []
for p in pairs:
    mv = intraday.get(p['d'], [])
    rs = [m['r'] ** 2 / m['sec'] for m in mv]
    ds = [m['div'] ** 2 / m['sec'] for m in mv if m['div'] is not None]
    if rs:
        per_sec_r.append(mean(rs))
    if ds:
        per_sec_div.append(mean(ds))

v_r_per_sec = mean(per_sec_r)
v_div_per_sec = mean(per_sec_div) if per_sec_div else None

obs_var_r = mean([p['r_total'] ** 2 for p in pairs])
obs_var_div = mean([p['div_total'] ** 2 for p in pairs])
exp_sec = mean([p['sec_total'] for p in pairs])

trading_part_r = v_r_per_sec * exp_sec
trading_part_div = (v_div_per_sec * exp_sec) if v_div_per_sec is not None else None

gap_r = obs_var_r - trading_part_r
gap_div = (obs_var_div - trading_part_div) if trading_part_div is not None else None


def share(gap, total):
    if total is None or total <= 0:
        return None
    return max(0.0, gap) / total


out['status'] = 'PROVISIONAL' if len(pairs) < PROVISIONAL_BELOW else 'ESTIMATED'
out['trading_time_reference'] = {
    'variance_per_trading_second_r': v_r_per_sec,
    'variance_per_trading_second_div': v_div_per_sec,
    'sessions_contributing_r': len(per_sec_r), 'sessions_contributing_div': len(per_sec_div),
    'basis': 'MEAN_OVER_SESSIONS_OF_MEAN_SQUARED_60M_SLOT_MOVE_PER_TRADING_SECOND',
    'weighting': 'EQUAL_PER_ENTRY_SLOT_THEN_EQUAL_PER_SESSION'}
out['next_session_leg'] = {
    'mean_trading_seconds': exp_sec,
    'observed_variance_r': obs_var_r, 'trading_time_explained_r': trading_part_r,
    'gap_excess_variance_r': gap_r,
    'observed_variance_div': obs_var_div, 'trading_time_explained_div': trading_part_div,
    'gap_excess_variance_div': gap_div}
out['overnight_variance_share'] = {
    'r': share(gap_r, obs_var_r), 'div': share(gap_div, obs_var_div),
    'meaning': 'FRACTION_OF_NEXT_SESSION_LEG_VARIANCE_NOT_EXPLAINED_BY_TRADING_TIME',
    'equivalent_extra_trading_seconds_r': (max(0.0, gap_r) / v_r_per_sec) if v_r_per_sec else None,
    'equivalent_extra_trading_seconds_div': ((max(0.0, gap_div) / v_div_per_sec)
                                             if (v_div_per_sec and gap_div is not None) else None)}
out['sub_interval_variance'] = {
    k: {'r': mean([p['r_' + k] ** 2 for p in pairs]), 'div': mean([p['div_' + k] ** 2 for p in pairs]),
        'mean_trading_seconds': mean([p['sec_' + k] for p in pairs]),
        'variance_per_trading_second_r': mean([p['r_' + k] ** 2 for p in pairs])
                                          / mean([p['sec_' + k] for p in pairs])}
    for k in ('A', 'B', 'C')}

# ---- session-block bootstrap of the share (resamples SESSION PAIRS, refits nothing else) --
import random

BOOT = 2000
BOOT_METHOD = 'SESSION_PAIR_BOOTSTRAP_OF_VARIANCE_SHARE_NO_MODEL_REFIT'
rng = random.Random(20261206)
idx = list(range(len(pairs)))
sess_r = {p['d']: v for p, v in zip(pairs, per_sec_r)} if len(per_sec_r) == len(pairs) else None
boot = {'r': [], 'div': []}
for _ in range(BOOT):
    pick = [pairs[rng.choice(idx)] for _ in idx]
    ref_r, ref_d = [], []
    for p in pick:
        mv = intraday.get(p['d'], [])
        rs = [m['r'] ** 2 / m['sec'] for m in mv]
        ds = [m['div'] ** 2 / m['sec'] for m in mv if m['div'] is not None]
        if rs:
            ref_r.append(mean(rs))
        if ds:
            ref_d.append(mean(ds))
    if not ref_r:
        continue
    sec = mean([p['sec_total'] for p in pick])
    ov_r = mean([p['r_total'] ** 2 for p in pick])
    s_r = share(ov_r - mean(ref_r) * sec, ov_r)
    if s_r is not None:
        boot['r'].append(s_r)
    if ref_d:
        ov_d = mean([p['div_total'] ** 2 for p in pick])
        s_d = share(ov_d - mean(ref_d) * sec, ov_d)
        if s_d is not None:
            boot['div'].append(s_d)


def _pct(v, q):
    v = sorted(v)
    return v[min(len(v) - 1, max(0, int(q * (len(v) - 1))))] if v else None


out['overnight_variance_share']['bootstrap'] = {
    'method': BOOT_METHOD, 'resamples': BOOT,
    'r': {'p05': _pct(boot['r'], 0.05), 'p50': _pct(boot['r'], 0.50), 'p95': _pct(boot['r'], 0.95),
          'n': len(boot['r'])},
    'div': {'p05': _pct(boot['div'], 0.05), 'p50': _pct(boot['div'], 0.50),
            'p95': _pct(boot['div'], 0.95), 'n': len(boot['div'])}}

# Aug 4-5 are known stress sessions; report whether they are inside the support.
out['support']['stress_sessions_present'] = sorted(
    {p['d'] for p in pairs if p['d'] in ('2026-08-04', '2026-08-05')}
    | {p['d_next'] for p in pairs if p['d_next'] in ('2026-08-04', '2026-08-05')})

json.dump(out, open(a.out_json, 'w'), indent=1, sort_keys=True, default=str)
print(json.dumps({k: v for k, v in out.items() if k != 'pairs'}, indent=1, sort_keys=True, default=str))
