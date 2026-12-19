#!/usr/bin/env python3
"""Offline walk-forward audit on an independently owner-verified seal export.
Reads only local restored archive files. No Supabase/Git/broker calls or writes.
Filename/hash and owner are checked, but independent server/manifest provenance
must have been established before invoking. Results NEVER publish.
"""
import argparse, json, sys
from pathlib import Path
from collections import Counter
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app/src/main/python"))
import bnf_late_session_forecast_v1 as late
import bnf_shadow_labels_v1 as labels

def audit(directory,owner,asof):
    files=sorted(Path(directory).glob("*.json.gz"))
    if len(files)>20_000:
        raise ValueError("CHUNK_BY_WHOLE_SESSION_DATES")
    seals=[labels.read_seal(p,owner) for p in files]
    seals=[s for s in seals if s["issued_ms"]<=asof]
    origins=[]
    for s in seals:
        a=late._base(s)
        if a is None: continue
        for h in late.targets(a[0],s["expiry"])["targets"]:
            origins.append((a[0],s,h))
    # Fit and score using only earlier matured dates; no same-day labels.
    observations=[]
    counts=Counter(); by=[]
    for t,s,h in sorted(origins,key=lambda x:(x[0],x[1]["seal_sha256"],x[2])):
        m=late.maturity(s,seals,h,asof_ms=asof)
        if m["status"]=="MATURED_RESEARCH_ONLY":
            observations.append(m)
        counts["label_"+m["status"]]+=1
    for t,s,h in sorted(origins,key=lambda x:(x[0],x[1]["seal_sha256"],x[2])):
        f=late.fit(s,h,observations)
        counts["fit_"+f["status"]]+=1
        if f["status"]!="FIT_RESEARCH_ONLY": continue
        a=late._base(s)
        target=late.targets(t,s["expiry"])["targets"][h]
        m=late.maturity(s,seals,h,asof_ms=asof)
        if m["status"]!="MATURED_RESEARCH_ONLY": continue
        p=late.project(s,f)
        baseline=late.baselines(a[2],a[0],a[1])["targets"][h]["repricing"]
        score=late.score(m,p,baseline)
        by.append({"origin_sha256":s["seal_sha256"],"expiry":s["expiry"],"origin_ms":t,"target_ms":target,
                   "horizon":h,"training_dates":f["training_dates"],"projection_status":p["status"],"score":score})
    return {"authority":late.AUTHORITY,"source":"OWNER_RESTORED_SEALS_CALLER_PROVENANCE_REQUIRED",
            "verified_local_seals":len(seals),"origin_target_cohorts":len(origins),"counts":dict(counts),
            "heldout_scores":by,"promotion":"NOT_AUTHORIZED"}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory");p.add_argument("--owner",required=True);p.add_argument("--asof-ms",required=True,type=int)
    a=p.parse_args()
    print(json.dumps(audit(a.directory,a.owner,a.asof_ms),allow_nan=False))
