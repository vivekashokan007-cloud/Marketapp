"""Offline exploratory 30-minute joint forward/IV challenger from exact seals.

No Android invocation, decision authority, publication, or promotion. This is a
prior-date empirical control, NOT the registered V16/Phase 4 challenger and not
a cash/basis model. Never train on evaluation-directory dates or a frozen study.
Archive-export authenticity is a prerequisite; filename hashes alone do not
authenticate an untrusted archive.
"""
from collections import Counter, defaultdict
from math import log
import hashlib
import json
import bnf_shadow_labels_v1 as labels
import bnf_sync_shadow_review_v2 as sync
import bnf_origin_smile_review_v2 as smile
import bnf_market_state_v1 as market

VERSION = "BNF_SHADOW_CAUSAL_EMPIRICAL_V1"
MIN_DATES = 15
MAX_DRAWS = 512


def _day(ms):
    return market.ms_to_ist(ms).date().isoformat()


def _band(ms):
    t = market.ms_to_ist(ms)
    return (t.hour * 60 + t.minute) // 30


def _anchor(surface):
    """Same-expiry futures BBO and contiguous origin ATM smile, no extrapolation."""
    try:
        f = surface["forward"]["mid"]
        key = surface["forward"]["instrument_key"]
        if not labels.finite(f) or f <= 0 or not isinstance(key,str) or not key.startswith("NSE_FO|"):
            return None
        rows = labels.surface_rows(surface)
        seg = next((s for s in surface["contiguous_segments"] if len(s)>=3 and s[0]<=f<=s[-1]),None)
        if seg is None:
            return None
        for a,b in zip(seg,seg[1:]):
            if a <= f <= b:
                iv_a,iv_b = rows[a]["iv"],rows[b]["iv"]
                if not all(labels.finite(x) and x>0 for x in (iv_a,iv_b)):
                    return None
                iv = iv_a + (iv_b-iv_a)*log(f/a)/log(b/a)
                return key,f,iv
    except (KeyError,TypeError,ValueError,ZeroDivisionError):
        return None


def training_observation(origin, target, result):
    """One joint label per origin, not a separate independent sample per strike."""
    if result.get("status")!="MATURED_RESEARCH_ONLY" or result.get("matched_pairs",0)<3:
        return None
    if (result.get("origin_sha256")!=origin.get("seal_sha256") or
            result.get("target_sha256")!=target.get("seal_sha256") or
            origin.get("owner_id")!=target.get("owner_id") or origin.get("expiry")!=target.get("expiry")):
        return None
    a,b=labels._origin(origin),labels._origin(target)
    if not a or not b:
        return None
    oa,ta=_anchor(a[2]),_anchor(b[2])
    if not oa or not ta or oa[0]!=ta[0]:
        return None
    known=result.get("label_known_ms")
    if (type(known) is not int or not a[0]<=a[1]<result["target_ms"]<=b[0]<=b[1]<=known
            or result["target_ms"]!=a[0]+sync.HORIZON_MS or _day(a[0])!=_day(b[0])):
        return None
    try:
        ret=log(ta[1]/oa[1])/oa[2]
        iv=log(ta[2]/oa[2])
    except (ValueError,ZeroDivisionError,OverflowError):
        return None
    if not all(labels.finite(x) for x in (ret,iv)):
        return None
    return dict(origin_sha256=origin["seal_sha256"],target_sha256=target["seal_sha256"],
                owner_id=origin["owner_id"],expiry=origin["expiry"],forward_key=oa[0],
                origin_ms=a[0],known_ms=known,day=_day(a[0]),band=_band(a[0]),
                standardized_return=ret,iv_log_change=iv)


def model_for(origin, observations):
    """Fit exclusively on earlier matured dates, same exact expiry & 30-min band.
    Scale empirical forward moves by current causal ATM IV; retain joint IV shift.
    Equal total weight per date. Do not truncate wings or silently drop draws."""
    base=labels._origin(origin)
    out=dict(version=VERSION, authority=sync.AUTHORITY, status="ORIGIN_INVALID",
             origin_sha256=origin.get("seal_sha256"), training_dates=0,training_rows=0)
    if base is None or (a:=_anchor(base[2])) is None:
        return out
    t=base[0]; day=_day(t)
    good={}
    for r in observations:
        if (r["owner_id"]==origin["owner_id"] and r["expiry"]==origin["expiry"] and
                r["forward_key"]==a[0] and r["band"]==_band(t) and
                r["day"]==_day(r["origin_ms"]) and r["day"]<day and _day(r["known_ms"])<day and
                r["origin_ms"]<r["known_ms"]<t and
                all(labels.finite(r[k]) for k in ("standardized_return","iv_log_change"))):
            k=r["origin_sha256"]
            if k in good and good[k]!=r:
                return dict(out,status="TRAINING_IDENTITY_CONFLICT")
            good[k]=r
    # Sort to ensure input order cannot affect the weights/model identity.
    tr=sorted(good.values(),key=lambda r:(r["origin_ms"],r["origin_sha256"]))
    counts=Counter(r["day"] for r in tr)
    out.update(training_dates=len(counts),training_rows=len(tr),
               status="INSUFFICIENT_PRIOR_DATES",training_day_counts=dict(counts))
    if len(counts)<MIN_DATES:
        return out
    if len(tr)>MAX_DRAWS:
        return dict(out,status="DRAW_BUDGET_EXCEEDED")
    draws=[dict(return_=r["standardized_return"]*a[2],iv_log_change=r["iv_log_change"],
                weight=1/(len(counts)*counts[r["day"]])) for r in tr]
    draws=[{"return":d["return_"],"iv_log_change":d["iv_log_change"],"weight":d["weight"]} for d in draws]
    # Hash the exact training rows + origin identity + version; never the outcome of this origin.
    digest=hashlib.sha256(json.dumps([VERSION,origin["seal_sha256"],tr],sort_keys=True,
                                    separators=(",",":"),allow_nan=False).encode()).hexdigest()
    return dict(out,status="FIT_RESEARCH_ONLY",model_sha256=digest,draws=draws,
                last_label_ms=max(r["known_ms"] for r in tr))


def project(origin, model):
    f=origin.get("forecast",{})
    if model.get("status")!="FIT_RESEARCH_ONLY":
        return {"status":model["status"],"scenarios":[]}
    base=labels._origin(origin)
    if (base is None or model["origin_sha256"]!=origin["seal_sha256"] or
        f.get("status")!="RESEARCH_ONLY" or f.get("target_ms")!=base[0]+sync.HORIZON_MS):
        return {"status":"ORIGIN_FORECAST_INVALID","scenarios":[]}
    try:
        return smile.reprice_origin_surface(base[2],f["repricing"]["requested_strikes"],
                                            tau_trading=f["tau_trading"],discount=f["discount"],
                                            draws=model["draws"])
    except (ValueError,OverflowError,TypeError,KeyError):
        return {"status":"REPRICE_REFUSED","scenarios":[]}


def _quantile(values, q):
    acc=0.0
    for value,weight in sorted(values):
        acc+=weight
        if acc+1e-12>=q:
            return value
    return max(value for value,_ in values)


def score(maturity, projection):
    """Same exact matched marks for all three arms. Denominators retained including
    no fit/unsupported/missing pairs. Marks are not fill or economic P&L."""
    scenarios=projection.get("scenarios",[])
    coords={k:i for i,k in enumerate(scenarios[0]["strikes"])} if scenarios else {}
    results=[]
    for r in maturity.get("labels",[]):
        status=r["status"]
        if status=="MATCHED_MARK":
            status="PAIRED_SCORED" if r["strike"] in coords else "CHALLENGER_UNAVAILABLE"
        row=dict(strike=r["strike"],status=status)
        if status=="PAIRED_SCORED":
            i=coords[r["strike"]]
            sides={}
            for j,side in enumerate(("ce","pe")):
                values=[(s[side][i],s["weight"]) for s in scenarios]
                lo,med,hi=(_quantile(values,q) for q in (.1,.5,.9))
                actual=r["target_books"][j]["mid"]
                sides[side]=dict(actual=actual,lo=lo,median=med,hi=hi,
                    challenger_abs_error=abs(med-actual),
                    frozen_iv_abs_error=abs(r["baseline_marks"][j]-actual),
                    unchanged_mid_abs_error=abs(r["origin_books"][j]["mid"]-actual),
                    challenger_winkler=(hi-lo)+10*max(lo-actual,actual-hi,0))
            row["sides"]=sides
        results.append(row)
    return dict(expected_pairs=maturity.get("expected_pairs",0),
                actual_matched=maturity.get("matched_pairs",0),
                common_scored=sum(r["status"]=="PAIRED_SCORED" for r in results),rows=results)
