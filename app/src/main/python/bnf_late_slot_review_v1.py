"""Automatic, non-admitting post-cash-close research marks from the exact
primary poll plus dedicated same-batch derivatives receipts.
Never uses a cash index price, adjacent futures expiry, unsealed quote or a
fabricated empirical fit. No trades/candidates/fees/probability claims.
"""
import copy, hashlib, json, re
import bnf_market_state_v1 as market
import bnf_origin_smile_review_v2 as smile
import bnf_late_session_forecast_v1 as late
import ev_v12_calendar as cal

SCHEMA="mr.bnf.late_slot_research.v1"
AUTHORITY="RESEARCH_ONLY_NOT_ADMISSION"
MODEL="UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL"
MAX_EXPIRIES=4
MAX_MARKS=4*62*6  # four independently captured expiry plans, registered max 6 targets each

def _sha(x):
    return hashlib.sha256(json.dumps(x,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()

def _normal(row):
    c=market.normalize_capture(row["meta"],row["body"])
    if not isinstance(c["sha256"],str) or re.fullmatch("[0-9a-f]{64}",c["sha256"]) is None:
        raise ValueError("RAW_CAPTURE_HASH_UNAVAILABLE")
    return c

def _base(now):
    return dict(schema=SCHEMA,authority=AUTHORITY,model=MODEL,fit_status="UNQUALIFIED",
                origin_ms=now,completed_ms=now,status="NO_BASELINE_GENERATED",
                expiries={},reason="LATE_SYNCHRONIZED_RECEIPT_MISSING")

def evaluate(late_input, settings, now_ms, *, checkpoint=lambda _:None, surface_sink=None):
    t=market.ms_to_ist(now_ms); minute=t.hour*60+t.minute
    if not 15*60+30<=minute<15*60+45:
        return None
    result=_base(now_ms)
    try:
        if not cal.DEFAULT_CALENDAR.is_session(t.date()):
            return dict(result,reason="NON_SESSION")
        if minute*60>=cal.derivative_close_s(t.date(),None)[0]:
            return None
    except (ValueError,cal.CalendarUnavailable):
        return dict(result,reason="SESSION_AUTHORITY_UNAVAILABLE")
    if not late_input:
        return result
    rate,prov,known=(settings.get(k) for k in ("rate","rate_provenance","rate_known_ms"))
    if (not late.labels.finite(rate) or not 0<=rate<1 or not isinstance(prov,str) or not prov.strip()
        or type(known)is not int or not 0<known<=now_ms):
        return dict(result,reason="DATED_RATE_UNAVAILABLE")
    try:
        checkpoint("late_research_inputs")
        listing,context=(_normal(late_input[k]) for k in ("listing","context"))
        # Exactly one latest dated reference. Never choose an older master
        # because its identity happens to make a forecast possible.
        refs=sorted((_normal(r) for r in late_input["refs"]),key=lambda r:r["receipt_ms"])
        refs=[r for r in refs if r["receipt_ms"]<=context["receipt_ms"]]
        if not refs or refs[-1]["body"].get("day")!=t.date().isoformat():
            return dict(result,reason="DATED_REFERENCE_UNAVAILABLE")
        ref=refs[-1]
        # Tied but conflicting master clocks have no unique provenance.
        if sum(r["receipt_ms"]==ref["receipt_ms"] for r in refs)!=1:
            return dict(result,reason="REFERENCE_IDENTITY_AMBIGUOUS")
        bound=[ref,listing,context]
        master=market.option_master(bound,context["receipt_ms"])
        fs=market.futures_master_rows(bound,context["receipt_ms"])
        expiries=sorted({r["expiry"] for r in master.values() if r["expiry"]>=t.date().isoformat()})
    except (KeyError,TypeError,ValueError,market.StateRefused):
        return dict(result,reason="LATE_REFERENCE_OR_LISTING_INVALID")
    result["reason"]="NO_SUPPORTED_EXPIRY_TARGET"
    anchors={}; pre={}
    for expiry in expiries[:MAX_EXPIRIES]:
        checkpoint("late_research_anchor")
        p=late.targets(now_ms,expiry)
        if p["status"]=="REFUSED": pre[expiry]=p.get("reason","SESSION_OR_EXPIRY_UNAVAILABLE"); continue
        try:
            fid=market.futures_identity(fs,expiry,context["receipt_ms"])
            anchors[expiry]=dict(market.exec_quote([context],fid["instrument_key"],now_ms,max_rel_spread=.01),expiry=expiry)
        except market.StateRefused as e:
            pre[expiry]=str(e)
    plans=smile.plan_same_batch(master,fs,context["receipt_ms"],anchors,checkpoint=checkpoint)
    for expiry in expiries:
        checkpoint("late_research_expiry")
        e={"status":"REFUSED","targets":{}}
        result["expiries"][expiry]=e
        if expiry not in expiries[:MAX_EXPIRIES]:
            e["reason"]="BOUNDED_EXPIRY_PLAN_OMITTED"; continue
        if expiry in pre:
            e["reason"]=pre[expiry]; continue
        plan=plans.get(expiry,{})
        if plan.get("status")!="REQUEST_PLAN_ONLY":
            e["reason"]=plan.get("reason","SYNCHRONIZED_PLAN_UNAVAILABLE"); continue
        row=late_input["batches"].get(expiry)
        if row is None:
            e["reason"]=late_input.get("receipt_failures",{}).get(expiry,"LATE_SYNCHRONIZED_RECEIPT_MISSING"); continue
        try:
            batch=_normal(row); origin=batch["receipt_ms"]
            if (not context["receipt_ms"]<=batch["request_started_ms"]<=origin<=now_ms or
                now_ms-origin>90_000 or late._late_slot(origin,expiry,cal.DEFAULT_CALENDAR)!=late._late_slot(now_ms,expiry,cal.DEFAULT_CALENDAR)):
                raise ValueError("LATE_ORIGIN_CLOCK_OR_SLOT")
            # The raw request URL must bind the exact recomputed plan, not
            # a same-looking set of returned instruments from another request.
            from urllib.parse import urlsplit,parse_qs
            u=urlsplit(batch["url"])
            keys=parse_qs(u.query).get("instrument_key",[])
            if (u.scheme!="https" or u.hostname!="api.upstox.com" or u.path!="/v3/market-quote/quotes"
                or len(keys)!=1 or keys[0].split(",")!=plan["instrument_keys"]):
                raise ValueError("LATE_REQUEST_PLAN_MISMATCH")
            tok=[q.get("instrument_token") for q in batch["body"]["data"].values()]
            if len(tok)!=len(set(tok)) or not set(tok).issubset(plan["instrument_keys"]):
                raise ValueError("LATE_BATCH_TOKEN_MISMATCH")
            if known>origin:
                raise ValueError("RATE_NOT_KNOWN_AT_ORIGIN")
            s=smile.build([ref,listing,batch],origin,rate=rate,rate_provenance=prov,rate_known_ms=known,
                          receipt_ids=[listing["capture_id"],batch["capture_id"]],fixed_plan=plan,checkpoint=checkpoint)
            surface=s.get("expiries",{}).get(expiry,{})
            if surface.get("status")!="RESEARCH_ONLY":
                e.update(reason=surface.get("status",s["status"]),pair_refusals=surface.get("refusals",{}));continue
            baseline=late.baselines(surface,origin,now_ms)
            e.update(capture_id=batch["capture_id"],capture_sha256=batch["sha256"],origin_ms=origin,
                     reference_id=ref["capture_id"],listing_id=listing["capture_id"],context_id=context["capture_id"],
                     reference_sha256=ref["sha256"],listing_sha256=listing["sha256"],
                     context_sha256=context["sha256"],surface_sha256=_sha(surface),
                     selected_strikes=surface["origin_selected_strikes"],forward_mid=surface["forward"]["mid"],
                     tau_parameter_years=surface["tau_trading"],requested_pairs=len(surface["origin_selected_strikes"]),
                     supported_pairs=surface["n_supported"],pair_refusals=surface["refusals"],rate=rate,
                     rate_provenance=prov,rate_known_ms=known,forward_key=surface["forward"]["instrument_key"])
            by={r["strike"]:r for r in surface["rows"] if r["status"]=="SUPPORTED"}
            for h,v in baseline["targets"].items():
                checkpoint("late_research_target")
                p=v["repricing"]; scenes=p.get("scenarios",[])
                target={"target_ms":v["target_ms"],"status":p.get("status","REPRICE_REFUSED"),"rows":[]}
                e["targets"][h]=target
                if p.get("status")!="RESEARCH_ONLY" or len(scenes)!=1: continue
                scene=scenes[0]
                for k,c,pv in zip(scene["strikes"],scene["ce"],scene["pe"],strict=True):
                    if k not in by or not all(late.labels.finite(x) and x>=0 for x in (c,pv)):
                        raise ValueError("INVALID_NUMERICAL_MARK")
                    pair=by[k]
                    target["rows"].append([k,pair["ce"]["instrument_key"],c,pair["pe"]["instrument_key"],pv])
                if len(target["rows"])<3:
                    target.update(status="INSUFFICIENT_NUMERICAL_PAIRS",rows=[])
            e["status"]="BASELINE_GENERATED" if any(v["rows"] for v in e["targets"].values()) else "REFUSED"
            if e["status"]=="REFUSED":e["reason"]=baseline.get("reason","NO_NUMERICAL_REPRICING")
            # Host replay only: exact derived surface is returned to a private
            # sink, never serialized into the bounded device poll evidence.
            if surface_sink is not None:
                surface_sink[expiry] = s
        except (KeyError,TypeError,ValueError,OverflowError,market.StateRefused) as ex:
            # Do not leave partial numerical results after a failed expiry.
            result["expiries"][expiry]={"status":"REFUSED","reason":str(ex)[:160],"targets":{}}
    return finalize(result,now_ms)

def finalize(result, completed_ms):
    """No target that has already started at issuance counts as a forecast.
    Idempotent; the immutable local poll evidence contains actual marks."""
    r=copy.deepcopy(result)
    r["completed_ms"]=completed_ms
    total=0
    for e in r["expiries"].values():
        for v in e["targets"].values():
            if v["target_ms"]<=completed_ms or completed_ms<r["origin_ms"]:
                v.update(status="TARGET_PASSED_OR_CLOCK_REGRESSED",rows=[])
            total+=2*len(v["rows"])
        if e["status"]=="BASELINE_GENERATED" and not any(v["rows"] for v in e["targets"].values()):
            e.update(status="REFUSED",reason="NO_FUTURE_NUMERICAL_TARGET")
    if total>MAX_MARKS:
        return dict(_base(r["origin_ms"]),completed_ms=completed_ms,reason="LATE_MARK_BOUND_EXCEEDED")
    r["status"]="BASELINE_GENERATED" if total else "NO_BASELINE_GENERATED"
    if total:r["reason"]="EMPIRICAL_FIT_UNQUALIFIED"
    return r

def summary(r):
    by={e:{h:2*len(v["rows"]) for h,v in x["targets"].items() if v["rows"]}
        for e,x in r["expiries"].items()}
    by={e:h for e,h in by.items() if h}
    return dict(schema=SCHEMA,authority=AUTHORITY,model=MODEL,fit_status="UNQUALIFIED",
                status=r["status"],origin_ms=r["origin_ms"],completed_ms=r["completed_ms"],
                projected=sum(sum(h.values()) for h in by.values()),by_expiry_horizon=by,
                research_sha256=_sha(r),reason=r["reason"],
                expiry_refusals={e:x.get("reason") for e,x in r["expiries"].items() if x["status"]!="BASELINE_GENERATED"})
