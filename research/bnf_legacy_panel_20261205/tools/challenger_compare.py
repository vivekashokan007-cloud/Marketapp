#!/usr/bin/env python3
"""Head-to-head: M2X baseline vs the frozen M2X_VOL_SCALED_v1 challenger (review Part 2).

The challenger specification is frozen in M2X_VOL_SCALED_V1_SPEC.md and this script refuses to
run unless that file still hashes to FROZEN_SPEC_SHA256. Both models see the same eligible
contracts, the same chronological decisions and the same realised outcomes; a fold either
model refuses is excluded from both and counted.

Neither model applies any corrective width multiplier. 6.36, 1.01 and the scorer's own
implied_width_factor are measurements, not inputs.

SELECT-only upstream; this script performs no network or database access.

Usage: challenger_compare.py <raw_dir> <out_json> [--dte-half 5] [--k 64] [--lots 1]
"""
from __future__ import annotations

import argparse, collections, glob, hashlib, json, math, os, sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(HERE, '..', '..', '..', 'app', 'src', 'main', 'python')))

import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_calendar as cal                 # noqa: E402
import ev_v12_fees as fees                    # noqa: E402
import contract_lot_table as lot              # noqa: E402
import score_outcome_bounds as bounds         # noqa: E402

C = cal.DEFAULT_CALENDAR
HORIZONS = ('60m', '120m', 'next_session')
DECISION_IST = (9, 45)
QUANTILES = (0.10, 0.50, 0.75, 0.90)
NOMINALS = (0.80, 0.90)
PROVISIONAL_BELOW = 15
SIGMA0_FLOOR = 0.01
STRESS = ('2026-08-04', '2026-08-05')
VERSION = 'm2x_baseline_vs_vol_scaled_v1_compare_v1'
FROZEN_SPEC = os.path.join(HERE, '..', 'M2X_VOL_SCALED_V1_SPEC.md')
FROZEN_SPEC_SHA256 = '3f2fa94a417aa8b12bfbfce9f4cdde05338201cad38ebc04ab13e61b6c8e51db'
CHALLENGER_ID = 'M2X_VOL_SCALED_v1'
STRUCTURES = ('LONG_CE', 'LONG_PE', 'DEBIT_CALL_VERTICAL', 'CREDIT_PUT_VERTICAL')


def assert_spec_frozen():
    with open(FROZEN_SPEC, 'rb') as fh:
        got = hashlib.sha256(fh.read()).hexdigest()
    if got != FROZEN_SPEC_SHA256:
        raise SystemExit('FROZEN_SPEC_CHANGED expected=%s got=%s' % (FROZEN_SPEC_SHA256, got))
    return got


# ------------------------------------------------------------------ shared helpers
def _mean(v):
    return math.fsum(v) / len(v)


def _var(v):
    if len(v) < 2:
        return None
    m = _mean(v)
    return math.fsum((x - m) ** 2 for x in v) / (len(v) - 1)


def _q(v, p):
    s = sorted(v)
    return s[min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))]


def pinball(d, y, q):
    f = _q(d, q)
    return (q * (y - f)) if y >= f else ((1.0 - q) * (f - y))


def winkler(d, y, nominal):
    a = 1.0 - nominal
    lo, hi = _q(d, a / 2.0), _q(d, 1.0 - a / 2.0)
    s = hi - lo
    if y < lo:
        s += (2.0 / a) * (lo - y)
    elif y > hi:
        s += (2.0 / a) * (y - hi)
    return s


def width(d, nominal):
    a = 1.0 - nominal
    return _q(d, 1.0 - a / 2.0) - _q(d, a / 2.0)


def crps(d, y):
    x = sorted(d)
    n = len(x)
    t1 = math.fsum(abs(v - y) for v in x) / n
    t2 = math.fsum((2 * i - n + 1) * v for i, v in enumerate(x)) / (n * n)
    return t1 - t2


def covered(d, y, nominal):
    a = 1.0 - nominal
    return 1.0 if _q(d, a / 2.0) <= y <= _q(d, 1.0 - a / 2.0) else 0.0


def atm_iv(rows):
    """OLS line of leg IV on ln(K/F), evaluated at the forward. Spec step 1, reused verbatim
    from tools/overnight_variance_share.py."""
    xs = [math.log(o['strike'] / o['forward']) for o in rows]
    ys = [o['iv'] for o in rows]
    n = len(xs)
    if n < 3:
        return None
    mx, my = _mean(xs), _mean(ys)
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return my
    b = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx


def decision_cutoff_ms(session_date):
    y, m, d = (int(x) for x in session_date.split('-'))
    return ms.ist_to_ms(datetime(y, m, d, DECISION_IST[0], DECISION_IST[1], tzinfo=ms.IST))


def slot_label(t_ms):
    d = ms.ms_to_ist(t_ms)
    return '%02d:%02d' % (d.hour, d.minute - d.minute % 15)


def load_rows(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, 'batch_*.json'))):
        with open(f) as fh:
            rows += json.load(fh)
    rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))
    return rows


def normalize(rows):
    return [leg.normalize_snapshot({
        'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'], 'poll_ms': r['poll_ms'],
        'saved_now_ms': r.get('saved_now_ms'), 'db_arrival_ms': r.get('db_arrival_ms'),
        'expiry': r.get('expiry'), 'atm': r.get('atm'), 'spot': r.get('spot'),
        'legs': r.get('legs')}, calendar=C) for r in rows]


# ------------------------------------------------------------------ structures and P&L
def build_structures(entry_rows, step):
    """Owner-permitted family only: bought CE, bought PE, and fully hedged two-leg verticals.
    No naked short leg, no four-leg structure. Legs are (option_type, strike, qty) with
    qty +1 bought and -1 sold; every structure nets to zero unhedged short exposure."""
    F = entry_rows[0]['forward']
    ks = sorted({o['strike'] for o in entry_rows})
    if len(ks) < 6 or not step:
        return []
    above = [k for k in ks if k >= F]
    below = [k for k in ks if k <= F]
    if not above or not below:
        return []
    ca, pb = above[0], below[-1]

    def has(t, k):
        return any(o['option_type'] == t and o['strike'] == k for o in entry_rows)

    out = []
    if has('CE', ca):
        out.append({'name': 'LONG_CE', 'legs': [('CE', ca, +1)]})
    if has('PE', pb):
        out.append({'name': 'LONG_PE', 'legs': [('PE', pb, +1)]})
    k_short_c = ca + 2 * step
    if has('CE', ca) and has('CE', k_short_c):
        out.append({'name': 'DEBIT_CALL_VERTICAL', 'legs': [('CE', ca, +1), ('CE', k_short_c, -1)]})
    k_sell_p, k_buy_p = pb - 2 * step, pb - 3 * step
    if has('PE', k_sell_p) and has('PE', k_buy_p):
        out.append({'name': 'CREDIT_PUT_VERTICAL', 'legs': [('PE', k_sell_p, -1), ('PE', k_buy_p, +1)]})
    return out


def leg_quote(rows, t, k, instrument_key=None):
    for o in rows:
        if o['option_type'] == t and o['strike'] == k and (instrument_key is None or o['instrument_key'] == instrument_key):
            return o
    return None


def entry_economics(structure, entry_rows, units, trade_date):
    """Executable entry: bought legs pay the ASK, sold legs receive the BID."""
    buy_pts = sell_pts = 0.0
    detail = []
    for t, k, qty in structure['legs']:
        o = leg_quote(entry_rows, t, k)
        if o is None or o.get('ask') is None or o.get('bid') is None:
            return None
        px = o['ask'] if qty > 0 else o['bid']
        if not (px and px > 0):
            return None
        if qty > 0:
            buy_pts += px
        else:
            sell_pts += px
        detail.append({'option_type': t, 'strike': k, 'qty': qty, 'entry_px': px,
                       'instrument_key': o['instrument_key'],
                       'entry_bid': o['bid'], 'entry_ask': o['ask'], 'entry_iv': o['iv'],
                       'rel_half_spread': (o['ask'] - o['bid']) / (2.0 * ((o['ask'] + o['bid']) / 2.0))
                                          if (o['ask'] + o['bid']) > 0 else None})
    fee = fees.one_side_fee(sell_pts, buy_pts, len(structure['legs']), units, trade_date)
    return {'net_debit_points': buy_pts - sell_pts, 'buy_points': buy_pts, 'sell_points': sell_pts,
            'entry_fee_rupees': fee, 'legs': detail}


def realised_exit(ent, exit_rows, units, trade_date):
    """Executable exit from the OBSERVED exit chain: close a bought leg at the BID, buy back a
    sold leg at the ASK. Any leg absent from the exit chain makes this a missing exit."""
    buy_pts = sell_pts = 0.0
    marks = []
    for lg in ent['legs']:
        o = leg_quote(exit_rows, lg['option_type'], lg['strike'], lg['instrument_key'])
        if o is None or o.get('bid') is None or o.get('ask') is None:
            return None, 'missing_exit'
        px = o['bid'] if lg['qty'] > 0 else o['ask']
        if not (px and px > 0):
            return None, 'missing_exit'
        if lg['qty'] > 0:
            sell_pts += px                 # closing a long is a sale
        else:
            buy_pts += px                  # closing a short is a purchase
        marks.append(px)
    fee = fees.one_side_fee(sell_pts, buy_pts, len(ent['legs']), units, trade_date)
    gross_pts = sell_pts - buy_pts - ent['net_debit_points']
    return {'exit_sell_points': sell_pts, 'exit_buy_points': buy_pts, 'exit_fee_rupees': fee,
            'gross_points': gross_pts,
            'after_cost_rupees': gross_pts * units - fee - ent['entry_fee_rupees'],
            'mark_source': 'executable_quote'}, 'executable_quote'


def model_pnl_draws(ent, draws, F0, tau1, units, trade_date):
    """Model exit distribution. Each draw moves the forward by r and every leg's IV by div,
    reprices on Black-76 at the realised exit tau, then applies that leg's OBSERVED entry
    relative half-spread so the modelled exit is charged a spread like a real one. These are
    proxy marks by construction and are counted as such -- never as executable quotes."""
    out = []
    for r, dv in draws:
        F1 = F0 * math.exp(r)
        buy_pts = sell_pts = 0.0
        ok = True
        for lg in ent['legs']:
            iv1 = (lg['entry_iv'] or 0.0) + dv
            if iv1 <= 0 or lg['rel_half_spread'] is None:
                ok = False
                break
            try:
                mid = fc.black76(F1, lg['strike'], tau1, iv1, lg['option_type'], leg.DISCOUNT_DF)
            except Exception:
                ok = False
                break
            h = lg['rel_half_spread']
            px = mid * (1.0 - h) if lg['qty'] > 0 else mid * (1.0 + h)
            px = max(px, 0.05)
            if lg['qty'] > 0:
                sell_pts += px
            else:
                buy_pts += px
        if not ok:
            continue
        try:
            fee = fees.one_side_fee(sell_pts, buy_pts, len(ent['legs']), units, trade_date)
        except fees.FeeUnavailable:
            continue
        gross = sell_pts - buy_pts - ent['net_debit_points']
        out.append(gross * units - fee - ent['entry_fee_rupees'])
    return out


# ------------------------------------------------------------------ one fold, both models
def fit_pair_of_models(cond, cond_std, sigma_star, *, cutoff, target, horizon, expiry, k):
    base = se.fit_m2_cross_expiry(cond, cutoff_ms=cutoff, session_date=target,
                                  horizon_name=horizon, expiry=expiry, expiry_regime='MONTHLY',
                                  k=k, calendar=C, evidence_time_basis=leg.CLOCK_BASIS)
    chal = se.fit_m2_cross_expiry(cond_std, cutoff_ms=cutoff, session_date=target,
                                  horizon_name=horizon, expiry=expiry, expiry_regime='MONTHLY',
                                  k=k, calendar=C, evidence_time_basis=leg.CLOCK_BASIS)
    chal_draws = None
    if chal.get('status') == 'OK':
        chal_draws = [(r * sigma_star, dv * sigma_star) for r, dv in chal['draws']]
    return base, chal, chal_draws


def score_block(draws, ys):
    row = {}
    for q in QUANTILES:
        row['pinball_q%02d' % int(q * 100)] = _mean([pinball(draws, y, q) for y in ys])
    for nom in NOMINALS:
        n = int(nom * 100)
        row['winkler_%d' % n] = _mean([winkler(draws, y, nom) for y in ys])
        row['coverage_%d' % n] = _mean([covered(draws, y, nom) for y in ys])
        row['width_%d' % n] = width(draws, nom)
    row['crps'] = _mean([crps(draws, y) for y in ys])
    return row


def run_horizon(snaps, horizon, *, dte_half, k, lots):
    sessions_all = sorted({s['session_date'] for s in snaps})
    folds, refusals = [], collections.Counter()
    marks = collections.Counter()

    for target in sessions_all:
        # The cutoff is the DECISION SNAPSHOT's own availability time, not a wall-clock 09:45.
        # The panel's 09:45 slot lands a few seconds late (median +8s), so a fixed 09:45:00
        # cutoff leaves the target session with no snapshot at or before it and the decision
        # cannot read its own entry IV. The live brain decides when the poll arrives, so the
        # decision instant is that poll's timestamp: it is excluded from training (strict <)
        # and available as decision-time state, which is exactly the live causal order.
        nominal = decision_cutoff_ms(target)
        dec = sorted((s for s in snaps
                      if s['status'] == 'OK' and s['session_date'] == target
                      and s['t_ms'] >= nominal),
                     key=lambda s: s['t_ms'])
        if not dec:
            refusals['DECISION_SNAPSHOT_MISSING'] += 1
            continue
        dec_snap = dec[0]
        cutoff = dec_snap['t_ms']
        train_snaps = [s for s in snaps if s['status'] == 'OK' and s['t_ms'] < cutoff]
        if not train_snaps:
            refusals['NO_TRAINING_TIME_SNAPSHOTS'] += 1
            continue
        verdict = leg.iv_unit_verdict(train_snaps, calendar=C)          # F7.1
        if verdict['status'] != 'VERIFIED':
            refusals['IV_UNIT_UNVERIFIED_AT_TRAINING_TIME'] += 1
            continue
        train_obs, _ = leg.observations(train_snaps, iv_verdict=verdict,
                                        repeated_mark_scan=False, calendar=C)
        try:
            outcome_sessions = bounds.outcome_dates(target, horizon, C)
        except cal.CalendarUnavailable:
            refusals['OUTCOME_CALENDAR_UNAVAILABLE'] += 1
            continue
        out_snaps = [s for s in snaps if s['status'] == 'OK'
                     and s['session_date'] in outcome_sessions]
        if not out_snaps:
            refusals['NO_OUTCOME_SNAPSHOTS'] += 1
            continue
        tgt_obs, _ = leg.observations(out_snaps, iv_verdict=verdict,
                                      repeated_mark_scan=False, calendar=C)

        by_snap_tr = collections.defaultdict(list)
        for o in train_obs:
            by_snap_tr[o['snapshot_id']].append(o)
        by_snap_tg = collections.defaultdict(list)
        for o in tgt_obs:
            by_snap_tg[o['snapshot_id']].append(o)
        sig_tr = {sid: atm_iv(rows) for sid, rows in by_snap_tr.items()}

        # sigma_star: the ATM IV of the decision snapshot itself (spec step 4).
        sigma_star = atm_iv(by_snap_tg.get(dec_snap['snapshot_id'], []))
        if sigma_star is None or not (sigma_star > SIGMA0_FLOOR):
            refusals['VOL_SCALE_SIGMA_STAR_UNAVAILABLE'] += 1
            folds.append({'target_session': target, 'status': 'VOL_SCALE_SIGMA_STAR_UNAVAILABLE'})
            continue

        train_pairs = [p for p in se.m2_pairs_from_observations(train_obs, horizon_name=horizon, calendar=C)
                       if bounds.eligible_pair(p)]
        tgt_pairs = [p for p in se.m2_pairs_from_observations(tgt_obs, horizon_name=horizon,
                                                             calendar=C)
                     if p['session_date'] == target and bounds.eligible_pair(p, cutoff)]
        if not tgt_pairs:
            refusals['TARGET_SESSION_NO_PAIRS'] += 1
            continue
        exps = {p['expiry'] for p in tgt_pairs}
        if len(exps) != 1:
            refusals['TARGET_SESSION_MIXED_EXPIRY'] += 1
            continue
        expiry = exps.pop()
        tgt_dte = (date.fromisoformat(expiry) - date.fromisoformat(target)).days
        lo, hi = tgt_dte - dte_half, tgt_dte + dte_half
        dte_ix = {(o['instrument_key'], o['t_ms']): o['dte_days'] for o in train_obs}
        snap_at = {(o['instrument_key'], o['t_ms']): o['snapshot_id'] for o in train_obs}
        cond = [p for p in train_pairs
                if lo <= dte_ix.get((p['instrument_key'], p['t0_ms']), -1) <= hi]

        # Spec step 2: standardize by the entry snapshot's ATM IV, refusing rather than defaulting.
        cond_std, dropped = [], 0
        for p in cond:
            sid = snap_at.get((p['instrument_key'], p['t0_ms']))
            s0 = sig_tr.get(sid)
            if s0 is None or not (s0 > SIGMA0_FLOOR):
                dropped += 1
                continue
            # The engine validates its own invariants on every pair: div == iv1 - iv0 exactly,
            # r consistent with f0/f1, and iv0/iv1 strictly positive. So the standardization is
            # applied to the UNDERLYING quantities, not pasted onto the deltas: f1 is rebuilt so
            # that ln(f1/f0) is exactly r/sigma0, and both IVs are divided by sigma0 so their
            # difference is exactly div/sigma0. Every invariant then still holds exactly and the
            # engine validates the challenger's pairs as strictly as the baseline's.
            r_std = p['r'] / s0
            cond_std.append(dict(p, r=r_std, div=p['div'] / s0,
                                 f1=p['f0'] * math.exp(r_std),
                                 iv0=p['iv0'] / s0, iv1=p['iv1'] / s0))

        base, chal, chal_draws = fit_pair_of_models(
            cond, cond_std, sigma_star, cutoff=cutoff, target=target, horizon=horizon,
            expiry=expiry, k=k)

        fold = {'target_session': target, 'target_expiry': expiry, 'target_dte': tgt_dte,
                'sigma_star': sigma_star, 'n_pairs_conditioned': len(cond),
                'n_pairs_standardized': len(cond_std),
                'pairs_dropped_sigma0_unavailable': dropped,
                'baseline_status': base.get('status'), 'challenger_status': chal.get('status')}

        if base.get('status') != 'OK' or chal.get('status') != 'OK':
            for r in (base.get('reasons') or []):
                refusals['BASELINE:' + str(r).split(':')[0]] += 1
            for r in (chal.get('reasons') or []):
                refusals['CHALLENGER:' + str(r).split(':')[0]] += 1
            fold['status'] = 'REFUSED_BY_AT_LEAST_ONE_MODEL'
            folds.append(fold)
            continue

        se.validate_artifact(base, cutoff_ms=cutoff, horizon_name=horizon)
        se.validate_artifact(chal, cutoff_ms=cutoff, horizon_name=horizon)
        legs_probe = [{'state': {'identity': {'strike': 57000.0}, 'forward': {'forward': 57000.0}}}]
        g_b = se.surface_refusal(base['surface_support'], legs_probe, expiry, target)
        g_c = se.surface_refusal(chal['surface_support'], legs_probe, expiry, target)
        if g_b or g_c:
            fold['status'] = 'GATE_REFUSED'
            fold['engine_gate'] = {'baseline': g_b or 'SUPPORTED', 'challenger': g_c or 'SUPPORTED'}
            refusals['ENGINE_GATE_REFUSED'] += 1
            folds.append(fold)
            continue

        base_draws = [(d[0], d[1]) for d in base['draws']]
        units = int(lot.resolve_contract_lot('BNF', target, expiry=expiry)['lot_size']) * lots

        # ---- per entry slot: shock scores and structure P&L, for BOTH models ---------------
        by_slot = collections.defaultdict(list)
        for p in tgt_pairs:
            by_slot[slot_label(p['t0_ms'])].append(p)

        slot_rows = []
        for slot, ps in sorted(by_slot.items()):
            row = {'slot': slot, 'n_pairs': len(ps),
                   'n_contracts': len({p['instrument_key'] for p in ps})}
            for tag in ('r', 'div'):
                ys = [p[tag] for p in ps]
                i = 0 if tag == 'r' else 1
                for mname, dr in (('baseline', base_draws), ('challenger', chal_draws)):
                    blk = score_block([d[i] for d in dr], ys)
                    for kk, vv in blk.items():
                        row['%s_%s_%s' % (mname, tag, kk)] = vv
            # structures at this slot
            ent_sid = {p['t0_ms']: None for p in ps}
            t0 = sorted(ent_sid)[0]
            entry_rows = [o for o in tgt_obs if o['t_ms'] == t0 and o['expiry'] == expiry]
            exit_t = sorted({p['t1_ms'] for p in ps})[0]
            exit_rows = [o for o in tgt_obs if o['t_ms'] == exit_t and o['expiry'] == expiry]
            exit_date = ms.ms_to_ist(exit_t).date().isoformat()
            step = None
            kk_sorted = sorted({o['strike'] for o in entry_rows})
            if len(kk_sorted) > 1:
                step = min(b - a for a, b in zip(kk_sorted, kk_sorted[1:]) if b > a)
            structs = build_structures(entry_rows, step) if entry_rows else []
            srows = []
            for st in structs:
                ent = entry_economics(st, entry_rows, units, target)
                if ent is None:
                    marks['entry_quote_incomplete'] += 1
                    continue
                real, cls = realised_exit(ent, exit_rows, units, exit_date)
                marks[cls] += 1
                if real is None:
                    continue
                try:
                    tau1 = ms.tau_years(exit_t, expiry, C)
                except Exception:
                    marks['exit_tau_refused'] += 1
                    continue
                F0 = entry_rows[0]['forward']
                srow = {'structure': st['name'], 'realised_after_cost_rupees': real['after_cost_rupees'],
                        'entry_fee_rupees': ent['entry_fee_rupees'],
                        'exit_fee_rupees': real['exit_fee_rupees'],
                        'realised_mark_source': real['mark_source'],
                        'model_mark_source': 'proxy_mark_black76_mid_with_observed_entry_half_spread'}
                ok = True
                for mname, dr in (('baseline', base_draws), ('challenger', chal_draws)):
                    pnl = model_pnl_draws(ent, dr, F0, tau1, units, exit_date)
                    if len(pnl) < max(8, len(dr) // 4):
                        ok = False
                        marks['model_pnl_insufficient_draws'] += 1
                        break
                    srow['%s_pnl_crps_rupees' % mname] = crps(pnl, real['after_cost_rupees'])
                    srow['%s_pnl_cov_80' % mname] = covered(pnl, real['after_cost_rupees'], 0.80)
                    srow['%s_pnl_width_80' % mname] = width(pnl, 0.80)
                    srow['%s_pnl_draws_used' % mname] = len(pnl)
                if ok:
                    marks['structures_scored'] += 1
                    srows.append(srow)
            if srows:
                for mname in ('baseline', 'challenger'):
                    for mk in ('pnl_crps_rupees', 'pnl_cov_80', 'pnl_width_80'):
                        row['%s_%s' % (mname, mk)] = _mean([s['%s_%s' % (mname, mk)] for s in srows])
                row['structures'] = srows
            row['n_structures_scored'] = len(srows)
            slot_rows.append(row)

        if not slot_rows:
            fold['status'] = 'NO_SCORABLE_SLOT'
            folds.append(fold)
            continue

        keys = sorted({kk for r in slot_rows for kk, vv in r.items() if isinstance(vv, float)})
        fold['heldout'] = {kk: _mean([r[kk] for r in slot_rows if kk in r])
                           for kk in keys
                           if any(kk in r for r in slot_rows)}
        fold['heldout'].update({'n_slots': len(slot_rows),
                                'n_structures_scored': sum(r['n_structures_scored'] for r in slot_rows),
                                'weighting': 'EQUAL_PER_ENTRY_SLOT_THEN_EQUAL_PER_SESSION'})
        fold['slots'] = [{kk: vv for kk, vv in r.items() if kk != 'structures'} for r in slot_rows]
        fold['status'] = 'OK'
        folds.append(fold)

    scored = [f for f in folds if f.get('status') == 'OK']
    return {'horizon': horizon, 'n_folds': len(folds), 'n_folds_scored': len(scored),
            'n_distinct_sessions_scored': len({f['target_session'] for f in scored}),
            'refusal_reasons': dict(refusals), 'mark_classification': dict(marks),
            'support_status': 'PROVISIONAL' if len(scored) < PROVISIONAL_BELOW else 'SUPPORTED',
            'aggregate': aggregate(scored), 'verdict': verdict_of(scored),
            'stress': stress_rows(scored), 'folds': folds}


def aggregate(scored):
    if not scored:
        return {}
    keys = sorted({kk for f in scored for kk, vv in f['heldout'].items() if isinstance(vv, float)})
    agg = {}
    for m in keys:
        vals, labs = [], []
        for f in scored:
            v = f['heldout'].get(m)
            if v is not None and fc.is_finite_number(v):
                vals.append(v); labs.append(f['target_session'])
        if len(vals) < 2:
            continue
        st = se.stats(vals, sessions=labs)
        agg[m] = {kk: st[kk] for kk in ('session_mean', 'se_session', 't_crit', 'n_sessions',
                                        'uncertainty_status')}
    return agg


def verdict_of(scored):
    """Paired, per-session comparison on the metrics that decide: Winkler interval score and
    CRPS, plus the after-cost option P&L CRPS. Lower is better for all three."""
    out = {'basis': 'PAIRED_PER_SESSION_DIFFERENCE_CHALLENGER_MINUS_BASELINE_LOWER_IS_BETTER'}
    tests = [('winkler_r_80', 'r', 'winkler_80'), ('winkler_div_80', 'div', 'winkler_80'),
             ('crps_r', 'r', 'crps'), ('crps_div', 'div', 'crps')]
    for label, tag, metric in tests:
        d, labs = [], []
        for f in scored:
            b = f['heldout'].get('baseline_%s_%s' % (tag, metric))
            c = f['heldout'].get('challenger_%s_%s' % (tag, metric))
            if b is None or c is None:
                continue
            d.append(c - b); labs.append(f['target_session'])
        if len(d) < 2:
            out[label] = {'status': 'INSUFFICIENT_SUPPORT', 'n': len(d)}
            continue
        st = se.stats(d, sessions=labs)
        m, se_, t = st['session_mean'], st['se_session'], st['t_crit']
        sig = (se_ is not None and se_ > 0 and t is not None and abs(m) > t * se_)
        out[label] = {'mean_difference': m, 'se_session': se_, 't_crit': t,
                      'n_sessions': st['n_sessions'],
                      'challenger_wins': m < 0, 'significant_at_95_one_sided': bool(sig),
                      'sessions_challenger_better': sum(1 for x in d if x < 0), 'n': len(d)}
    for label, key in (('pnl_crps_rupees', 'pnl_crps_rupees'),):
        d, labs = [], []
        for f in scored:
            b = f['heldout'].get('baseline_' + key)
            c = f['heldout'].get('challenger_' + key)
            if b is None or c is None:
                continue
            d.append(c - b); labs.append(f['target_session'])
        if len(d) < 2:
            out[label] = {'status': 'INSUFFICIENT_SUPPORT', 'n': len(d)}
            continue
        st = se.stats(d, sessions=labs)
        m, se_, t = st['session_mean'], st['se_session'], st['t_crit']
        out[label] = {'mean_difference_rupees': m, 'se_session': se_, 't_crit': t,
                      'n_sessions': st['n_sessions'], 'challenger_wins': m < 0,
                      'significant_at_95_one_sided': bool(se_ and se_ > 0 and t and abs(m) > t * se_),
                      'sessions_challenger_better': sum(1 for x in d if x < 0), 'n': len(d)}
    return out


def stress_rows(scored):
    rows = []
    for f in scored:
        if f['target_session'] not in STRESS:
            continue
        h = f['heldout']
        rows.append({'session': f['target_session'], 'sigma_star': f['sigma_star'],
                     **{kk: h[kk] for kk in sorted(h)
                        if isinstance(h.get(kk), float)
                        and ('winkler_80' in kk or 'coverage_80' in kk or 'crps' in kk)}})
    return {'sessions': STRESS, 'note': 'known stress cases, reported separately and inside the aggregate',
            'rows': rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('raw_dir'); ap.add_argument('out_json')
    ap.add_argument('--dte-half', type=int, default=5)
    ap.add_argument('--k', type=int, default=fc.M1_K)
    ap.add_argument('--lots', type=int, default=1)
    ap.add_argument('--horizons', nargs='+', default=list(HORIZONS), help='e.g. 60m 120m next_session sessions_2')
    a = ap.parse_args()
    try:
        horizons = bounds.validate_horizons(a.horizons)
    except (ValueError, fc.EvidenceError) as exc:
        ap.error(str(exc))

    spec_hash = assert_spec_frozen()
    snaps = normalize(load_rows(a.raw_dir))
    results = {h: run_horizon(snaps, h, dte_half=a.dte_half, k=a.k, lots=a.lots) for h in horizons}

    out = {'version': VERSION, 'challenger_id': CHALLENGER_ID,
           'frozen_spec': {'path': 'M2X_VOL_SCALED_V1_SPEC.md', 'sha256': spec_hash,
                           'frozen_before_comparison': True},
           'no_corrective_multiplier': ('neither 6.36 nor 1.01 nor any measured width factor is '
                                        'applied by either model'),
           'evidence': {'source': leg.SOURCE_ID, 'clock_basis': leg.CLOCK_BASIS,
                        'execution_evidence': leg.EXECUTION_EVIDENCE,
                        'iv_basis': leg.IV_BASIS_RESOLVED,
                        'sessions': sorted({s['session_date'] for s in snaps})},
           'settings': {'dte_half_width': a.dte_half, 'k_draws': a.k, 'lots': a.lots,
                        'sigma0_floor': SIGMA0_FLOOR, 'structures': list(STRUCTURES),
                        'fee_identity': ms.fee_identity('2026-08-04'),
                        'decision_cutoff_ist': '%02d:%02d' % DECISION_IST},
           'results': {h: {kk: vv for kk, vv in results[h].items() if kk != 'folds'} for h in horizons},
           'folds': {h: results[h]['folds'] for h in horizons}}
    with open(a.out_json, 'w') as fh:
        json.dump(out, fh, indent=1, sort_keys=True, default=str)

    print('spec frozen sha256 %s' % spec_hash[:16])
    for h in horizons:
        r = results[h]
        print('\n== %s  folds %d scored %d  sessions %d  [%s]'
              % (h, r['n_folds'], r['n_folds_scored'], r['n_distinct_sessions_scored'],
                 r['support_status']))
        print('   marks %s' % r['mark_classification'])
        if r['refusal_reasons']:
            print('   refusals %s' % r['refusal_reasons'])
        for label, v in sorted(r['verdict'].items()):
            if label == 'basis' or not isinstance(v, dict):
                continue
            if v.get('status'):
                print('   %-18s %s (n=%d)' % (label, v['status'], v.get('n', 0)))
                continue
            key = 'mean_difference_rupees' if 'mean_difference_rupees' in v else 'mean_difference'
            print('   %-18s diff %+.6g  %s%s  better_in %d/%d sessions'
                  % (label, v[key], 'CHALLENGER' if v['challenger_wins'] else 'BASELINE',
                     ' (significant)' if v['significant_at_95_one_sided'] else '',
                     v['sessions_challenger_better'], v['n']))
    print('\nwrote', a.out_json)


if __name__ == '__main__':
    main()
