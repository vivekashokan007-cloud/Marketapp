"""Isolated forward/premium challenger. No Paper decision authority or production I/O.

NumPy is imported only by research fits; common joint repricing uses the standard library.
All clocks are aware timestamps, rates decimal/year, IV decimal/year, returns log.
"""
from __future__ import annotations
from datetime import datetime, date, timedelta
from collections import Counter
from math import exp, isfinite, log, sqrt
import re
import ev_v12_calendar as cal
import bnf_premium_forecaster_v1 as premium

VERSION = "BNF_FORWARD_RESEARCH_V2"
MIN_DATES = 15
RIDGE = 16.0
DISAGREEMENT_POINTS = 50.0  # registered exploratory diagnostic, not an eligibility gate


def stamp(value):
    if not isinstance(value, str):
        raise ValueError("TIMESTAMP_REQUIRED")
    # Python 3.10 does not accept +00 or Z.
    value = re.sub(r'([+-]\d{2})$', r'\1:00', value) if 'T' in value or ' ' in value else value
    if value.endswith('Z'):
        value = value[:-1] + '+00:00'
    out = datetime.fromisoformat(value)
    if out.tzinfo is None:
        raise ValueError("TIMEZONE_REQUIRED")
    return out.astimezone(cal.IST)


def finite(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and isfinite(x)


def anchor(*, expiry, cutoff_ms, futures=None, parity=None, cash=None, prior_close=None):
    """Select a fresh matching-expiry BBO reference; fallback cash nowcast is diagnostic.
    LTP and receipt-only parity never substitute for an executable reference.
    """
    def fresh(row):
        if not isinstance(row, dict):
            return False
        feed, receipt = row.get("feed_ms"), row.get("receipt_ms")
        return all(finite(v) for v in (feed, receipt, cutoff_ms)) and (
            0 <= cutoff_ms-feed <= 90_000 and feed <= receipt <= cutoff_ms)
    def positive(x):
        return finite(x) and x > 0
    out = {"expiry": expiry, "cutoff_ms": cutoff_ms, "authority": "NONE_RESEARCH_ONLY",
           "status": "MISSING_FRESH_ANCHOR", "forward": None, "source": None,
           "parity_gap_points": None, "parity_status": "UNVERIFIED"}
    if (fresh(futures) and futures.get("expiry") == expiry and
            futures.get("source") == "MATCHING_EXPIRY_FUTURES_BBO_MID" and
            positive(futures.get("bid")) and positive(futures.get("ask")) and
            futures["ask"] >= futures["bid"]):
        out.update(status="OK", forward=(futures["bid"]+futures["ask"])/2,
                   source="MATCHING_EXPIRY_FUTURES_BBO_MID")
    elif (fresh(cash) and positive(cash.get("spot")) and isinstance(prior_close, dict)
          and prior_close.get("expiry") == expiry and positive(prior_close.get("spot"))
          and positive(prior_close.get("forward")) and finite(prior_close.get("known_ms"))
          and finite(prior_close.get("close_ms"))
          and prior_close["close_ms"] <= prior_close["known_ms"] < cutoff_ms
          and datetime.fromtimestamp(prior_close["close_ms"]/1000, cal.IST).date()
          < datetime.fromtimestamp(cutoff_ms/1000, cal.IST).date()):
        out.update(status="DIAGNOSTIC_ONLY", forward=prior_close["forward"]*cash["spot"]/prior_close["spot"],
                   source="PRIOR_CLOSE_BASIS_CASH_NOWCAST")
    if (out["status"] == "OK" and isinstance(parity, dict) and parity.get("expiry") == expiry
            and positive(parity.get("forward")) and finite(parity.get("receipt_ms"))
            and 0 <= cutoff_ms-parity["receipt_ms"] <= 90_000):
        gap = out["forward"]-parity["forward"]
        out.update(parity_gap_points=gap, parity_status=(
            "FORWARD_DISAGREEMENT_UNVERIFIED" if abs(gap)>DISAGREEMENT_POINTS
            else "WITHIN_DIAGNOSTIC_THRESHOLD"))
    return out


def targets(day, minute, *, last_observed_day, slots=(555,585,615,675,735,795,855,915,930,940),
            calendar=cal.DEFAULT_CALENDAR):
    """Predeclare actual exchange-session targets; do not jump missing capture days.
    Targets beyond the sample endpoint remain unmatured and unissued here.
    """
    day, last = date.fromisoformat(day), date.fromisoformat(last_observed_day)
    if not calendar.is_session(day):
        raise ValueError("ORIGIN_NOT_SESSION")
    for h in (30,60,120):
        if minute+h in slots:
            yield "intraday_"+str(h), day.isoformat(), minute+h
    if minute==930:
        yield "post_close_10", day.isoformat(),940
    if minute in (555,615,795,915,930) and day<last:
        for h in range(1,7):
            d=calendar.next_session(day,h)
            if d>last:
                break
            if h==1 and minute==930:
                yield ("close_open_weekday" if (d-day).days==1 else "close_open_long_gap"),d.isoformat(),555
            yield "session_"+str(h),d.isoformat(),minute


def convert_iv(iv, from_tau, to_tau):
    """Preserve total variance at identical quote/forward/discount, not IV level."""
    if not all(finite(x) and x>0 for x in (iv,from_tau,to_tau)):
        raise ValueError("INVALID_VARIANCE_CLOCK")
    return iv*sqrt(from_tau/to_tau)


def excess_basis(future, cash, rate, tau_calendar):
    if not all(finite(x) for x in (future,cash,rate,tau_calendar)) or min(future,cash)<=0 or not 0<=rate<1 or tau_calendar<0:
        raise ValueError("INVALID_BASIS")
    return log(future/cash)-rate*tau_calendar


def breadth_divergence(members, cash_return, *, cutoff_ms, weight_first_seen_ms):
    """As-of price-drifted weights are supplied by caller. Missing or corporate-action-
    suspect quotes are not imputed. Return-weighted divergence is only diagnostic.
    """
    if not finite(cash_return) or not finite(weight_first_seen_ms) or weight_first_seen_ms>cutoff_ms:
        return None
    total=sum(r["weight"] for r in members if finite(r.get("weight")) and r["weight"]>0)
    if not total:
        return None
    covered=weighted=0.0
    seen=set()
    for r in members:
        key=r.get("key")
        if not key or key in seen: return None
        seen.add(key)
        w,px,ref,feed,rcpt=(r.get(k) for k in ("weight","price","reference","feed_ms","receipt_ms"))
        if not all(finite(v) for v in (w,px,ref,feed,rcpt)) or min(w,px,ref)<=0:
            continue
        if not (0<=cutoff_ms-feed<=90000 and feed<=rcpt<=cutoff_ms) or r.get("corporate_action_suspect"):
            continue
        ret=log(px/ref)
        if abs(ret)>log(1.3): continue  # unusual move: do not silently infer a split
        covered+=w; weighted+=w*ret
    if covered/total<0.90: return None
    return weighted/covered-cash_return


def _training(rows, *, cutoff, expiry, regime, horizon, feature_count):
    cutoff=stamp(cutoff)
    start=datetime.combine(cutoff.date(), datetime.min.time(), cal.IST)
    good=[]
    for r in rows:
        if (r["expiry"],r["regime"],r["horizon"])!=(expiry,regime,horizon): continue
        origin,known,target,label=map(stamp,(r["origin"],r["origin_known"],r["target"],r["target_known"]))
        if not (origin<=known<target<=label<start): continue
        if not (len(r["x"])==feature_count and all(finite(x) for x in r["x"]) and finite(r["y"])): continue
        good.append(r)
    return good


def fit(rows, *, cutoff, expiry, regime, horizon, feature_count, min_dates=MIN_DATES):
    """Zero-centered robust ridge, no free intercept, date-weighted, training-only scaling.
    Separate cohorts by expiry/regime/horizon. Lower min_dates is labelled sensitivity.
    """
    import numpy as np
    tr=_training(rows,cutoff=cutoff,expiry=expiry,regime=regime,horizon=horizon,feature_count=feature_count)
    counts=Counter(stamp(r["origin"]).date() for r in tr)
    result={"version":VERSION,"authority":"NONE_RESEARCH_ONLY","expiry":expiry,"regime":regime,
            "horizon":horizon,"cutoff":cutoff,"dates":len(counts),"rows":len(tr),
            "min_dates":min_dates,"ridge":RIDGE,"status":"ZERO_TILT_INSUFFICIENT_DATES"}
    if len(counts)<min_dates: return result
    x=np.asarray([r["x"] for r in tr],float); y=np.asarray([r["y"] for r in tr],float)
    w=np.array([1/counts[stamp(r["origin"]).date()] for r in tr])
    # No translation of y; intercept-free. Center feature levels using prior-only location.
    center=np.average(x,axis=0,weights=w)
    scale=np.maximum(np.sqrt(np.average((x-center)**2,axis=0,weights=w)),1e-6)
    a=np.clip((x-center)/scale,-3.5,3.5)
    sigma=max(1e-5,float(np.median(np.abs(y))))
    coef=np.zeros(feature_count)
    for _ in range(8):
        rob=w*np.minimum(1.,1.5/np.maximum(np.abs(y-a@coef)/sigma,1e-12))
        coef=np.linalg.solve(a.T@(rob[:,None]*a)+RIDGE*np.eye(feature_count),a.T@(rob*y))
    result.update(status="FIT_RESEARCH_ONLY" if min_dates>=MIN_DATES else "FIT_EXPLORATORY_SMALL_SAMPLE",
                  center=center.tolist(),scale=scale.tolist(),coef=coef.tolist(),
                  cap=float(np.quantile(np.abs(y),.85)),
                  last_label=max(stamp(r["target_known"]) for r in tr).isoformat())
    return result


def predict(model, features):
    import numpy as np
    if "coef" not in model or len(features)!=len(model["coef"]) or not all(finite(x) for x in features):
        return 0.0
    x=np.clip((np.array(features)-model["center"])/model["scale"],-3.5,3.5)
    return float(np.clip(x@model["coef"],-model["cap"],model["cap"]))


def calibrated_scale(rows, *, cutoff, expiry, regime, horizon, min_dates=MIN_DATES):
    """Shrink realized / implied variance ratio toward 1; one mean per distinct date."""
    tr=_training(rows,cutoff=cutoff,expiry=expiry,regime=regime,horizon=horizon,feature_count=0)
    days={}
    for r in tr:
        iv,dt=r.get("origin_iv"),r.get("variance_dt")
        if not all(finite(x) and x>0 for x in (iv,dt)): continue
        days.setdefault(stamp(r["origin"]).date(),[]).append(r["y"]**2/(iv**2*dt))
    if len(days)<min_dates: return {"k":1.0,"days":len(days),"status":"IV_IMPLIED_FALLBACK"}
    ratio=(10+sum(sum(v)/len(v) for v in days.values()))/(10+len(days))
    return {"k":sqrt(ratio),"days":len(days),"status":"RESEARCH_ONLY"}


def joint_draws(rows, *, cutoff, expiry, regime, horizon, tilt, scale, min_dates=MIN_DATES):
    """Empirical paired deviations; keep joint forward/IV dependence, not assumed sign."""
    tr=_training(rows,cutoff=cutoff,expiry=expiry,regime=regime,horizon=horizon,feature_count=0)
    tr=[r for r in tr if finite(r.get("iv_log_change"))]
    counts=Counter(stamp(r["origin"]).date() for r in tr)
    if len(counts)<min_dates: return {"status":"INSUFFICIENT_PAIRED_DATES","draws":[]}
    if not finite(tilt) or not finite(scale) or scale<=0: raise ValueError("INVALID_SCALE_OR_TILT")
    w=[1/(len(counts)*counts[stamp(r["origin"]).date()]) for r in tr]
    mean=sum(a*r["y"] for a,r in zip(w,tr))
    sd=sqrt(sum(a*(r["y"]-mean)**2 for a,r in zip(w,tr)))
    if sd<=0: return {"status":"ZERO_EMPIRICAL_VARIANCE","draws":[]}
    return {"status":"RESEARCH_ONLY","days":len(counts),"draws":[
        {"return":tilt+scale*(r["y"]-mean)/sd,"iv_log_change":r["iv_log_change"],"weight":a}
        for a,r in zip(w,tr)]}


def reprice_joint(forward, strikes, smile, *, tau_trading, discount, draws, forecast_strikes=None):
    """Joint repricing from a shared smile in relative log-moneyness.
    Refuse unquoted wings and any scenario that violates vertical/convexity bounds.
    No residual price adjustments, no extrapolation, no marginal-leg netting.
    """
    from bisect import bisect_right
    ks=list(strikes); sm=list(smile)
    if (len(ks)<3 or len(ks)!=len(sm) or not all(finite(x) and x>0 for x in ks+sm)
        or any(a>=b for a,b in zip(ks,ks[1:]))):
        raise ValueError("INVALID_SMILE")
    if not all(finite(x) and x>0 for x in (forward,tau_trading,discount)) or discount>1:
        raise ValueError("INVALID_ANCHOR_OR_CLOCK")
    grid=[log(k/forward) for k in ks]
    targets=ks if forecast_strikes is None else list(forecast_strikes)
    if len(targets)<3 or not all(finite(x) and x>0 for x in targets) or any(a>=b for a,b in zip(targets,targets[1:])):
        raise ValueError("INVALID_FORECAST_STRIKES")
    if (not draws or not all(finite(d.get("weight")) and d["weight"]>=0 and
                            finite(d.get("return")) and finite(d.get("iv_log_change")) for d in draws)
        or abs(sum(d["weight"] for d in draws)-1)>1e-8):
        raise ValueError("INVALID_WEIGHT_OR_DRAW")
    def interp(x):
        if x<=grid[0]: return sm[0]
        if x>=grid[-1]: return sm[-1]
        i=bisect_right(grid,x)-1
        return sm[i]+(sm[i+1]-sm[i])*(x-grid[i])/(grid[i+1]-grid[i])
    out=[]
    for s in draws:
        f=forward*exp(s["return"])
        support=[(k,log(k/f)) for k in targets if grid[0]-1e-12<=log(k/f)<=grid[-1]+1e-12]
        if len(support)<3: return {"status":"INSUFFICIENT_SMILE_SUPPORT","scenarios":[]}
        k=[a for a,_ in support]
        iv=[interp(x)*exp(s["iv_log_change"]) for _,x in support]
        ce=[premium.black76(f,a,tau_trading,v,"CE",discount) for a,v in zip(k,iv)]
        pe=[c-discount*(f-a) for a,c in zip(k,ce)]
        slope=[(b-a)/(kb-ka) for a,b,ka,kb in zip(ce,ce[1:],k,k[1:])]
        if min(pe)<-1e-7 or min(slope)<-discount-1e-7 or max(slope)>1e-7 or min(b-a for a,b in zip(slope,slope[1:]))<-1e-7:
            return {"status":"SCENARIO_SURFACE_INFEASIBLE","scenarios":[]}
        out.append({"forward":f,"strikes":k,"ce":ce,"pe":pe,"weight":s["weight"]})
    # Keep exactly the common supported strikes across draws.
    common=set(out[0]["strikes"]).intersection(*(set(s["strikes"]) for s in out))
    if len(common)<3: return {"status":"INSUFFICIENT_COMMON_SMILE_SUPPORT","scenarios":[]}
    for s in out:
        idx=[i for i,k in enumerate(s["strikes"]) if k in common]
        for key in ("strikes","ce","pe"): s[key]=[s[key][i] for i in idx]
    result={"status":"RESEARCH_ONLY","scenarios":out}
    if forecast_strikes is not None:
        result.update(requested_strikes=list(targets),unsupported_strikes=[float(k) for k in targets if k not in common])
    return result


def rollover_preflight(*, year=2027, authorities=None):
    """Staging readiness only; no extension of covered years or live schedule.
    Inputs are reviewed source receipts, not guessed dates. No authority is granted
    by this check; exact calendar/fee/lot patches still require owner review.
    """
    if year!=2027: raise ValueError("UNREGISTERED_ROLLOVER_YEAR")
    required=("nse_fo_holidays","nse_derivative_sessions","dated_fees","dated_contract_lots")
    authorities=authorities or {}
    missing=[]
    for name in required:
        r=authorities.get(name)
        if not isinstance(r,dict) or r.get("verified_year")!=year or not isinstance(r.get("source_url"),str) or not r["source_url"].startswith("https://") or not isinstance(r.get("sha256"),str) or not re.fullmatch("[0-9a-f]{64}",r["sha256"]) or r.get("reviewed") is not True:
            missing.append(name)
    return {"year":year,"status":"MISSING_VERIFIED_AUTHORITY" if missing else "READY_FOR_SEPARATE_REVIEW_NOT_ACTIVATED",
            "missing":missing,"covered_years":list(cal.COVERED_YEARS),"authority":"NONE_RESEARCH_ONLY"}
