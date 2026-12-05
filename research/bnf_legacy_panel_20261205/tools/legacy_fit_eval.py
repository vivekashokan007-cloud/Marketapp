#!/usr/bin/env python3
"""Walk-forward M2X fit + chronological held-out evaluation on the legacy BNF panel.

Deliverables 3 and 4 of the 2026-12-05 handoff section 8.

What this does
--------------
For each horizon and each target session D (in chronological order), it fits `fit_m2_cross_expiry` using ONLY pairs
whose entry session is strictly before D and whose single `label_available_ms` is strictly before the decision
cutoff on D, then scores that sealed artifact against the outcomes actually observed on D. Nothing is refitted on
the held-out session and no threshold is tuned here.

Three things this deliberately does NOT do
------------------------------------------
1. It does not call the priced-path threshold bootstrap
   (`bnf_action_selector_v1.policy_bootstrap`, scope RESAMPLES_PRICED_PATHS_REFITS_STOP_TARGET_ONLY_NO_MODEL_REFIT_
   NO_OOS_CALIBRATION) whole-model calibration. That bootstrap resamples priced paths and refits stop/target only;
   it is a resolution device for one percentile of an already-fitted object. The held-out layer here is a separate,
   whole-pipeline evaluation: evidence -> pairs -> M2X fit -> predictive distribution -> scored on unseen sessions.
2. It never treats overlapping pairs as independent observations. Within one session the 60m/120m windows overlap
   heavily and the same contracts recur, so each held-out session is collapsed to ONE score first; the independent
   sample is the number of held-out SESSIONS, and the Student-t critical value uses df = S - 1 via
   `bnf_scenario_engine_v1.stats(..., sessions=...)`.
3. It does not make M1 available. M1 has no calibrated uncertainty estimate of its own
   (M1_UNCERTAINTY_STATUS = UNAVAILABLE_UNCALIBRATED_M1_PROXY), so it is reported as unavailable, not scored.

DTE conditioning is applied at the PAIR level on the entry (t0) DTE, against the target session's own DTE. M2X does
not rescale dIV across DTE and its support is the observed per-expiry DTE range, so pooling DTE 0..32 would let
near-expiry outcomes stand in for a DTE-25 contract. This narrows support; it never widens a bound.

SELECT-only upstream; this script performs no network or database access.

Usage:
    python3 -I tools/legacy_fit_eval.py raw out/fit_eval.json [--dte-half 5] [--k 64]
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import math
import os
import sys
from datetime import date, datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get('BNF_PY', os.path.join(HERE, '..', '..', '..', 'app', 'src', 'main', 'python')))

import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_calendar as cal                 # noqa: E402

C = cal.DEFAULT_CALENDAR
HORIZONS = ('60m', '120m', 'next_session')
DECISION_IST = (9, 45)       # the decision cutoff on the target session: its first entry slot
EVAL_VERSION = 'legacy_m2x_walkforward_heldout_v1'
EVAL_SCOPE = ('CHRONOLOGICAL_HELDOUT_WHOLE_PIPELINE_REFIT_PER_TARGET_SESSION_'
              'SESSION_IS_THE_INDEPENDENT_UNIT_NO_THRESHOLD_TUNING')


def load_obs(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, 'batch_*.json'))):
        with open(f) as fh:
            rows += json.load(fh)
    rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))
    snaps = [leg.normalize_snapshot({
        'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'], 'poll_ms': r['poll_ms'],
        'saved_now_ms': r.get('saved_now_ms'), 'db_arrival_ms': r.get('db_arrival_ms'),
        'expiry': r.get('expiry'), 'atm': r.get('atm'), 'spot': r.get('spot'), 'legs': r.get('legs')}) for r in rows]
    verdict = leg.iv_unit_verdict(snaps, calendar=C)
    if verdict['status'] != 'VERIFIED':
        raise SystemExit('IV unit unverified: %r' % verdict)
    obs, diag = leg.observations(snaps, iv_verdict=verdict)
    return obs, verdict, diag


def decision_cutoff_ms(session_date):
    y, m, d = (int(x) for x in session_date.split('-'))
    return ms.ist_to_ms(datetime(y, m, d, DECISION_IST[0], DECISION_IST[1], tzinfo=ms.IST))


def dte_of(expiry, session_date):
    return (date.fromisoformat(expiry) - date.fromisoformat(session_date)).days


def entry_dte_index(obs):
    return {(o['instrument_key'], o['t_ms']): o['dte_days'] for o in obs}


def interval(draws, lo=0.05, hi=0.95):
    """Central predictive interval of the artifact's own equal-session-weighted draws."""
    def q(v, p):
        s = sorted(v)
        return s[min(len(s) - 1, max(0, math.ceil(p * len(s)) - 1))]
    r = [d[0] for d in draws]
    dv = [d[1] for d in draws]
    return {'r': [q(r, lo), q(r, hi)], 'div': [q(dv, lo), q(dv, hi)]}


def score_session(art, actual):
    """Collapse one held-out session to ONE score per quantity. `actual` is that session's own pairs.

    Coverage is the share of the session's realised outcomes inside the artifact's central 90% predictive interval;
    the session mean of |error| against the artifact's median draw is reported alongside. These are session-level
    numbers precisely because the session's pairs overlap and cannot be counted as independent observations."""
    iv = interval(art['draws'])
    med_r = sorted(d[0] for d in art['draws'])[len(art['draws']) // 2]
    med_dv = sorted(d[1] for d in art['draws'])[len(art['draws']) // 2]
    cov_r = sum(1 for p in actual if iv['r'][0] <= p['r'] <= iv['r'][1]) / len(actual)
    cov_dv = sum(1 for p in actual if iv['div'][0] <= p['div'] <= iv['div'][1]) / len(actual)
    return {
        'n_actual_pairs': len(actual),
        'n_actual_contracts': len({p['instrument_key'] for p in actual}),
        'coverage_r_90': cov_r,
        'coverage_div_90': cov_dv,
        'mae_r': math.fsum(abs(p['r'] - med_r) for p in actual) / len(actual),
        'mae_div': math.fsum(abs(p['div'] - med_dv) for p in actual) / len(actual),
        'realised_sd_r': _sd([p['r'] for p in actual]),
        'predicted_sd_r': _sd([d[0] for d in art['draws']]),
        'realised_sd_div': _sd([p['div'] for p in actual]),
        'predicted_sd_div': _sd([d[1] for d in art['draws']]),
        # The dispersion ratio is the sharpest single diagnostic: coverage saturates at 1.0 and then stops
        # discriminating, while the ratio keeps reporting HOW over- or under-wide the predictive law is.
        'sd_ratio_r': _ratio(_sd([d[0] for d in art['draws']]), _sd([p['r'] for p in actual])),
        'sd_ratio_div': _ratio(_sd([d[1] for d in art['draws']]), _sd([p['div'] for p in actual])),
        'predictive_interval_90': iv,
    }


def _ratio(pred, real):
    if pred is None or real is None or real == 0:
        return None
    return pred / real


def _sd(v):
    if len(v) < 2:
        return None
    m = math.fsum(v) / len(v)
    return math.sqrt(math.fsum((x - m) ** 2 for x in v) / (len(v) - 1))


def run_horizon(obs, horizon, *, dte_half, k):
    pairs = se.m2_pairs_from_observations(obs, horizon_name=horizon, calendar=C)
    dte_ix = entry_dte_index(obs)
    by_session = collections.defaultdict(list)
    for p in pairs:
        by_session[p['session_date']].append(p)
    sessions = sorted(by_session)

    folds, refusals = [], collections.Counter()
    for target in sessions:
        tgt_pairs = by_session[target]
        tgt_expiry = {p['expiry'] for p in tgt_pairs}
        if len(tgt_expiry) != 1:
            refusals['TARGET_SESSION_MIXED_EXPIRY'] += 1
            continue
        tgt_expiry = tgt_expiry.pop()
        tgt_dte = dte_of(tgt_expiry, target)
        cutoff = decision_cutoff_ms(target)

        # Declared DTE conditioning on the ENTRY leg's DTE, against the target session's own DTE.
        lo, hi = tgt_dte - dte_half, tgt_dte + dte_half
        cond = [p for p in pairs
                if lo <= dte_ix.get((p['instrument_key'], p['t0_ms']), -1) <= hi]

        art = se.fit_m2_cross_expiry(
            cond, cutoff_ms=cutoff, session_date=target, horizon_name=horizon,
            expiry=tgt_expiry, expiry_regime='MONTHLY', k=k, calendar=C,
            evidence_time_basis=leg.CLOCK_BASIS)

        fold = {'target_session': target, 'target_expiry': tgt_expiry, 'target_dte': tgt_dte,
                'decision_cutoff_ms': cutoff, 'dte_window': [lo, hi],
                'n_pairs_conditioned_available': len(cond), 'status': art.get('status')}
        if art.get('status') != 'OK':
            for r in art.get('reasons', []):
                refusals[str(r).split(':')[0]] += 1
            fold['reasons'] = art.get('reasons')
            fold['n_pairs_used'] = art.get('n_pairs')
            fold['n_independent_sessions'] = art.get('n_independent_sessions')
            folds.append(fold)
            continue

        # Causality assertions on the sealed artifact, re-checked here rather than trusted.
        assert art['model_cutoff_ms'] < cutoff, (art['model_cutoff_ms'], cutoff)
        assert all(s < target for s in art['sessions_used']), art['sessions_used']
        assert art['evidence_time_basis'] == leg.CLOCK_BASIS
        se.validate_artifact(art, cutoff_ms=cutoff, horizon_name=horizon)

        fold.update({
            'artifact_id': art['artifact_id'],
            'n_pairs_used': art['n_pairs'],
            'n_contracts': art['n_contracts'],
            'n_independent_sessions': art['n_independent_sessions'],
            'sessions_used': art['sessions_used'],
            'evidence_expiries': art['evidence_expiries'],
            'draws_per_session': art['draws_per_session'],
            'session_weighting': art['session_weighting'],
            'evidence_time_basis': art['evidence_time_basis'],
            'model_cutoff_ms': art['model_cutoff_ms'],
            'surface_support': art['surface_support'],
            'heldout': score_session(art, tgt_pairs),
        })
        folds.append(fold)

    scored = [f for f in folds if f.get('status') == 'OK']
    agg = {}
    if scored:
        labels = [f['target_session'] for f in scored]
        for metric in ('coverage_r_90', 'coverage_div_90', 'mae_r', 'mae_div', 'sd_ratio_r', 'sd_ratio_div'):
            vals = [f['heldout'][metric] for f in scored if f['heldout'][metric] is not None]
            labs = [f['target_session'] for f in scored if f['heldout'][metric] is not None]
            if not vals:
                continue
            st = se.stats(vals, sessions=labs)
            # A metric pinned at its own ceiling has zero between-session spread, so the Student-t bound collapses
            # onto the point estimate. Reporting that as a confidence bound would overstate what was measured.
            if st.get('se_session') == 0:
                st['uncertainty_status'] = 'DEGENERATE_ZERO_BETWEEN_SESSION_SPREAD_METRIC_SATURATED'
            agg[metric] = st
        del labels
    return {
        'horizon': horizon,
        'pairs_total': len(pairs),
        'sessions_with_pairs': sessions,
        'n_folds': len(folds),
        'n_folds_scored': len(scored),
        'refusal_reasons': dict(refusals),
        'folds': folds,
        'heldout_aggregate': agg,
        'calibration': calibration_verdict(agg, scored),
        'aggregate_note': ('One score per held-out SESSION, then session-mean +/- Student-t one-sided 95% at '
                           'df = S-1. The pairs inside a session overlap, so they are never the sample unit.'),
    }


NOMINAL = 0.90


def calibration_verdict(agg, scored):
    """A verdict per predicted quantity, so a saturated coverage number cannot be read as "well calibrated".

    r and div are judged separately because they are produced by different parts of M2X: r is the contract's own
    forward log-return and div its absolute IV change, and M2X rescales neither across DTE or moneyness.
    """
    out = {'nominal_coverage': NOMINAL, 'basis': 'HELDOUT_SESSION_MEANS'}
    for q in ('r', 'div'):
        cov, ratio = agg.get('coverage_%s_90' % q), agg.get('sd_ratio_%s' % q)
        if not cov or not ratio:
            out[q] = {'status': 'NOT_ASSESSED'}
            continue
        c, sr = cov['session_mean'], ratio['session_mean']
        if sr > 1.5:
            status, why = 'OVER_WIDE_UNDER_CONFIDENT', (
                'the predictive law is %.1fx wider than the realised within-session dispersion, so the 90%% interval '
                'swallows essentially every outcome and coverage stops discriminating' % sr)
        elif sr < 0.75:
            status, why = 'TOO_NARROW_OVER_CONFIDENT', (
                'the predictive law is only %.2fx the realised within-session dispersion, so the interval '
                'under-covers' % sr)
        elif abs(c - NOMINAL) <= 0.07:
            status, why = 'APPROXIMATELY_CALIBRATED', (
                'held-out coverage %.3f is within 0.07 of nominal %.2f and dispersion ratio %.2f is near 1' %
                (c, NOMINAL, sr))
        else:
            status, why = 'MISCOVERING', 'held-out coverage %.3f departs from nominal %.2f' % (c, NOMINAL)
        worst = sorted(scored, key=lambda f: f['heldout']['coverage_%s_90' % q])[:2]
        out[q] = {'status': status, 'why': why,
                  'heldout_coverage_session_mean': c, 'sd_ratio_session_mean': sr,
                  'n_heldout_sessions': cov['n_sessions'],
                  'worst_sessions': [{'session': f['target_session'],
                                      'coverage': f['heldout']['coverage_%s_90' % q],
                                      'sd_ratio': f['heldout']['sd_ratio_%s' % q]} for f in worst]}
    return out


def gate_probe(sup, target_expiry, target_session, strike, forward):
    """Ask the ENGINE whether a candidate at the target DTE/moneyness is supported, instead of inferring it.

    `surface_refusal` reads only identity.strike and forward.forward from each leg, so this passes the minimal
    shape it needs. It is a probe of the support gate alone -- NOT a built state, and never an admission.
    """
    legs = [{'state': {'identity': {'strike': strike}, 'forward': {'forward': forward}}}]
    return se.surface_refusal(sup, legs, target_expiry, target_session)


def surface_table(results):
    """Supported / unsupported surface across the historical expiries, per horizon, from the sealed artifacts."""
    rows = []
    for horizon, res in results.items():
        for f in res['folds']:
            sup = f.get('surface_support')
            if not sup:
                rows.append({'horizon': horizon, 'target_session': f['target_session'],
                             'target_expiry': f['target_expiry'], 'target_dte': f['target_dte'],
                             'supported': False, 'reason': f.get('reasons'),
                             'n_pairs_used': f.get('n_pairs_used'),
                             'n_independent_sessions': f.get('n_independent_sessions')})
                continue
            per_expiry = {e: {'dte_days': v['dte_days'], 'log_moneyness': [round(x, 5) for x in v['log_moneyness']]}
                          for e, v in sup['by_expiry'].items()}
            covering = [e for e, v in sup['by_expiry'].items()
                        if v['dte_days'][0] <= f['target_dte'] <= v['dte_days'][1]]
            # Executed gate verdicts at the target DTE: at-the-money (ln K/F = 0) and at each pooled moneyness edge.
            probes = {}
            for label, x in (('atm', 0.0),
                             ('pooled_lo_edge', sup['log_moneyness'][0]),
                             ('pooled_hi_edge', sup['log_moneyness'][1]),
                             ('beyond_pooled_hi', sup['log_moneyness'][1] + 0.02)):
                fwd = 57000.0
                probes[label] = gate_probe(sup, f['target_expiry'], f['target_session'],
                                           strike=fwd * math.exp(x), forward=fwd) or 'SUPPORTED'
            rows.append({'horizon': horizon, 'target_session': f['target_session'],
                         'engine_gate_verdicts': probes,
                         'target_expiry': f['target_expiry'], 'target_dte': f['target_dte'],
                         'supported': True, 'support_basis': sup['basis'],
                         'pooled_dte_days': sup['dte_days'],
                         'pooled_log_moneyness': [round(x, 5) for x in sup['log_moneyness']],
                         'evidence_expiries': f['evidence_expiries'],
                         'expiries_whose_own_dte_span_covers_target': covering,
                         'per_expiry_support': per_expiry,
                         'n_pairs_used': f['n_pairs_used'],
                         'n_independent_sessions': f['n_independent_sessions']})
    return rows


def dte_gap_finding(results):
    """Does using earlier expiry cycles actually solve the DTE support gap, or is a transfer route still needed?

    The question is answered by support, not by assertion: for every scored fold, does at least one evidence expiry's
    OWN contiguous DTE span cover the target DTE? If yes for all of them, the older cycles supply the support
    directly and no DTE/IV transfer model is required for this horizon.
    """
    out = {'question': 'DO_EARLIER_EXPIRY_CYCLES_COVER_THE_TARGET_DTE_WITHOUT_A_TRANSFORMATION',
           'basis': 'PER_EXPIRY_OWN_DTE_SPAN_MUST_CONTAIN_TARGET_DTE', 'by_horizon': {}}
    for horizon, res in results.items():
        rows, covered, pooled_only = [], 0, []
        for f in res['folds']:
            if f.get('status') != 'OK':
                continue
            sup = f['surface_support']['by_expiry']
            own = [e for e, v in sup.items() if v['dte_days'][0] <= f['target_dte'] <= v['dte_days'][1]]
            rows.append({'session': f['target_session'], 'target_dte': f['target_dte'],
                         'evidence_expiries': f['evidence_expiries'],
                         'expiries_covering_target_dte': own})
            if own:
                covered += 1
            else:
                pooled_only.append(f['target_session'])
        out['by_horizon'][horizon] = {
            'n_scored_folds': len(rows),
            'n_folds_with_own_expiry_dte_support': covered,
            'folds_supported_only_by_pooling_across_the_gap': pooled_only,
            'verdict': ('EARLIER_CYCLES_SUPPLY_THE_DTE_SUPPORT_DIRECTLY' if rows and covered == len(rows)
                        else 'INSUFFICIENT' if not rows else 'SOME_FOLDS_LACK_OWN_EXPIRY_SUPPORT'),
            'detail': rows,
        }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('raw_dir')
    ap.add_argument('out_json')
    ap.add_argument('--dte-half', type=int, default=5)
    ap.add_argument('--k', type=int, default=fc.M1_K)
    a = ap.parse_args()

    obs, verdict, odiag = load_obs(a.raw_dir)
    results = {h: run_horizon(obs, h, dte_half=a.dte_half, k=a.k) for h in HORIZONS}

    out = {
        'version': EVAL_VERSION,
        'scope': EVAL_SCOPE,
        'evidence': {
            'source': leg.SOURCE_ID,
            'clock_basis': leg.CLOCK_BASIS,
            'execution_evidence': leg.EXECUTION_EVIDENCE,
            'iv_unit_verdict': {k: verdict[k] for k in
                                ('status', 'unit', 'scale_to_decimal', 'median_ratio', 'n_samples', 'method')},
            'n_observations': len(obs),
            'coverage': leg.coverage(obs),
            'observation_diagnostics': odiag,
        },
        'settings': {'dte_half_width': a.dte_half, 'k_draws': a.k,
                     'decision_cutoff_ist': '%02d:%02d' % DECISION_IST,
                     'min_pairs': se.M2_MIN_PAIRS, 'min_sessions': se.M2_MIN_SESSIONS,
                     'pair_tolerance_ms': se.M2_PAIR_TOLERANCE_MS,
                     'dte_conditioning': 'ENTRY_T0_DTE_ABS_WINDOW_AGAINST_TARGET_SESSION_DTE'},
        'uncertainty': {
            'method': se.UNCERTAINTY_METHOD,
            'm2x_basis': se.CALIBRATED_UNCERTAINTY_BASIS.get(se.M2X_MODEL_ID),
            'm1_status': se.M1_UNCERTAINTY_STATUS,
            'm1_note': ('M1 is NOT made available here: it has no calibrated uncertainty estimate of its own, so it '
                        'is reported unavailable rather than scored.'),
            'threshold_bootstrap_is_not_this': {
                'module': 'bnf_action_selector_v1.policy_bootstrap',
                'method': 'SESSION_BLOCK_BOOTSTRAP_OF_THRESHOLD_FIT_AND_PATH_POLICY_v1',
                'scope': 'RESAMPLES_PRICED_PATHS_REFITS_STOP_TARGET_ONLY_NO_MODEL_REFIT_NO_OOS_CALIBRATION',
                'why_separate': ('That bootstrap resolves one percentile of an already-fitted priced-path object and '
                                 'refits stop/target only. It is not whole-model calibration and is not used as the '
                                 'held-out evidence here.'),
            },
        },
        'results': {h: {k: v for k, v in results[h].items() if k != 'folds'} for h in HORIZONS},
        'dte_gap_finding': dte_gap_finding(results),
        'folds': {h: results[h]['folds'] for h in HORIZONS},
        'surface_table': surface_table(results),
    }
    with open(a.out_json, 'w') as fh:
        json.dump(out, fh, indent=1, sort_keys=True, default=str)

    # Console summary
    print('evidence  %d obs  IV %s/%s  clock %s  exec_evidence=%s'
          % (len(obs), verdict['status'], verdict['unit'], leg.CLOCK_BASIS, leg.EXECUTION_EVIDENCE))
    for h in HORIZONS:
        r = results[h]
        print('\n%-13s pairs %5d  folds %2d  scored %2d  refusals %s'
              % (h, r['pairs_total'], r['n_folds'], r['n_folds_scored'], r['refusal_reasons'] or '{}'))
        for m, st in sorted(r['heldout_aggregate'].items()):
            lo = (st['session_mean'] - st['t_crit'] * st['se_session']) if st['uncertainty_status'] == 'OK' else None
            print('   %-16s session_mean %8.5f  S=%d  se %s  lcb95 %s%s'
                  % (m, st['session_mean'], st['n_sessions'],
                     ('%.5f' % st['se_session']) if st['se_session'] is not None else 'None',
                     ('%.5f' % lo) if lo is not None else 'None',
                     '' if st['uncertainty_status'] == 'OK' else '  [' + st['uncertainty_status'] + ']'))
        for q in ('r', 'div'):
            v = r['calibration'].get(q, {})
            if v.get('status'):
                print('   CALIBRATION %-4s %s' % (q, v['status']))
                if v.get('why'):
                    print('        %s' % v['why'])
    print('\nwrote', a.out_json)


if __name__ == '__main__':
    main()
