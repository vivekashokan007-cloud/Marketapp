"""Actual disposable Postgres publication ACL/replay/concurrency regression."""
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import subprocess
from datetime import datetime,timezone,timedelta

ROOT=Path(__file__).resolve().parents[2]
DB="research_projection_suite"

def sql(q,role=None,bad=False):
    p=subprocess.run(["psql","-X","-q","-At","-v","ON_ERROR_STOP=1","-d",DB,"-c",
        ("set role "+role+";\n" if role else "")+q],capture_output=True,text=True)
    if bad:
        assert p.returncode!=0,p.stdout
        return p.stderr
    assert p.returncode==0,p.stderr
    return p.stdout.strip()

subprocess.run(["psql","-X","-q","-d","postgres","-c","create database "+DB],check=True)
sql("""do $$ begin
 if not exists(select 1 from pg_roles where rolname='anon') then create role anon nologin;end if;
 if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin;end if;
 if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role nologin bypassrls;end if;
end $$;
create table public.app_config(key text primary key,value jsonb,updated_at timestamptz);
alter table public.app_config enable row level security;
create policy all_open on public.app_config for all using(true) with check(true);
grant select,insert,update,delete on public.app_config to anon,authenticated,service_role;
""")
path=ROOT/"supabase/migrations/20261216172000_bnf_research_projection_publish.sql"
sql(path.read_text());sql(path.read_text())
now=int(datetime.now(timezone.utc).timestamp()*1000)
session=(datetime.now(timezone.utc)+timedelta(hours=5,minutes=30)).date().isoformat()
key="bnf_research_projection_"+session
# Server-side tests exercise authorization/ordering only. Native validator
# and host tests independently verify full canonical digests and mark shape.
def packet(i):
    return dict(format="bnf_rolling_projection_v1",scope="RESEARCH_ONLY",issue_basis="CURRENT_ISSUANCE",
                session=session,origin_ms=now-10000+i,input_cutoff_ms=now-10000+i,issued_ms=now-5000+i,
                sha256=("%064x"%i),input_sha256="a"*64,model_sha256="b"*64,
                pairs=[[64000,"NSE_FO|1","NSE_FO|2"]],clocks=[[now+100000,[[1,2,3,1,2,3]]]])
def invoke(p,role="service_role",bad=False):
    raw=json.dumps(p).replace("'","''")
    return sql("select public.bnf_publish_research_projection_v1('"+raw+"'::jsonb)",role,bad)
def check(label,condition):
    assert condition,label
    print("PASS",label,flush=True)

p=packet(1)
for role in ("anon","authenticated"):
    check(role+" cannot publish RPC", "permission denied" in invoke(p,role,bad=True))
    check(role+" cannot insert research key", "row-level security" in sql("insert into app_config values ('"+key+"','{}',now())",role,bad=True))
check("service publishes",json.loads(invoke(p))["status"]=="PUBLISHED")
check("duplicate idempotent",json.loads(invoke(p))["status"]=="ALREADY_PUBLISHED")
for role in ("anon","authenticated"):
    check(role+" can read",sql("select count(*) from app_config where key='"+key+"'",role)=="1")
    check(role+" cannot overwrite",sql("with a as(update app_config set value='{}' where key='"+key+"' returning 1) select count(*) from a",role)=="0")
    check(role+" cannot delete",sql("with a as(delete from app_config where key='"+key+"' returning 1) select count(*) from a",role)=="0")
    sql("insert into app_config values ('ordinary_"+role+"','{}',now())",role)
    check(role+" cannot move ordinary key in","row-level security" in sql("update app_config set key='"+key+"' where key='ordinary_"+role+"'",role,bad=True))
check("reject historical replay","INVALID_RESEARCH_PACKET" in invoke(dict(p,issue_basis="HISTORICAL_ASOF_REPLAY"),bad=True))
check("reject scope escalation","INVALID_RESEARCH_PACKET" in invoke(dict(p,scope="PAPER_AUTHORITY"),bad=True))
check("reject conflicting issue","CONFLICTING_RESEARCH_ISSUE" in invoke(dict(p,sha256="f"*64),bad=True))
with ThreadPoolExecutor(max_workers=8) as ex:
    statuses=list(ex.map(lambda i:json.loads(invoke(packet(i)))["status"],range(2,30)))
check("concurrent publication converges on newest",json.loads(sql("select value from app_config where key='"+key+"'"))==packet(29))
check("older retry superseded",json.loads(invoke(p))["status"]=="SUPERSEDED")
check("unrelated keys intact",sql("select count(*) from app_config where key like 'ordinary_%'")=="2")
stale=dict(packet(31),origin_ms=now-400000,input_cutoff_ms=now-400000,issued_ms=now-350000)
check("older stale retry cannot replace latest",json.loads(invoke(stale))["status"]=="SUPERSEDED")
check("future issue refused","INVALID_RESEARCH_CHRONOLOGY" in invoke(dict(packet(31),issued_ms=now+300000),bad=True))
print("RESEARCH PROJECTION DATABASE CHECKS PASSED",flush=True)
sql("""create table public.ml_brain_snapshots(id bigint,session_date date,poll_ts timestamptz,created_at timestamptz,context_json jsonb);
create table public.ml_option_chain_snapshots(session_date date,expiry date,poll_ts timestamptz,strike numeric,option_type text,
 instrument_key text,bid numeric,ask numeric,option_greeks_json jsonb,source_received_at timestamptz);
grant select on public.ml_brain_snapshots,public.ml_option_chain_snapshots to service_role;
""")
read_sql="select public.bnf_research_projection_inputs_v1("+str(now)+")"
check("source RPC denies anon", "permission denied" in sql(read_sql,"anon",bad=True))
empty=json.loads(sql(read_sql,"service_role"))
check("empty source is explicit",empty["context"]["rows"]==[] and empty["chain"]==[])
# Build an observed 09:15 mark on today's session when it is in the past;
# test completeness using exact identities and exclude a late receipt.
poll=session+" 09:15:05+05:30"
if int(datetime.fromisoformat(poll).timestamp()*1000)+20000<now:
    expiry=session
    context=json.dumps({"bnfDteMeta":{"raw_expiry":expiry},"bnfDTE":0,"snapshot_latest_poll":{"bnfSpot":64000,"bnfAtmIv":20}})
    sql("insert into ml_brain_snapshots values(1,'"+session+"','"+poll+"','"+poll+"'::timestamptz+interval '1 second','"+context+"');")
    for typ,key in (("CE","NSE_FO|100"),("PE","NSE_FO|101")):
        sql("insert into ml_option_chain_snapshots values('"+session+"','"+expiry+"','"+poll+"',64000,'"+typ+"','"+key+"',10,11,'{\"iv\":20}','"+poll+"'::timestamptz+interval '2 seconds')")
    src=json.loads(sql(read_sql,"service_role"))
    check("source exact paired shape",len(src["context"]["rows"])==1 and len(src["chain"])==1 and src["chain"][0]["pairs"][0][2:4]==["NSE_FO|100","NSE_FO|101"])
print("ALL RESEARCH SOURCE/PUBLICATION TESTS PASSED",flush=True)
