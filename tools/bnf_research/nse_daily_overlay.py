"""Inspect authorized local NSE daily reports against explicit EOD cells.

No website client, database access, updates to historical quotes or order path.
Produces a review plan, never an approved source or a replacement for V3.
"""
import argparse
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import re
import time
from zipfile import ZipFile, is_zipfile

from continuous_context import clock
from ev_v12_calendar import DEFAULT_CALENDAR

MAX_BYTES = 32 * 1024 * 1024
INDEX = 'NSE_INDEX_DAILY'
FO = 'NSE_FO_UDIFF_FINAL'
NAMES = {'NIFTY BANK': 'BANKNIFTY', 'INDIA VIX': 'INDIA_VIX'}
HEADERS = {
    INDEX: {'Index Name', 'Index Date', 'Closing Index Value'},
    FO: {'TradDt', 'BizDt', 'Sgmt', 'Src', 'FinInstrmTp', 'FinInstrmId', 'TckrSymb',
         'XpryDt', 'FininstrmActlXpryDt', 'StrkPric', 'OptnTp', 'ClsPric', 'OpnIntrst'}
}


def numeric(x, *, count=False):
    try:
        if not re.fullmatch(r'[0-9]{1,18}(?:\.[0-9]{1,10})?', str(x)):
            raise ValueError('unrecognised number')
        n = Decimal(str(x))
    except InvalidOperation as exc:
        raise ValueError('invalid decimal') from exc
    if (count and n != int(n)) or (not count and n <= 0):
        raise ValueError('invalid price or open interest')
    return n


def csv_rows(blob, kind):
    if is_zipfile(BytesIO(blob)):
        with ZipFile(BytesIO(blob)) as z:
            members = z.infolist()
            if (len(members) != 1 or not members[0].filename.lower().endswith('.csv')
                    or members[0].file_size > MAX_BYTES or members[0].flag_bits & 1):
                raise ValueError('expected a single bounded CSV')
            with z.open(members[0]) as f:
                blob = f.read(MAX_BYTES+1)
    if len(blob) > MAX_BYTES or b'\0' in blob:
        raise ValueError('invalid report size or encoding')
    reader = csv.reader(StringIO(blob.decode('utf-8-sig'), newline=''), strict=True)
    header = [k.strip() for k in next(reader, [])]
    if (not HEADERS[kind] <= set(header) or len(header) != len(set(header)) or '' in header):
        raise ValueError('missing or duplicate report column')
    for row in reader:
        if len(row) != len(header):
            raise ValueError('column count mismatch')
        yield reader.line_num, dict(zip(header, (v.strip() for v in row)))


def observation(kind, day, row):
    if kind == INDEX:
        name = NAMES.get(row['Index Name'].upper())
        if not name:
            return None
        if datetime.strptime(row['Index Date'], '%d-%m-%Y').date() != day:
            raise ValueError('wrong index date')
        return name, {'close': row['Closing Index Value']}
    if row['TckrSymb'] != 'BANKNIFTY':
        return None
    if (row['TradDt'] != day.isoformat() or row['BizDt'] != day.isoformat()
            or row['Src'] != 'NSE' or row['Sgmt'] != 'FO'):
        raise ValueError('wrong trading date, business date or venue')
    expiry = row['FininstrmActlXpryDt'] or row['XpryDt']
    if (expiry != row['XpryDt'] or date.fromisoformat(expiry) < day
            or not re.fullmatch('[1-9][0-9]*', row['FinInstrmId'])):
        raise ValueError('expiry discrepancy or invalid instrument')
    # File identity includes the NSE instrument number. Never assume that
    # number alone is interchangeable with a historical broker token.
    base = 'BANKNIFTY/' + expiry + '/' + row['FinInstrmId'] + '/'
    if row['FinInstrmTp'] == 'IDO' and row['OptnTp'] in ('CE', 'PE'):
        key = base + row['OptnTp'] + '/' + format(numeric(row['StrkPric']).normalize(), 'f')
    elif row['FinInstrmTp'] == 'IDF' and not row['OptnTp'] and row['StrkPric'] in ('', '0', '0.00'):
        key = base + 'FUT'
    else:
        raise ValueError('unrecognised BANKNIFTY contract format')
    return key, {'close': row['ClsPric'], 'open_interest_raw': row['OpnIntrst']}


def plan(blob, manifest, cells, *, ingested_ms=None, calendar=DEFAULT_CALENDAR):
    """Each target is an explicit daily cell, with its existing value or null.

    ingested_ms is the local intake clock (injectable for deterministic tests).
    Receipt metadata is a declaration, not independent proof of acquisition.
    """
    if ingested_ms is None:
        ingested_ms = time.time_ns()//1_000_000
    kind, session, received = (manifest[k] for k in ('kind', 'session', 'received_ms'))
    day = date.fromisoformat(session)
    if (kind not in HEADERS or session != day.isoformat() or not calendar.is_session(day)
            or type(received) is not int or type(ingested_ms) is not int
            or not clock(day, 15, 30) <= received <= ingested_ms
            or not isinstance(manifest.get('source_ref'), str) or not manifest['source_ref'].strip()):
        raise ValueError('invalid source, session or intake time')
    if len(blob) > MAX_BYTES or hashlib.sha256(blob).hexdigest() != manifest['sha256']:
        raise ValueError('oversize file or report checksum mismatch')
    observations = {}
    ids = set()
    for line, row in csv_rows(blob, kind):
        obs = observation(kind, day, row)
        if obs is None:
            continue
        key, fields = obs
        identity = key.split('/')[2] if kind == FO else key
        if key in observations or identity in ids:
            raise ValueError('duplicate instrument')
        ids.add(identity)
        observations[key] = (line, fields)
    if not observations:
        raise ValueError('no supported instruments')
    decisions, seen = [], set()
    for cell in cells:
        if set(cell) != {'session', 'instrument', 'field', 'value'} or cell['session'] != session:
            raise ValueError('expected an explicit dated daily cell')
        key, field = cell['instrument'], cell['field']
        count = field == 'open_interest_raw'
        if ((key, field) in seen or (field != 'close' and not (kind == FO and count))
                or not isinstance(key, str) or not key.strip()):
            raise ValueError('duplicate or unsupported daily target')
        seen.add((key, field))
        current = cell['value']
        if current is not None:
            current = numeric(current, count=count)
        line, row = observations.get(key, (None, {}))
        raw = row.get(field)
        value = None
        if raw in (None, '', '-'):
            status = 'UNAVAILABLE'
        else:
            try:
                value = numeric(raw, count=count)
            except ValueError:
                status = 'INVALID_SOURCE'
            else:
                if current is None:
                    status = 'REVIEW_MISSING'
                else:
                    status = 'AGREE' if current == value else 'CONFLICT'
        decisions.append(dict(cell, line=line, source_value=str(value) if value is not None else None,
                              status=status))
    return dict(scope='REVIEW_ONLY_NSE_DAILY_V1', can_write=False, execution_evidence=False,
                source={k: manifest[k] for k in ('kind', 'session', 'sha256', 'received_ms', 'source_ref')},
                ingested_ms=ingested_ms, earliest_use_ms=max(received, ingested_ms),
                matched_report_instruments=len(observations), cells=decisions)


def compare_previous_close(report, *, session, cutoff_ms, broker_reference, opening,
                           calendar=DEFAULT_CALENDAR):
    """Cross-check a known broker reference without changing a gap or any input."""
    day = date.fromisoformat(session)
    source = report['source']
    if (report['scope'] != 'REVIEW_ONLY_NSE_DAILY_V1' or source['kind'] != INDEX
            or not calendar.is_session(day) or type(cutoff_ms) is not int
            or not clock(day, 9, 15) <= cutoff_ms < clock(day, 23, 59)+60_000
            or source['session'] != calendar.prev_session(day).isoformat()):
        raise ValueError('wrong prior session or report')
    hits = [c for c in report['cells'] if c['instrument'] == 'BANKNIFTY' and c['field'] == 'close']
    if len(hits) != 1 or hits[0]['status'] in ('UNAVAILABLE', 'INVALID_SOURCE'):
        return dict(status='NO_REFERENCE')
    close, ref, op = map(numeric, (hits[0]['source_value'], broker_reference, opening))
    return dict(status='AGREE' if close == ref else 'CONFLICT',
                available_at_cutoff=report['earliest_use_ms'] <= cutoff_ms,
                nse_minus_broker=str(close-ref), nse_gap_points=str(op-close),
                broker_gap_points=str(op-ref), live_authority=False)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ('report', 'manifest', 'cells'):
        p.add_argument(arg, type=Path)
    args = p.parse_args()
    with args.report.open('rb') as f:
        result = plan(f.read(MAX_BYTES+1), json.loads(args.manifest.read_text()),
                      json.loads(args.cells.read_text()))
    print(json.dumps(result, allow_nan=False, indent=2))
