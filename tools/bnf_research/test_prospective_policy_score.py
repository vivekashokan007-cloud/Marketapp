import copy
import unittest
from datetime import datetime
from pathlib import Path
import sys

# Tests run with app/src/main/python on PYTHONPATH.
import bnf_market_state_v1 as market
from ev_v12_calendar import DEFAULT_CALENDAR
from monitor_comparison import missing_monitor_intervals, POLICIES
from prospective_policy_score import score,score_registered_december,DEC_REGISTRY_SHA256


def ms(iso):
    return market.ist_to_ms(datetime.fromisoformat(iso + '+05:30'))


T = ms('2026-12-16T09:20:00')


def record(t=T, offset=0, expiry='2026-12-29'):
    outcomes = [dict(policy=p, status='CLOSED', close=dict(closed_ms=t+60_000, net_rupees=100+i*10+offset),
                     observations=[dict(at=t+60_000, net=100+i*10+offset)], missing_ms=[], missing_intervals=[])
                for i,p in enumerate(POLICIES)]
    report = dict(cutoff_ms=t, entries=[
        dict(arm='control', priority=priority, choice=dict(horizon='60m'), status='ENTRY_REPLAY',
             decision_hash='test', expiry=expiry, admission_ms=t, monitor_cadence_ms=300_000) for priority in ('single_leg_first','all_structures')],
        monitors={'test': outcomes})
    return dict(registered_ms=t-1000, cutoff_ms=t, report=report)


class ProspectiveTests(unittest.TestCase):
    def test_matched_paired_difference_and_equal_session_weight(self):
        records = [record(), record(T+300_000, 100), record(ms('2026-12-17T15:35:00'), -100)]
        r = score(dict(as_of_ms=ms('2026-12-17T15:40:00'), opportunities=records))['fixed_entry_monitors']
        self.assertEqual(r['matched'], 3)
        self.assertEqual(r['matched_sessions'], 2)
        self.assertEqual(r['arms']['installed']['mean_day_opportunity_rupees'], 75)
        self.assertEqual(r['arms']['strict']['mean_paired_delta_vs_control'], 10)
        self.assertEqual(r['arms']['WAIT']['mean_day_opportunity_rupees'], 0)
        self.assertEqual(r['windows'], {'OPENING':2,'LATE':1})
        self.assertFalse(r['review_threshold_reached'])

    def test_unobserved_monitor_interval_or_unmatured_outcome_is_not_zero(self):
        a = record()
        a['report']['monitors']['test'][1]['missing_intervals'] = [{'session':'2026-12-16'}]
        b = record(T+300_000)
        r = score(dict(as_of_ms=T+300_001, opportunities=[a,b]))['fixed_entry_monitors']
        self.assertEqual(r['matched'],0)
        self.assertEqual(r['exclusions'], {'strict:INCOMPLETE_MONITOR_COVERAGE':1, 'installed:UNMATURED_OR_INVALID_CLOSE':1})
        self.assertIsNone(r['arms']['installed']['mean_day_opportunity_rupees'])

    def test_missing_registry_and_development_never_become_wait_profit(self):
        a = record(ms('2026-12-15T09:20:00'))
        b = record()
        b['registered_ms'] = T+1
        c = record(T+300_000)
        c['report'] = None
        r = score(dict(as_of_ms=T+600_000, opportunities=[a,b,c]))['fixed_entry_monitors']
        self.assertEqual(r['matched'],0)
        self.assertEqual(r['registered'],3)
        self.assertEqual(sum(r['exclusions'].values()),3)

    def test_duplicates_refused(self):
        with self.assertRaisesRegex(ValueError,'Duplicate'):
            score(dict(as_of_ms=T+100_000, opportunities=[record(),record()]))

    def test_nonfinite_or_non_numeric_monitor_mark_never_counts_as_complete(self):
        for mark in (float('nan'), float('inf'), float('-inf'), True, '100'):
            with self.subTest(mark=mark):
                rec=record()
                rec['report']['monitors']['test'][0]['observations'][0]['net']=mark
                result=score(dict(as_of_ms=T+100_000,opportunities=[rec]))
                self.assertEqual(0,result['fixed_entry_monitors']['matched'])
                self.assertEqual({'installed:MISSING_MARK':1},result['fixed_entry_monitors']['exclusions'])
                self.assertEqual(0,result['entry_priority']['matched'])

    def test_malformed_trace_is_an_exclusion_and_does_not_abort_other_opportunities(self):
        bad=record()
        bad['report']['monitors']['test'][0]['observations']=[None]
        good=record(T+300_000)
        result=score(dict(as_of_ms=T+400_000,opportunities=[bad,good]))['fixed_entry_monitors']
        self.assertEqual(1,result['matched'])
        self.assertEqual({'installed:INVALID_MONITOR_TRACE':1},result['exclusions'])

    def test_scorer_recomputes_gap_and_exact_close_mark(self):
        a = record()
        a['report']['monitors']['test'][0]['close']['net_rupees'] += 1
        r = score(dict(as_of_ms=T+600_000, opportunities=[a]))['fixed_entry_monitors']
        self.assertEqual(r['exclusions'], {'installed:CLOSE_MARK_MISMATCH':1})
        b = record()
        row = b['report']['monitors']['test'][0]
        row['close']['closed_ms'] = T+600_000
        row['observations'][0]['at'] = T+600_000
        r = score(dict(as_of_ms=T+600_000, opportunities=[b]))['fixed_entry_monitors']
        self.assertEqual(r['exclusions'], {'installed:INCOMPLETE_MONITOR_COVERAGE':1})

    def test_cadence_must_match_recorded_frozen_contract(self):
        for cadence in (None,True,60_000,'300000'):
            a=record()
            for e in a['report']['entries']:
                e['monitor_cadence_ms']=cadence
            r=score(dict(as_of_ms=T+100_000, opportunities=[a]))['fixed_entry_monitors']
            self.assertEqual({'FROZEN_MONITOR_CADENCE_UNVERIFIED':1},r['exclusions'])

    def test_registered_manifest_preserves_all_missing_opportunities(self):
        doc=dict(as_of_ms=T+600_000, publication_receipt=dict(registered_ms=T-86400_000,
                 manifest_sha256=DEC_REGISTRY_SHA256,source_ref='SYNTHETIC_TEST_ONLY'),reports=[])
        result=score_registered_december(doc)
        self.assertEqual(result['direction_challengers']['registered'],88)
        self.assertEqual(result['direction_challengers']['matched'],0)
        self.assertEqual(result['direction_challengers']['exclusions'], {
            'DIRECTION_REPORT_MISSING_OR_MISMATCHED':1,'OPPORTUNITY_NOT_YET_MATURE':87})
        doc['reports']=[dict(cutoff_ms=T+1)]
        with self.assertRaisesRegex(ValueError,'UNREGISTERED_OR_DUPLICATE'):
            score_registered_december(doc)
        doc['reports']=[record()]
        with self.assertRaisesRegex(ValueError,'REGISTERED_CLOCK_MISMATCH'):
            score_registered_december(doc)

    def test_opening_and_late_gaps_and_overnight_are_distinct(self):
        gap = lambda a,b: missing_monitor_intervals(ms(a), ms(b), '2026-12-29', 300_000, DEFAULT_CALENDAR)
        self.assertEqual(len(gap('2026-12-16T09:20:00','2026-12-16T09:40:00')),1)
        self.assertEqual(len(gap('2026-12-16T15:31:00','2026-12-16T15:43:00')),1)
        self.assertEqual(gap('2026-12-16T15:42:00','2026-12-17T09:17:00'),[])
        self.assertEqual(len(gap('2026-12-16T15:43:00','2026-12-17T09:30:00')),1)


if __name__ == '__main__':
    unittest.main()
