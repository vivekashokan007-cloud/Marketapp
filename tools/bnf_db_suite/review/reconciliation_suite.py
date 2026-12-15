"""Run only against the disposable local PostgreSQL/PostgREST harness, NEVER production.

Requires the same dependencies as atomic_suite.py. Exercises a live in-flight
transaction, expiry, tombstone and another-owner isolation through PostgREST.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import atomic_suite as A
import rest_suite as R


def main():
    if not R.BIN:
        print('POSTGREST_BIN missing: NOT RUN')
        return 2
    port = 37000 + os.getpid() % 1000
    R.psql('create database %s' % R.DB, db='postgres')
    proc = session = None
    try:
        R.psql((HERE.parent / 'stubs.sql').read_text())
        R.psql("insert into auth.users values ('%s'), ('%s')" % (R.A, R.B))
        R.psql(Path(A.MIG1).read_text())
        R.psql(Path(A.MIG2).read_text())
        R.psql((HERE / 'admission_reconciliation.sql').read_text())
        proc = R.start_pgrst(port)
        ta, tb = R.jwt(R.A), R.jwt(R.B)
        A.rpc(port, ta, 'bnf_set_account', dict(p_balance=100000, p_as_of_ms=1, p_max_worst_case=None, p_updated_ms=10))
        d, op = A.did('a'), 'bnfa1_race1'
        A.decision(port, ta, d)
        expiry = int(time.time() * 1000) + 2500
        ev = A.adm_event(1000, 100, 'race1')
        ev['admission'].update(entry_decision_id=d, request={'expires_ms': expiry})
        req = dict(p_decision_id=d, p_operation_id=op, p_event=ev)
        session = A.PsqlSession(R.A)
        serialized = json.dumps(ev, separators=(',', ':'))
        session.send("begin; select public.bnf_admit('%s','%s',$event$%s$event$::jsonb); select 'ADMIT_HELD';" % (d, op, serialized))
        held = session.wait_for('ADMIT_HELD')
        R.check('admission committed only after open transaction finishes', 'ADMITTED' in held, held)
        result = {}
        t = threading.Thread(target=lambda: result.update(zip(('http', 'body'), A.rpc(port, ta, 'bnf_reconcile_admission', req))))
        t.start()
        time.sleep(0.3)
        R.check('reconciliation waits for in-flight owner transaction', t.is_alive())
        time.sleep(max(0, (expiry - int(time.time() * 1000) + 200) / 1000))
        session.send("commit; select 'COMMITTED';")
        session.wait_for('COMMITTED')
        t.join(timeout=10)
        R.check('committed in-flight admission is found', not t.is_alive() and result.get('body', {}).get('status') == 'RESERVED_IDENTICAL', result)
        changed = json.loads(json.dumps(req)); changed['p_event']['admission']['economics']['worst_case_loss_rupees'] = -999
        _, answer = A.rpc(port, ta, 'bnf_reconcile_admission', changed)
        R.check('changed admission payload is a conflict', answer.get('status') == 'CONFLICT', answer)
        close = {'plan_id': d, 'close': {'close_id': 'closed-on-other-device'}}
        st, _ = R.http('POST', port, A.EV, ta, R.row(d, 'close', close), A.UP)
        R.check('another device stored the close', st in (200, 201, 204), st)
        _, answer = A.rpc(port, ta, 'bnf_reconcile_admission', req)
        R.check('released reservation supplies the stored close', answer.get('status') == 'RELEASED_IDENTICAL' and answer.get('close') == close, answer)
        _, answer = A.rpc(port, tb, 'bnf_reconcile_admission', req)
        R.check('another owner cannot read the first owner reservation', answer.get('status') == 'ABSENT_EXPIRED', answer)
        # For another decision the absence produces a durable cancellation, so
        # even a later delivery carrying a forged future expiry cannot open it.
        d2, op2 = A.did('b'), 'bnfa1_absent'
        A.decision(port, ta, d2)
        old = A.adm_event(1000, 100, 'absent')
        old['admission'].update(entry_decision_id=d2, request={'expires_ms': int(time.time()*1000) - 1})
        args = dict(p_decision_id=d2, p_operation_id=op2, p_event=old)
        _, answer = A.rpc(port, R.jwt(None, role='anon'), 'bnf_reconcile_admission', args)
        R.check('anonymous caller cannot reconcile', isinstance(answer, dict) and answer.get('status') != 'ABSENT_EXPIRED', answer)
        _, answer = A.rpc(port, ta, 'bnf_reconcile_admission', args)
        R.check('expired absence is recorded', answer.get('status') == 'ABSENT_EXPIRED', answer)
        _, answer = A.rpc(port, ta, 'bnf_reconcile_admission', args)
        R.check('expiry reconciliation is idempotent', answer.get('status') == 'ABSENT_EXPIRED', answer)
        old['admission']['request']['expires_ms'] = int(time.time()*1000) + 300000
        _, answer = A.rpc(port, ta, 'bnf_admit', args)
        R.check('a delayed or modified admission cannot bypass the tombstone', answer.get('reason') == 'ADMISSION_OPERATION_CANCELLED', answer)
        failures = [name for name, ok in R.results if not ok]
        if failures:
            print('RECONCILIATION SUITE FAILED:', ', '.join(failures))
            return 1
        print('RECONCILIATION SUITE PASSED')
        return 0
    finally:
        if session: session.close()
        if proc: proc.terminate(); proc.wait(timeout=10)
        R.psql('drop database if exists %s with (force)' % R.DB, db='postgres')


if __name__ == '__main__':
    sys.exit(main())
