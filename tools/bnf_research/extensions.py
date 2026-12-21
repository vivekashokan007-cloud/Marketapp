"""Recoverable research extensions for offline full-policy comparisons."""
import hashlib
import json
import math
import sqlite3

import bnf_decision_plan_v1 as plans


def offer(admission, plan_id, active, now, continuation):
    ec = admission['exit_contract']
    if not continuation or continuation.get('basis') != plans.CONTINUATION_BASIS:
        return None
    c = continuation
    vals = [c.get(k) for k in ('mean','lcb_rupees','var10_rupees')]
    limit = ec.get('remaining_risk_limit_rupees')
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in vals+[limit]):
        return None
    if min(vals[:2])<=0 or vals[2] < -limit or c.get('as_of_ms')!=now:
        return None
    if not (admission['admitted_ms']<=now<=active<c['horizon_end_ms']<=ec['deadline_ms']):
        return None
    if not c.get('exit_fills_hash') or not c.get('artifact_id') or not c.get('scenario_set_id'):
        return None
    evidence = {k:c[k] for k in ('basis','mean','lcb_rupees','var10_rupees','as_of_ms','horizon_end_ms',
                                 'exit_fills_hash','scenario_set_id','artifact_id','horizon_identity')}
    raw=json.dumps(evidence,sort_keys=True,separators=(',',':'),allow_nan=False)
    return dict(decision_id=plan_id,admission_hash=admission['admission_hash'],prev_outlook_ms=active,
                new_outlook_ms=c['horizon_end_ms'],as_of_ms=now,horizon=c['horizon_identity']['name'],
                continuation_hash=hashlib.sha256(raw.encode()).hexdigest(),continuation_text=raw)


class ExtensionStore:
    """Each replay owns its own SQLite file. Reopen and verify the chain before using it."""
    def __init__(self, path):
        self.path=path
        with sqlite3.connect(path) as db:
            db.execute('create table if not exists extensions (plan text, seq integer, body text not null, primary key(plan,seq))')

    def history(self, plan_id, admission):
        with sqlite3.connect(self.path) as db:
            items=db.execute('select seq,body from extensions where plan=? order by seq',(plan_id,)).fetchall()
        out=[]
        outlook=admission['exit_contract']['initial_outlook_ms']
        last=admission['admitted_ms']-1
        for seq,body in items:
            row=json.loads(body)
            original=offer(admission,plan_id,outlook,row['as_of_ms'],json.loads(row['continuation_text']))
            if seq!=len(out)+1 or not original or row!=dict(original,ext_seq=seq) or row['as_of_ms']<=last:
                raise ValueError('Invalid extension chain')
            out.append(row)
            outlook,last=row['new_outlook_ms'],row['as_of_ms']
        return out

    def confirm(self, proposal, seq, admission):
        plan_id=proposal['decision_id']
        if seq<1:
            raise ValueError('Invalid sequence')
        row=dict(proposal,ext_seq=seq)
        raw=json.dumps(row,sort_keys=True,separators=(',',':'),allow_nan=False)
        with sqlite3.connect(self.path) as db:
            db.execute('begin immediate')
            existing=self.history(plan_id,admission)
            if seq<=len(existing):
                if existing[seq-1]!=row:
                    raise ValueError('Conflicting extension retry')
            else:
                active=existing[-1]['new_outlook_ms'] if existing else admission['exit_contract']['initial_outlook_ms']
                checked=offer(admission,plan_id,active,row['as_of_ms'],json.loads(row['continuation_text']))
                if seq!=len(existing)+1 or checked!=proposal or existing and row['as_of_ms']<=existing[-1]['as_of_ms']:
                    raise ValueError('Invalid extension predecessor')
                db.execute('insert into extensions values (?,?,?)',(plan_id,seq,raw))
        return self.history(plan_id,admission)[seq-1]
