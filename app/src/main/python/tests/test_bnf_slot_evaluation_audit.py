import json, hashlib
from pathlib import Path
import sys, unittest
from test_bnf_raw_training_panel_v1 import row,body,decoded,OWNER,OTHER
sys.path.insert(0,str(Path(__file__).resolve().parents[5]/'tools'))
import bnf_slot_evaluation_audit as audit
import ev_v12_calendar as cal

DAY='2026-12-18'
CUTOFF='2026-12-21T12:00:00Z'
def fixture(i=1,prev=None,digest='1',day=DAY,observed_day='2026-12-21'):
    start=audit.ms(cal.ist_dt(cal._d(day),9,15))
    observed=audit.ms(cal.ist_dt(cal._d(observed_day),16,0))
    slots=[dict(ordinal=j,forecast_status='NO_FORECAST_RECEIPT') for j in range(1,80)]
    def generated(j,n,status,reason=None):
        a=start+(j-1)*300000
        b=a+300001 if status=='GENERATED_LATE' else a+1000
        s=dict(status=status,origin_ms=a,completed_ms=b,projected=n,attempt_slot=f'{day}|{j}',by_expiry_horizon={'2026-12-29':{'60m':n}} if n else {},reason=reason)
        slots[j-1].update(forecast_status=status,forecast=s,decision={'state':'WAIT'})
    generated(1,10,'GENERATED')
    generated(2,6,'GENERATED_LATE')
    generated(76,0,'FINAL_MODEL_REFUSAL','ENTRY_AFTER_CASH_CLOSE_VARIANCE_CLOCK_UNSUPPORTED')
    generated(79,0,'CLOSE_SNAPSHOT','ENTRY_AFTER_DERIVATIVES_CLOSE')
    doc=dict(schema=audit.SCHEMA,event='session_final_report',session_date=day,observed_ms=observed,expected_slots=79,due_slots=79,ledger_sha256=digest*64,supersedes_ledger_sha256=prev,rows=slots,calendar_status='VERIFIED_SESSION',coverage_eligible=True,evidence_degraded=False)
    r=row(i,day=observed_day,start='16:00:00',receive='16:00:00',seen='16:00:20')
    return body(dict(r,session_date=day,source='market_radar',endpoint='/slot-ledger',first_seen_authority='SERVER_CLOCK_V1'),doc)
class SlotAudit(unittest.TestCase):
    def run_audit(self,*rows,cutoff=CUTOFF):
        return audit.audit(rows,owner=OWNER,cutoff=cutoff)
    def test_counts_no_wait_conflation(self):
        r=self.run_audit(fixture())['sessions'][DAY]
        self.assertEqual(r['status'],'VERIFIED_REPORT')
        self.assertEqual(r['forecast_counts'],{'GENERATED':1,'GENERATED_LATE':1,'NO_FORECAST_RECEIPT':75,'FINAL_MODEL_REFUSAL':1,'CLOSE_SNAPSHOT':1})
        self.assertEqual(r['decision_counts']['WAIT'],4)
        self.assertEqual(r['repricing_counts'][0]['count'],16)
    def test_revision_requires_entire_chain(self):
        a=fixture(); b=fixture(2,prev='1'*64,digest='2')
        self.assertEqual(self.run_audit(b)['sessions'][DAY]['status'],'REPORT_LINEAGE_UNRESOLVED')
        r=decoded(b);r['observed_ms']+=1000
        b=body(dict(b,request_started_at='2026-12-21T16:00:01+05:30',response_received_at='2026-12-21T16:00:01+05:30'),r)
        self.assertEqual(self.run_audit(b,a)['sessions'][DAY]['digest'],'2'*64)
        self.assertEqual(self.run_audit(a,a|{'capture_id':b['capture_id']},b|{'capture_id':fixture(3)['capture_id']})['sessions'][DAY]['revisions'],2)
    def test_owner_hash_timing_and_degraded(self):
        a=fixture(); self.assertFalse(self.run_audit(dict(a,first_seen_authority=None))['sessions'])
        self.assertFalse(self.run_audit(dict(a,original_sha256='0'*64))['sessions'])
        with self.assertRaisesRegex(audit.raw.Refused,'OWNER_MISMATCH'): self.run_audit(dict(a,owner_id=OTHER))
        d=decoded(a);d['rows'][0]['forecast']['projected']=3
        self.assertFalse(self.run_audit(body(a,d))['sessions'])
        corrupt_later=dict(body(fixture(2),d))
        self.assertEqual(self.run_audit(a,corrupt_later)['sessions'][DAY]['status'],'REPORT_LINEAGE_UNRESOLVED')
        d=decoded(a);d['evidence_degraded']=True
        self.assertEqual(self.run_audit(body(a,d))['sessions'][DAY]['status'],'COVERAGE_UNVERIFIED')

    def test_explicit_session_denominator_includes_missing_and_refused(self):
        r=audit.audit([fixture()],owner=OWNER,cutoff=CUTOFF,
                      expected_sessions=['2026-12-17',DAY,'2026-12-19','2027-01-04'])
        self.assertEqual(r['expected_sessions']['2026-12-17']['status'],'REPORT_MISSING')
        self.assertEqual(r['expected_sessions']['2026-12-19']['status'],'NOT_A_TRADING_SESSION')
        self.assertEqual(r['expected_sessions']['2027-01-04']['status'],'CALENDAR_UNVERIFIED')
        self.assertEqual(r['coverage_denominator'],dict(expected_slots=158,forecast_capable_slots=156,
                         verified_generated_slots=2,verified_report_slots=79,independently_verified_numeric_forecast_slots=0,generated_slots_with_original_observation=0))
        r=audit.audit([dict(fixture(),first_seen_authority=None)],owner=OWNER,cutoff=CUTOFF,expected_sessions=[DAY])
        self.assertEqual(r['expected_sessions'][DAY]['status'],'REPORT_REJECTED')
        self.assertEqual(r['coverage_denominator']['verified_generated_slots'],0)
        self.assertEqual(r['coverage_denominator']['expected_slots'],79)

    def test_original_stage_observation_crosscheck(self):
        report=fixture()
        f=decoded(report)["rows"][0]["forecast"]
        observed=f["completed_ms"]
        original=body(dict(row(8,start="09:15:01",receive="09:15:01",seen="09:15:03"),
                     source="market_radar",endpoint="/slot-ledger",first_seen_authority="SERVER_CLOCK_V1"),
                     dict(schema=audit.OBSERVATION,session_date=DAY,observed_ms=observed,event="forecast",
                          row=dict(ordinal=1,forecast=f)))
        out=self.run_audit(report,original)
        r=out["sessions"][DAY]
        self.assertEqual(r["status"],"VERIFIED_REPORT")
        self.assertEqual(r["generated_slots_with_original_observation"],1)
        self.assertFalse(r["numeric_projection_independently_verified"])
        self.assertTrue(r["slots"][0]["original_observation_match"])
        self.assertFalse(r["slots"][1]["original_observation_match"])
        d=decoded(original);d["row"]["forecast"]["projected"]=11
        r=self.run_audit(report,body(original,d))["sessions"][DAY]
        self.assertEqual(r["generated_slots_with_original_observation"],0)
        legacy=self.run_audit(report,dict(original,first_seen_authority=None))
        self.assertEqual(legacy["sessions"][DAY]["status"],"VERIFIED_REPORT")
        self.assertEqual(legacy["observation_rejected"],{"SERVER_CLOCK_UNVERIFIED":1})

    def test_recovery_exact_text_identity_recomputes_and_rejects_mutations(self):
        a=fixture()
        d=decoded(a)
        final_fields={'schema','event','observed_ms','ledger_sha256','ledger_hash_scheme','supersedes_ledger_sha256'}
        info=dict(admission_hold_until_reconciled=True,status='RESERVATION_RECOVERED_DEGRADED')
        payload={k:v for k,v in d.items() if k not in final_fields}
        payload.update(evidence_degraded=True,reservation_recovery='RESERVATION_RECOVERED_DEGRADED',
                       reservation_recovery_record=info)
        text=json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False)
        journal=json.dumps({'_recovery':info},sort_keys=True,separators=(',',':'))
        h=lambda t:hashlib.sha256(t.encode()).hexdigest()
        d.update(payload,ledger_hash_scheme='RECOVERY_EXACT_TEXT_V2',
                 recovery_report_text=text,recovery_journal_text=journal,
                 ledger_sha256=h(h(text)+':'+h(journal)))
        self.assertEqual('COVERAGE_UNVERIFIED',self.run_audit(body(a,d))['sessions'][DAY]['status'])
        altered=dict(d,expected_slots=78)
        self.assertFalse(self.run_audit(body(a,altered))['sessions'])
        altered=dict(d,recovery_journal_text=journal+' ')
        self.assertFalse(self.run_audit(body(a,altered))['sessions'])
        altered=dict(d,ledger_hash_scheme='RECOVERY_REPORT_AND_JOURNAL_V1')
        self.assertFalse(self.run_audit(body(a,altered))['sessions'])

    def test_claude_kotlin_recovery_fixture_exact_bytes_and_tamper(self):
        # Synthetic report generated by the independent Kotlin recovery probe.
        # The envelope here is a test fixture, NOT historical server provenance.
        from datetime import datetime, timedelta, timezone
        original=(Path(__file__).parent/'fixtures'/'bnf_kotlin_recovery_final.json').read_bytes()
        doc=json.loads(original)
        received=datetime.fromtimestamp(doc['observed_ms']/1000,timezone.utc)
        r=fixture()
        r.update(request_started_at=received.isoformat(),response_received_at=received.isoformat(),
                 first_seen_at=(received+timedelta(seconds=1)).isoformat())
        exact=body(r,doc,raw=original)
        verified=self.run_audit(exact)['sessions'][DAY]
        self.assertEqual('COVERAGE_UNVERIFIED',verified['status'])
        self.assertEqual(doc['ledger_sha256'],verified['digest'])
        self.assertFalse(verified['numeric_projection_independently_verified'])
        changed=json.loads(original)
        changed['rows'][0]['capture']['ratio']=0.2
        self.assertFalse(self.run_audit(body(r,changed))['sessions'])
        changed=json.loads(original)
        changed['recovery_report_text']+=' '
        self.assertFalse(self.run_audit(body(r,changed))['sessions'])
        self.assertFalse(self.run_audit(dict(exact,first_seen_authority=None))['sessions'])

    def test_expected_duplicate_and_not_mature(self):
        with self.assertRaisesRegex(audit.raw.Refused,'EXPECTED_SESSION_DUPLICATE'):
            audit.audit([],owner=OWNER,cutoff=CUTOFF,expected_sessions=[DAY,DAY])
        r=audit.audit([],owner=OWNER,cutoff='2026-12-18T06:00:00Z',expected_sessions=[DAY])
        self.assertEqual(r['expected_sessions'][DAY]['status'],'SESSION_NOT_MATURE')
        self.assertEqual(r['coverage_denominator']['expected_slots'],0)

    def test_late_research_receipt_never_inflates_active_forecasts(self):
        a=fixture();d=decoded(a);f=d['rows'][75]['forecast']
        f['late_research']=dict(schema='mr.bnf.late_slot_research.v1',authority='RESEARCH_ONLY_NOT_ADMISSION',
            model='UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL',fit_status='UNQUALIFIED',origin_ms=f['origin_ms'],
            completed_ms=f['completed_ms'],research_sha256='a'*64,projected=62,status='BASELINE_GENERATED',
            by_expiry_horizon={'2026-12-29':{'sessions_1':62}})
        f['late_research_status']='RECORDED_BASELINE_ONLY';f['evidence_status']='RECORDED';f['late_research_completed_late']=False
        r=self.run_audit(body(a,d))['sessions'][DAY]
        self.assertEqual(r['recorded_late_research_slots'],1)
        self.assertEqual(r['recorded_late_research_marks'],62)
        self.assertEqual(r['forecast_counts']['GENERATED'],1)
        f['late_research']['projected']=63
        self.assertFalse(self.run_audit(body(a,d))['sessions'])
