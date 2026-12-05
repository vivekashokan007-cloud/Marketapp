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


def synthetic_artifact(se, draws, *, sessions=6, horizon='60m', cutoff=T0, expiry='2026-12-29'):
    """SYNTHETIC sealed M2-shaped artifact (test-only) with chosen paired draws."""
    return se._seal({'schema': se.ARTIFACT_SCHEMA, 'model_id': se.M2_MODEL_ID, 'status': 'OK',
                     'session_date': '2026-12-04', 'horizon': horizon, 'horizon_identity': se.horizon_identity(horizon),
                     'expiry': expiry, 'cutoff_ms': cutoff,
                     'model_cutoff_ms': cutoff - 86400000, 'n_independent_sessions': sessions,
                     'label': 'SYNTHETIC', 'draws': [[float(r), float(d)] for r, d in draws]})


SYNTHETIC_BUDGETS = {'max_per_trade_capital_rupees': 500000.0, 'max_loss_budget_rupees': 20000.0,
                     'max_worst_case_loss_rupees': 60000.0, 'portfolio_max_loss_rupees': 120000.0,
                     'settings_source': 'SYNTHETIC_TEST_SETTINGS'}
