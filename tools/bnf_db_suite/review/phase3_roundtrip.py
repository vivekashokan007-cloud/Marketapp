"""Phase 3 sealed Paper lifecycle over loopback PostgREST and a disposable PostgreSQL server.

Run from tools/bnf_db_suite/run.sh in a replay-clock cluster (see the acceptance kit).
The database's admission clock must be inside the fixture request's validity window.
"""
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
ROOT = HERE.parents[2]
PYTHON = ROOT / 'app/src/main/python'
sys.path[:0] = [str(PYTHON), str(PYTHON/'tests')]
import atomic_suite as atomic
import rest_suite as rest
from test_bnf_phase3_candidate_v1 import Candidate, T0, STEP, SESSION, entry, plans, outbox

CAPITAL = 2_000_000.
PORT = 38432

def require(value, message):
    if not value:
        raise AssertionError(message)

def approx(a,b):
    return math.isclose(float(a),float(b),rel_tol=0,abs_tol=.000001)

def upsert(token, row):
    code, detail = rest.http('POST', PORT, atomic.EV, token, rest.row(
        row['decision_id'], row['kind'], json.loads(row['body_json']), row['enqueued_ms']), atomic.UP)
    require(code in (200,201,204), (code,detail))

def api(token, name, params):
    code, result=atomic.rpc(PORT,token,name,params)
    require(code==200,(name,code,result))
    return result

def verify(config, fake_clock):
    candidate=Candidate()
    candidate.setUp()
    server=None
    rest.psql('create database '+rest.DB,db='postgres')
    try:
        rest.psql((HERE.parent/'stubs.sql').read_text())
        rest.psql("insert into auth.users values ('%s'),('%s')" % (rest.A,rest.B))
        for file in (atomic.MIG1,atomic.MIG2,ROOT/'supabase/migrations/20261213062015_bnf_trigger_execute_acl.sql'):
            rest.psql(Path(file).read_text())
        function_hashes=dict(line.split('|') for line in rest.psql(
            "select proname,md5(prosrc) from pg_proc where pronamespace='public'::regnamespace and proname in ('bnf_admit','bnf_set_account')").splitlines())
        require(function_hashes=={'bnf_admit':'aa0391fbacc30a2dba1f8c065d2c6ed7','bnf_set_account':'aa61d6c1aef8431303b6f983385a2012'},function_hashes)
        rpc_name='bnf_admit'
        if config=='review':
            rest.psql((HERE/'admission_reconciliation.sql').read_text())
            rpc_name='bnf_admit_reconciled'
        server=rest.start_pgrst(PORT)
        token=rest.jwt(rest.A)
        other=rest.jwt(rest.B)
        account={'p_balance':CAPITAL,'p_as_of_ms':T0-1,'p_max_worst_case':None,'p_updated_ms':T0-1}
        require(api(token,'bnf_set_account',account)['status']=='OK','account setup')
        fake_clock.write_text('2026-12-04 14:05:32\n')
        with patch.object(entry,'ADMISSION_SERVER',None):
            r=candidate.cycle(T0)
            did=r['decision_id']
            require(r['card']['admission']['status']=='ADMISSION_PENDING',r['card']['admission'])
            all_rows=lambda:[x for x in outbox.pending(candidate.root)['rows'] if x['decision_id']==did]
            initial={x['kind']:x for x in all_rows()}
            upsert(token,initial['decision'])
            event=json.loads(initial['admission']['body_json'])
            params={'p_decision_id':did,'p_operation_id':event['admission']['admission_id'],'p_event':event}
            db_now=int(rest.psql('select floor(extract(epoch from clock_timestamp())*1000)::bigint'))
            require(T0<=db_now<event['admission']['request']['expires_ms'],('fixture clock',db_now,event['admission']['request']))
            verdict=api(token,rpc_name,params)
            require(verdict['status']=='ADMITTED',verdict)
            require(entry.apply_admission_result(candidate.root,did,verdict,T0+1000)['state']=='CONFIRMED',verdict)
            duplicate=api(token,rpc_name,params)
            require(duplicate['status']=='ALREADY_ADMITTED',duplicate)
            reserved=candidate.plan(did)['admission']['economics']['affordability_capital_rupees']
            require(approx(verdict['reserved_rupees'],reserved),verdict)
            candidate.move(T0+STEP)
            hold=candidate.cycle(T0+STEP)['actions'][0]
            require(hold['action']=='HOLD' and hold['plan_id']==did,hold['action'])
            candidate.move(T0+2*STEP,points=400)
            exit_action=candidate.cycle(T0+2*STEP)['actions'][0]
            require(exit_action['trigger']=='EXIT_TARGET',exit_action['trigger'])
            fake_clock.write_text('2026-12-04 14:15:33\n')
            tail=[row for row in all_rows() if row['kind'] in ('exit_intent','close')]
            for row in tail:
                upsert(token,row)
                upsert(token,row)
            entry.record_close_confirmation_json(candidate.root,did,'CONFIRMED','LOCAL_POSTGREST_READBACK',T0+2*STEP+2000)
        path='/bnf_paper_events?select=decision_id,kind,payload&order=kind'
        code,rows=rest.http('GET',PORT,path,token)
        require(code==200 and sorted(r['kind'] for r in rows)==['admission','close','decision','exit_intent'],(code,[r.get('kind') for r in rows]))
        require(rest.http('GET',PORT,path,other)==(200,[]),'owner isolation')
        require(rest.http('GET',PORT,path,rest.jwt(None,role='anon'))[0]>=400,'anonymous read')
        code,reservations=rest.http('GET',PORT,'/bnf_paper_reservations?select=decision_id,status,reserved_rupees',token)
        require(code==200 and len(reservations)==1 and reservations[0]['status']=='RELEASED',reservations)
        on_device=candidate.plan(did)
        own_rows,_=entry.review_outcomes(candidate.root,SESSION)
        with tempfile.TemporaryDirectory() as clean:
            status=entry.restore.apply_rows(clean,rows,T0+2*STEP+2000)
            require(not status['conflicts'] and not status['refused'],status)
            remote_plan=plans.get_plan(entry.store_dir(clean),did)
            for key in ('decision','admission','close'):
                require(remote_plan[key]==on_device[key],key+' body changed on restore')
            restored,_=entry.review_outcomes(clean,SESSION)
            require(restored==own_rows and len(restored)==1,'evening review disagreement')
            capital=entry.capital_state(candidate.setting(paper_account={'balance_rupees':CAPITAL,'as_of_ms':T0-1}),
                                       plans.plan_overview(entry.store_dir(clean)),T0+2*STEP+2000)
        close=remote_plan['close']
        booked=float(rest.psql("select sum((payload->'close'->>'net_rupees')::numeric) from public.bnf_paper_events where kind='close'"))
        require(approx(booked,close['net_rupees']) and approx(capital['free_rupees'],CAPITAL+booked) and capital['reserved_rupees']==0,capital)
        require(approx(restored[0]['fees'],plans._ec(on_device)['entry_fee_rupees']+close['exit_fee_rupees']),'fee mismatch')
        print(json.dumps({'profile':config,'tested_rpc':rpc_name,'underlying_function_md5':function_hashes,'decision_id':did,
                          'action':on_device['decision']['action'],'structure':on_device['admission']['exit_contract']['structure'],
                          'position_status':remote_plan['status'],'reserve_count':len(reservations),'reserved_at_entry':reserved,
                          'close_trigger':close['trigger'],'net_rupees':booked,'fees':restored[0]['fees'],'balance':capital['free_rupees'],
                          'reserved_after_close':capital['reserved_rupees'],'journal_events':len(rows),'other_owner_rows':0,
                          'replay':duplicate['status'],'verified_seals':['decision','admission','close']}),flush=True)
    finally:
        candidate.doCleanups()
        if server: server.terminate(); server.wait(timeout=10)
        rest.psql('drop database '+rest.DB,db='postgres')

if __name__=='__main__':
    if os.environ.get('PGHOST')!='127.0.0.1' or not rest.BIN or not os.environ.get('PHASE3_TEST_CLOCK'):
        raise SystemExit('Requires local disposable replay-clock PostgreSQL and PostgREST')
    for profile in ('deployed','review'):
        verify(profile,Path(os.environ['PHASE3_TEST_CLOCK']))
