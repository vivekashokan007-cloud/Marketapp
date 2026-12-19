"""Isolated post-cash-close, pre-derivatives-close research model.

Use exact matching-expiry synchronized option/futures seals. Total implied
variance w=IV²*tau is inferred from the simultaneous observed books; model
direct paired log-forward and log-w changes for EACH entry slot/target cohort,
not a fabricated extension of the cash variance clock. Discount uses dated
calendar time. No active recommendation, fit publication, or execution authority.
The caller must independently verify restored owner archive provenance; seal
hash/issued clock alone is not proof of server availability.
"""
from collections import Counter
import hashlib
import json
import math
import bnf_market_state_v1 as market
import ev_v12_calendar as cal
import bnf_shadow_labels_v1 as labels
import bnf_shadow_causal_v1 as causal
import bnf_origin_smile_review_v2 as smile

VERSION = "BNF_LATE_TOTAL_VARIANCE_EMPIRICAL_V1"
AUTHORITY = "RESEARCH_ONLY_NOT_ADMISSION"
MIN_DATES = 15
MAX_DRAWS = 512
TARGET_WINDOW_MS = 60_000


def _ms(t):
    return market.ist_to_ms(t)


def _day(ms):
    return market.ms_to_ist(ms).date().isoformat()


def _late_slot(ms, expiry, calendar):
    t = market.ms_to_ist(ms)
    if not calendar.is_session(t.date()) or not calendar.is_session(expiry) or t.date() >= cal._d(expiry):
        raise ValueError("LATE_EXPIRY_OR_SESSION_UNAVAILABLE")
    close, _ = cal.derivative_close_s(t.date(), expiry)
    tod = t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1e6
    if not cal.SESSION_CLOSE_S <= tod < close:
        raise ValueError("OUTSIDE_NONEXPIRING_LATE_SESSION")
    return (t.hour*60+t.minute)//5


def targets(origin_ms, expiry, calendar=cal.DEFAULT_CALENDAR):
    """Registered target windows, independently fitted, never scaled from 60m.
    Last tradable scheduled five-minute mark only if still in the future; next opening and 1–4 subsequent
    sessions at the corresponding late slot, before contract cessation.
    Missing calendar is explicit (does not invent 2027 holidays)."""
    try:
        band = _late_slot(origin_ms, expiry, calendar)
        t = market.ms_to_ist(origin_ms)
        close, rule=cal.derivative_close_s(t.date(),expiry)
        last_trade_minute = close//60-5
        days = {"remaining_session": t.replace(hour=last_trade_minute//60,minute=last_trade_minute%60,second=0,microsecond=0)}
        day = t.date()
        for n in range(1,5):
            try:
                day = calendar.next_session(day)
            except cal.CalendarUnavailable:
                break
            if day >= cal._d(expiry):
                break
            if n == 1:
                days["next_open_30m"] = t.replace(year=day.year,month=day.month,day=day.day,hour=9,minute=45,second=0,microsecond=0)
            mins=band*5
            days["sessions_%d"%n]=t.replace(year=day.year,month=day.month,day=day.day,hour=mins//60,minute=mins%60,second=0,microsecond=0)
        out={}
        for name, target in days.items():
            close,_=cal.derivative_close_s(target.date(),expiry)
            end=target.hour*3600+target.minute*60
            if origin_ms<_ms(target) and target.date()<cal._d(expiry) and end+60<=close:
                out[name]=_ms(target)
        return {"status":"RESEARCH_TARGETS_ONLY","band":band,"regime":rule,"targets":out}
    except (ValueError,TypeError,OverflowError,cal.CalendarUnavailable) as exc:
        return {"status":"REFUSED","reason":str(exc),"targets":{}}


def _scale(surface, target_ms, draws):
    """Use calendar-time tau only as Black parameterization; empirical w
    already contains the variance change, so no double counting decay."""
    expiry=surface["forward"]["expiry"]
    tau=(market.expiry_close(expiry)-market.ms_to_ist(target_ms)).total_seconds()/(365*86400)
    old=surface["tau_trading"]
    if not math.isfinite(tau) or tau<=0 or not labels.finite(old) or old<=0:
        raise ValueError("TARGET_TAU_INVALID")
    rate=surface["rate"]
    if not labels.finite(rate):
        raise ValueError("DATED_RATE_INVALID")
    df=math.exp(-rate*tau)
    base=0.5*math.log(old/tau)
    actual=[dict(return_=d["return"],iv_log_change=base+0.5*d["log_w_change"],weight=d["weight"]) for d in draws]
    actual=[{"return":d["return_"],"iv_log_change":d["iv_log_change"],"weight":d["weight"]} for d in actual]
    return smile.reprice_origin_surface(surface,surface["origin_selected_strikes"],tau_trading=tau,discount=df,draws=actual)


def baselines(surface, origin_ms, issued_ms, calendar=cal.DEFAULT_CALENDAR):
    """Seal prospective unchanged-forward/total-variance controls even when no
    qualified empirical fit exists. No production pricing authority."""
    p=targets(origin_ms,surface["forward"]["expiry"],calendar)
    out={"version":VERSION,"authority":AUTHORITY,"status":"LATE_RESEARCH_ONLY",
         "model":"UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL","fit_status":"UNQUALIFIED",
         "origin_ms":origin_ms,"issued_ms":issued_ms,"targets":{}}
    for name,target in p["targets"].items():
        if not origin_ms<=issued_ms<target:
            continue
        try:
            result=_scale(surface,target,[{"return":0.,"log_w_change":0.,"weight":1.}])
        except (KeyError,ValueError,OverflowError,TypeError):
            result={"status":"REPRICE_REFUSED","scenarios":[]}
        out["targets"][name]={"target_ms":target,"repricing":result}
    if not out["targets"]:
        out.update(status="LATE_TARGETS_UNAVAILABLE",reason=p.get("reason","NO_FUTURE_TARGET"))
    return out


def _base(doc):
    b=labels._origin(doc)
    if b is None:
        return None
    a=causal._anchor(b[2])
    if a is None or b[2]["forward"].get("source")!="MATCHING_EXPIRY_FUTURES_BBO_MID":
        return None
    try:
        w=a[2]**2*b[2]["tau_trading"]
        if not labels.finite(w) or w<=0:
            return None
        return b[0],b[1],b[2],a[0],a[1],w
    except (TypeError,ValueError,KeyError,OverflowError):
        return None


def maturity(origin, pool, horizon, *, asof_ms, calendar=cal.DEFAULT_CALENDAR):
    """First eligible complete *whole* seal in target window; no later
    target shopping. Exact pair denominator and futures token preserved."""
    a=_base(origin)
    if a is None:
        return {"status":"ORIGIN_INVALID"}
    p=targets(a[0],origin["expiry"],calendar)
    target=p["targets"].get(horizon)
    if target is None or a[1]>=target or asof_ms<target+TARGET_WINDOW_MS:
        return {"status":"TARGET_UNAVAILABLE_OR_NOT_MATURE"}
    candidates=[]
    for d in pool:
        b=labels._origin(d)
        if (b and d.get("owner_id")==origin.get("owner_id") and d.get("expiry")==origin.get("expiry")
                and target<=b[0]<target+TARGET_WINDOW_MS and b[1]<=asof_ms):
            candidates.append((b[0],b[1],d["seal_sha256"],d))
    if not candidates:
        return {"status":"TARGET_SEAL_MISSING"}
    d=min(candidates,key=lambda x:x[:3])[3]
    b=_base(d)
    if b is None or a[3]!=b[3]:
        return {"status":"TARGET_FORWARD_INVALID"}
    old=labels.surface_rows(a[2]);new=labels.surface_rows(b[2])
    requested=a[2]["origin_selected_strikes"]
    if sorted(set(requested))!=requested or not 3<=len(requested)<=31:
        return {"status":"ORIGIN_DENOMINATOR_INVALID"}
    pairs=[]
    for k in requested:
        x,y=labels._pair(old.get(k,{})),labels._pair(new.get(k,{}))
        if x and y and x[0]==y[0]:
            pairs.append({"strike":k,"keys":x[0],"origin_books":x[1],"target_books":y[1]})
    if len(pairs)<3:
        return {"status":"INSUFFICIENT_EXACT_PAIRS","requested":len(requested),"matched":len(pairs)}
    ret=math.log(b[4]/a[4]);dw=math.log(b[5]/a[5])
    if not all(labels.finite(x) for x in (ret,dw)):
        return {"status":"NONFINITE_LABEL"}
    return {"status":"MATURED_RESEARCH_ONLY","owner":origin["owner_id"],"expiry":origin["expiry"],
            "origin_sha256":origin["seal_sha256"],"target_sha256":d["seal_sha256"],"forward_key":a[3],
            "origin_ms":a[0],"known_ms":max(target+TARGET_WINDOW_MS,b[1]),"day":_day(a[0]),
            "band":p["band"],"regime":p["regime"],"horizon":horizon,"return":ret,"log_w_change":dw,
            "expected_pairs":len(requested),"matched_pairs":len(pairs),"pairs":pairs}


def _dte_band(day, expiry):
    days = (cal._d(expiry)-cal._d(day)).days
    if days <= 0:
        return None
    return next((name for upper,name in ((7,"1_7"),(15,"8_15"),(31,"16_31"),(62,"32_62")) if days<=upper), "63_PLUS")


DTE_REVIEW_VERSION = "bnf_late_dte_heldout_expiry_review_v1"


def fit(origin, horizon, observations, calendar=cal.DEFAULT_CALENDAR, *, heldout_dte_review=False):
    a=_base(origin)
    if a is None:
        return {"status":"ORIGIN_INVALID"}
    p=targets(a[0],origin["expiry"],calendar)
    if horizon not in p["targets"]:
        return {"status":"TARGET_UNAVAILABLE"}
    rows={}
    day=_day(a[0])
    dte_band = _dte_band(day,origin["expiry"])
    def cohort_matches(x):
        if not heldout_dte_review:
            return x.get("expiry")==origin["expiry"] and x.get("forward_key")==a[3]
        try:
            return (x.get("expiry") != origin["expiry"] and isinstance(x.get("forward_key"),str)
                    and x["forward_key"] != a[3] and dte_band is not None
                    and _dte_band(x["day"],x["expiry"]) == dte_band)
        except (TypeError,ValueError,KeyError):
            return False
    for x in observations:
        if (x.get("status")=="MATURED_RESEARCH_ONLY" and x.get("owner")==origin["owner_id"]
            and cohort_matches(x) and x.get("horizon")==horizon
            and x.get("band")==p["band"] and x.get("regime")==p["regime"] and type(x.get("origin_ms")) is int and type(x.get("known_ms")) is int
            and x["day"]==_day(x["origin_ms"]) and x["day"]<day and _day(x["known_ms"])<day
            and x["origin_ms"]<x["known_ms"]<a[0] and x.get("matched_pairs",0)>=3
            and all(labels.finite(x.get(k)) for k in ("return","log_w_change"))):
            registered=targets(x["origin_ms"],x["expiry"],calendar)
            t=registered["targets"].get(horizon)
            if registered.get("band")!=p["band"] or registered.get("regime")!=p["regime"] or t is None or x["known_ms"]<t+TARGET_WINDOW_MS:
                continue
            key=x["origin_sha256"]
            if key in rows and rows[key]!=x:
                return {"status":"TRAINING_IDENTITY_CONFLICT"}
            rows[key]=x
    ordered=sorted(rows.values(),key=lambda x:(x["origin_ms"],x["origin_sha256"]))
    dates=Counter(x["day"] for x in ordered)
    out={"version":VERSION,"authority":AUTHORITY,"status":"INSUFFICIENT_PRIOR_DATES","origin_sha256":origin["seal_sha256"],
         "horizon":horizon,"target_ms":p["targets"][horizon],"training_dates":len(dates),"training_rows":len(ordered)}
    version = DTE_REVIEW_VERSION if heldout_dte_review else VERSION
    if heldout_dte_review:
        out.update(version=version,heldout_expiry=origin["expiry"],dte_band=dte_band,
                   training_expiries=sorted({x["expiry"] for x in ordered}))
    if len(dates)<MIN_DATES:
        return out
    if heldout_dte_review and len(out["training_expiries"])<2:
        return dict(out,status="INSUFFICIENT_TRAINING_EXPIRIES")
    if len(ordered)>MAX_DRAWS:
        return dict(out,status="DRAW_LIMIT")
    draws=[{k:x[k] for k in ("return","log_w_change")} | {"weight":1/(len(dates)*dates[x["day"]])} for x in ordered]
    digest=hashlib.sha256(json.dumps([version,origin["seal_sha256"],horizon,ordered],sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
    return dict(out,status="FIT_RESEARCH_ONLY",draws=draws,model_sha256=digest,last_known_ms=max(x["known_ms"] for x in ordered))


def project(origin, fitted, calendar=cal.DEFAULT_CALENDAR):
    if fitted.get("status")!="FIT_RESEARCH_ONLY" or fitted.get("origin_sha256")!=origin.get("seal_sha256"):
        return {"status":"FIT_UNAVAILABLE","scenarios":[]}
    a=_base(origin)
    if not a:
        return {"status":"ORIGIN_INVALID","scenarios":[]}
    p=targets(a[0],origin["expiry"],calendar)
    if p["targets"].get(fitted.get("horizon"))!=fitted.get("target_ms"):
        return {"status":"TARGET_MISMATCH","scenarios":[]}
    try:
        return dict(_scale(a[2],fitted["target_ms"],fitted["draws"]),authority=AUTHORITY,model_sha256=fitted["model_sha256"])
    except (KeyError,ValueError,OverflowError,TypeError):
        return {"status":"REPRICE_REFUSED","scenarios":[]}


def score(label, projection, baseline):
    """Paired held-out marks, never an executable return or admission result."""
    arms=(projection.get("scenarios",[]),baseline.get("scenarios",[]))
    shared=set.intersection(*(set(s["strikes"]) for scenarios in arms for s in scenarios)) if all(arms) else set()
    rows=[]
    for pair in label.get("pairs",[]):
        k=pair["strike"]
        if k not in shared:
            continue
        for i,side in enumerate(("ce","pe")):
            actual=pair["target_books"][i]["mid"]
            values=[(s[side][s["strikes"].index(k)],s["weight"]) for s in arms[0]]
            lo,mid,hi=(causal._quantile(values,q) for q in (.1,.5,.9))
            baseline_mid=causal._quantile([(s[side][s["strikes"].index(k)],s["weight"]) for s in arms[1]],.5)
            rows.append({"strike":k,"side":side,"actual":actual,"p10":lo,"median":mid,"p90":hi,
                         "abs_error":abs(mid-actual),"baseline_abs_error":abs(baseline_mid-actual),
                         "unchanged_mid_abs_error":abs(pair["origin_books"][i]["mid"]-actual),
                         "covered":lo<=actual<=hi,"winkler":hi-lo+10*max(lo-actual,actual-hi,0)})
    return {"expected_pairs":label.get("expected_pairs",0),"matched_pairs":label.get("matched_pairs",0),
            "common_scored_pairs":len(rows)//2,"rows":rows,"execution_claim":"NONE_MARKS_NOT_FILLS"}
