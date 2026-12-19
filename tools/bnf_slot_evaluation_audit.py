"""Read-only evaluation from owner-authorized slot report originals.
No report = unknown, no numerical receipt = no verified forecast.
A later reconciliation is allowed for reporting only, not historical fitting.
"""
from collections import Counter, defaultdict
from datetime import timedelta
import argparse
import json
import hashlib
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app/src/main/python'))
import bnf_raw_training_panel_v1 as raw
import ev_v12_calendar as cal

ENDPOINT='/slot-ledger'
SCHEMA='mr.bnf.scheduled_slot_final_report.v1'
OBSERVATION='mr.bnf.scheduled_slot_observation.v1'

def forecast_digest(f):
    return hashlib.sha256(json.dumps(f,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
def ms(x):
    return int(x.timestamp()*1000)

def verify_recovery_identity(doc):
    """Exact-text contract: native canonicalization orders keys; consumers hash
    the embedded UTF-8 text and require semantic equality of all payload fields.
    Receipt body/server-clock verification remains an additional requirement.
    """
    require=raw.require
    scheme=doc.get('ledger_hash_scheme')
    if scheme=='RECOVERY_REPORT_AND_JOURNAL_V1':
        require(False,'LEGACY_RECOVERY_HASH_UNVERIFIABLE')
    if scheme!='RECOVERY_EXACT_TEXT_V2':
        return
    report_text,journal_text=doc.get('recovery_report_text'),doc.get('recovery_journal_text')
    require(isinstance(report_text,str) and isinstance(journal_text,str) and
            len(report_text.encode())<=256*1024 and len(journal_text.encode())<=32*1024,
            'RECOVERY_PAYLOAD_BOUNDS')
    report=raw.json_object(report_text.encode())
    journal=raw.json_object(journal_text.encode())
    final_fields={'schema','event','observed_ms','ledger_sha256','ledger_hash_scheme',
                  'supersedes_ledger_sha256','recovery_report_text','recovery_journal_text'}
    require(not final_fields.intersection(report),'RECOVERY_PAYLOAD_FIELDS')
    require(report=={k:v for k,v in doc.items() if k not in final_fields},'RECOVERY_REPORT_MISMATCH')
    info=journal.get('_recovery')
    require(isinstance(info,dict) and info.get('admission_hold_until_reconciled') is True and
            report.get('reservation_recovery_record')==info and report.get('evidence_degraded') is True and
            report.get('reservation_recovery')=='RESERVATION_RECOVERED_DEGRADED',
            'RECOVERY_JOURNAL_MISMATCH')
    sha=lambda t:hashlib.sha256(t.encode('utf-8')).hexdigest()
    require(doc.get('ledger_sha256')==sha(sha(report_text)+':'+sha(journal_text)),
            'RECOVERY_HASH_MISMATCH')

def verified_report(r, owner, cutoff):
    day, start, received, seen, doc=raw.verify_envelope(r,owner,cutoff,final_report=True)
    require=raw.require
    require(r.get('source')=='market_radar' and r.get('endpoint')==ENDPOINT,'REPORT_ENDPOINT')
    require(r.get('first_seen_authority')==raw.SERVER_CLOCK_MARKER,'SERVER_CLOCK_UNVERIFIED')
    require(doc.get('schema')==SCHEMA and doc.get('event')=='session_final_report','REPORT_SCHEMA')
    require(doc.get('session_date')==day.isoformat() and start==received and doc.get('observed_ms')==ms(start),'REPORT_IDENTITY')
    rule=cal.session_rule_for(day)
    close=rule['non_expiring_close_s']
    try:
        known=cal.DEFAULT_CALENDAR.is_session(day) and close is not None
    except cal.CalendarUnavailable:
        known=False
    total=((close or 15*3600+45*60)-cal.SESSION_OPEN_S)//300+1
    origin=ms(cal.ist_dt(day,9,15))
    require(doc.get('expected_slots')==doc.get('due_slots')==total and ms(start)>=origin+(total-1)*300000+60000,'REPORT_GRID')
    digest,previous=doc.get('ledger_sha256'),doc.get('supersedes_ledger_sha256')
    require(isinstance(digest,str) and raw.SHA.fullmatch(digest) and 'supersedes_ledger_sha256' in doc
            and (previous is None or isinstance(previous,str) and raw.SHA.fullmatch(previous)) and digest!=previous,'REPORT_LINEAGE')
    verify_recovery_identity(doc)
    rows=doc.get('rows')
    require(isinstance(rows,list) and len(rows)==total,'REPORT_ROWS')
    # Older pre-audit reports did not have verified calendar/evidence state:
    # do not count those as fully validated, even if they can be inspected.
    eligible=known and doc.get('calendar_status')=='VERIFIED_SESSION' and doc.get('coverage_eligible') is True
    counts=Counter()
    by_expiry=Counter()
    decisions=Counter()
    research_slots=0
    research_marks=0
    research_late_slots=0
    slots=[]
    for i,row in enumerate(rows,1):
        require(isinstance(row,dict) and row.get('ordinal')==i,'REPORT_ORDINAL')
        f=row.get('forecast') or {}
        require(isinstance(f,dict),'FORECAST_SHAPE')
        status=row.get('forecast_status')
        decision=row.get('decision') or {}
        require(isinstance(decision,dict),'DECISION_SHAPE')
        decision_state=decision.get('state','NO_DECISION')
        decisions[str(decision_state)]+=1
        if status in ('GENERATED','GENERATED_LATE','CLOSE_SNAPSHOT','FINAL_MODEL_REFUSAL'):
            require(status==f.get('status') and f.get('attempt_slot')==f'{day}|{i}','FORECAST_SLOT_LINK')
            a,b,n=f.get('origin_ms'),f.get('completed_ms'),f.get('projected')
            slot_start=origin+(i-1)*300000
            slot_end=slot_start+(60000 if i==total else 300000)
            require(type(a) is type(b) is type(n) is int and slot_start<=a<slot_end and a<=b<=ms(start) and n>=0,'FORECAST_TIME')
            cohorts=f.get('by_expiry_horizon')
            require(isinstance(cohorts,dict) and len(cohorts)<=16,'FORECAST_COHORTS')
            bucket_total=0
            for expiry,horizons in cohorts.items():
                require(raw.exact_day(expiry)>=day and isinstance(horizons,dict) and len(horizons)<=366,'FORECAST_COHORTS')
                for h,k in horizons.items():
                    require(isinstance(h,str) and 1<=len(h)<=40 and type(k) is int and k>0,'FORECAST_COHORT_COUNT')
                    bucket_total+=k
                    by_expiry[(expiry,h)]+=k
            require(bucket_total==n,'FORECAST_TOTAL')
            if status.startswith('GENERATED'):
                require(n>0 and (status=='GENERATED_LATE')==(b>=slot_end) and i<total,'FORECAST_STATUS')
            else:
                require(n==0 and (status=='CLOSE_SNAPSHOT')==(i==total),'NONFORECAST_STATUS')
        elif status not in ('NO_FORECAST_RECEIPT','NO_FORECAST_GENERATED','ORIGIN_OUTSIDE_SLOT','SUPERSEDED','EVIDENCE_DEGRADED'):
            raise raw.Refused('FORECAST_STATUS_UNKNOWN')
        research=f.get("late_research")
        if research is not None:
            require(isinstance(research,dict) and research.get("schema")=="mr.bnf.late_slot_research.v1"
                    and research.get("authority")=="RESEARCH_ONLY_NOT_ADMISSION"
                    and research.get("model")=="UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL"
                    and research.get("fit_status")=="UNQUALIFIED"
                    and research.get("origin_ms")==f.get("origin_ms") and research.get("completed_ms")==f.get("completed_ms")
                    and isinstance(research.get("research_sha256"),str) and raw.SHA.fullmatch(research["research_sha256"]),
                    "LATE_RESEARCH_RECEIPT")
            by=research.get("by_expiry_horizon")
            require(isinstance(by,dict) and len(by)<=4,"LATE_RESEARCH_COHORTS")
            n=0
            for expiry,hs in by.items():
                require(raw.exact_day(expiry)>day and isinstance(hs,dict) and 1<=len(hs)<=6,"LATE_RESEARCH_COHORT")
                for h,k in hs.items():
                    require(h in ("remaining_session","next_open_30m","sessions_1","sessions_2","sessions_3","sessions_4")
                            and type(k)is int and 6<=k<=62 and k%2==0,"LATE_RESEARCH_COUNT")
                    n+=k
            require(n==research.get("projected") and 0<=n<=1488 and research.get("status")==(
                "BASELINE_GENERATED" if n else "NO_BASELINE_GENERATED"),"LATE_RESEARCH_TOTAL")
            if f.get("late_research_status")=="RECORDED_BASELINE_ONLY":
                require(n>0 and status=="FINAL_MODEL_REFUSAL" and f.get("evidence_status")=="RECORDED"
                        and 76<=i<total,"LATE_RESEARCH_SLOT_LINK")
                research_slots+=1
                research_marks+=n
                late_completion=f["completed_ms"]>=origin+i*300000
                require(f.get("late_research_completed_late") is late_completion,"LATE_RESEARCH_COMPLETION_CLASS")
                research_late_slots+=int(late_completion)
        counts[status]+=1
        slots.append({'ordinal':i,'forecast_status':status,'decision_state':decision_state,
                      'decision_id':f.get('decision_id'),'decision_hash':f.get('decision_hash'),
                      'forecast_receipt_sha256':forecast_digest(f) if f else None,
                      'decision_link_verified':bool(f.get('decision_id') and f.get('decision_id')==decision.get('decision_id') and
                        isinstance(f.get('decision_hash'),str) and raw.SHA.fullmatch(f['decision_hash']) and f['decision_hash']==decision.get('decision_hash'))})
    return dict(day=day.isoformat(),digest=digest,previous=previous,observed_ms=ms(start),eligible=eligible,
                evidence_degraded=doc.get('evidence_degraded') is not False,expected_slots=total,
                forecast_counts=dict(counts),decision_counts=dict(decisions),recorded_late_research_slots=research_slots,recorded_late_research_completed_late_slots=research_late_slots,recorded_late_research_marks=research_marks,repricing_counts=[dict(expiry=e,horizon=h,count=n) for (e,h),n in sorted(by_expiry.items())],
                slots=slots,original_sha256=r['original_sha256'],
                numeric_projection_independently_verified=False,
                decision_link_authority='SAME_REPORT_ONLY')

def audit(rows, *, owner, cutoff, expected_sessions=None):
    cutoff=raw.timestamp(cutoff)
    accepted=defaultdict(list); refused=Counter(); invalid_days=Counter(); seen=set()
    observations=defaultdict(set); observation_refused=Counter()
    for r in rows:
        raw.require(isinstance(r,dict) and r.get('owner_id')==owner,'OWNER_MISMATCH')
        cid=r.get('capture_id')
        raw.require(isinstance(cid,str) and cid not in seen,'CAPTURE_ID_DUPLICATE')
        seen.add(cid)
        try:
            # The same endpoint contains both final reports and immutable stage
            # observations. Ordinary stage records must not poison final lineage.
            _, start, received, _, doc=raw.verify_envelope(r,owner,cutoff,final_report=True)
            if doc.get('schema')==OBSERVATION:
                try:
                    raw.require(r.get('source')=='market_radar' and r.get('endpoint')==ENDPOINT,
                                'OBSERVATION_ENDPOINT')
                    raw.require(r.get('first_seen_authority')==raw.SERVER_CLOCK_MARKER,
                                'SERVER_CLOCK_UNVERIFIED')
                    day=raw.exact_day(doc.get('session_date')).isoformat()
                    raw.require(day<=r['session_date'] and start==received and
                                doc.get('observed_ms')==ms(start),'OBSERVATION_IDENTITY')
                    if doc.get('event')=='forecast':
                        row=doc.get('row')
                        raw.require(isinstance(row,dict) and type(row.get('ordinal')) is int and
                                    1<=row['ordinal']<=79,'OBSERVATION_SLOT')
                        f=row.get('forecast')
                        raw.require(isinstance(f,dict) and f.get('attempt_slot')==f"{day}|{row['ordinal']}" and
                                    type(f.get('completed_ms')) is int and f['completed_ms']<=ms(start) and
                                    doc.get('evidence_status')!='EVIDENCE_DEGRADED','OBSERVATION_FORECAST')
                        observations[(day,row['ordinal'])].add(forecast_digest(f))
                except raw.Refused as e:
                    observation_refused[str(e)]+=1
                continue
            a=verified_report(r,owner,cutoff)
            accepted[a['day']].append(a)
        except (raw.Refused,cal.CalendarUnavailable) as e:
            refused[str(e)]+=1
            if str(e)=='NOT_KNOWN_AT_CUTOFF':
                continue
            # A malformed revision indexed under the same covered date must
            # not let an earlier report look like the authoritative latest report.
            try:
                invalid_days[raw.exact_day(r.get("session_date")).isoformat()]+=1
            except raw.Refused:
                pass
    results={}
    for day, reports in sorted(accepted.items()):
        nodes={}; conflict=False
        for row in sorted(reports,key=lambda x:x['observed_ms']):
            old=nodes.get(row['digest'])
            if old is not None:
                # Exact-byte repeats allowed; conflicting report for same digest
                # is not silently accepted.
                if old['original_sha256']!=row['original_sha256']:
                    conflict=True
            else:
                nodes[row['digest']]=row
        roots=[x for x in nodes.values() if x['previous'] is None]
        current=roots[0] if len(roots)==1 else None
        visited=set()
        while current is not None and current['digest'] not in visited:
            visited.add(current['digest'])
            children=[x for x in nodes.values() if x['previous']==current['digest']]
            if not children:
                break
            if len(children)!=1 or children[0]['observed_ms']<=current['observed_ms']:
                conflict=True
                break
            current=children[0]
        if conflict or len(visited)!=len(nodes) or current is None or invalid_days[day]:
            results[day]={'status':'REPORT_LINEAGE_UNRESOLVED','revisions':len(nodes)}
        else:
            results[day]=dict(current,status='VERIFIED_REPORT' if current['eligible'] and not current['evidence_degraded'] else 'COVERAGE_UNVERIFIED',revisions=len(nodes))
            matched=0
            for slot in results[day]['slots']:
                observed=observations[(day,slot['ordinal'])]
                slot['original_observation_match']=bool(slot['forecast_receipt_sha256'] and slot['forecast_receipt_sha256'] in observed)
                matched+=int(slot['forecast_status'] in ('GENERATED','GENERATED_LATE') and slot['original_observation_match'])
            results[day]['generated_slots_with_original_observation']=matched
    # An authoritative requested session denominator must not shrink to the
    # reports that happened to arrive. No calendar extrapolation.
    if expected_sessions is not None:
        days = [raw.exact_day(x) for x in expected_sessions]
        raw.require(len(set(days))==len(days),'EXPECTED_SESSION_DUPLICATE')
        expected = {}
        for day in sorted(days):
            key = day.isoformat()
            try:
                known = cal.DEFAULT_CALENDAR.is_session(day)
                rule = cal.session_rule_for(day) if known else {}
                close = rule.get('non_expiring_close_s')
            except cal.CalendarUnavailable:
                known, close = None, None
            if known is False:
                expected[key] = {'status':'NOT_A_TRADING_SESSION'}
            elif close is None:
                expected[key] = {'status':'CALENDAR_UNVERIFIED'}
            elif cutoff < cal.ist_dt(day,close//3600,(close%3600)//60)+timedelta(minutes=1):
                expected[key] = {'status':'SESSION_NOT_MATURE'}
            else:
                total = (close-cal.SESSION_OPEN_S)//300+1
                report = results.get(key)
                verified = report is not None and report['status']=='VERIFIED_REPORT'
                forecast_counts = report.get('forecast_counts',{}) if verified else {}
                expected[key] = {
                    'status':report['status'] if report else (
                        'REPORT_REJECTED' if invalid_days[key] else 'REPORT_MISSING'),
                    'expected_slots':total,'forecast_capable_slots':total-1,
                    'verified_generated_slots':sum(forecast_counts.get(k,0) for k in ('GENERATED','GENERATED_LATE')),
                    'verified_report_slots':total if verified else 0,
                    'independently_verified_numeric_forecast_slots':0,
                    'generated_slots_with_original_observation':report.get('generated_slots_with_original_observation',0) if verified else 0,
                }
        totals = {k:sum(x.get(k,0) for x in expected.values()) for k in (
            'expected_slots','forecast_capable_slots','verified_generated_slots','verified_report_slots',
            'independently_verified_numeric_forecast_slots','generated_slots_with_original_observation')}
        return {'authority':'OFFLINE_OWNER_EXPORT_REVIEW_ONLY','sessions':results,'rejected':dict(refused),'observation_rejected':dict(observation_refused),
                'expected_sessions':expected,'coverage_denominator':totals,
                'expected_session_status_counts':dict(Counter(x['status'] for x in expected.values()))}
    return {'authority':'OFFLINE_OWNER_EXPORT_REVIEW_ONLY','sessions':results,'rejected':dict(refused),'observation_rejected':dict(observation_refused)}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--authorized-reports-ndjson',required=True);p.add_argument('--owner',required=True);p.add_argument('--cutoff',required=True)
    p.add_argument('--expected-session',action='append',help='Explicit authoritative session date; repeat for each expected date')
    a=p.parse_args()
    with open(a.authorized_reports_ndjson,encoding='utf8') as f:
        print(json.dumps(audit((raw.json_object(line.encode()) for line in f if line.strip()),owner=a.owner,cutoff=a.cutoff,expected_sessions=a.expected_session),indent=2,sort_keys=True))
if __name__=='__main__': main()
