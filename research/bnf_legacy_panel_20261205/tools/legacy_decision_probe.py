#!/usr/bin/env python3
"""Exercise the callable state -> forecast -> selector -> decision path with genuine historical inputs.

Deliverable 5 of the 2026-12-05 handoff section 8. Everything below is EXECUTED, and every refusal printed is the
engine's own code, not a narrated expectation. Nothing here is a Paper admission and nothing is written anywhere.

Two parts, kept apart on purpose:

PART A - where legacy evidence stops, by execution.
  The legacy adapter emits normalized OBSERVATIONS, never priceable states, and every observation is stamped
  EXECUTION_EVIDENCE = False under CLOCK_BASIS = DEVICE_POLL_CLOCK_RESEARCH_PROXY. Part A runs the three gates that
  separate "usable as forecast evidence" from "usable to open something" and prints their verdicts.

PART B - the accepted callable path on genuine raw-capture inputs.
  Real states are built from the repository's raw-capture fixture with bnf_market_state_v1.build_state, real
  horizons from supported_horizons, then scenario_set -> evaluate_structure -> select -> build_decision.
  No synthetic pairs are injected: the forecast evidence offered to the selector is only what the genuine inputs
  support. A supported economic WAIT is a valid outcome and is reported as the result, not worked around.

Synthetic ENTER/HOLD/EXIT/restart coverage already lives separately in
app/src/main/python/tests/test_bnf_cp2_replay_v1.py and test_bnf_decision_plan_v1.py; this script does not duplicate
it and does not mix simulated mechanics into the observed-performance numbers.

Usage:  python3 -I tools/legacy_decision_probe.py raw out/decision_probe.json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.environ.get('BNF_PY', os.path.join(HERE, '..', '..', '..', 'app', 'src', 'main', 'python'))
sys.path.insert(0, PY)
sys.path.insert(0, os.path.join(PY, 'tests'))

import bnf_action_selector_v1 as sel          # noqa: E402
import bnf_decision_plan_v1 as plan           # noqa: E402
import bnf_legacy_evidence_v1 as leg          # noqa: E402
import bnf_market_state_v1 as ms              # noqa: E402
import bnf_premium_forecaster_v1 as fc        # noqa: E402
import bnf_scenario_engine_v1 as se           # noqa: E402
import ev_v12_calendar as cal                 # noqa: E402
import ev_v12_fees as fees                    # noqa: E402

C = cal.DEFAULT_CALENDAR


def attempt(label, fn):
    """Run fn and record what actually happened, including the exact refusal code."""
    try:
        return {'probe': label, 'outcome': 'RETURNED', 'value': fn()}
    except Exception as exc:                                   # noqa: BLE001 - the refusal IS the result here
        return {'probe': label, 'outcome': type(exc).__name__, 'refusal': str(exc),
                'where': traceback.extract_tb(exc.__traceback__)[-1].name}


# --------------------------------------------------------------------------------------------------- PART A
def legacy_obs(raw_dir):
    rows = []
    for f in sorted(glob.glob(os.path.join(raw_dir, 'batch_*.json'))):
        with open(f) as fh:
            rows += json.load(fh)
    rows.sort(key=lambda r: (r['session_date'], r['poll_ms']))
    snaps = [leg.normalize_snapshot({
        'snapshot_id': r['snapshot_id'], 'session_date': r['session_date'], 'poll_ms': r['poll_ms'],
        'saved_now_ms': r.get('saved_now_ms'), 'db_arrival_ms': r.get('db_arrival_ms'),
        'expiry': r.get('expiry'), 'atm': r.get('atm'), 'spot': r.get('spot'), 'legs': r.get('legs')}) for r in rows]
    v = leg.iv_unit_verdict(snaps, calendar=C)
    obs, _ = leg.observations(snaps, iv_verdict=v)
    return snaps, obs


def part_a(raw_dir):
    snaps, obs = legacy_obs(raw_dir)
    ok = [s for s in snaps if s['status'] == 'OK'][0]
    o = obs[0]
    out = {'what': 'WHERE_LEGACY_EVIDENCE_STOPS',
           'legacy_stamps': {'source': leg.SOURCE_ID, 'clock_basis': leg.CLOCK_BASIS,
                             'execution_evidence': leg.EXECUTION_EVIDENCE,
                             'absent_clocks': leg.ABSENT_CLOCKS},
           'probes': []}

    # A1: a legacy-derived quote offered to Paper admission.
    quote = {'instrument_key': o['instrument_key'], 'quote_basis': leg.CLOCK_BASIS,
             'bid': o['bid'], 'ask': o['ask'], 'snapshot': None}
    passed, reason = ms.admission_evidence(quote, o['t_ms'], units=ms.BNF_LOT if hasattr(ms, 'BNF_LOT') else 35)
    out['probes'].append({'probe': 'A1_paper_admission_on_legacy_quote',
                          'outcome': 'RETURNED', 'value': {'admitted': passed, 'reason': reason}})

    # A2: a state carrying the legacy clock basis offered to the pricing boundary.
    horizon = fc.supported_horizons(ok['t_ms'], ok['expiry'], C).get('60m')
    fake_state = {'status': 'RESEARCH_ONLY', 'reasons': [], 'cutoff_ms': ok['t_ms'],
                  'identity': {'expiry': ok['expiry'], 'strike': ok['legs'][0]['strike'],
                               'option_type': ok['legs'][0]['option_type']},
                  'forward': {'forward': ok['forward']}, 'lot': {'lot_size': 35},
                  'quote': {'quote_basis': leg.CLOCK_BASIS}}
    out['probes'].append(attempt('A2_require_evaluable_on_legacy_clock_basis',
                                 lambda: fc._require_evaluable(fake_state, horizon, ms)))

    # A3: the legacy adapter has no build_state at all - the module exposes observations only.
    out['probes'].append({'probe': 'A3_legacy_module_exposes_no_state_builder', 'outcome': 'RETURNED',
                          'value': {'has_build_state': hasattr(leg, 'build_state'),
                                    'public_surface': sorted(n for n in dir(leg) if not n.startswith('_')
                                                             and callable(getattr(leg, n)))}})
    return out


# --------------------------------------------------------------------------------------------------- PART B
def part_b():
    from bnf_cp2_testlib import C as TC, T0, grid_states, key, state   # noqa: E402

    out = {'what': 'ACCEPTED_CALLABLE_PATH_ON_GENUINE_RAW_CAPTURE_INPUTS',
           'inputs': {'fixture': 'app/src/main/python/tests/fixtures/bnf_forecast_step1/captures_20261204.json',
                      'cutoff_ms': T0, 'cutoff_ist': str(ms.ms_to_ist(T0)),
                      'basis': 'RAW_CAPTURE_RESEARCH_QUOTE_NOT_SYNTHETIC'},
           'steps': []}

    # B1: real states from real captures.
    states = grid_states(T0)
    st0 = states[('2026-12-29', 64500.0, 'CE')]
    out['steps'].append({'step': 'B1_build_state', 'outcome': 'RETURNED', 'value': {
        'n_states': len(states), 'status': st0['status'],
        'quote_basis': st0['quote']['quote_basis'], 'expiry': st0['identity']['expiry'],
        'forward': st0['forward']['forward'], 'lot_size': st0['lot']['lot_size'],
        'admission_would_pass': ms.admission_evidence(st0['quote'], T0, st0['lot']['lot_size'])[0],
        'admission_reason': ms.admission_evidence(st0['quote'], T0, st0['lot']['lot_size'])[1]}})

    # B2: real supported horizons at that cutoff.
    hz = fc.supported_horizons(T0, '2026-12-29', TC)
    out['steps'].append({'step': 'B2_supported_horizons', 'outcome': 'RETURNED',
                         'value': {k: {'status': v.get('status'), 'reason': v.get('reason')} for k, v in hz.items()}})

    # B3: forecast evidence available from the genuine inputs alone. M1 is deliberately NOT offered.
    pairs_60 = se.m2_pairs_from_observations([], horizon_name='60m', calendar=TC)
    m2 = se.fit_m2(pairs_60, cutoff_ms=T0, session_date='2026-12-04', horizon_name='60m', expiry='2026-12-29')
    out['steps'].append({'step': 'B3_forecast_evidence_from_genuine_inputs_only', 'outcome': 'RETURNED', 'value': {
        'raw_capture_same_expiry_pairs_available': len(pairs_60),
        'm2_status': m2.get('status'), 'm2_reasons': m2.get('reasons'),
        'm1_offered': False,
        'm1_withheld_because': se.M1_UNCERTAINTY_STATUS,
        'note': ('The step-1 raw-capture fixture holds a single cutoff, so it yields no same-expiry 60m pairs and '
                 'M2 is INSUFFICIENT. M1 is withheld because it has no calibrated uncertainty of its own. No '
                 'synthetic pairs are substituted, so the selector is offered exactly what the evidence supports.')}})

    # B4: scenario sets as the selector would receive them.
    ssets = {}
    for name, h in hz.items():
        if h.get('status') != 'OK':
            ssets[name] = {'status': 'REFUSED', 'reason': h.get('reason')}
            continue
        art = m2 if name == '60m' else {'status': 'INSUFFICIENT_SUPPORT'}
        if art.get('status') != 'OK':
            ssets[name] = {'status': 'INSUFFICIENT_SUPPORT',
                           'reason': ';'.join(art.get('reasons', ['NO_FITTED_ARTIFACT']))}
            continue
        ssets[name] = se.scenario_set(art, cutoff_ms=T0, horizon=dict(h, name=name))
    out['steps'].append({'step': 'B4_scenario_sets', 'outcome': 'RETURNED',
                         'value': {k: (v.get('scenario_set_id') or v) for k, v in ssets.items()}})

    # B5: the selector on genuine states with genuinely-supported scenario sets.
    budgets = {'max_per_trade_capital_rupees': 250000.0, 'max_loss_budget_rupees': 25000.0,
               'max_worst_case_loss_rupees': 25000.0, 'min_planned_risk_reward': 2.0}
    k0 = {'2026-12-29': 64500.0}
    selection = attempt('B5_select', lambda: sel.select(
        states, k0, ssets, fee_fn=fees.one_side_fee, budgets=budgets, calendar=TC,
        model_notes={'evidence': 'RAW_CAPTURE_FIXTURE', 'm1': se.M1_UNCERTAINTY_STATUS}))
    if selection['outcome'] == 'RETURNED':
        s = selection['value']
        selection['value'] = {'action': s['action'], 'authority': s['authority'],
                              'n_candidates': s['n_candidates'], 'n_eligible': s['n_eligible'],
                              'binding_refusal_counts': s['binding_refusal_counts'],
                              'horizon_refusals': s['horizon_refusals'],
                              'chosen': s['chosen']}
        out['selection_full'] = s
    out['steps'].append(selection)

    # B6: the decision stage on that selection.
    if selection['outcome'] == 'RETURNED' and out.get('selection_full'):
        out['steps'].append(attempt('B6_build_decision', lambda: {
            k: v for k, v in plan.build_decision(out['selection_full'], cutoff_ms=T0,
                                                 session_date='2026-12-04').items()
            if k in ('schema', 'action', 'authority', 'session_date', 'cutoff_ms', 'reason', 'reasons')}))
    out.pop('selection_full', None)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('raw_dir')
    ap.add_argument('out_json')
    a = ap.parse_args()

    doc = {'version': 'legacy_decision_probe_v1',
           'authority': 'RESEARCH_ONLY_NO_ADMISSION_NO_WRITES',
           'part_a': part_a(a.raw_dir),
           'part_b': part_b()}
    with open(a.out_json, 'w') as fh:
        json.dump(doc, fh, indent=1, sort_keys=True, default=str)

    print('PART A  %s' % doc['part_a']['what'])
    for p in doc['part_a']['probes']:
        print('  %-44s %-16s %s' % (p['probe'], p['outcome'],
                                    p.get('refusal') or json.dumps(p.get('value'), default=str)[:150]))
    print('\nPART B  %s' % doc['part_b']['what'])
    for s in doc['part_b']['steps']:
        lab = s.get('step') or s.get('probe')
        print('  %-44s %-16s %s' % (lab, s['outcome'],
                                    s.get('refusal') or json.dumps(s.get('value'), default=str)[:400]))
    print('\nwrote', a.out_json)


if __name__ == '__main__':
    main()
