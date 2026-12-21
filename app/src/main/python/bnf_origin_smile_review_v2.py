"""Origin-only broad BNF IV-surface evidence from existing sealed V3 capture receipts.

Offline/review adapter: not a decision or fill authority. Select the entire bounded
strike window from origin master and futures BBO BEFORE testing quote availability.
Do not replace missing strikes, and do not use a target quote or chain IV.
"""
from collections import Counter
from math import exp, isfinite
import bnf_market_state_v1 as market
import bnf_premium_forecaster_v1 as premium
import paper_broker_snapshot_v1 as broker_clock

SCHEMA = "mr.bnf.origin_smile.review.v2"
MAX_EXPIRIES = 4
MAX_STRIKES = 31
MAX_SPREAD = .10  # exploratory surface, not the stricter admission threshold
MAX_SKEW_MS = 5000
SYNC_CLOCK_POLICY = "RECEIPT_CAUSAL_BROKER_GENERATION_BOUNDED_V1"


def _book(q):
    return {k: q[k] for k in ("instrument_key", "bid", "ask", "bid_qty", "ask_qty",
                              "mid", "capture_id", "times")}


def _iv_band(q, f, k, t, cp, df):
    intrinsic = df*max(f-k if cp=="CE" else k-f, 0)
    upper = df*(f if cp=="CE" else k)
    if not intrinsic < q["ask"] < upper or q["bid"] >= upper:
        raise ValueError("BBO_OUTSIDE_BLACK_BOUNDS")
    low = 0.0 if q["bid"] <= intrinsic else premium.solve_iv(q["bid"],f,k,t,cp,df)
    high = premium.solve_iv(q["ask"],f,k,t,cp,df)
    return low,high


def _shared_iv(ce, pe, f, k, t, df):
    bands = [_iv_band(q,f,k,t,cp,df) for cp,q in (("CE",ce),("PE",pe))]
    low, high = max(x[0] for x in bands),min(x[1] for x in bands)
    if low > high or high <= 0:
        raise ValueError("PAIR_IV_BANDS_DISJOINT")
    # OTM mid is preferred, but only within the two observed bid/ask IV bands.
    cp,q = ("CE",ce) if k >= f else ("PE",pe)
    try:
        iv = min(high,max(low,premium.solve_iv(q["mid"],f,k,t,cp,df)))
    except premium.EvidenceError:
        iv = (low+high)/2
    if iv <= 0: raise ValueError("PAIR_IV_UNAVAILABLE")
    return iv,low,high


def _fresh(q, ftime, cutoff):
    t=q["times"]
    feed, receipt = t["feed_server_ts_ms"],t["http_receipt_ms"]
    return 0 <= cutoff-feed <= 90_000 and feed <= receipt <= cutoff and abs(feed-ftime)<=MAX_SKEW_MS

def _anchor_clock_refusal(q, cutoff):
    """Explain the existing strict anchor rule without relaxing its clock limits."""
    times=q["times"]
    feed, receipt=times["feed_server_ts_ms"],times["http_receipt_ms"]
    if receipt > cutoff: return "ANCHOR_RECEIPT_AFTER_CUTOFF"
    if feed > cutoff: return "ANCHOR_FEED_AFTER_CUTOFF"
    if feed > receipt: return "ANCHOR_FEED_AFTER_RECEIPT"
    if cutoff-feed > 90_000: return "ANCHOR_FEED_TOO_OLD"
    return None


def _sync_clock_refusal(q, cutoff):
    """Separate native receipt causality from broker server generation time.

    Never correct a recorded timestamp or infer exchange event time. Reuse the
    accepted broker-snapshot clock envelope, with an additional strict causal
    native receipt and receipt-age check. Historical multi-batch review keeps
    its old stricter clock policy; this is for dedicated synchronized batches.
    """
    t=q.get("times",{})
    began, receipt, feed=(t.get(k) for k in
        ("http_request_started_ms","http_receipt_ms","feed_server_ts_ms"))
    if any(type(x) is not int or x<=0 for x in (began,receipt,feed,cutoff)):
        return "SYNC_CLOCK_MISSING_OR_INVALID"
    if began>receipt or receipt>cutoff:
        return "SYNC_NATIVE_RECEIPT_NOT_CAUSAL"
    if receipt-began>broker_clock.MAX_LATENCY_MS:
        return "SYNC_REQUEST_LATENCY_EXCEEDED"
    tolerance=broker_clock.FUTURE_SKEW_S*1000
    if not began-tolerance<=feed<=receipt+tolerance:
        return "SYNC_BROKER_GENERATION_OUTSIDE_REQUEST_SKEW"
    max_age=broker_clock.MAX_AGE_S*1000
    if cutoff-receipt>max_age or cutoff-feed>max_age:
        return "SYNC_SNAPSHOT_STALE"
    return None


def _sync_fresh(q, ftime, cutoff):
    return (_sync_clock_refusal(q,cutoff) is None and
            abs(q["times"]["feed_server_ts_ms"]-ftime)<=MAX_SKEW_MS)


def build_from_device(files_dir, receipt, cutoff_ms, *, rate, rate_provenance, rate_known_ms):
    """Use the same receipt/byte-hash validator as the actual Paper poll."""
    import bnf_device_captures_v1 as device
    import bnf_paper_entry_v1 as entry
    cap=entry._decision_captures(device.read_records(files_dir,cutoff_ms),receipt,cutoff_ms)
    if cap.get("capture_status") != "READY":
        return {"schema":SCHEMA,"authority":"NONE_RESEARCH_ONLY","cutoff_ms":cutoff_ms,
                "status":cap.get("capture_status"),"expiries":{}}
    captures=[market.normalize_capture(r["meta"],r["body"]) for r in cap["records"]]
    return build(captures,cutoff_ms,rate=rate,rate_provenance=rate_provenance,
                 rate_known_ms=rate_known_ms,receipt_ids=cap["capture_ids"])


def build(captures, cutoff_ms, *, rate, rate_provenance, rate_known_ms, receipt_ids, fixed_plan=None,
          checkpoint=None):
    """Construct fixed, bounded origin-only support for each exact expiry.
    Caller must supply an already verified decision receipt; no target argument exists.
    All listed rows and refusals inside the origin window remain visible.
    """
    if checkpoint is not None: checkpoint("surface_start")
    out={"schema":SCHEMA,"authority":"NONE_RESEARCH_ONLY","cutoff_ms":cutoff_ms,
         "status":"RESEARCH_ONLY","expiries":{},"receipt_ids":list(receipt_ids)}
    # This is an explicit, versioned policy for the new same-batch experiment.
    # Do not change historical multi-batch cohort eligibility.
    fresh=_sync_fresh if fixed_plan is not None else _fresh
    if fixed_plan is not None:
        out["clock_policy"]=SYNC_CLOCK_POLICY
    if (not isinstance(rate,(float,int)) or isinstance(rate,bool) or not isfinite(rate) or not 0<=rate<1
        or not isinstance(rate_provenance,str) or not rate_provenance.strip()
        or type(rate_known_ms) is not int or not 0<rate_known_ms<=cutoff_ms):
        return dict(out,status="DATED_RATE_UNAVAILABLE")
    if len(receipt_ids)<(2 if fixed_plan is not None else 3) or len(set(receipt_ids))!=len(receipt_ids):
        return dict(out,status="CAPTURE_MISMATCH")
    selected=[c for c in captures if c["capture_id"] in receipt_ids and c["receipt_ms"]<=cutoff_ms]
    if len(selected)!=len(receipt_ids) or len({c["capture_id"] for c in selected})!=len(receipt_ids):
        return dict(out,status="CAPTURE_MISMATCH")
    by_id={c["capture_id"]:c for c in selected}
    if (by_id[receipt_ids[0]]["endpoint"]!="/v2/option/contract" or
        any(by_id[x]["endpoint"]!="/v3/market-quote/quotes" for x in receipt_ids[1:])):
        return dict(out,status="CAPTURE_MISMATCH")
    # Never use V3 rows outside the exact receipt, including later supplemental requests.
    refs=[c for c in captures if c["endpoint"]=="/instrument-master" and c["receipt_ms"]<=cutoff_ms]
    bound=selected+refs
    try: master=market.option_master(bound,cutoff_ms)
    except market.StateRefused as exc: return dict(out,status=str(exc))
    expiries=sorted({m["expiry"] for m in master.values() if m["expiry"]>=market.ms_to_ist(cutoff_ms).date().isoformat()})
    out["omitted_expiries"]=expiries[MAX_EXPIRIES:] if fixed_plan is None else [e for e in expiries if e!=fixed_plan["expiry"]]
    for expiry in (expiries[:MAX_EXPIRIES] if fixed_plan is None else [e for e in expiries if e==fixed_plan["expiry"]]):
        if checkpoint is not None: checkpoint("surface_expiry")
        e={"status":"RESEARCH_ONLY","rows":[]}
        out["expiries"][expiry]=e
        ident=None
        try:
            ident=market.futures_identity(market.futures_master_rows(bound,cutoff_ms),expiry,cutoff_ms)
            q=market.exec_quote(bound,ident["instrument_key"],cutoff_ms,max_rel_spread=.01)
            f,ftime=q["mid"],q["times"]["feed_server_ts_ms"]
            if not fresh(q,ftime,cutoff_ms):
                raise market.StateRefused((_sync_clock_refusal(q,cutoff_ms) if fixed_plan is not None else None)
                                          or "FUTURES_TIMES_INVALID")
            e["forward"]={**_book(q),"expiry":expiry,"source":"MATCHING_EXPIRY_FUTURES_BBO_MID",
                          "identity_capture_id":ident["source_capture_id"]}
            tau=market.tau_years(cutoff_ms,expiry)
            calendar_years=(market.expiry_close(expiry)-market.ms_to_ist(cutoff_ms)).total_seconds()/(365*86400)
            if calendar_years<=0: raise market.StateRefused("EXPIRY_CLOCK_INVALID")
            df=exp(-rate*calendar_years)
            e.update(tau_trading=tau,discount=df,rate=rate,rate_provenance=rate_provenance,rate_known_ms=rate_known_ms)
        except (market.StateRefused,ValueError) as exc:
            e["status"]=str(exc); continue
        strikes={}
        for key,m in master.items():
            k=m["strike"]
            if m["expiry"]==expiry and isinstance(k,(float,int)) and isfinite(k) and k>0:
                strikes.setdefault(k,{}).setdefault(m["option_type"],[]).append(key)
        chosen=(sorted(sorted(strikes,key=lambda k:(abs(k-f),k))[:MAX_STRIKES])
                if fixed_plan is None else fixed_plan["selected_strikes"])
        e["listed_strikes"]=len(strikes); e["origin_selected_strikes"]=chosen
        e["master_capture_id"]=by_id[receipt_ids[0]]["capture_id"]
        if fixed_plan is not None: e["request_plan_origin_ms"]=fixed_plan["origin_cutoff_ms"]
        for k in chosen:
            if checkpoint is not None: checkpoint("surface_strike")
            row={"strike":k,"status":"REFUSED","keys":strikes[k]}
            e["rows"].append(row)
            try:
                ks=strikes[k]
                if any(len(ks.get(cp,[]))!=1 for cp in ("CE","PE")):
                    raise ValueError("PAIR_IDENTITY_MISSING_OR_AMBIGUOUS")
                ce,pe=(market.exec_quote(bound,ks[cp][0],cutoff_ms,max_rel_spread=MAX_SPREAD) for cp in ("CE","PE"))
                row.update(ce=_book(ce),pe=_book(pe))
                if not all(fresh(q,ftime,cutoff_ms) for q in (ce,pe)) or abs(ce["times"]["feed_server_ts_ms"]-pe["times"]["feed_server_ts_ms"])>MAX_SKEW_MS:
                    raise ValueError("PAIR_OR_FORWARD_CLOCK_SKEW")
                iv,lo,hi=_shared_iv(ce,pe,f,k,tau,df)
                row.update(status="SUPPORTED",iv=iv,iv_low=lo,iv_high=hi)
            except (market.StateRefused,premium.EvidenceError,ValueError) as exc:
                row["reason"]=str(exc)
        # Preserve gaps rather than joining separated regions with invented IVs.
        segments=[]
        listed=sorted(strikes)
        gaps=[b-a for a,b in zip(listed,listed[1:]) if b>a]
        gap_limit=2*min(gaps) if gaps else 0
        for i,row in enumerate(e["rows"]):
            if row["status"]!="SUPPORTED": continue
            if (i==0 or e["rows"][i-1]["status"]!="SUPPORTED" or
                row["strike"]-e["rows"][i-1]["strike"]>gap_limit): segments.append([])
            segments[-1].append(row["strike"])
        e["contiguous_segments"]=segments
        e["n_supported"]=sum(len(s) for s in segments)
        e["refusals"]=dict(Counter(r["reason"] for r in e["rows"] if r["status"]!="SUPPORTED"))
        if not any(len(s)>=3 and s[0]<=f<=s[-1] for s in segments): e["status"]="NO_ATM_CONTIGUOUS_SUPPORT"
    return out


def plan_same_batch(master, futures_rows, cutoff_ms, anchors, *, checkpoint=None):
    """Pure request planner: origin-known futures anchors only; one BBO batch per exact
    expiry, explicit exclusions. No HTTP request or decision lifecycle side effects.
    Up to 63 distinct numeric keys per request, independent of the full capture.
    """
    plans={}
    for expiry in sorted({m["expiry"] for m in master.values()})[:MAX_EXPIRIES]:
        if checkpoint is not None: checkpoint("plan_expiry")
        try:
            market.tau_years(cutoff_ms,expiry)
            fid=market.futures_identity(futures_rows,expiry,cutoff_ms)
            a=anchors[expiry]
            if a.get("instrument_key")!=fid["instrument_key"] or a.get("expiry")!=expiry:
                raise ValueError("ANCHOR_IDENTITY_MISMATCH")
            f=a["mid"]
            if not isinstance(f,(int,float)) or isinstance(f,bool) or not isfinite(f) or f<=0:
                raise ValueError("ANCHOR_PRICE_INVALID")
            refusal=_sync_clock_refusal(a,cutoff_ms)
            if refusal: raise ValueError(refusal)
            strikes={}
            for key,m in master.items():
                k=m.get("strike")
                if m["expiry"]==expiry and isinstance(k,(int,float)) and isfinite(k) and k>0:
                    strikes.setdefault(k,{}).setdefault(m["option_type"],[]).append(key)
            chosen=sorted(sorted(strikes,key=lambda k:(abs(k-f),k))[:MAX_STRIKES])
            keys=[fid["instrument_key"]]; missing=[]
            for k in chosen:
                pair=strikes[k]
                if any(len(pair.get(cp,[]))!=1 for cp in ("CE","PE")):
                    missing.append(k); continue
                keys.extend(pair[cp][0] for cp in ("CE","PE"))
            if len(keys)!=len(set(keys)) or not all(key.startswith("NSE_FO|") and key.split("|",1)[1].isdigit() for key in keys):
                raise ValueError("INVALID_OR_DUPLICATE_REQUEST_KEY")
            plans[expiry]={"status":"REQUEST_PLAN_ONLY","expiry":expiry,"origin_cutoff_ms":cutoff_ms,
                           "selected_strikes":chosen,"missing_pair_strikes":missing,"instrument_keys":keys,
                           "anchor_capture_id":a["capture_id"],"clock_policy":SYNC_CLOCK_POLICY,
                           "anchor_times":a["times"],
                           "anchor_feed_minus_receipt_ms":a["times"]["feed_server_ts_ms"]-a["times"]["http_receipt_ms"]}
        except (KeyError,TypeError,ValueError) as exc:
            plans[expiry]={"status":"REFUSED","reason":str(exc)}
    return plans


def reprice_origin_surface(origin_expiry, forecast_strikes, *, tau_trading, discount, draws):
    """Only the ATM-containing continuous supported smile may be used; no gaps or
    extrapolation. Report requested but unsupported strikes, never silently substitute."""
    import bnf_forward_research_v2 as research
    if origin_expiry.get("status")!="RESEARCH_ONLY":
        return {"status":"ORIGIN_SURFACE_REFUSED","scenarios":[],"requested_strikes":list(forecast_strikes)}
    f=origin_expiry["forward"]["mid"]
    seg=next((s for s in origin_expiry["contiguous_segments"] if len(s)>=3 and s[0]<=f<=s[-1]),None)
    if seg is None: return {"status":"NO_ATM_CONTIGUOUS_SUPPORT","scenarios":[]}
    iv={r["strike"]:r["iv"] for r in origin_expiry["rows"] if r["status"]=="SUPPORTED"}
    return research.reprice_joint(f,seg,[iv[k] for k in seg],tau_trading=tau_trading,
                                  discount=discount,draws=draws,forecast_strikes=forecast_strikes)


def consume_same_batch(captures, cutoff_ms, *, listing_id, plan, batch_id,
                       rate, rate_provenance, rate_known_ms, checkpoint=None):
    """Consume a single research-only exact-plan V3 receipt, separate from the
    production decision receipt. Recompute the plan as of its original cutoff
    before accepting the batch; validate its requested keys, clock and expiry.
    Capture bodies must first pass raw-byte/HTTP/hash authentication upstream.
    """
    from urllib.parse import parse_qs, urlsplit
    def refused(reason):
        return {"schema":SCHEMA,"status":reason,"authority":"NONE_RESEARCH_ONLY","expiries":{}}
    try:
        if checkpoint is not None: checkpoint("consume_plan")
        before=plan["origin_cutoff_ms"]
        expiry=plan["expiry"]
        if not 0<before<cutoff_ms or plan["status"]!="REQUEST_PLAN_ONLY": return refused("PLAN_CLOCK_INVALID")
        refs=[c for c in captures if c["endpoint"]=="/instrument-master" and c["receipt_ms"]<=before]
        selected={}
        for cid in (listing_id,plan["anchor_capture_id"],batch_id):
            rows=[c for c in captures if c["capture_id"]==cid]
            if len(rows)!=1: return refused("CAPTURE_ID_AMBIGUOUS_OR_MISSING")
            selected[cid]=rows[0]
        listing,anchor,batch=(selected[cid] for cid in (listing_id,plan["anchor_capture_id"],batch_id))
        if (listing["endpoint"]!="/v2/option/contract" or listing["receipt_ms"]>before or
            anchor["endpoint"]!="/v3/market-quote/quotes" or anchor["receipt_ms"]>before or
            batch["endpoint"]!="/v3/market-quote/quotes" or
            not before<=batch["request_started_ms"]<=batch["receipt_ms"]<=cutoff_ms):
            return refused("CAPTURE_CLOCK_OR_ENDPOINT_INVALID")
        old=refs+[listing,anchor]
        fid=market.futures_identity(market.futures_master_rows(old,before),expiry,before)
        aq=market.exec_quote(old,fid["instrument_key"],before,max_rel_spread=.01)
        expected=plan_same_batch(market.option_master(old,before),market.futures_master_rows(old,before),before,
                                 {expiry:dict(aq,expiry=expiry)},checkpoint=checkpoint).get(expiry)
        if expected!=plan: return refused("ORIGIN_PLAN_MISMATCH")
        url=urlsplit(batch.get("url") or "")
        requested=parse_qs(url.query).get("instrument_key",[])
        if (url.scheme!="https" or url.netloc!="api.upstox.com" or url.path!=batch["endpoint"] or
            len(requested)!=1 or requested[0].split(",")!=plan["instrument_keys"]):
            return refused("REQUEST_KEYS_MISMATCH")
        data=batch["body"].get("data")
        if batch["body"].get("status")!="success" or not isinstance(data,dict):
            return refused("BROKER_BATCH_FAILED")
        tokens=[v.get("instrument_token") for v in data.values() if isinstance(v,dict)]
        if len(tokens)!=len(data) or len(tokens)!=len(set(tokens)) or not set(tokens).issubset(plan["instrument_keys"]):
            return refused("BATCH_RESPONSE_IDENTITY_MISMATCH")
        return build(refs+[listing,batch],cutoff_ms,rate=rate,rate_provenance=rate_provenance,
                     rate_known_ms=rate_known_ms,receipt_ids=[listing_id,batch_id],fixed_plan=plan,checkpoint=checkpoint)
    except (KeyError,TypeError,ValueError,AttributeError,OverflowError) as exc:
        return refused("PLAN_OR_BATCH_INVALID:"+str(exc))
