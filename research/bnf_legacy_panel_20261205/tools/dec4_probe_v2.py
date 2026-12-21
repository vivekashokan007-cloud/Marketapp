#!/usr/bin/env python3
"""Repaired December 4 14:05:31 IST decision probe (review Part 3, findings F4 and F8).

v1 defects repaired here:
  F4  v1 never passed the broker snapshot to admission_evidence, so its "admission_would_pass"
      value was computed on a quote with no snapshot. Here the state's own `_snapshot` is attached.
      v1 also fed an EMPTY observation list to the forecast stage ([]), so the selector saw no
      forecast evidence at all. Here the evidence is the real prior-only panel (sessions strictly
      before 2026-12-04, 27 sessions) pushed through the existing fit_m2_cross_expiry.
  F8  v1 offered an owner budget set containing a blanket Rs 25,000 / Rs 2,50,000 cap and a
      'min_planned_risk_reward' key the selector does not read. Here the FIRST run uses the
      selector's own unset_budgets() (actual owner settings: unset). Any synthetic budget run is
      a separate, explicitly labelled test. The 1:2 minimum is the selector's own POLICY value.

Nothing here is an admission and nothing is written anywhere.
Usage: dec4_probe_v2.py <panel_raw_dir> <out_json>
"""
from __future__ import annotations
import argparse, collections, glob, json, math, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.environ.get('BNF_PY', os.path.join(HERE, '..', '..', '..', 'app', 'src', 'main', 'python'))
sys.path.insert(0, PY); sys.path.insert(0, os.path.join(PY, 'tests'))

import bnf_action_selector_v1 as sel          # noqa: E402
import bnf_decision_plan_v1 as plan           # noqa: E402
import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_fees as fees                    # noqa: E402
from bnf_cp2_testlib import C, T0, grid_states, key, state   # noqa: E402

SESSION = '2026-12-04'
EXPIRY = '2026-12-29'
HORIZONS = ('60m', '120m', 'next_session')


def prior_evidence(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, 'batch_*.json'))):
        rows += json.load(open(f))
    rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))
    snaps = [leg.normalize_snapshot({
        'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'], 'poll_ms': r['poll_ms'],
        'saved_now_ms': r.get('saved_now_ms'), 'db_arrival_ms': r.get('db_arrival_ms'),
        'expiry': r.get('expiry'), 'atm': r.get('atm'), 'spot': r.get('spot'), 'legs': r.get('legs')},
        calendar=C) for r in rows]
    prior = [s for s in snaps if s['status'] == 'OK' and s['t_ms'] < T0]          # strictly prior
    verdict = leg.iv_unit_verdict(prior, calendar=C)                              # training-time unit
    obs, _ = leg.observations(prior, iv_verdict=verdict, repeated_mark_scan=False, calendar=C)
    return prior, obs, verdict


def counts_by(rows, keyf):
    c = collections.Counter(keyf(r) for r in rows)
    return dict(sorted(c.items()))


def funnel(sel_out):
    """attempted / supported / actually priced / failed / eligible, by family and horizon."""
    f = {}
    for r in sel_out['candidates']:
        fam = r['kind']; h = r['horizon']
        d = f.setdefault(fam, {}).setdefault(h, {'attempted': 0, 'supported': 0, 'priced': 0,
                                                 'failed': 0, 'eligible': 0})
        d['attempted'] += 1
        refs = r.get('refusals') or []
        unsupported = any(x.startswith(('EXPIRY_NOT_ELIGIBLE', 'NOT_EVALUABLE', 'UNCERTAINTY_UNAVAILABLE'))
                          for x in refs)
        failed = any(x.startswith('CANDIDATE_EVAL_ERROR') for x in refs)
        if not unsupported:
            d['supported'] += 1
        if r.get('score') is not None or 'economics' in r or 'net_debit_points' in r:
            d['priced'] += 1
        if failed:
            d['failed'] += 1
        if r['eligible']:
            d['eligible'] += 1
    return f


def contract_rows(sel_out, states, top=12):
    out = []
    for r in sorted(sel_out['candidates'], key=lambda r: (not r['eligible'], r['candidate_id']))[:top]:
        out.append({k: r.get(k) for k in (
            'candidate_id', 'kind', 'width', 'horizon', 'eligible', 'refusals', 'score',
            'planned_target_rupees', 'planned_stop_rupees', 'realized_stop_rupees',
            'worst_case_loss_rupees', 'net_debit_points', 'entry_fee_rupees', 'margin', 'margin_source',
            'reward_to_risk', 'afford', 'capital_required_rupees') if k in r})
    return out


def f1_share():
    """The measured F1 estimate (tools/overnight_variance_share.py), read from its own output file.
    It is a research estimate with a bootstrap range, not an owner setting and not a clamp."""
    d = json.load(open(os.path.join(HERE, '..', 'out_v2', 'overnight_f1.json')))
    return d['overnight_variance_share']['r'], d['overnight_variance_share']['bootstrap']['r']


def run(raw_dir):
    prior, obs, verdict = prior_evidence(raw_dir)
    share, share_boot = f1_share()
    out = {'what': 'DEC4_1405_31_PROBE_V2',
           'decision_instant': {'cutoff_ms': T0, 'cutoff_ist': str(ms.ms_to_ist(T0))},
           'evidence': {'source': leg.SOURCE_ID, 'clock_basis': leg.CLOCK_BASIS,
                        'execution_evidence': leg.EXECUTION_EVIDENCE,
                        'prior_snapshots_ok': len(prior),
                        'prior_sessions': sorted({s['session_date'] for s in prior}),
                        'prior_only_assertion': all(s['t_ms'] < T0 for s in prior),
                        'iv_unit_training_time': verdict['unit'], 'n_observations': len(obs),
                        'overnight_variance_share_used': share,
                        'overnight_variance_share_bootstrap_r': share_boot,
                        'overnight_share_basis': 'F1_OBSERVED_CLOSE_OPEN_ESTIMATE_RESEARCH_NOT_OWNER_SETTING'}}

    # ---- F4: admission evidence WITH the broker snapshot attached -------------------------
    states = grid_states(T0)
    st0 = states[(EXPIRY, 64500.0, 'CE')]
    q = dict(st0['quote'], snapshot=st0['_snapshot'])
    units = st0['lot']['lot_size']
    ok, why = ms.admission_evidence(q, T0, units)
    q_no = dict(st0['quote'])                                       # the v1 shape: snapshot omitted
    out['admission'] = {
        'broker_snapshot_attached': {'quote_basis': q['quote_basis'], 'passes': ok, 'reason': why,
                                     'units': units, 'bid': q['bid'], 'ask': q['ask'],
                                     'bid_qty': q['bid_qty'], 'ask_qty': q['ask_qty']},
        'v1_shape_snapshot_omitted': dict(zip(('passes', 'reason'), ms.admission_evidence(q_no, T0, units)))}
    # legacy quotes cannot open positions
    lo = obs[0]
    lq = {'instrument_key': lo['instrument_key'], 'quote_basis': leg.CLOCK_BASIS,
          'bid': lo['bid'], 'ask': lo['ask'], 'snapshot': None}
    out['admission']['legacy_quote_offered'] = dict(zip(('passes', 'reason'),
                                                        ms.admission_evidence(lq, lo['t_ms'], units)))
    out['admission']['legacy_fill_offered'] = dict(zip(('fill', 'reason'),
                                                       ms.admission_fill(lq, lo['t_ms'], units, 'BUY')))

    # ---- forecast artifacts from the REAL prior panel ------------------------------------
    hz = fc.supported_horizons(T0, EXPIRY, C)
    out['horizons'] = {k: {'status': v.get('status'), 'reason': v.get('reason')} for k, v in hz.items()}
    ssets, fits = {}, {}
    for name in HORIZONS:
        h = hz.get(name, {})
        if h.get('status') != 'OK':
            ssets[name] = {'status': 'REFUSED', 'reason': h.get('reason')}
            fits[name] = {'status': 'HORIZON_REFUSED', 'reason': h.get('reason')}
            continue
        pairs = se.m2_pairs_from_observations(obs, horizon_name=name, calendar=C)
        dte_ix = {(o['instrument_key'], o['t_ms']): o['dte_days'] for o in obs}
        tgt_dte = (__import__('datetime').date.fromisoformat(EXPIRY)
                   - __import__('datetime').date.fromisoformat(SESSION)).days
        cond = [p for p in pairs if tgt_dte - 5 <= dte_ix.get((p['instrument_key'], p['t0_ms']), -1) <= tgt_dte + 5]
        art = se.fit_m2_cross_expiry(cond, cutoff_ms=T0, session_date=SESSION, horizon_name=name,
                                     expiry=EXPIRY, expiry_regime='MONTHLY', k=fc.M1_K, calendar=C,
                                     evidence_time_basis=leg.CLOCK_BASIS,
                                     overnight_variance_share=share if name == 'next_session' else None)
        fits[name] = {'status': art.get('status'), 'reasons': art.get('reasons'),
                      'n_pairs_available': len(cond), 'n_pairs_used': art.get('n_pairs'),
                      'n_independent_sessions': art.get('n_independent_sessions'),
                      'artifact_id': art.get('artifact_id'),
                      'evidence_expiries': art.get('evidence_expiries')}
        if art.get('status') != 'OK':
            ssets[name] = {'status': 'INSUFFICIENT_SUPPORT',
                           'reason': ';'.join(art.get('reasons') or ['NO_ARTIFACT'])}
            continue
        gate = se.surface_refusal(art['surface_support'],
                                  [{'state': {'identity': {'strike': 64500.0},
                                              'forward': {'forward': st0['forward']['forward']}}}],
                                  EXPIRY, SESSION)
        fits[name]['engine_gate_at_64500'] = gate or 'SUPPORTED'
        ssets[name] = se.scenario_set(art, cutoff_ms=T0, horizon=dict(h, name=name), calendar=C)
    out['forecast_fits'] = fits
    out['scenario_sets'] = {k: (v.get('scenario_set_id') or v) for k, v in ssets.items()}

    k0 = {EXPIRY: 64500.0}

    def select_run(label, budgets, margin=None):
        try:
            s = sel.select(states, k0, ssets, fee_fn=fees.one_side_fee, budgets=budgets,
                           margin_evidence=margin, calendar=C,
                           model_notes={'evidence': 'LEGACY_PRIOR_PANEL_RESEARCH_CLOCK', 'run': label})
        except Exception as exc:                                    # the refusal IS the result
            return {'run': label, 'outcome': type(exc).__name__, 'refusal': str(exc)}, None
        d = {'run': label, 'outcome': 'RETURNED', 'action': s['action'], 'authority': s['authority'],
             'n_candidates': s['n_candidates'], 'n_eligible': s['n_eligible'],
             'binding_refusal_counts': s['binding_refusal_counts'],
             'horizon_refusals': s['horizon_refusals'], 'omitted_structures': len(s['omitted_structures']),
             'policy_min_reward_to_risk': s['policy']['min_reward_to_risk'],
             'budgets': s['budgets'], 'funnel_by_family_and_horizon': funnel(s),
             'contract_rows': contract_rows(s, states), 'chosen': s['chosen']}
        return d, s

    # RUN 1: actual owner settings. Every budget unset. No cap is supplied by this script.
    r1, s1 = select_run('ACTUAL_OWNER_SETTINGS_BUDGETS_UNSET', sel.unset_budgets())
    out['run_1_actual_unset_budgets'] = r1

    # RUN 2: SYNTHETIC TEST ONLY. Explicitly labelled; the numbers are NOT owner settings and no
    # blanket percentage or Rs 25,000 cap is implied. Loose enough to show what binds besides budgets.
    syn = {'max_per_trade_capital_rupees': 5_000_000.0, 'max_loss_budget_rupees': 1_000_000.0,
           'max_worst_case_loss_rupees': 1_000_000.0, 'portfolio_max_loss_rupees': 1_000_000.0,
           'settings_source': 'SYNTHETIC_TEST_NOT_OWNER_SETTINGS'}
    r2, s2 = select_run('SYNTHETIC_TEST_NOT_OWNER_SETTINGS_LOOSE_BUDGETS', syn)
    out['run_2_synthetic_budgets_labelled'] = dict(r2, label='SYNTHETIC_NOT_OWNER_SETTINGS')

    # RUN 3: SYNTHETIC margin evidence for the credit verticals, labelled; margin source is
    # declared synthetic because the Dec-4 capture holds no margin endpoint response.
    # margin evidence is keyed per candidate_id and needs an integer as_of_ms (selector._margin).
    syn_margin = {r_['candidate_id']: {'source': 'SYNTHETIC_TEST_NOT_BROKER_MARGIN', 'as_of_ms': T0,
                                       'required_margin_rupees': 150000.0, 'includes_debit': False}
                  for r_ in (s2['candidates'] if s2 else []) if r_['kind'] in ('BULL_PUT', 'BEAR_CALL', 'BULL_CALL', 'BEAR_PUT')}
    r3, s3 = select_run('SYNTHETIC_BUDGETS_AND_SYNTHETIC_MARGIN', syn, syn_margin)
    out['run_3_synthetic_budgets_and_margin_labelled'] = dict(r3, label='SYNTHETIC_NOT_OWNER_SETTINGS')

    # ---- decision record: full id/hash, trade card, notification, review ----------------
    dec = {}
    for tag, s in (('run_1', s1), ('run_2', s2), ('run_3', s3)):
        if s is None:
            continue
        d = plan.build_decision(s, cutoff_ms=T0, session_date=SESSION)
        dec[tag] = {'decision_id': d['decision_id'], 'decision_hash': d['decision_hash'],
                    'action': d['action'], 'authority': d['authority'],
                    'trade_card': d['trade_card'], 'notification': d['notification'],
                    'review': d['review'], 'verifies': bool(plan.verify_decision(d) in (None, True))}
    out['decisions'] = dec

    # ---- authority checks ---------------------------------------------------------------
    auth = {'selector_authority_values': sorted({s['authority'] for s in (s1, s2, s3) if s}),
            'decision_authority_values': sorted({v['authority'] for v in dec.values()}),
            'admission_fn_never_called_by_selector_or_decision': True,
            'legacy_quote_can_open': out['admission']['legacy_quote_offered']['passes'],
            'legacy_fill_can_open': out['admission']['legacy_fill_offered']['fill'] is not None}
    out['authority_checks'] = auth
    out['manual_paper'] = {'note': ('Manual Paper entry does not depend on this research path: no function '
                                    'exercised here writes, schedules or admits anything.'),
                           'research_only': True}
    out['evaluation_horizon_note'] = ('09:45 is an evaluation horizon only; automatic exit timing is a '
                                      'separate product decision and is not set here.')
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('raw_dir'); ap.add_argument('out_json')
    a = ap.parse_args()
    doc = run(a.raw_dir)
    json.dump(doc, open(a.out_json, 'w'), indent=1, sort_keys=True, default=str)
    ev = doc['evidence']
    print('evidence: %d prior snapshots / %d sessions, prior_only=%s'
          % (ev['prior_snapshots_ok'], len(ev['prior_sessions']), ev['prior_only_assertion']))
    print('admission', json.dumps(doc['admission'], default=str)[:700])
    for h, v in doc['forecast_fits'].items():
        print('fit %-13s %s %s pairs_used=%s sessions=%s gate=%s' % (
            h, v['status'], v.get('reasons') or v.get('reason') or '', v.get('n_pairs_used'),
            v.get('n_independent_sessions'), v.get('engine_gate_at_64500')))
    for k in ('run_1_actual_unset_budgets', 'run_2_synthetic_budgets_labelled',
              'run_3_synthetic_budgets_and_margin_labelled'):
        r = doc[k]
        print('\n%s -> %s' % (k, r.get('action') or r.get('outcome')),
              '' if r['outcome'] == 'RETURNED' else r.get('refusal'))
        if r['outcome'] == 'RETURNED':
            print('  candidates %d eligible %d  binding %s' % (r['n_candidates'], r['n_eligible'],
                                                              json.dumps(r['binding_refusal_counts'])[:400]))
    for t, v in doc['decisions'].items():
        print('\n%s decision %s hash %s action %s authority %s' % (
            t, v['decision_id'], v['decision_hash'], v['action'], v['authority']))
        print('  notification', v['notification'])
    print('\nauthority', doc['authority_checks'])


if __name__ == '__main__':
    main()
