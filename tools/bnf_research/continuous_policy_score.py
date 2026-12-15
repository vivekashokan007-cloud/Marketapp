"""Registered V2 comparator only; V1 scores and registry are unchanged."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

import bnf_market_state_v1 as market
import continuous_context as cc
import direction_surface as ds
from prospective_policy_score import (DEC_REGISTRY, DEC_REGISTRY_SHA256, SPEC, SPEC_SHA256,
                                      integer, opportunity_window, read_direction, summarize)

SUPPLEMENT=Path(__file__).with_name('PROSPECTIVE_CONTINUOUS_V2.md')
SUPPLEMENT_SHA256='597ac3970489ea39f778a8903077cfcb7873927d766afc4043e49ca06d9dd370'
V1_DIRECTION_SHA256='d4092d7660aa542d33d05dede313297def0b2c2574c3a7d16343ccee401dee02'
NAMES=('control',*ds.ARMS)


def score_registered_continuous(doc, *, stratum="PRIMARY"):
    offset={"PRIMARY":0,"CAPTURE_ALIGNED_45S":45_000}.get(stratum)
    if offset is None:
        raise ValueError("UNKNOWN_REGISTERED_STRATUM")
    for path, expected in ((SPEC,SPEC_SHA256),(DEC_REGISTRY,DEC_REGISTRY_SHA256),
                           (SUPPLEMENT,SUPPLEMENT_SHA256),
                           (SUPPLEMENT.with_name('PROSPECTIVE_DIRECTION_V1.md'),V1_DIRECTION_SHA256)):
        if hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
            raise ValueError('FROZEN_REGISTRATION_OR_SPEC_CHANGED')
    original=json.loads(DEC_REGISTRY.read_bytes())['opportunities']
    schedule={r['cutoff_ms']+offset:dict(r,cutoff_ms=r['cutoff_ms']+offset,
                                        admission_ms=r['admission_ms']+offset) for r in original}
    receipt=doc['continuous_publication_receipt']
    as_of=doc['as_of_ms']; reg=receipt.get('registered_ms')
    if (not integer(as_of) or not integer(reg) or not 0<reg<min(r['cutoff_ms'] for r in original) or reg>as_of
            or receipt.get('manifest_sha256')!=DEC_REGISTRY_SHA256
            or receipt.get('supplement_sha256')!=SUPPLEMENT_SHA256
            or not isinstance(receipt.get('source_ref'),str) or not receipt['source_ref']):
        raise ValueError('INVALID_CONTINUOUS_REGISTRATION_RECEIPT')
    reports={}
    for row in doc.get('reports',[]):
        t=row['cutoff_ms']
        if not integer(t) or t not in schedule or t in reports:
            raise ValueError('UNREGISTERED_OR_DUPLICATE_CUTOFF')
        report=row.get('continuous_direction_report')
        if report is not None and (report.get('cutoff_ms')!=t or any(
            'admission_ms' in e and e['admission_ms']!=schedule[t]['admission_ms']
            for e in report.get('entries',[]))):
            raise ValueError('REGISTERED_CLOCK_MISMATCH')
        reports[t]=report
    rows=[]; excluded=Counter(); waits=Counter(); by_window={}
    for t in sorted(schedule):
        wnd=opportunity_window(t)
        cov=by_window.setdefault(wnd,dict(registered=0,matched=0,exclusions=Counter()))
        cov['registered']+=1
        report=reports.get(t); reason=None; vals={}
        if t>as_of:
            reason='OPPORTUNITY_NOT_YET_MATURE'
        elif not isinstance(report,dict) or report.get('scope')!=cc.SCOPE:
            reason='CONTINUOUS_REPORT_MISSING_OR_MISMATCHED'
        else:
            for arm in NAMES:
                v,why=read_direction(report,arm,as_of,version=cc.VERSION)
                if v is None:
                    reason=arm+':'+why
                    break
                vals[arm]=v
            if not reason and all(v['wait'] for v in vals.values()):
                reason='ALL_ARMS_WAIT'
        if reason:
            excluded[reason]+=1; cov['exclusions'][reason]+=1
            continue
        for a,v in vals.items():
            if v['wait']:
                waits[a]+=1
        cov['matched']+=1
        rows.append(dict(day=market.ms_to_ist(t).date().isoformat(),cutoff_ms=t,window=wnd,
            expiries=[v['expiry'] for v in vals.values() if not v['wait']],
            horizons=[v['horizon'] for v in vals.values() if not v['wait']],
            values={**{a:v['values']['installed'] for a,v in vals.items()},'WAIT':0.}))
    return dict(scope=cc.SCOPE, stratum=stratum, offset_ms=offset, as_of_ms=as_of, supplement_sha256=SUPPLEMENT_SHA256,
                registry_sha256=DEC_REGISTRY_SHA256, registration_receipt=receipt,
                registration_status='REQUIRES_INDEPENDENT_PUBLICATION_RECEIPT_VERIFICATION',
                continuous_challengers=dict(summarize(rows,(*NAMES,'WAIT'),'control',excluded,len(schedule)),
                                             matched_waits=dict(waits),window_coverage=by_window),
                limitations='Matched descriptive counterfactuals; separate from V1, not portfolio profits or proof of skill.')


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('reports',type=Path);p.add_argument('output',type=Path)
    p.add_argument('--stratum',choices=['PRIMARY','CAPTURE_ALIGNED_45S'],default='PRIMARY')
    a=p.parse_args()
    result=score_registered_continuous(json.loads(a.reports.read_text()),stratum=a.stratum)
    with a.output.open('x') as f:
        json.dump(result,f,indent=2,allow_nan=False)
