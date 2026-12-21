"""Offline separate-cohort exploratory validation; never publishes or activates."""
import argparse
from collections import Counter,defaultdict
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app/src/main/python"))
import bnf_shadow_labels_v1 as labels
import bnf_shadow_causal_v1 as causal
import bnf_sync_shadow_review_v2 as sync


def load(directory, owner):
    out={}; refused=Counter()
    for path in sorted(Path(directory).glob("*.json.gz")):
        try:
            d=labels.read_seal(path,owner)
            out[d["seal_sha256"]]=d
        except (ValueError,OSError,EOFError,TypeError) as e:
            refused[type(e).__name__]+=1
    return out,dict(refused)


def maturities(seals, asof):
    # Enumerate only exact expiry/target window, not the full corpus for every origin.
    by=defaultdict(list)
    for d in seals.values():
        o=labels._origin(d)
        if o:
            by[d["expiry"]].append((o[0],d["seal_sha256"]))
    import bisect
    for l in by.values():
        l.sort()
    for d in seals.values():
        target=d.get("forecast",{}).get("target_ms")
        items=by.get(d.get("expiry"),[])
        if type(target) is int:
            start=bisect.bisect_left(items,(target,""))
            end=bisect.bisect_right(items,(target+labels.TARGET_WINDOW_MS,"z"))
            candidates=[seals[h] for _,h in items[start:end]]
        else:
            candidates=[]
        yield d,labels.mature(d,candidates,asof_ms=asof)


def run(training, evaluation, owner, asof):
    train,tr_refused=load(training,owner)
    test,te_refused=load(evaluation,owner)
    train_days={causal._day(d["issued_ms"]) for d in train.values()}
    eval_days={causal._day(d["issued_ms"]) for d in test.values()}
    if train.keys() & test.keys() or train_days & eval_days:
        raise ValueError("TRAINING_EVALUATION_COHORT_OVERLAP")
    obs=[]
    for origin,result in maturities(train,asof):
        target=train.get(result.get("target_sha256"))
        if target:
            r=causal.training_observation(origin,target,result)
            if r:
                obs.append(r)
    outcomes=[]; models=Counter()
    for origin,result in maturities(test,asof):
        if origin["issued_ms"]>asof:
            continue
        m=causal.model_for(origin,obs); models[m["status"]]+=1
        p=causal.project(origin,m)
        outcomes.append(dict(origin_sha256=origin["seal_sha256"],maturity=result["status"],
            model={k:v for k,v in m.items() if k!="draws"},
            projection_status=p["status"],score=causal.score(result,p)))
    return dict(authority=sync.AUTHORITY,experiment=causal.VERSION,
        training_refused=tr_refused,evaluation_refused=te_refused,training_seals=len(train),
        evaluation_seals=len(test),training_observations=len(obs),model_status=dict(models),
        expected_pairs=sum(r["score"]["expected_pairs"] for r in outcomes),
        actual_matched=sum(r["score"]["actual_matched"] for r in outcomes),
        common_scored=sum(r["score"]["common_scored"] for r in outcomes),
        execution_claim="NONE_MARKS_NOT_FILLS",promotion="NOT_QUALIFIED",outcomes=outcomes)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training-directory",required=True)
    parser.add_argument("--evaluation-directory",required=True)
    parser.add_argument("--owner",required=True)
    parser.add_argument("--asof-ms",required=True,type=int)
    a=parser.parse_args()
    print(json.dumps(run(a.training_directory,a.evaluation_directory,a.owner,a.asof_ms),
                     sort_keys=True,allow_nan=False))
