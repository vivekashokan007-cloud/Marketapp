"""Review-only bounded candidate and pre-state diagnostics.

No admission/selector authority, no remote writes, no eviction without a separately
validated owner-bound remote acknowledgement. This local implementation stops at
capacity; production cloud archive integration is deliberately not asserted.
"""
import fcntl
import gzip
import hashlib
import json
import math
import os
import uuid
from pathlib import Path
import tempfile

MAX_COMPRESSED=256*1024
MAX_RAW=4*1024*1024
MAX_TOTAL=8*1024*1024
MAX_ROWS=4096
DIR="bnf_candidate_audit_v2_review"

CANDIDATE_FIELDS=("candidate_id","kind","horizon","horizon_t1_ms","eligible","refusals","model_id","scenario_set_id",
    "n_independent_sessions","lcb_rupees","policy_mean_rupees","policy_session_mean_rupees","se_session_rupees",
    "t_crit","planned_target_rupees","planned_stop_rupees","realized_stop_rupees","var10_rupees","score",
    "required_margin_rupees","affordability_capital_rupees","worst_case_loss_rupees","exit_counts")
LEG_FIELDS=("instrument_key","side","strike","option_type","entry_px","bid","ask","capture_id")
STATE_FIELDS=("instrument_key","expiry","strike","option_type","status","reasons")


def _scalar(x):
    if x is None or isinstance(x,(str,bool,int)): return x
    if isinstance(x,float): return x if math.isfinite(x) else None
    if isinstance(x,(list,tuple)): return [_scalar(v) for v in x]
    if isinstance(x,dict): return {str(k):_scalar(v) for k,v in x.items()}
    return None


def _fields(obj, fields):
    return {k:_scalar(obj.get(k)) for k in fields}


def build(*, decision, selection, states, pre_states, cutoff_ms):
    """Freeze every priced/refused selector row and every pre-state reason supplied.
    No raw broker bodies, settings, credentials or full path matrices enter the audit.
    """
    selected=selection.get("chosen") or {}
    rows=selection.get("candidates",[])
    expected=selection.get("n_candidates",0)
    if not isinstance(rows,list) or expected!=len(rows) or len(rows)>MAX_ROWS or len(pre_states)>MAX_ROWS:
        raise ValueError("AUDIT_CAP_OR_COUNT_MISMATCH")
    state_by_key={s["instrument_key"]:s for s in states.values()}
    seen=set(); out=[]
    for c in rows:
        identity=(c.get("candidate_id"),c.get("horizon"))
        if not all(isinstance(x,str) and x for x in identity) or identity in seen:
            raise ValueError("AUDIT_CANDIDATE_IDENTITY")
        seen.add(identity)
        ev=c.get("economics") or {}
        row=_fields(c,CANDIDATE_FIELDS)
        row.update(artifact_id=_scalar(ev.get("artifact_id")),units=_scalar(ev.get("units")),
                   entry_fee_rupees=_scalar(ev.get("entry_fee_rupees")),
                   disposition=("SELECTED_BY_SCAN" if identity==(selected.get("candidate_id"),selected.get("horizon"))
                                else "ELIGIBLE_NOT_SELECTED" if c.get("eligible") else "REFUSED"),
                   economics_status="AVAILABLE" if ev else "NOT_EVALUATED_OR_UNAVAILABLE")
        legs=[]
        # candidate_legs retain exact identities even if economics never ran.
        for leg in (ev.get("legs") or c.get("candidate_legs") or []):
            l=_fields(leg,LEG_FIELDS)
            st=state_by_key.get(l["instrument_key"],{})
            q=st.get("quote") or {}; t=q.get("times") or {}
            l.update(_fields(t,("feed_server_ts_ms","http_receipt_ms","exchange_quote_ts_ms")),
                     bid_qty=_scalar(q.get("bid_qty")),ask_qty=_scalar(q.get("ask_qty")),
                     quote_capture_id=_scalar(q.get("capture_id")))
            legs.append(l)
        row["legs"]=legs
        row["leg_identity_status"]="PRESENT" if legs else "NOT_RETAINED"
        out.append(row)
    pre=[]; seen=set()
    for s in pre_states:
        key=s.get("instrument_key")
        if not isinstance(key,str) or not key or key in seen: raise ValueError("AUDIT_STATE_IDENTITY")
        seen.add(key)
        r=_fields(s,STATE_FIELDS)
        st=state_by_key.get(key,{})
        f=st.get("forward") or {}; q=st.get("quote") or {}
        p=f.get("parity_crosscheck") or {}; gap=p.get("futures_minus_parity_points")
        r.update(forward=_scalar(f.get("forward")),forward_source=_scalar(f.get("forward_source")),
                 forward_capture_id=_scalar(f.get("capture_id")),parity_gap_points=_scalar(gap),
                 parity_status=("FORWARD_DISAGREEMENT_UNVERIFIED" if isinstance(gap,(float,int))
                                and math.isfinite(gap) and abs(gap)>50 else "NOT_FLAGGED_OR_UNAVAILABLE"),
                 quote_capture_id=_scalar(q.get("capture_id")),
                 rate=_scalar((st.get("discount") or {}).get("rate")),
                 tau_trading=_scalar(st.get("tau_entry_years")))
        pre.append(r)
    doc={"schema":"mr.candidate_audit.review.v2","authority":"NONE_RESEARCH_ONLY","cutoff_ms":cutoff_ms,
         "scan_decision_id":decision.get("decision_id"),"scan_decision_hash":decision.get("decision_hash"),
         "expected_candidates":expected,"retained_candidates":len(out),"pre_state_count":len(pre),
         "horizon_refusals":_scalar(selection.get("horizon_refusals",{})),
         "expiry_eligibility":_scalar(selection.get("expiry_eligibility",{})),
         "omitted_structures":_scalar(selection.get("omitted_structures",[])),
         "policy":_scalar(selection.get("policy",{})),"budgets":_scalar(selection.get("budgets",{})),
         "rows":sorted(out,key=lambda r:(r["candidate_id"],r["horizon"])),
         "pre_states":sorted(pre,key=lambda r:r["instrument_key"])}
    return doc


def record(files_dir, doc, *, committed_decision_id=None, superseded=False, total_cap=MAX_TOTAL, owner_id=None,
           checkpoint=None, nonblocking=False):
    """Atomic bounded local evidence; no automatic eviction or false cloud receipt.
    Caller must isolate exceptions. No write happens if cap/serialization fails.
    """
    if checkpoint is not None: checkpoint("audit_validate")
    if owner_id is not None:
        try:
            if str(uuid.UUID(owner_id)) != owner_id:
                raise ValueError("OWNER_ID_INVALID")
        except (TypeError, ValueError, AttributeError):
            raise ValueError("OWNER_ID_INVALID")
        import bnf_owner_scope_v1 as scope
        if scope.current_owner(files_dir) != owner_id:
            raise ValueError("AUDIT_OWNER_CHANGED")
    doc=dict(doc,committed_decision_id=committed_decision_id,scan_superseded=bool(superseded),owner_id=owner_id)
    raw=json.dumps(doc,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
    if len(raw)>MAX_RAW: raise ValueError("AUDIT_RAW_CAP")
    if checkpoint is not None: checkpoint("audit_compress")
    packed=gzip.compress(raw,compresslevel=1,mtime=0)
    if len(packed)>MAX_COMPRESSED: raise ValueError("AUDIT_COMPRESSED_CAP")
    digest=hashlib.sha256(packed).hexdigest()
    d=Path(files_dir)/DIR; d.mkdir(parents=True,exist_ok=True)
    path=d/(str(int(doc["cutoff_ms"]))+"_"+digest+".json.gz")
    with (d/".lock").open("a") as lk:
        try:
            fcntl.flock(lk,fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
        except BlockingIOError:
            return {"status":"AUDIT_BUSY","sha256":None,"bytes":0}
        if checkpoint is not None: checkpoint("audit_locked")
        if path.is_file():
            if path.read_bytes()!=packed: raise OSError("AUDIT_HASH_CONFLICT")
            return {"status":"ALREADY_RECORDED","sha256":digest,"bytes":len(packed)}
        queued=0
        for p in d.glob("*.json.gz"):
            if checkpoint is not None: checkpoint("audit_capacity")
            queued+=p.stat().st_size
        if queued+len(packed)>total_cap:
            return {"status":"CAPACITY_NO_UNVERIFIED_EVICTION","sha256":None,"bytes":0}
        fd,tmp=tempfile.mkstemp(dir=d,prefix=".audit_",suffix=".tmp")
        try:
            with os.fdopen(fd,"wb") as f:
                f.write(packed);f.flush();os.fsync(f.fileno())
            if checkpoint is not None: checkpoint("audit_commit")
            os.replace(tmp,path)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    return {"status":"LOCAL_REVIEW_ONLY_NOT_CLOUD_ACKNOWLEDGED","sha256":digest,"bytes":len(packed)}
