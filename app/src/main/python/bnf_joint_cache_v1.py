"""Bounded research candidate cache bound to an already verified rolling issue.

The existing Paper card and monitor consume these through explicit candidate
configuration. Nothing in a remote packet can qualify its own model.
"""
import json,os
from pathlib import Path
import bnf_joint_path_v1 as joint
import bnf_rolling_projection_v1 as rolling
from local_lock_v1 import FileLock,LockTimeout

CACHE='bnf_joint_projection_cache'
MAX_BYTES=1048576

def _source(files_dir,session,now):
    path=Path(files_dir)/rolling.CACHE/(session+'.json')
    doc=rolling.read_document(str(path))
    if not doc or type(doc.get('installed_ms'))!=int or doc['installed_ms']>now:raise ValueError('joint primary issue missing')
    return rolling.validate(doc['packet'],session,now)

def _check(packet,source,now):
    joint.validate(packet)
    if packet['source_projection_sha256']!=source['sha256']:raise ValueError('joint primary issue changed')
    # The compact slice retains all issuer metadata, selected exact pairs,
    # and an unchanged prefix of the original clock/band rows.
    p=packet['projection']
    if any(p.get(k)!=source.get(k) for k in source if k not in ('sha256','pairs','clocks')):raise ValueError('joint issuer metadata changed')
    indices=[]
    for pair in p['pairs']:
        if pair not in source['pairs']:raise ValueError('joint source pair changed')
        indices.append(source['pairs'].index(pair))
    expected=[[t,[bands[i] for i in indices]] for t,bands in source['clocks'][:len(p['clocks'])]]
    if p['clocks']!=expected:raise ValueError('joint source bands changed')
    joint.scenario_set(packet,now,packet['times'][-1])

def install(files_dir,text,session,now):
    from bnf_paper_entry_v1 import _atomic_write
    try:
        if not isinstance(text,str) or len(text.encode())>MAX_BYTES:raise ValueError('joint mobile byte limit')
        packet=json.loads(text);source=_source(files_dir,session,now);_check(packet,source,now)
        folder=Path(files_dir)/CACHE;folder.mkdir(parents=True,exist_ok=True)
        with FileLock(str(folder/'cache.lock')):
            existing=sorted(folder.glob('*.json'))
            name=joint.digest(packet['keys'])+'.json';path=folder/name
            if not path.exists() and len(existing)>=4:raise ValueError('joint mobile cache full')
            _atomic_write(str(path),text)
        return dict(status='INSTALLED',sha256=packet['sha256'],source_projection_sha256=source['sha256'],bytes=len(text.encode()))
    except (ValueError,KeyError,TypeError,OSError,LockTimeout) as e:
        return dict(status='REFUSED',reason=str(e)[:120])

def available(files_dir,session,now):
    try:source=_source(files_dir,session,now)
    except (ValueError,KeyError,TypeError,OSError):return []
    rows=[]
    for path in sorted((Path(files_dir)/CACHE).glob('*.json'))[:4]:
        try:
            if path.stat().st_size>MAX_BYTES:continue
            packet=json.loads(path.read_text());_check(packet,source,now);rows.append(packet)
        except (ValueError,KeyError,TypeError,OSError):continue
    return rows

def project(files_dir,states,session,now,fee_fn,budgets,margin_evidence,open_risk):
    import bnf_action_selector_v1 as sel
    import bnf_decision_plan_v1 as dp
    from collections import Counter
    packets=available(files_dir,session,now);rows=[];omitted=[]
    expiries={s['identity']['expiry'] for s in states.values()}
    atm={e:min(s['identity']['strike'] for s in states.values() if s['identity']['expiry']==e) for e in expiries}
    # Dynamic widths enumerate the provided menu; ATM does not restrict widths.
    candidates=sel.candidate_structures(states,atm,omitted,dynamic=True)
    for packet in packets:
        end=packet['times'][-1];sset=joint.scenario_set(packet,now,end)
        for c in candidates:
            keys={l['state']['instrument_key'] for l in c['legs']}
            if not keys<=set(packet['keys']):continue
            r=sel.evaluate_candidate(c,sset,fee_fn=fee_fn,budgets=budgets,margin_evidence=margin_evidence,open_worst_case_rupees=open_risk)
            r['horizon']=sset['horizon_identity']['name'];rows.append(r)
    # This format's model id is deliberately not in the qualification registry.
    # Keep the connection executable while refusing unsupported promotion.
    if any(r['eligible'] for r in rows):raise ValueError('unqualified joint model unexpectedly eligible')
    refusals=Counter(reason for r in rows for reason in r['refusals'])
    if not packets:refusals['JOINT_PROJECTION_UNAVAILABLE']=1
    selection=dict(version=joint.MODEL,authority='RESEARCH_ONLY',action='WAIT',chosen=None,n_candidates=len(rows),n_eligible=0,
        candidates=rows,binding_refusal_counts=dict(refusals),horizon_refusals={},omitted_structures=omitted,expiry_eligibility={},policy=dict(sel.POLICY),budgets=sel.budgets_record(budgets),
        model_notes=dict(candidate_version=joint.MODEL,scope='ISOLATED_JOINT_PATH_REVIEW'))
    decision=dp.build_decision(selection,cutoff_ms=now,session_date=session,input_provenance=dict(scope='RESEARCH_ONLY'))
    return dict(decision=decision,selection=selection,premium_projections=[])

def continuation(files_dir,plan,session,now):
    import bnf_decision_plan_v1 as dp
    ec=dp._ec(plan)
    keys={l['instrument_key'] for l in ec['legs']}
    for packet in available(files_dir,session,now):
        end=min(ec['deadline_ms'],packet['times'][-1])
        clocks=[t for t in packet['times'] if now<t<=end]
        if keys<=set(packet['keys']) and clocks:return joint.scenario_set(packet,now,clocks[-1]),None
    return None,'JOINT_HELD_PROJECTION_UNAVAILABLE'
