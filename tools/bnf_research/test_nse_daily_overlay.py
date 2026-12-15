"""Synthetic dialect fixtures. Real authorized report qualification is separate."""
import hashlib
from io import BytesIO
import unittest
from zipfile import ZipFile

import nse_daily_overlay as nse
from test_continuous_context import ms

DAY = '2026-12-11'
RECEIVED = ms(DAY+'T18:00:00')
CUTOFF = ms('2026-12-14T09:20:00')
IDX = (b'Index Name,Index Date,Closing Index Value\nNifty Bank,11-12-2026,64001.50\n'
       b'India VIX,11-12-2026,14.5\nNifty 50,11-12-2026,100\n')
FO = (b'TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,TckrSymb,XpryDt,FininstrmActlXpryDt,'
      b'StrkPric,OptnTp,ClsPric,OpnIntrst,SttlmPric\n'
      b'2026-12-11,2026-12-11,FO,NSE,IDO,123,BANKNIFTY,2026-12-29,2026-12-29,64000.00,PE,80.65,900,91\n'
      b'2026-12-11,2026-12-11,FO,NSE,IDF,456,BANKNIFTY,2026-12-29,2026-12-29,,,65000,600,64001\n')
PE = 'BANKNIFTY/2026-12-29/123/PE/64000'


def cell(key='BANKNIFTY', field='close', value=None):
    return dict(session=DAY, instrument=key, field=field, value=value)


def draft(blob=IDX, kind=nse.INDEX, cells=None, intake=RECEIVED+1, **kwargs):
    meta = dict(kind=kind, session=DAY, received_ms=RECEIVED, source_ref='synthetic fixture',
                sha256=hashlib.sha256(blob).hexdigest())
    return nse.plan(blob, dict(meta, **kwargs), [cell()] if cells is None else cells, ingested_ms=intake)


def zipped(multiple=False):
    raw = BytesIO()
    with ZipFile(raw, 'w') as z:
        z.writestr('fixture.csv', FO)
        if multiple:
            z.writestr('second.csv', FO)
    return raw.getvalue()


def compare(plan, session='2026-12-14'):
    return nse.compare_previous_close(plan, session=session, cutoff_ms=ms(session+'T09:20:00'),
                                      broker_reference=64001, opening=64020)


class OverlayTest(unittest.TestCase):
    def test_compare_only_explicit_targets_and_preserve_inputs(self):
        cells = [cell(), cell('INDIA_VIX', value=14.5), cell('NIFTY50')]
        r = draft(cells=cells)
        self.assertEqual([c['status'] for c in r['cells']], ['REVIEW_MISSING', 'AGREE', 'UNAVAILABLE'])
        self.assertEqual(r['matched_report_instruments'], 2)
        self.assertIsNone(cells[0]['value'])
        self.assertFalse(r['can_write'] or r['execution_evidence'])
        self.assertEqual(draft(cells=[cell(value=64000)])['cells'][0]['status'], 'CONFLICT')
        self.assertEqual(r, draft(cells=cells))

    def test_archive_derivatives_identity_units_and_settlement(self):
        cells = [cell(PE), cell(PE, 'open_interest_raw'), cell(PE.replace('/PE/', '/CE/')),
                 cell(PE.replace('12-29', '12-22')), cell('BANKNIFTY/2026-12-29/456/FUT')]
        r = draft(zipped(), nse.FO, cells)
        self.assertEqual([v['source_value'] for v in r['cells']], ['80.65', '900', None, None, '65000'])
        with self.assertRaises(ValueError):
            draft(zipped(True), nse.FO, cells)

    def test_previous_session_and_late_recovery(self):
        on_time = compare(draft())
        self.assertEqual(on_time['nse_gap_points'], '18.50')
        self.assertEqual(on_time['broker_gap_points'], '19')
        self.assertTrue(on_time['available_at_cutoff'])
        late = compare(draft(intake=CUTOFF+1))
        self.assertFalse(late['available_at_cutoff'] or late['live_authority'])
        with self.assertRaises(ValueError):
            compare(draft(), session='2026-12-15')

    def test_refuse_broken_provenance_and_dates(self):
        for kwargs in [dict(sha256='0'*64), dict(received_ms=RECEIVED+2), dict(source_ref=''),
                       dict(received_ms=ms(DAY+'T15:00:00')), dict(session='2026-12-12')]:
            with self.assertRaises(ValueError):
                draft(**kwargs)
        for blob in [IDX.replace(b'11-12', b'10-12'), IDX + IDX.splitlines(True)[1],
                     IDX.replace(b'Index Name', b'Index Name,Index Name'), IDX+b'bad\n']:
            with self.assertRaises(ValueError):
                draft(blob)

    def test_invalid_number_not_a_fill_and_no_intraday_targets(self):
        for v in [b'NaN', b'Inf', b'-1', b'0', b'1e400']:
            self.assertEqual(draft(IDX.replace(b'64001.50', v))['cells'][0]['status'], 'INVALID_SOURCE')
        for cells in [[cell(field='bid')], [cell(field='delta')], [cell(), cell()],
                      [dict(cell(), session='2026-12-14')], [dict(cell(), poll_ts=CUTOFF)]]:
            with self.assertRaises(ValueError):
                draft(cells=cells)

    def test_refuse_ambiguous_contract_or_wrong_venue(self):
        for blob in [FO.replace(b',NSE,', b',BSE,'), FO.replace(b',IDF,456', b',IDF,123'),
                     FO.replace(b'29,2026-12-29', b'29,2026-12-28'), FO.replace(b',PE,', b',XX,')]:
            with self.assertRaises(ValueError):
                draft(blob, nse.FO, [cell(PE)])
