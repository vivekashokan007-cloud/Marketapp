"""Shared helpers for checkpoint-2 tests (REPLAY fixture from step 1; SYNTHETIC inputs are labelled)."""
import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, '..'))
import bnf_market_state_v1 as ms  # noqa: E402
import bnf_premium_forecaster_v1 as fc  # noqa: E402
import ev_v12_calendar as cal  # noqa: E402

FIX = os.path.join(HERE, 'fixtures', 'bnf_forecast_step1')
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=ms.IST))
T1 = ms.ist_to_ms(datetime(2026, 12, 4, 15, 5, 31, tzinfo=ms.IST))
C = cal.DEFAULT_CALENDAR
_CAPS = None


def caps():
    global _CAPS
    if _CAPS is None:
        with open(os.path.join(FIX, 'captures_20261204.json')) as f:
            _CAPS = [ms.normalize_capture(c['meta'], c['body']) for c in json.load(f)]
    return _CAPS


def spot_path():
    with open(os.path.join(FIX, 'spot_path_20261105_20261204.json')) as f:
        return [{'session_date': r['session_date'], 'slot_ms': ms.parse_db_ts_ms(r['poll_ts']), 'spot': r['spot']}
                for r in json.load(f)]


def key(strike, cp, expiry='2026-12-29', cutoff=T0):
    m = ms.option_master(caps(), cutoff)
    return next(k for k, v in m.items() if (v['expiry'], v['strike'], v['option_type']) == (expiry, strike, cp))


def state(strike, cp, cutoff=T0, keep_snapshot=False, **kw):
    st = ms.build_state(caps(), instrument_key=key(strike, cp, cutoff=cutoff), cutoff_ms=cutoff, rate=0.0,
                        rate_provenance='SYNTHETIC_ZERO_RATE', calendar=C, **kw)
    if not keep_snapshot:
        st.pop('_snapshot', None)
    return st


def grid_states(cutoff=T0):
    return {('2026-12-29', float(k), cp): state(float(k), cp, cutoff, keep_snapshot=True)
            for k in (64300, 64400, 64500, 64600, 64700) for cp in ('CE', 'PE')}


def synthetic_m2_pairs(sessions=('2026-11-25', '2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02'),
                       per_session=8, horizon_ms=3600000, expiry='2026-12-29'):
    """SYNTHETIC paired (r, dIV) evidence: negatively correlated spot/IV moves (labelled, test-only).
    Each pair is bound to the same-day horizon of its duration and to one contract expiry."""
    ident = {'name': '%dm' % (horizon_ms // 60000), 'kind': 'SAME_DAY', 'duration_ms': horizon_ms}
    out = []
    for si, d in enumerate(sessions):
        base = ms.ist_to_ms(datetime.fromisoformat(d + 'T10:00:00+05:30'))
        for j in range(per_session):
            r = ((j - per_session / 2) + 0.37 * si) * 0.0009
            out.append({'instrument_key': 'NSE_FO|SYN', 'expiry': expiry, 'session_date': d, 't1_session_date': d,
                        'horizon': dict(ident), 't0_ms': base + j * 300000,
                        't1_ms': base + j * 300000 + horizon_ms, 'r': r, 'div': -0.6 * r + 0.0004 * (j % 3 - 1),
                        'label': 'SYNTHETIC'})
    return out


SYNTHETIC_SESSIONS = ('2026-11-20', '2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27',
                      '2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03')


# SYNTHETIC declared moneyness/DTE coverage for test artifacts (Codex R1); real coverage comes from fit_m2.
SYNTHETIC_SURFACE = {'status': 'OBSERVED_RANGE', 'log_moneyness': [-0.05, 0.05], 'dte_days': [25, 40], 'label': 'SYNTHETIC'}


def synthetic_artifact(se, draws, *, sessions=6, horizon='60m', cutoff=T0, expiry='2026-12-29', draw_sessions=None,
                       overnight_variance_share=None, surface_support='DEFAULT', evidence_time_basis=None):
    """SYNTHETIC sealed M2-shaped artifact (test-only) with chosen paired draws. Each draw is assigned (round-robin)
    to one of `sessions` labelled prior sessions, so session identities are preserved as in a real artifact."""
    labs = list(draw_sessions) if draw_sessions is not None else \
        [SYNTHETIC_SESSIONS[i % sessions] for i in range(len(draws))]
    extra = {'evidence_time_basis': evidence_time_basis} if evidence_time_basis else {}
    return se._seal({**extra, 'schema': se.ARTIFACT_SCHEMA, 'model_id': se.M2_MODEL_ID, 'status': 'OK',
                     'session_date': '2026-12-04', 'horizon': horizon, 'horizon_identity': se.horizon_identity(horizon),
                     'expiry': expiry, 'cutoff_ms': cutoff,
                     'model_cutoff_ms': cutoff - 86400000, 'n_independent_sessions': len(set(labs)),
                     'overnight_variance_share': overnight_variance_share,
                     'surface_support': SYNTHETIC_SURFACE if surface_support == 'DEFAULT' else surface_support,
                     'label': 'SYNTHETIC', 'draws': [[float(r), float(d)] for r, d in draws], 'draw_sessions': labs})


SYNTHETIC_EXTERNAL_OPEN_RISK = 0.0     # SYNTHETIC: no legacy / manual Paper exposure in these tests
REMAINING_BASIS = 'NET_RUPEES_IF_HELD_TO_PLANNED_EXIT_FROM_NOW'
SYNTHETIC_BUDGETS = {'max_per_trade_capital_rupees': 500000.0, 'max_loss_budget_rupees': 20000.0,
                     'max_worst_case_loss_rupees': 60000.0, 'portfolio_max_loss_rupees': 120000.0,
                     'settings_source': 'SYNTHETIC_TEST_SETTINGS'}


def payload_equivalent(a, b, rel=1e-9, abs_=1e-12, _path=""):
    """Structural equality of two parsed artifact payloads with a numeric tolerance. Cross-MACHINE bit-identity of a fit is NOT a
    property the system relies on (libm differs in the last bits between hosts, which changes every digest derived from the floats); the
    seal protects the BYTES that are produced once and transported. Returns a list of differences (empty = equivalent). 64-hex digests
    (artifact ids / seals) are skipped because they are functions of the exact float bits."""
    import math
    import re
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a) != set(b):
            return ["%s: keys differ %s" % (_path, sorted(set(a) ^ set(b))[:4])]
        for k in a:
            out += payload_equivalent(a[k], b[k], rel, abs_, _path + "/" + str(k))
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return ["%s: length %d != %d" % (_path, len(a), len(b))]
        for i, (x, y) in enumerate(zip(a, b)):
            out += payload_equivalent(x, y, rel, abs_, "%s[%d]" % (_path, i))
    elif isinstance(a, bool) or isinstance(b, bool) or isinstance(a, str) or isinstance(b, str) or a is None or b is None:
        if isinstance(a, str) and isinstance(b, str) and re.fullmatch(r"[0-9a-f]{64}", a) and re.fullmatch(r"[0-9a-f]{64}", b):
            return []
        if a != b:
            out.append("%s: %r != %r" % (_path, a, b))
    elif not math.isclose(float(a), float(b), rel_tol=rel, abs_tol=abs_):
        out.append("%s: %r != %r" % (_path, a, b))
    return out[:5]
