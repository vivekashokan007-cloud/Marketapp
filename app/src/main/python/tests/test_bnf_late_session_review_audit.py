"""Offline audit accounting, no market skill claims."""
from datetime import timedelta
from pathlib import Path
import sys, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[5]/'tools'))
import bnf_late_session_review as review
import ev_v12_calendar as cal

def rec(i,day,expiry='2026-12-29',arm='heldout_expiry_dte',partial=False,band=186):
    rows=[dict(strike=k,side=s,abs_error=1.,baseline_abs_error=2.,
               unchanged_mid_abs_error=3.,winkler=4.,covered=True)
          for k in range(2 if partial else 3) for s in ('ce','pe')]
    return dict(arm=arm,origin_sha256=str(i),horizon='remaining_session',
                regime='LATE',band=band,dte_band='16_31',expiry=expiry,
                origin_ms=review.late._ms(cal.ist_dt(cal._d(day),15,30)),
                score=dict(expected_pairs=3,matched_pairs=2 if partial else 3,common_scored_pairs=len(rows)//2,rows=rows))

class LateAudit(unittest.TestCase):
    def test_independent_dates_and_complete_pair_denominator(self):
        group=[rec(i,'2026-12-18') for i in range(80)]
        group+=[rec(100,'2026-12-17',partial=True)]
        row=review.summarize(group)[0]
        self.assertEqual(row['origin_dates'],2)
        self.assertEqual(row['complete_matched_dates'],1)
        self.assertEqual(row['common_scored_pairs'],242)
        self.assertEqual(row['date_balanced_paired_metrics']['baseline_abs_error'],2.)
        self.assertEqual(row['research_denominator_status'],'INSUFFICIENT_OR_CONTROL_ONLY')
        self.assertEqual(row['execution_claim'],'NONE_MARKS_NOT_FILLS')
    def test_separate_cohorts_and_expiry_gate(self):
        d=cal._d('2026-12-18')
        records=[rec(i,(d-timedelta(days=i)).isoformat()) for i in range(40)]
        self.assertEqual(review.summarize(records)[0]['research_denominator_status'],'INSUFFICIENT_OR_CONTROL_ONLY')
        records[-1]['expiry']='2026-11-24'
        self.assertEqual(review.summarize(records)[0]['research_denominator_status'],'MINIMUM_PRESENT_NOT_PROMOTION')
        records[-1]['band']=187
        self.assertEqual(len(review.summarize(records)),2)
        self.assertTrue(all(r['research_denominator_status']=='INSUFFICIENT_OR_CONTROL_ONLY' for r in review.summarize(records)))
    def test_duplicate_and_nonpaired_rows_rejected(self):
        a=rec(1,'2026-12-18')
        with self.assertRaisesRegex(ValueError,'DUPLICATE'): review.summarize([a,a])
        a['score']['rows'][1]['side']='ce'
        with self.assertRaisesRegex(ValueError,'PAIRED_DENOMINATOR'): review.summarize([a])
    def test_empty_export_never_authorizes(self):
        with tempfile.TemporaryDirectory() as d:
            r=review.audit(d,'fixture',0)
        self.assertEqual(r['verified_local_seals'],0)
        self.assertEqual(r['promotion'],'NOT_AUTHORIZED')
        self.assertEqual(r['cohort_summary'],[])
    def test_both_arms_invoked_and_no_same_arm_duplicate_count(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d,'seal.json.gz').touch()
            seal=dict(owner_id='fixture',expiry='2026-12-29',issued_ms=100,seal_sha256='fixture')
            with patch.object(review.labels,'read_seal',return_value=seal), \
                 patch.object(review.late,'_base',return_value=(1,2,{})), \
                 patch.object(review.late,'targets',return_value={'targets':{'h':3}}), \
                 patch.object(review.late,'maturity',return_value={'status':'TARGET_SEAL_MISSING'}), \
                 patch.object(review.late,'fit',return_value={'status':'INSUFFICIENT_PRIOR_DATES'}) as fit:
                r=review.audit(d,'fixture',100)
            self.assertEqual(fit.call_count,2)
            self.assertEqual({x.kwargs['heldout_dte_review'] for x in fit.call_args_list},{False,True})
            self.assertEqual(r['counts']['label_TARGET_SEAL_MISSING'],1)
