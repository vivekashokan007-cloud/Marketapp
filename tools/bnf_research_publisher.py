"""Host-only rolling packet publication. No production action by default.

Use a service-role credential from the host environment only after the
migration is approved. The packet is archived before the RPC; retries must
use identical bytes. The phone continues to enforce the native validator.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.parse

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/"app/src/main/python"))
from bnf_rolling_projection_v1 import canonical, validate
from bnf_artifact_job import Rest


def archive(folder,packet):
    folder=Path(folder)/packet["session"]
    folder.mkdir(parents=True,exist_ok=True)
    path=folder/(packet["sha256"]+".json")
    data=canonical(packet).encode()
    try:
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if path.read_bytes()!=data:raise ValueError("archive identity conflict")
    # Never overwrite an existing sealed receipt. An interrupted incomplete
    # archive requires an explicit operator repair before another attempt.
    return path


def publish(rest,packet,folder,now_ms,*,enabled=False):
    validate(packet,packet["session"],now_ms)
    if packet.get("issue_basis")!="CURRENT_ISSUANCE":
        raise ValueError("historical replay cannot be published")
    if packet["issued_ms"]-packet["origin_ms"]>120000:
        raise ValueError("stale source at issuance")
    from bnf_joint_cache_v1 import decode_issue
    decode_issue(packet)
    path=archive(folder,packet)
    if not enabled:return dict(status="DRY_RUN",sha256=packet["sha256"],archive=path.name)
    # Once the write window has closed, only verify the exact issue by readback.
    expired = now_ms - packet["issued_ms"] > 120000
    ack = {"status": "READ_ONLY", "sha256": packet["sha256"]}
    if not expired:
        ack=rest._req("POST","rpc/bnf_publish_research_projection_v1",{"p_packet":packet})
        if not isinstance(ack,dict) or ack.get("status") not in ("PUBLISHED","ALREADY_PUBLISHED","SUPERSEDED"):
            raise ValueError("unexpected publication acknowledgement")
    key="bnf_research_projection_"+packet["session"]
    rows=rest.get("app_config?key=eq."+urllib.parse.quote(key)+"&select=value")
    if not isinstance(rows,list) or len(rows)!=1:raise ValueError("projection readback missing")
    received=validate(rows[0]["value"],packet["session"],max(now_ms,time.time_ns()//1000000))
    if received.get("issue_basis")!="CURRENT_ISSUANCE":raise ValueError("readback basis")
    if received["sha256"]!=packet["sha256"]:
        if expired:raise ValueError("stale publication cannot be confirmed")
        if (received["issued_ms"]<=packet["issued_ms"] or received["origin_ms"]<packet["origin_ms"]):
            raise ValueError("publication readback conflict")
        status="SUPERSEDED"
    else:
        if received!=packet or ack.get("sha256")!=packet["sha256"] or ack["status"]=="SUPERSEDED":raise ValueError("publication readback mismatch")
        status="VERIFIED_READBACK"
    return dict(status=status,sha256=packet["sha256"],readback_sha256=received["sha256"],rpc=ack["status"],archive=path.name)


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--packet",required=True,type=Path)
    p.add_argument("--capsule", type=Path, action="append", default=[], help="Exact contract and horizon capsule to include in this issue")
    p.add_argument("--archive",required=True,type=Path)
    p.add_argument("--supabase-url")
    p.add_argument("--key-env",default="SUPABASE_SERVICE_ROLE_KEY")
    p.add_argument("--publish",action="store_true")
    a=p.parse_args()
    if a.publish and (not a.supabase_url or not os.getenv(a.key_env)):p.error("approved host credentials required")
    if a.publish and not a.supabase_url.startswith("https://"):p.error("HTTPS required")
    rest=Rest(a.supabase_url,os.environ[a.key_env]) if a.publish else None
    packet = json.loads(a.packet.read_text())
    if a.capsule:
        from bnf_joint_cache_v1 import attach
        packet = attach(packet, [json.loads(path.read_text()) for path in a.capsule])
    print(json.dumps(publish(rest,packet,a.archive,time.time_ns()//1000000,enabled=a.publish)))
if __name__=="__main__":main()
