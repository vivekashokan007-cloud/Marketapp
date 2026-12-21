"""
ml_train.py — Market Radar v2.1 Nightly Training Script
========================================================
Called by Kotlin TrainingService via Chaquopy at 11 PM nightly.

Usage (Kotlin via Chaquopy):
    Python.getModule("ml_train").callAttr("run",
        "/data/backtest_trades.csv",   # primary training data
        "/data/paper_export/generations/<id>/paper_trades.json", # verified generation path
        "/data/ml_model.json",          # current model (replaced if better)
        log_fn,                         # optional Kotlin callback for logs
        "/data/eval_export/generations/<id>/outcomes.json",
        "/data/eval_export/generations/<id>/snapshots.json")

Usage (CLI for testing):
    python3 ml_train.py BACKTEST GENERATION/PAPER MODEL [GENERATION/OUTCOMES] [GENERATION/SNAPSHOTS]

Returns JSON string with:
    {success, deployed, accuracy_new, accuracy_old, n_train, duration_sec, reason}
"""

import json
import hashlib
import math
import os
import re
import csv as _csv
import time

# ── import ml_engine from same directory ────────────────────────────────────
try:
    import ml_engine as _ml
except ImportError:
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ml_engine as _ml

# ── Constants ────────────────────────────────────────────────────────────────

MIN_IMPROVEMENT  = 0.005   # deploy new model only if accuracy improves by >0.5%
MIN_TRAIN_ROWS   = 500     # skip training if less than this (not enough data)
APP_TRADE_WEIGHT = 3       # each real app trade replicated 3× in training mix
EVAL_OUTCOME_WEIGHT = 4    # evaluator-backed labels should outrank raw trade-close inference
MAX_APP_ROWS     = 500     # cap app trades to prevent distribution shift
RETRAIN_DISABLED_REASON = 'retrain_disabled_pending_canonical_won_unification'
EXPORT_MANIFEST_SCHEMA_VERSION = 'market_radar_export_manifest_v1_20260913'


def validate_export_manifest(manifest_path, expected_kind=None, expected_dataset_label=None):
    """Validate one committed immutable export generation, independently of training.

    This guard deliberately requires files to live beside ``manifest.json`` in
    the committed generation directory. Legacy fixed-file/status projections are
    not canonical inputs.
    """
    path = os.fspath(manifest_path) if manifest_path is not None else ''

    def fail(reason):
        return {'ok': False, 'reason': reason, 'manifest_path': path}

    if not path or not os.path.isfile(path):
        return fail('export_manifest_missing')
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            manifest = json.load(handle)
    except Exception as exc:
        return fail(f'export_manifest_malformed:{type(exc).__name__}')
    if not isinstance(manifest, dict):
        return fail('export_manifest_not_object')
    if manifest.get('schema_version') != EXPORT_MANIFEST_SCHEMA_VERSION:
        return fail('export_manifest_schema_mismatch')
    status = manifest.get('status')
    if status not in ('complete', 'empty'):
        return fail(f'export_manifest_incomplete:{status or "missing_status"}')
    kind = manifest.get('kind')
    if expected_kind is not None and kind != expected_kind:
        return fail(f'export_manifest_kind_mismatch:{kind or "missing"}')
    dataset = manifest.get('dataset_label')
    if expected_dataset_label is not None and dataset != expected_dataset_label:
        return fail(f'export_manifest_dataset_mismatch:{dataset or "missing"}')
    generation_id = manifest.get('generation_id')
    if not isinstance(generation_id, str) or not generation_id or '/' in generation_id or '..' in generation_id:
        return fail('export_manifest_generation_id_invalid')
    cutoff = manifest.get('export_cutoff')
    if not isinstance(cutoff, str) or not cutoff.strip():
        return fail('export_manifest_cutoff_missing')
    try:
        from datetime import datetime
        datetime.fromisoformat(cutoff.replace('Z', '+00:00'))
    except Exception:
        return fail('export_manifest_cutoff_invalid')
    if manifest.get('live_training_eligible') is not False:
        return fail('export_manifest_live_training_eligible_not_false')

    generation_dir = os.path.dirname(os.path.abspath(path))
    sha_re = re.compile(r'^[0-9a-f]{64}$')

    def load_array(filename, checksum, count, label):
        if not isinstance(filename, str) or os.path.basename(filename) != filename:
            return None, f'export_manifest_{label}_path_invalid'
        if not isinstance(checksum, str) or not sha_re.fullmatch(checksum.lower()):
            return None, f'export_manifest_{label}_checksum_missing_or_invalid'
        file_path = os.path.join(generation_dir, filename)
        if not os.path.isfile(file_path):
            return None, f'export_manifest_{label}_file_missing'
        with open(file_path, 'rb') as handle:
            raw = handle.read()
        if hashlib.sha256(raw).hexdigest() != checksum.lower():
            return None, f'export_manifest_{label}_checksum_mismatch'
        try:
            rows = json.loads(raw.decode('utf-8'))
        except Exception:
            return None, f'export_manifest_{label}_json_malformed'
        if not isinstance(rows, list):
            return None, f'export_manifest_{label}_json_not_array'
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None, f'export_manifest_{label}_row_count_invalid'
        if len(rows) != count:
            return None, f'export_manifest_{label}_row_count_mismatch'
        if status == 'empty' and rows:
            return None, f'export_manifest_{label}_empty_status_has_rows'
        return rows, None

    if kind == 'paper_trades_export':
        if dataset != 'paper_research_not_live':
            return fail(f'export_manifest_dataset_mismatch:{dataset or "missing"}')
        filename = manifest.get('file')
        if filename != 'paper_trades.json':
            return fail('export_manifest_paper_path_invalid')
        _, error = load_array(filename, manifest.get('checksum_sha256'), manifest.get('row_count'), 'paper')
        if error:
            return fail(error)
    elif kind == 'canonical_eval_export':
        if dataset != 'canonical_evaluation_inputs':
            return fail(f'export_manifest_dataset_mismatch:{dataset or "missing"}')
        if manifest.get('outcomes_file') != 'outcomes.json' or manifest.get('snapshots_file') != 'snapshots.json':
            return fail('export_manifest_canonical_paths_invalid')
        checksums = manifest.get('checksum_sha256')
        counts = manifest.get('row_count')
        if not isinstance(checksums, dict):
            return fail('export_manifest_checksums_missing')
        if not isinstance(counts, dict):
            return fail('export_manifest_row_counts_missing')
        for label, filename in (('outcomes', 'outcomes.json'), ('snapshots', 'snapshots.json')):
            _, error = load_array(filename, checksums.get(label), counts.get(label), label)
            if error:
                return fail(error)
    else:
        return fail(f'export_manifest_kind_mismatch:{kind or "missing"}')

    return {
        'ok': True,
        'reason': None,
        'kind': kind,
        'dataset_label': dataset,
        'generation_id': generation_id,
        'export_cutoff': cutoff,
        'manifest': manifest,
    }


# ─────────────────────────────────────────────────────────────────────────────
# APP TRADE CONVERTER
# ─────────────────────────────────────────────────────────────────────────────

def _legacy_h2_won(trade_dict, pnl=None):
    """Diagnostic H2/legacy label only — not the training target (G8)."""
    for key in ('canonical_won', 'outcome_h2', 'won'):
        value = trade_dict.get(key)
        if value is None or value == '':
            continue
        text = str(value).strip().lower()
        if text in ('1', 'true', 'yes'):
            return True
        if text in ('0', 'false', 'no'):
            return False
    if pnl is None:
        return None
    try:
        return float(pnl) > 0
    except (TypeError, ValueError):
        return None


def _managed_net_pnl(trade_dict):
    """Prefer friction-inclusive managed/net fields; never invent zeros."""
    for key in (
        'managed_pnl', 'learning_net_pnl', 'net_pnl', 'actual_pnl',
        'final_pnl', 'pnl',
    ):
        value = trade_dict.get(key)
        if value is None or value == '':
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _annotate_net_training_labels(trade_dict, *, diagnostic_pnl=None):
    """G8: training label = versioned net target; keep H2/canonical as diagnostics."""
    try:
        from position_exit_policy import annotate_legacy_and_net_targets, NET_TARGET_VERSION
    except ImportError:
        NET_TARGET_VERSION = 'net_target_v1_gross_minus_costs_once_20260912'

        def annotate_legacy_and_net_targets(**kwargs):
            return {
                'canonical_won': kwargs.get('canonical_won'),
                'outcome_h2': kwargs.get('outcome_h2'),
                'won': kwargs.get('won'),
                'learning_won_net': None,
                'learning_result_net': 'unavailable',
                'net_target_version': NET_TARGET_VERSION,
            }

    managed = _managed_net_pnl(trade_dict)
    h2_won = _legacy_h2_won(trade_dict, diagnostic_pnl)
    h2_int = None if h2_won is None else (1 if h2_won else 0)
    annotated = annotate_legacy_and_net_targets(
        managed_pnl=managed,
        canonical_won=trade_dict.get('canonical_won', h2_int),
        outcome_h2=trade_dict.get('outcome_h2', h2_int),
        won=trade_dict.get('won', h2_won),
        is_success=trade_dict.get('is_success'),
        target_was_reached=trade_dict.get('target_was_reached'),
    )
    # Prefer explicit learning_won_net if already present on the row.
    if trade_dict.get('learning_won_net') is not None and trade_dict.get('learning_won_net') != '':
        text = str(trade_dict.get('learning_won_net')).strip().lower()
        if text in ('1', 'true', 'yes'):
            annotated['learning_won_net'] = 1
        elif text in ('0', 'false', 'no'):
            annotated['learning_won_net'] = 0
    return annotated, managed, h2_won


def _resolve_training_won(trade_dict, pnl=None):
    """G8 training label: learning_won_net (net_target_v1). H2 kept as diagnostic only."""
    annotated, managed, h2_won = _annotate_net_training_labels(trade_dict, diagnostic_pnl=pnl)
    net_won = annotated.get('learning_won_net')
    if net_won is not None:
        return bool(int(net_won))
    # Fail closed: do not fall back to H2-as-net for the training target.
    return None


def _row_label_value(row):
    """Read the G8 net training label; fall back to diagnostics only for display helpers."""
    for key in ('learning_won_net',):
        value = row.get(key)
        if value is None or value == '':
            continue
        text = str(value).strip().lower()
        if text in ('true', '1', 'yes'):
            return 1
        if text in ('false', '0', 'no'):
            return 0
    annotated, _, _ = _annotate_net_training_labels(row)
    net_won = annotated.get('learning_won_net')
    if net_won is not None:
        return int(net_won)
    return None

def _app_trade_to_row(t):
    """
    Convert a live app trade dict (trades_v2 schema) to backtest-CSV-compatible row.
    Maps the richer 61-column app format to the 41-column training format.
    Returns None if essential fields missing or trade not closed.
    """
    # Must be closed with a known outcome
    pnl = t.get('actual_pnl')
    if pnl is None or pnl == '':
        pnl = t.get('pnl') or t.get('net_pnl') or t.get('final_pnl')
    if pnl is None:
        return None
    try:
        pnl = float(pnl)
    except:
        return None

    annotated, managed_pnl, h2_won = _annotate_net_training_labels(t, diagnostic_pnl=pnl)
    won = _resolve_training_won(t, pnl)
    if won is None:
        return None
    diagnostic_h2 = h2_won

    # Strategy type normalisation
    stype = str(t.get('strategy', t.get('type', ''))).upper()
    STRAT_MAP = {
        'BEAR CALL': 'BEAR_CALL', 'BEARCALL': 'BEAR_CALL',
        'BULL PUT':  'BULL_PUT',  'BULLPUT':  'BULL_PUT',
        'BEAR PUT':  'BEAR_PUT',  'BEARPUT':  'BEAR_PUT',
        'BULL CALL': 'BULL_CALL', 'BULLCALL': 'BULL_CALL',
        'IRON CONDOR': 'IRON_CONDOR', 'IRONCONDOR': 'IRON_CONDOR',
        'IRON BUTTERFLY': 'IRON_BUTTERFLY',
    }
    stype = STRAT_MAP.get(stype.replace('_', ' '), stype)

    mode = str(t.get('mode', 'intraday')).lower()
    vix  = t.get('entry_vix') or t.get('vix') or 17.0
    spot = t.get('entry_spot') or t.get('spot') or 0
    # R3.5: never fabricate NF / dte=3 — missing identity/DTE skips the row.
    raw_index = t.get('index_key') if t.get('index_key') not in (None, '') else t.get('index')
    if raw_index in (None, ''):
        return None
    index = str(raw_index).strip().upper()
    if index not in ('NF', 'BNF'):
        return None
    dte_raw = t.get('dte') if t.get('dte') not in (None, '') else t.get('tDTE')
    if dte_raw in (None, ''):
        dte_raw = t.get('trading_dte') if t.get('trading_dte') not in (None, '') else t.get('calendar_dte')
    if dte_raw in (None, ''):
        return None
    try:
        dte = int(dte_raw)
        if dte < 0 or float(dte_raw) != dte:
            return None
    except Exception:
        return None

    entry_credit = (t.get('entry_credit') or t.get('net_premium') or
                    t.get('netPremium') or 0)
    max_profit   = t.get('max_profit') or t.get('maxProfit') or 0
    max_loss     = t.get('max_loss')   or t.get('maxLoss')   or 0
    width        = t.get('width') or 200
    sigma_away   = t.get('sigma_from_atm') or t.get('sigmaOTM') or t.get('sigma_away') or 0

    is_credit = stype in ('BEAR_CALL', 'BULL_PUT', 'IRON_CONDOR', 'IRON_BUTTERFLY')
    legs = 4 if 'IRON' in stype else 2

    # Derive vix_regime
    try:
        v = float(vix)
        if v >= 20:   vix_regime = 'HIGH (20-25)'
        elif v >= 15: vix_regime = 'NORMAL (15-20)'
        else:         vix_regime = 'LOW (<15)'
    except:
        vix_regime = 'NORMAL (15-20)'

    return {
        'date': str(t.get('date', '')),
        'index': index,
        'strategy': stype,
        'mode': mode,
        'sell_strike': t.get('sell_strike') or t.get('sellStrike') or 0,
        'buy_strike':  t.get('buy_strike')  or t.get('buyStrike')  or 0,
        'width': width,
        'legs': legs,
        'entry_credit': entry_credit,
        'max_profit': max_profit,
        'max_loss': max_loss,
        'paper_pnl': max_profit if won else -max_loss,
        'cost': 0,
        'net_pnl': managed_pnl if managed_pnl is not None else pnl,
        'managed_pnl': managed_pnl if managed_pnl is not None else pnl,
        # G8 training target (net contract); H2/canonical retained as diagnostics only.
        'learning_won_net': 1 if won else 0,
        'learning_result_net': annotated.get('learning_result_net'),
        'net_target_version': annotated.get('net_target_version'),
        'canonical_won': annotated.get('canonical_won') if annotated.get('canonical_won') is not None else (1 if diagnostic_h2 else 0) if diagnostic_h2 is not None else None,
        'outcome_h2': annotated.get('outcome_h2') if annotated.get('outcome_h2') is not None else (1 if diagnostic_h2 else 0) if diagnostic_h2 is not None else None,
        'won': str(won),
        'diagnostic_h2_won': None if diagnostic_h2 is None else (1 if diagnostic_h2 else 0),
        'exit_reason': str(t.get('exit_reason', t.get('exitReason', 'CLOSE'))),
        'target_hit': str(won),
        'stop_hit': str(not won),
        'vix': vix,
        'spot': spot,
        'sigma_away': sigma_away,
        'gap_sigma': t.get('gap_sigma') or 0,
        'weekday': t.get('weekday') or 0,
        'dte': dte,
        'sell_strike2': t.get('sell_strike2') or '',
        'buy_strike2':  t.get('buy_strike2')  or '',
        'vix_regime': vix_regime,
        'is_credit': str(is_credit),
        'day_group': 'Mon-Wed' if int(t.get('weekday', 0)) <= 2 else 'Thu-Fri', # T4: Proper day group based on IST
        'inside_day': t.get('inside_day', ''),
        'outside_day': t.get('outside_day', ''),
        'uptrend': t.get('uptrend', ''),
        'downtrend': t.get('downtrend', ''),
        'bullish_close': t.get('bullish_close', ''),
        'bearish_close': t.get('bearish_close', ''),
        'day_range_sigma': t.get('day_range_sigma') or '',
        'consec_days': t.get('consec_days', ''),
        'day_direction': str(t.get('day_direction', 'FLAT')).upper(),
        'day_range': str(t.get('day_range', 'NORMAL')).upper(),
        'day_vix': 'HIGH' if float(vix) >= 20 else ('LOW' if float(vix) < 15 else 'NORMAL'),
        'move_sigma': t.get('move_sigma') or 0,
    }


def _is_experiment_trade(t):
    """Paper trade governed by an experiment exit policy (entry_snapshot.position_policy_id non-blank)."""
    if not isinstance(t, dict) or not t.get('paper'):
        return False
    es = t.get('entry_snapshot') if 'entry_snapshot' in t else t.get('entrySnapshot')
    if isinstance(es, str):
        try:
            es = json.loads(es)
        except ValueError:
            es = None
    return isinstance(es, dict) and bool(str(es.get('position_policy_id') or '').strip())


def _load_app_trades(path):
    """Load app trades JSON → list of training rows."""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        trades = raw if isinstance(raw, list) else raw.get('trades', [])
        rows = []
        for t in trades[:MAX_APP_ROWS]:
            if _is_experiment_trade(t):
                continue  # Codex R4: implied-EV v1.2 Rule B trades are not v7 training rows
            r = _app_trade_to_row(t)
            if r:
                rows.append(r)
        return rows
    except Exception as e:
        return []


def _load_csv_rows(path):
    """Load backtest CSV rows as list of dicts."""
    if not path or not os.path.exists(path):
        return []
    try:
        rows = []
        with open(path, 'r', newline='', encoding='utf-8') as f:
            reader = _csv.DictReader(f)
            for row in reader:
                rows.append(dict(row))
        return rows
    except Exception as e:
        return []


def _load_json_array(path):
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            raw = json.load(f)
        return raw if isinstance(raw, list) else []
    except Exception:
        return []


def _parse_jsonish(value, default):
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
            if isinstance(default, list) and isinstance(parsed, list):
                return parsed
            if isinstance(default, dict) and isinstance(parsed, dict):
                return parsed
        except Exception:
            return default
    return default


def _snapshot_candidate_to_row(cand, snap_ctx, outcome, snap):
    if not isinstance(cand, dict):
        return None
    latest = snap_ctx.get('snapshot_latest_poll') if isinstance(snap_ctx, dict) else {}
    latest = latest if isinstance(latest, dict) else {}
    from market_context_quality import training_ready
    gap = snap_ctx.get('gap') if isinstance(snap_ctx, dict) else {}
    gap = gap if isinstance(gap, dict) else {}
    strategy = str(cand.get('type') or cand.get('strategy') or '').upper()
    if not strategy:
        return None
    index = str(cand.get('index') or cand.get('index_key') or 'UNKNOWN').upper()
    if index not in ('NF', 'BNF'):
        index = 'UNKNOWN'
    if index == 'BNF' and not training_ready(latest):
        return None
    # Merge outcome + candidate fields for net annotation (G8).
    label_src = dict(outcome) if isinstance(outcome, dict) else {}
    for k in ('managed_pnl', 'learning_won_net', 'net_pnl', 'sim_pnl_h2',
              'canonical_won', 'outcome_h2', 'won', 'is_success'):
        if k not in label_src and isinstance(cand, dict) and cand.get(k) is not None:
            label_src[k] = cand.get(k)
    # Prefer managed/net; keep sim_pnl_h2 only as diagnostic gross/H2 path.
    if label_src.get('managed_pnl') is None and label_src.get('net_pnl') is None:
        # Do not treat H2 sim pnl as net — leave managed unset so fail-closed applies
        # unless learning_won_net already present.
        pass
    annotated, managed_pnl, h2_won = _annotate_net_training_labels(
        label_src,
        diagnostic_pnl=label_src.get('sim_pnl_h2'),
    )
    won = annotated.get('learning_won_net')
    if won is None:
        return None
    won = int(won)
    mode = str(
        cand.get('trade_mode')
        or cand.get('mode')
        or snap_ctx.get('tradeMode')
        or snap_ctx.get('trade_mode')
        or _parse_jsonish(snap.get('poll_summary_json'), {}).get('trade_mode')
        or 'intraday'
    ).lower()
    vix = latest.get('vix') or latest.get('VIX') or snap_ctx.get('vix') or 17.0
    spot = (
        latest.get('bnfSpot') or latest.get('bnf') or latest.get('BNF')
        if index == 'BNF'
        else latest.get('nfSpot') or latest.get('nf') or latest.get('NF')
    ) or 0
    width = cand.get('width')
    if not width:
        try:
            width = abs(float(cand.get('sellStrike') or 0) - float(cand.get('buyStrike') or 0))
        except Exception:
            width = 0
    sigma_away = cand.get('sigmaOTM') or cand.get('sigma_away') or 0
    move_sigma = latest.get('moveSigma') or latest.get('move_sigma') or 0
    day_range_sigma = latest.get('dayRangeSigma') or latest.get('day_range_sigma') or 0
    day_direction = str(latest.get('dayDirection') or latest.get('day_direction') or 'FLAT').upper()
    day_range = str(latest.get('dayRange') or latest.get('day_range') or 'NORMAL').upper()
    weekday = latest.get('weekday') or 0
    try:
        weekday = int(weekday)
    except Exception:
        weekday = 0
    is_credit = cand.get('isCredit')
    if is_credit is None:
        is_credit = strategy in ('BEAR_CALL', 'BULL_PUT', 'IRON_CONDOR', 'IRON_BUTTERFLY')
    pnl = outcome.get('sim_pnl_h2') or 0
    try:
        pnl = float(pnl)
    except Exception:
        pnl = 0.0
    return {
        'date': str(snap.get('session_date') or outcome.get('session_date') or ''),
        'index': index,
        **{k: latest.get(k) for k in ('market_context_version', 'bnfDayRangeStatus', 'bnfPreviousCloseStatus')},
        'strategy': strategy,
        'mode': mode,
        'sell_strike': cand.get('sellStrike') or 0,
        'buy_strike': cand.get('buyStrike') or 0,
        'width': width or 0,
        'legs': 4 if (cand.get('sellStrike2') is not None or cand.get('buyStrike2') is not None) else 2,
        'entry_credit': cand.get('netPremium') or 0,
        'max_profit': cand.get('maxProfit') or 0,
        'max_loss': cand.get('maxLoss') or 0,
        'paper_pnl': pnl,
        'cost': 0,
        'net_pnl': managed_pnl if managed_pnl is not None else None,
        'managed_pnl': managed_pnl,
        'learning_won_net': won,
        'learning_result_net': annotated.get('learning_result_net'),
        'net_target_version': annotated.get('net_target_version'),
        # Diagnostics: H2/sim path preserved, not used as training target.
        'canonical_won': annotated.get('canonical_won'),
        'outcome_h2': annotated.get('outcome_h2') if annotated.get('outcome_h2') is not None else (1 if h2_won else 0) if h2_won is not None else None,
        'won': won,
        'diagnostic_h2_won': None if h2_won is None else (1 if h2_won else 0),
        'diagnostic_sim_pnl_h2': pnl,
        'exit_reason': 'NET_TARGET_EVAL',
        'target_hit': str(won == 1),
        'stop_hit': str(won == 0),
        'vix': vix,
        'spot': spot,
        'sigma_away': sigma_away,
        'gap_sigma': latest['gapSigma'] if index == 'BNF' else gap.get('sigma') or 0,
        'weekday': weekday,
        'dte': cand.get('tDTE') or cand.get('dte') or 3,
        'sell_strike2': cand.get('sellStrike2') or '',
        'buy_strike2': cand.get('buyStrike2') or '',
        'vix_regime': 'HIGH (20-25)' if float(vix) >= 20 else ('LOW (<15)' if float(vix) < 15 else 'NORMAL (15-20)'),
        'is_credit': str(bool(is_credit)),
        'day_group': 'Thu-Fri' if weekday >= 3 else 'Mon-Wed',
        'inside_day': latest.get('insideDay') or latest.get('inside_day') or '',
        'outside_day': latest.get('outsideDay') or latest.get('outside_day') or '',
        'uptrend': latest.get('uptrend') or '',
        'downtrend': latest.get('downtrend') or '',
        'bullish_close': latest.get('bullishClose') or latest.get('bullish_close') or '',
        'bearish_close': latest.get('bearishClose') or latest.get('bearish_close') or '',
        'day_range_sigma': day_range_sigma,
        'consec_days': latest.get('consecDays') or latest.get('consec_days') or 0,
        'day_direction': day_direction,
        'day_range': day_range,
        'day_vix': 'HIGH' if float(vix) >= 20 else ('LOW' if float(vix) < 15 else 'NORMAL'),
        'move_sigma': move_sigma,
        'training_role': str(outcome.get('role') or 'secondary').lower(),
        'snapshot_id': outcome.get('snapshot_id'),
        'candidate_id': outcome.get('candidate_id'),
    }


def _load_canonical_eval_rows(outcomes_path, snapshots_path):
    outcomes = _load_json_array(outcomes_path)
    snapshots = _load_json_array(snapshots_path)
    if not outcomes or not snapshots:
        return []
    snapshot_map = {}
    for snap in snapshots:
        try:
            sid = int(snap.get('id'))
        except Exception:
            continue
        snapshot_map[sid] = snap
    rows = []
    for outcome in outcomes:
        if str(outcome.get('role') or 'secondary').lower() != 'primary':
            continue
        try:
            sid = int(outcome.get('snapshot_id'))
        except Exception:
            continue
        snap = snapshot_map.get(sid)
        if not snap:
            continue
        snap_ctx = _parse_jsonish(snap.get('context_json'), {})
        primary = _parse_jsonish(snap.get('primary_candidate_json'), {})
        row = _snapshot_candidate_to_row(primary, snap_ctx, outcome, snap)
        if row is not None:
            rows.append(row)
    return rows


def _evaluate_on_holdout(engine, rows):
    """
    Quick holdout accuracy: last 15% of rows.
    Returns accuracy float.
    """
    n      = len(rows)
    val_n  = max(8, min(int(n * 0.15), n // 4))
    tr_n   = n - val_n
    val_rows = rows[tr_n:]

    correct = 0
    for r in val_rows:
        won = _row_label_value(r)
        if won is None:
            continue
        won = won == 1
        p, _, _ = engine.predict(r)
        if (p >= engine.thr_take) == won or (p < engine.thr_watch) == (not won):
            correct += 1
    return correct / max(len(val_rows), 1)


# ─────────────────────────────────────────────────────────────────────────────
# MAIN ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def run(backtest_csv_path, app_trades_path, model_path, log_fn=None, outcomes_path=None, snapshots_path=None):
    """
    Nightly training run.

    Steps:
      1. Load backtest CSV + app trades
      2. Mix: app trades replicated APP_TRADE_WEIGHT times (recency boost)
      3. Train new MLEngine
      4. Compare holdout accuracy to deployed model
      5. Deploy new model if accuracy improved by MIN_IMPROVEMENT
      6. Return JSON result string

    Returns: JSON string with {success, deployed, accuracy_new, accuracy_old,
                                n_train, n_app, duration_sec, reason}
    """
    def log(msg):
        if log_fn:
            try: log_fn(msg)
            except: pass

    t0 = time.time()
    result = {
        'success': False, 'deployed': False,
        'accuracy_new': 0.0, 'accuracy_old': 0.0,
        'n_train': 0, 'n_app': 0, 'n_eval': 0,
        'duration_sec': 0.0, 'reason': '',
        'top_features': [],
    }

    try:
        result['reason'] = RETRAIN_DISABLED_REASON
        result['live_training_eligible'] = False
        result['paper_contamination_guard'] = 'ml_train_disabled_paper_not_live'
        log(f"ml_train: SKIPPED — {RETRAIN_DISABLED_REASON}")
        # R4.5: validate requested immutable generations before returning the
        # global training-disable result. This prevents the kill switch from
        # masking corrupt/missing export evidence.
        validations = []
        if app_trades_path:
            paper_manifest = os.path.join(os.path.dirname(os.path.abspath(app_trades_path)), 'manifest.json')
            validations.append(validate_export_manifest(
                paper_manifest,
                expected_kind='paper_trades_export',
                expected_dataset_label='paper_research_not_live',
            ))
        if outcomes_path is not None or snapshots_path is not None:
            if not outcomes_path or not snapshots_path:
                validations.append({'ok': False, 'reason': 'canonical_export_pair_required'})
            elif os.path.dirname(os.path.abspath(outcomes_path)) != os.path.dirname(os.path.abspath(snapshots_path)):
                validations.append({'ok': False, 'reason': 'canonical_export_generation_mismatch'})
            else:
                canonical_manifest = os.path.join(os.path.dirname(os.path.abspath(outcomes_path)), 'manifest.json')
                validations.append(validate_export_manifest(
                    canonical_manifest,
                    expected_kind='canonical_eval_export',
                    expected_dataset_label='canonical_evaluation_inputs',
                ))
        invalid = next((item for item in validations if not item.get('ok')), None)
        if invalid is not None:
            result['reason'] = invalid.get('reason') or 'export_manifest_invalid'
            result['manifest_validation'] = validations
            result['duration_sec'] = round(time.time() - t0, 1)
            return json.dumps(result)
        if validations:
            result['manifest_validation'] = validations
            result['duration_sec'] = round(time.time() - t0, 1)
            return json.dumps(result)
        result['duration_sec'] = round(time.time() - t0, 1)
        return json.dumps(result)

        # ── 1. Load data ─────────────────────────────────────────────────────
        log("ml_train: loading backtest CSV …")
        bt_rows   = _load_csv_rows(backtest_csv_path)
        log(f"ml_train: {len(bt_rows)} backtest rows loaded")

        log("ml_train: loading paper research rows (not live) …")
        app_rows  = _load_app_trades(app_trades_path)
        log(f"ml_train: {len(app_rows)} app trades loaded")
        result['n_app'] = len(app_rows)

        log("ml_train: loading canonical evaluation rows …")
        eval_rows = _load_canonical_eval_rows(outcomes_path, snapshots_path)
        log(f"ml_train: {len(eval_rows)} evaluator-backed rows loaded")
        result['n_eval'] = len(eval_rows)

        # ── 2. Mix ───────────────────────────────────────────────────────────
        # Evaluator-backed rows are the strongest ground truth because they are
        # derived from captured brain recommendations plus H2 market outcomes.
        # Raw app trade closes remain useful, but lower in trust than canonical
        # evaluator labels and higher than historical backtest rows.
        all_rows = bt_rows + eval_rows + app_rows
        sample_weights = (
            [1.0] * len(bt_rows)
            + [float(EVAL_OUTCOME_WEIGHT)] * len(eval_rows)
            + [float(APP_TRADE_WEIGHT)] * len(app_rows)
        )

        n = len(all_rows)
        log(
            f"ml_train: {n} rows "
            f"({len(bt_rows)} backtest + {len(eval_rows)} canonical eval @ weight={EVAL_OUTCOME_WEIGHT} "
            f"+ {len(app_rows)} live trades @ weight={APP_TRADE_WEIGHT})"
        )

        if n < MIN_TRAIN_ROWS:
            result['reason'] = f'Insufficient data: {n} rows < {MIN_TRAIN_ROWS} minimum'
            log(f"ml_train: SKIPPED — {result['reason']}")
            result['duration_sec'] = round(time.time() - t0, 1)
            return json.dumps(result)

        # ── 3. Train ─────────────────────────────────────────────────────────
        log("ml_train: starting training (GBT + NN) …")
        new_engine = _ml.train_from_csv.__wrapped__(all_rows, log_fn=log) if hasattr(_ml.train_from_csv, '__wrapped__') \
                     else _train_from_rows(all_rows, log_fn=log, sample_weights=sample_weights)
        result['n_train'] = n

        # ── 4. Compare to deployed model ─────────────────────────────────────
        acc_gbt = getattr(new_engine.gbt, 'val_acc', 0.0)
        acc_nn  = getattr(new_engine.nn, 'val_acc', 0.0)
        acc_new = (acc_gbt + acc_nn) / 2.0  # Simple ensemble average for deployment decision
        
        result['acc_gbt']      = round(acc_gbt, 4)
        result['acc_ens']      = round(acc_nn, 4)  # acc_ens stores NN/ensemble accuracy
        result['accuracy_new'] = round(acc_new, 4)

        acc_old = 0.0
        if os.path.exists(model_path):
            try:
                old_engine = _ml.load_model(model_path)
                acc_old    = getattr(old_engine.gbt, 'val_acc', 0.0)
                log(f"ml_train: old model accuracy: {acc_old:.3f}")
            except Exception as e:
                log(f"ml_train: could not load old model: {e}")
        result['accuracy_old'] = round(acc_old, 4)

        # ── 5. Deploy ────────────────────────────────────────────────────────
        improvement = acc_new - acc_old
        if acc_old == 0.0 or improvement >= MIN_IMPROVEMENT:
            # T9: Backup previous model before overwrite
            if os.path.exists(model_path):
                try:
                    import shutil
                    shutil.copy2(model_path, model_path + ".bak")
                    log(f"ml_train: created model backup: {os.path.basename(model_path)}.bak")
                except Exception as e:
                    log(f"ml_train: backup failed: {e}")
            
            _ml.save_model(new_engine, model_path)
            result['deployed'] = True
            result['reason'] = (f'Deployed: accuracy {acc_old:.3f} → {acc_new:.3f} '
                                f'(+{improvement:.3f})')
            log(f"ml_train: {result['reason']}")
        else:
            result['reason'] = (f'Kept old model: improvement {improvement:+.3f} '
                                f'below threshold {MIN_IMPROVEMENT:.3f}')
            log(f"ml_train: {result['reason']}")

        # ── 6. Feature importance ─────────────────────────────────────────────
        result['top_features'] = [
            {'name': fn, 'importance': round(imp, 4)}
            for fn, imp in new_engine.gbt.top_features(5)
        ]

        result['success'] = True

    except Exception as ex:
        result['reason']  = f'Exception: {ex}'
        result['success'] = False
        log(f"ml_train: ERROR — {ex}")

    result['duration_sec'] = round(time.time() - t0, 1)
    log(f"ml_train: done in {result['duration_sec']}s  deployed={result['deployed']}")
    return json.dumps(result)


def _train_from_rows(rows, log_fn=None, sample_weights=None):
    """
    Like train_from_csv but accepts a list of dicts directly (no file I/O).
    Internal — used by run() after mixing backtest + app trades.
    """
    def log(msg):
        if log_fn: log_fn(msg)

    # Parse target
    y = []
    clean = []
    for r in rows:
        from market_context_quality import feature_row_ready
        if str(r.get('index') or r.get('index_key') or '').upper() == 'BNF' and not feature_row_ready(r):
            continue
        label = _row_label_value(r)
        if label is None:
            continue
        y.append(label)
        clean.append(r)

    n = len(clean)
    if n == 0:
        raise ValueError('No valid rows with won=True/False')

    # TR4: Fix Validation Leak. Split into train (85%) and val (15%)
    val_n  = max(8, min(int(n * 0.15), n // 4))
    tr_n   = n - val_n
    
    train_rows = clean[:tr_n]
    train_y    = y[:tr_n]
    train_weights = sample_weights[:tr_n] if sample_weights else None
    
    val_rows   = clean[tr_n:]
    val_y      = y[tr_n:]

    log(f"ml_train: Split {n} rows into {len(train_rows)} training / {len(val_rows)} validation")

    engine = _ml.MLEngine()
    _ml.record_training_context(engine, train_rows)
    engine.n_train       = n
    engine.base_win_rate = sum(train_y) / len(train_y)

    # Fit feature engine on training data only
    engine.feature_engine.fit(train_rows)
    X_train = [engine.feature_engine.extract(r) for r in train_rows]
    X_val   = [engine.feature_engine.extract(r) for r in val_rows]

    # Fit GBT/NN on training data
    engine.regime.fit(train_rows, log_fn=log_fn)
    engine.gbt.fit(X_train, train_y, log_fn=log, sample_weights=train_weights)
    engine.nn.fit(X_train, train_y, log_fn=log)

    # Calibrate Meta-Calibrator and find Thresholds on VALIDATION data (No Leak)
    gbt_v_preds = [engine.gbt.predict_proba(X_val[i]) for i in range(len(X_val))]
    nn_v_preds  = [engine.nn.predict_proba(X_val[i]) if engine.nn.trained else 0.5 for i in range(len(X_val))]
    v_regimes   = [engine.regime.predict(val_rows[i])[0] for i in range(len(val_rows))]
    
    engine.meta.calibrate(gbt_v_preds, nn_v_preds, v_regimes, val_y)

    # Evaluate best thresholds on validation outputs
    val_results = []
    for i in range(len(X_val)):
        pm = engine.meta.predict(gbt_v_preds[i], nn_v_preds[i], v_regimes[i])
        val_results.append((pm, val_y[i]))

    best_thr = 0.65
    for thr_step in range(70, 42, -2):
        thr  = thr_step / 100.0
        take = [(p, yi) for p, yi in val_results if p >= thr]
        if len(take) < 10: continue 
        prec = sum(yi for _, yi in take) / len(take)
        if prec >= 0.96:
            best_thr = thr
            break

    engine.thr_take  = best_thr
    engine.thr_watch = max(0.46, best_thr - 0.12)
    engine.trained   = True
    
    # Store validation accuracy for reporting
    engine.gbt.val_acc = sum(1 for i, p in enumerate(gbt_v_preds) if (p >= 0.5) == val_y[i]) / len(val_y)
    
    return engine


# ─────────────────────────────────────────────────────────────────────────────
# ONLINE LEARNING — gradient update after a single closed trade
# ─────────────────────────────────────────────────────────────────────────────

def online_update(model_path, trade_dict, log_fn=None):
    """
    Lightweight gradient update after a trade closes.
    Updates only the NN (GBT can't be updated online — trees are immutable).
    Fast: <1 sec on S23 Ultra.

    trade_dict: app trade dict with 'won' key set.
    Returns JSON: {success, p_before, p_after, direction_correct}
    """
    def log(msg):
        if log_fn:
            try: log_fn(msg)
            except: pass

    result = {'success': False, 'p_before': 0.0, 'p_after': 0.0,
               'direction_correct': False}
    try:
        result['reason'] = 'online_update_disabled_pending_label_unification'
        log("online_update: skipped (pending canonical won-label unification)")
        return json.dumps(result)

        engine = _ml.load_model(model_path)
        row    = _app_trade_to_row(trade_dict)
        if row is None:
            result['reason'] = 'Could not convert trade'
            return json.dumps(result)

        won = _resolve_training_won(trade_dict, row.get('net_pnl'))
        if won is None:
            result['reason'] = 'Could not resolve canonical won label'
            return json.dumps(result)
        feat = engine.feature_engine.extract(row)

        # Score before update
        p_before, _, _ = engine.predict(row)
        result['p_before'] = round(p_before, 4)

        # Single-sample gradient step on the NN only (3 micro-steps, lr=0.005)
        engine.nn.online_step(feat, 1 if won else 0, lr=0.005, n_steps=3)

        # Score after update
        p_after, _, _ = engine.predict(row)
        result['p_after']            = round(p_after, 4)
        result['direction_correct']  = (p_after > p_before) == won
        result['success']            = True

        # Save updated model
        _ml.save_model(engine, model_path)
        log(f"online_update: p {p_before:.3f} → {p_after:.3f}  won={won}")

    except Exception as ex:
        result['reason'] = str(ex)
        log(f"online_update: ERROR {ex}")

    return json.dumps(result)


# ─────────────────────────────────────────────────────────────────────────────
# QUICK VALIDATION — called by Kotlin after loading to confirm model is usable
# ─────────────────────────────────────────────────────────────────────────────

def validate_model(model_path):
    """
    Confirm model loads and predicts without error.
    Returns JSON: {ok, version, n_train, thr_take, thr_watch, base_wr}
    """
    try:
        engine = _ml.load_model(model_path)
        # Smoke test: one prediction
        sample = {
            'strategy': 'BEAR_CALL', 'mode': 'intraday', 'vix': 18.0,
            'sigma_away': 0.65, 'gap_sigma': 0.0, 'dte': 3,
            'entry_credit': 60, 'width': 200, 'move_sigma': -0.1,
            'day_range_sigma': 0.8, 'consec_days': 2,
            'max_profit': 3900, 'max_loss': 9100, 'legs': 2,
            'is_credit': True, 'vix_regime': 'NORMAL (15-20)',
            'day_group': 'Mon-Wed', 'day_direction': 'DOWN',
            'day_range': 'NORMAL', 'day_vix': 'NORMAL', 'weekday': 1,
        }
        p, reg, _ = engine.predict(sample)
        assert 0 < p < 1, f'Bad prediction: {p}'
        return json.dumps({
            'ok': True,
            'version':   engine.ml_version,
            'n_train':   engine.n_train,
            'thr_take':  engine.thr_take,
            'thr_watch': engine.thr_watch,
            'base_wr':   round(engine.base_win_rate, 3),
            'sample_p':  round(p, 3),
            'regime':    reg,
        })
    except Exception as ex:
        return json.dumps({'ok': False, 'error': str(ex)})


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    import sys

    if len(sys.argv) >= 2 and sys.argv[1] == 'validate':
        model_path = sys.argv[2] if len(sys.argv) > 2 else 'model.json'
        print(validate_model(model_path))
        sys.exit(0)

    if len(sys.argv) >= 2 and sys.argv[1] == 'online':
        # ml_train.py online model.json '{"strategy":"BEAR_CALL","won":"True",...}'
        model_path  = sys.argv[2] if len(sys.argv) > 2 else 'model.json'
        trade_json  = sys.argv[3] if len(sys.argv) > 3 else '{}'
        trade_dict  = json.loads(trade_json)
        print(online_update(model_path, trade_dict, log_fn=print))
        sys.exit(0)

    # Default: full training
    bt_path    = sys.argv[1] if len(sys.argv) > 1 else 'backtest_trades.csv'
    app_path      = sys.argv[2] if len(sys.argv) > 2 else 'paper_trades.json'
    model_path    = sys.argv[3] if len(sys.argv) > 3 else 'model.json'
    outcomes_path = sys.argv[4] if len(sys.argv) > 4 else None
    snapshots_path = sys.argv[5] if len(sys.argv) > 5 else None

    result = run(bt_path, app_path, model_path, log_fn=print, outcomes_path=outcomes_path, snapshots_path=snapshots_path)
    print('\nResult:', result)
