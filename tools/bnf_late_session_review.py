#!/usr/bin/env python3
"""Offline walk-forward audit on an independently owner-verified seal export.
Reads only local restored archive files. No Supabase/Git/broker calls or writes.
Filename/hash and owner are checked, but independent server/manifest provenance
must have been established before invoking. Results NEVER publish.
"""
import argparse, json, sys, math
from pathlib import Path
from collections import Counter, defaultdict
from statistics import mean
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app/src/main/python"))
import bnf_late_session_forecast_v1 as late
import bnf_shadow_labels_v1 as labels

ARMS = {"exact_expiry":False,"heldout_expiry_dte":True}
METRICS=("abs_error","baseline_abs_error","unchanged_mid_abs_error","winkler","covered")

def summarize(records):
    """Report per arm, regime, slot, DTE and horizon. Repeat strikes/seals
    cannot inflate independent dates; marks are not executable P&L."""
    groups=defaultdict(list)
    identities=set()
    for r in records:
        identity=(r["arm"],r["origin_sha256"],r["horizon"])
        if identity in identities:
            raise ValueError("DUPLICATE_ORIGIN_TARGET_ARM")
        identities.add(identity)
        groups[(r["arm"],r["regime"],r["band"],r["dte_band"],r["horizon"])].append(r)
    output=[]
    for (arm,regime,band,dte,horizon),group in sorted(groups.items()):
        days=defaultdict(list); complete=set(); expiries=set()
        all_dates={late._day(r["origin_ms"]) for r in group}
        expected=matched=common=0
        for r in group:
            score=r["score"]
            e,m,c=(score[k] for k in ("expected_pairs","matched_pairs","common_scored_pairs"))
            rows=score["rows"]
            if not (0<=c<=m<=e and 2*c==len(rows)
                    and len({(x["strike"],x["side"]) for x in rows})==len(rows)
                    and all({x["side"] for x in rows if x["strike"]==k}=={"ce","pe"} for k in {x["strike"] for x in rows})):
                raise ValueError("PAIRED_DENOMINATOR_INVALID")
            expected+=e; matched+=m; common+=c
            if rows:
                day=late._day(r["origin_ms"])
                metrics={k:mean(float(x[k]) for x in rows) for k in METRICS}
                if not all(math.isfinite(v) for v in metrics.values()):
                    raise ValueError("NONFINITE_SCORE")
                days[day].append(metrics)
                if 3<=e==m==c:
                    complete.add(day); expiries.add(r["expiry"])
        metrics={k:mean(mean(x[k] for x in values) for values in days.values()) for k in METRICS} if days else {}
        ready=(arm=="heldout_expiry_dte" and len(complete)>=40 and len(expiries)>=2)
        output.append(dict(arm=arm,regime=regime,band=band,dte_band=dte,horizon=horizon,
                           origin_targets=len(group),origin_dates=len(all_dates),scored_dates=len(days),
                           complete_matched_dates=len(complete),complete_matched_expiries=sorted(expiries),
                           requested_pairs=expected,matched_pairs=matched,common_scored_pairs=common,
                           date_balanced_paired_metrics=metrics,
                           research_denominator_status="MINIMUM_PRESENT_NOT_PROMOTION" if ready else "INSUFFICIENT_OR_CONTROL_ONLY",
                           execution_claim="NONE_MARKS_NOT_FILLS"))
    return output

def audit(directory,owner,asof):
    files=sorted(Path(directory).glob("*.json.gz"))
    if len(files)>20_000:
        raise ValueError("BOUNDED_WHOLE_SESSION_EXPORT_REQUIRED")
    seals=[labels.read_seal(p,owner) for p in files]
    return audit_records(seals, owner, asof)


def audit_records(seals, owner, asof):
    """Explicit research inputs after independent owner/provenance checks.
    Also accepts derived automatic-late observations in memory; never treats
    them as newly issued historical shadow files or as certified forecasts.
    """
    seals=list(seals)
    if len(seals)>20_000 or any(s.get("owner_id")!=owner for s in seals):
        raise ValueError("BOUNDED_OWNER_SEALS_REQUIRED")
    seals=[s for s in seals if s["issued_ms"]<=asof]
    # Same content under two filenames cannot count twice.
    if len({s["seal_sha256"] for s in seals})!=len(seals):
        raise ValueError("DUPLICATE_SEAL_IDENTITY")
    origins=[]; pools=defaultdict(list); capture_identities=set()
    for s in seals:
        pools[(s["owner_id"],s["expiry"])].append(s)
        a=late._base(s)
        if a is None: continue
        # An original automatic receipt and an optional shadow receipt for
        # the same exact expiry/origin cannot manufacture two observations.
        identity=(s["owner_id"],s["expiry"],a[0])
        if identity in capture_identities:
            raise ValueError("DUPLICATE_ORIGIN_RECEIPT_CLOCK")
        capture_identities.add(identity)
        for h in late.targets(a[0],s["expiry"])["targets"]:
            origins.append((a[0],s,h))
    observations=[]; counts=Counter(); by=[]; matured={}
    origins.sort(key=lambda x:(x[0],x[1]["seal_sha256"],x[2]))
    for t,s,h in origins:
        m=late.maturity(s,pools[(s["owner_id"],s["expiry"])],h,asof_ms=asof)
        counts["label_"+m["status"]]+=1
        if m["status"]=="MATURED_RESEARCH_ONLY":
            observations.append(m)
            matured[(s["seal_sha256"],h)]=m
    for t,s,h in origins:
        a=late._base(s)
        targets=late.targets(t,s["expiry"])
        m=matured.get((s["seal_sha256"],h))
        for arm,heldout in ARMS.items():
            f=late.fit(s,h,observations,heldout_dte_review=heldout)
            counts[arm+"_fit_"+f["status"]]+=1
            if f["status"]!="FIT_RESEARCH_ONLY" or m is None: continue
            p=late.project(s,f)
            baseline=late.baselines(a[2],a[0],a[1])["targets"][h]["repricing"]
            score=late.score(m,p,baseline)
            by.append({"arm":arm,"origin_sha256":s["seal_sha256"],"expiry":s["expiry"],"origin_ms":t,
                       "target_ms":targets["targets"][h],"horizon":h,"band":targets["band"],"regime":targets["regime"],
                       "dte_band":late._dte_band(late._day(t),s["expiry"]),
                       "training_dates":f["training_dates"],"training_expiries":f.get("training_expiries",[s["expiry"]]),
                       "last_known_ms":f["last_known_ms"],"projection_status":p["status"],"score":score})
    return {"authority":late.AUTHORITY,"source":"OWNER_RESTORED_SEALS_CALLER_PROVENANCE_REQUIRED",
            "verified_local_seals":len(seals),"origin_target_cohorts":len(origins),"counts":dict(counts),
            "heldout_scores":by,"cohort_summary":summarize(by),
            "promotion":"NOT_AUTHORIZED","skill_evidence":"CALLER_PROVENANCE_AND_PROSPECTIVE_PAPER_REQUIRED"}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory");p.add_argument("--owner",required=True);p.add_argument("--asof-ms",required=True,type=int)
    a=p.parse_args()
    print(json.dumps(audit(a.directory,a.owner,a.asof_ms),allow_nan=False))
