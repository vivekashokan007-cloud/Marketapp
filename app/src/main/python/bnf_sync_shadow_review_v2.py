"""Actual supplemental collector bridge. No Paper authority; no network in Python.
Exact production-origin receipt -> per-expiry request plan -> authenticated raw supplemental
envelope -> synchronized smile -> prospective fixed-horizon *baseline* shadow seal.
No fitted challenger is fabricated when a causal, accepted model is unavailable.
"""
import base64
import hashlib
import json
import time
from math import exp
from pathlib import Path
from uuid import UUID
import bnf_device_captures_v1 as device
import bnf_market_state_v1 as market
import bnf_origin_smile_review_v2 as smile
import bnf_candidate_audit_v2 as audit
import bnf_owner_scope_v1 as scope

SCHEMA="mr.bnf.synchronized_shadow.review.v2"
MAX_BODY=512*1024
HORIZON_MS=30*60*1000
MAX_PLAN_AGE_MS=30_000
AUTHORITY="NONE_RESEARCH_ONLY"
# Do not consume the last 2 MiB of the shared audit queue with optional captures.
SHADOW_TOTAL_CAP=6*1024*1024
MAX_REFERENCE_BODY=8*1024*1024
BRIDGE_WORK_SECONDS=3.5  # below native wait limit, separate from market timestamps


class ShadowWorkStopped(RuntimeError):
    pass


def _checkpoint(permit):
    deadline=time.monotonic()+BRIDGE_WORK_SECONDS
    def check(stage):
        if permit is not None and not permit.shouldContinue():
            raise ShadowWorkStopped("SHADOW_PREEMPTED:"+stage)
        if time.monotonic()>=deadline:
            raise ShadowWorkStopped("SHADOW_WORK_DEADLINE:"+stage)
    return check


def _noop(stage):
    pass


def _json(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),allow_nan=False)


def _owner(files_dir, owner):
    return isinstance(owner,str) and str(UUID(owner))==owner and scope.current_owner(files_dir)==owner


def _records(files_dir, cutoff, ids, endpoints=None, *, check=_noop):
    if ids is None: raise ValueError("SHADOW_EXACT_IDS_REQUIRED")
    return device.read_records(files_dir,cutoff,capture_ids=ids,endpoints=endpoints,
                               checkpoint=check,max_body_bytes=MAX_REFERENCE_BODY)["records"]


def _normalized(records):
    return [market.normalize_capture(r["meta"],r["body"]) for r in records]


def prepare(files_dir, receipt, cutoff, owner, reference_capture_id, *, check=_noop):
    """Freeze exact master, listing and anchor reference IDs, separately from new batch."""
    check("prepare_start")
    import bnf_paper_entry_v1 as entry
    check("prepare_imported")
    if not _owner(files_dir,owner): raise ValueError("OWNER_UNVERIFIED")
    # Stop before requesting anything when the shared evidence queue cannot reserve
    # a maximum-sized additional envelope. The atomic record cap below rechecks.
    queued=0
    for p in Path(files_dir,audit.DIR).glob("*.json.gz"):
        check("prepare_queue")
        queued+=p.stat().st_size
    if queued+audit.MAX_COMPRESSED>SHADOW_TOTAL_CAP:
        return {"schema":SCHEMA,"authority":AUTHORITY,"cutoff_ms":cutoff,
                "owner_id":owner,"status":"SHADOW_CAPACITY_RESERVED_FOR_PAPER_AUDIT","plans":{}}
    r=json.loads(receipt)
    ids=r.get("ids",[])
    if not isinstance(ids,list) or len(ids)>64: raise ValueError("RECEIPT_TOO_LARGE")
    out={"schema":SCHEMA,"authority":AUTHORITY,"cutoff_ms":cutoff,"owner_id":owner,
         "status":"REFERENCE_CAPTURE_ID_UNAVAILABLE","plans":{}}
    if r.get("status")!="READY":
        out["status"]=entry._decision_captures({"records":[]},receipt,cutoff)["capture_status"]
        return out
    if not isinstance(reference_capture_id,str) or not reference_capture_id or reference_capture_id in ids:
        return out
    # Resolve the exact master that the native collector used, not the most
    # recent master discovered by an unbounded scan of unrelated captures.
    refs=_records(files_dir,cutoff,[reference_capture_id],{"/instrument-master"},check=check)
    if (len(refs)!=1 or not isinstance(refs[0]["body"],dict)
            or refs[0]["body"].get("day")!=market.ms_to_ist(cutoff).date().isoformat()):
        out["status"]="REFERENCE_CAPTURE_UNVERIFIED"
        return out
    records=_records(files_dir,cutoff,ids,check=check)
    check("prepare_receipt")
    cap=entry._decision_captures({"records":records+refs},receipt,cutoff)
    out={"schema":SCHEMA,"authority":AUTHORITY,"cutoff_ms":cutoff,"owner_id":owner,
         "status":cap["capture_status"],"plans":{}}
    if cap["capture_status"]!="READY": return out
    captures=_normalized(cap["records"])
    check("prepare_master")
    listing_id=ids[0]
    master=market.option_master(captures,cutoff)
    futures=market.futures_master_rows(captures,cutoff)
    # Only the actual receipt's final context quote batch can anchor the request.
    base=[c for c in captures if c["endpoint"]=="/instrument-master" or c["capture_id"] in (listing_id,ids[-1])]
    anchors={}
    anchor_failures={}
    for expiry in sorted({r["expiry"] for r in master.values()})[:smile.MAX_EXPIRIES]:
        check("prepare_anchor")
        try:
            fid=market.futures_identity(futures,expiry,cutoff)
            anchors[expiry]=dict(market.exec_quote(base,fid["instrument_key"],cutoff,max_rel_spread=.01),expiry=expiry)
        except market.StateRefused as exc:
            anchor_failures[expiry]=str(exc)
    out["plans"]=smile.plan_same_batch(master,futures,cutoff,anchors,checkpoint=check)
    for expiry, reason in anchor_failures.items():
        if expiry in out["plans"] and out["plans"][expiry].get("reason")==repr(expiry):
            out["plans"][expiry]["reason"]=reason
    out["listing_id"]=listing_id
    out["reference_ids"]=[c["capture_id"] for c in base if c["endpoint"]=="/instrument-master"]
    out["origin_receipt_ids"]=ids
    out["origin_hashes"]={c["capture_id"]:c["sha256"] for c in base}
    check("prepare_complete")
    return out


def prepare_json(files_dir, receipt, cutoff, owner, reference_capture_id, permit=None):
    check=_checkpoint(permit)
    try:
        result=prepare(files_dir,receipt,int(cutoff),owner,reference_capture_id,check=check)
        check("prepare_serialize")
        return _json(result)
    except ShadowWorkStopped as exc:
        return _json({"schema":SCHEMA,"authority":AUTHORITY,"status":str(exc).split(":")[0],"reason":str(exc),"plans":{}})


def _shadow(surface, origin, issued):
    e=surface
    if e.get("status")!="RESEARCH_ONLY":
        return {"status":"SURFACE_REFUSED","reason":e.get("status")}
    expiry=e["forward"]["expiry"]
    when=market.ms_to_ist(origin)
    if when.hour*60+when.minute>=15*60+30:
        # Independent late-session research targets, not a change to the
        # incumbent entry/session gate or a qualified prediction.
        import bnf_late_session_forecast_v1 as late
        return late.baselines(e,origin,issued)
    target=origin+HORIZON_MS
    # No late seals; never extend 2026 calendar or cross a closed session.
    if not origin<=issued<target or market.ms_to_ist(origin).date()!=market.ms_to_ist(target).date():
        return {"status":"FORECAST_CLOCK_INVALID"}
    reason=market.execution_window_refusal(expiry,target)
    if reason: return {"status":"TARGET_NOT_TRADABLE","reason":reason}
    tau=market.tau_years(target,expiry)
    df=exp(-e["rate"]*(market.expiry_close(expiry)-market.ms_to_ist(target)).total_seconds()/(365*86400))
    # Forecast grid fixed from the origin selection, including unsupported strikes.
    result=smile.reprice_origin_surface(e,e["origin_selected_strikes"],tau_trading=tau,discount=df,
                  draws=[{"return":0.,"iv_log_change":0.,"weight":1.}])
    return {"status":result["status"],"model":"UNCHANGED_FORWARD_FROZEN_IV_BASELINE",
            "challenger_status":"NO_APPROVED_CAUSAL_FITTED_MODEL","target_ms":target,
            "tau_trading":tau,"discount":df,"repricing":result}


def observe(files_dir, prepared, expiry, envelope, settings, owner, *, clock=None, check=_noop):
    # clock is a Python-only test seam; native cannot supply a forged issuance clock.
    clock=clock or (lambda:int(time.time()*1000))
    check("observe_start")
    if not _owner(files_dir,owner) or prepared.get("owner_id")!=owner or prepared.get("schema")!=SCHEMA:
        raise ValueError("OWNER_OR_PREPARED_MISMATCH")
    plan=prepared["plans"][expiry]
    before=prepared["cutoff_ms"]
    issue=clock()
    forecast_sample=issue
    doc={"schema":SCHEMA,"authority":AUTHORITY,"cutoff_ms":issue,"expiry":expiry,
         "prepared":prepared,"capture":envelope,"forecast":{"status":"NOT_ISSUED"}}
    if plan["status"]!="REQUEST_PLAN_ONLY":
        doc["surface"]={"status":plan.get("reason","PLAN_REFUSED")}
    elif envelope.get("status")!="HTTP_RESPONSE":
        doc["surface"]={"status":envelope.get("status","CAPTURE_UNAVAILABLE")}
    else:
        try:
            origin=envelope["receipt_ms"]; began=envelope["request_started_ms"]
            raw=base64.b64decode(envelope["body_b64"],validate=True)
            if (len(raw)>MAX_BODY or len(raw)!=envelope["body_bytes"] or hashlib.sha256(raw).hexdigest()!=envelope["sha256"]):
                raise ValueError("BATCH_HASH_OR_SIZE_MISMATCH")
            if not before<=began<=origin<=issue or origin-before>MAX_PLAN_AGE_MS:
                raise ValueError("BATCH_CLOCK_INVALID")
            if envelope["http_status"]!=200: raise ValueError("BROKER_HTTP_ERROR")
            ids=prepared["reference_ids"]+[prepared["listing_id"],plan["anchor_capture_id"]]
            old=_normalized(_records(files_dir,before,ids,check=check))
            check("observe_origin")
            if len(old)!=len(set(ids)) or any(c["sha256"]!=prepared["origin_hashes"].get(c["capture_id"]) for c in old):
                raise ValueError("ORIGIN_REFERENCE_HASH_MISMATCH")
            batch={"capture_id":envelope["capture_id"],"endpoint":device.QUOTE_ENDPOINT,
                   "request_started_ms":began,"receipt_ms":origin,"url":envelope["url"],"body":json.loads(raw)}
            # The owner settings snapshot is observed at the plan cutoff, with a causal persisted revision.
            # An absent revision never gets invented from the current clock.
            known=settings.get("rate_known_ms")
            rate=settings.get("rate") if type(known) is int and 0<known<=before else None
            result=smile.consume_same_batch(old+[batch],origin,listing_id=prepared["listing_id"],plan=plan,
                       batch_id=batch["capture_id"],rate=rate,rate_provenance=settings.get("rate_provenance"),rate_known_ms=known,
                       checkpoint=check)
            doc["surface"]=result
            e=result.get("expiries",{}).get(expiry)
            check("observe_reprice")
            if e:
                forecast_sample=clock()
                doc["forecast"]=_shadow(e,origin,forecast_sample)
            check("observe_repriced")
        except (ValueError,TypeError,KeyError,OverflowError,AttributeError) as ex:
            doc["surface"]={"status":"CAPTURE_OR_MODEL_REFUSED","reason":str(ex)}
    doc["issued_ms"]=clock()
    # Never seal a forecast or invent a timestamp following clock regression.
    if not before<=issue<=forecast_sample<=doc["issued_ms"]:
        return {"status":"SHADOW_CLOCK_REGRESSED","expiry":expiry,
                "forecast_status":"NOT_SEALED","sha256":None}
    if doc["forecast"].get("target_ms",doc["issued_ms"]+1)<=doc["issued_ms"]:
        doc["forecast"]={"status":"SEAL_TOO_LATE"}
    if doc["forecast"].get("status")=="LATE_RESEARCH_ONLY":
        f=doc["forecast"]
        f["issued_ms"]=doc["issued_ms"]
        f["targets"]={h:v for h,v in f["targets"].items() if doc["issued_ms"]<v["target_ms"]}
        if not f["targets"]:
            f["status"]="SEAL_TOO_LATE"
    doc["cutoff_ms"]=doc["issued_ms"]
    # Same authenticated, content-addressed private archive as candidate evidence.
    e=doc["surface"].get("expiries",{}).get(expiry,{})
    # Actual broker/feed clocks, not exchange event time. Capture all denominators.
    skew=[]; ages=[]; offsets=[]
    ft=e.get("forward",{}).get("times",{}).get("feed_server_ts_ms")
    for row in e.get("rows",[]):
        if ft is None or not all(k in row for k in ("ce","pe")): continue
        ct,pt=(row[k]["times"]["feed_server_ts_ms"] for k in ("ce","pe"))
        skew.append(max(abs(ct-ft),abs(pt-ft),abs(ct-pt)))
        ages.append(max(envelope["receipt_ms"]-t for t in (ct,pt,ft)))
        offsets.extend(t-envelope["receipt_ms"] for t in (ct,pt,ft))
    started,received=envelope.get("request_started_ms"),envelope.get("receipt_ms")
    elapsed=received-started if type(started) is int and type(received) is int and received>=started else None
    repriced=doc["forecast"].get("repricing",{}).get("scenarios",[])
    metrics={"requested_pairs":len(plan.get("selected_strikes",[])),
             "supported_pairs":e.get("n_supported",0),
             "repriced_pairs":len(repriced[0]["strikes"]) if repriced else 0,
             "late_research_pairs_by_horizon":{
                 h:len(v["repricing"]["scenarios"][0]["strikes"])
                 for h,v in doc["forecast"].get("targets",{}).items()
                 if v.get("repricing",{}).get("scenarios")},
             "measured_pair_clock_count":len(skew),
             "max_feed_clock_skew_ms":max(skew,default=None),
             "max_feed_clock_age_ms":max(ages,default=None),
             "max_feed_minus_receipt_ms":max(offsets,default=None),
             "min_feed_minus_receipt_ms":min(offsets,default=None),
             "request_elapsed_ms":elapsed,
             "http_status":envelope.get("http_status"),
             "body_bytes":envelope.get("body_bytes")}
    doc["metrics"]=metrics
    saved=audit.record(files_dir,doc,owner_id=owner,total_cap=SHADOW_TOTAL_CAP,checkpoint=check,nonblocking=True)
    sealed=saved["status"] in ("LOCAL_REVIEW_ONLY_NOT_CLOUD_ACKNOWLEDGED","ALREADY_RECORDED") and bool(saved["sha256"])
    return {"status":saved["status"],"expiry":expiry,
            "surface_status":e.get("status",doc["surface"]["status"]),
            "forecast_status":doc["forecast"]["status"] if sealed else "NOT_SEALED",
            "sha256":saved["sha256"],
            "seal_filename":f'{doc["issued_ms"]}_{saved["sha256"]}.json.gz' if sealed else None,**metrics}


def observe_json(files_dir, prepared, expiry, envelope, settings, owner, permit=None):
    check=_checkpoint(permit)
    try:
        check("observe_decode")
        return _json(observe(files_dir,json.loads(prepared),expiry,json.loads(envelope),json.loads(settings),owner,check=check))
    except ShadowWorkStopped as exc:
        return _json({"status":str(exc).split(":")[0],"reason":str(exc),"expiry":expiry})
