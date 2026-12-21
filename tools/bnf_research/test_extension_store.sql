-- Run in a disposable DB after stubs.sql, bnf_paper_events and extension_store.sql.
begin;
insert into auth.users values ('00000000-0000-4000-a000-000000000011'), ('00000000-0000-4000-a000-000000000012');
set local role authenticated;
set local request.jwt.claim.sub='00000000-0000-4000-a000-000000000011';
create function pg_temp.trace(t bigint,e bigint) returns text language sql immutable as $$
 select jsonb_build_object('as_of_ms',t,'horizon_end_ms',e)::text
$$;
create function pg_temp.digest_trace(t bigint,e bigint) returns text language sql immutable as $$
 select encode(sha256(convert_to(pg_temp.trace(t,e),'UTF8')),'hex')
$$;
do $$
declare
 d text := 'bnfd1_000000000000000000000011';
 h text := repeat('a',64);
begin
 insert into public.bnf_paper_events(decision_id,kind,payload) values
 (d,'admission',jsonb_build_object('admission',jsonb_build_object('admission_hash',h,'admitted_ms',5,'exit_contract',
       jsonb_build_object('initial_outlook_ms',100,'deadline_ms',400))));
 insert into public.bnf_plan_extensions(decision_id,admission_hash,ext_seq,prev_outlook_ms,new_outlook_ms,as_of_ms,continuation_hash,continuation_text,horizon)
 values(d,h,1,100,200,90,pg_temp.digest_trace(90,200),pg_temp.trace(90,200),'60m'),(d,h,2,200,300,192,pg_temp.digest_trace(192,300),pg_temp.trace(192,300),'60m');
 insert into public.bnf_plan_extensions select * from public.bnf_plan_extensions where ext_seq=1;
 if (select count(*) from public.bnf_plan_extensions)<>2 then raise exception 'duplicate'; end if;
 begin
  insert into public.bnf_plan_extensions(decision_id,admission_hash,ext_seq,prev_outlook_ms,new_outlook_ms,as_of_ms,continuation_hash,continuation_text,horizon)
  values(d,h,2,200,301,192,pg_temp.digest_trace(192,301),pg_temp.trace(192,301),'60m');
  raise exception 'accepted conflict';
 exception when raise_exception then if sqlerrm!='EXTENSION_CONFLICT' then raise; end if; end;
 begin
  insert into public.bnf_plan_extensions(decision_id,admission_hash,ext_seq,prev_outlook_ms,new_outlook_ms,as_of_ms,continuation_hash,continuation_text,horizon)
  values(d,h,3,301,390,294,pg_temp.digest_trace(294,390),pg_temp.trace(294,390),'60m');
  raise exception 'accepted invalid parent';
 exception when raise_exception then if sqlerrm!='EXTENSION_CHAIN_INVALID' then raise; end if; end;
 insert into public.bnf_paper_events(decision_id,kind,payload) values(d,'exit_intent',jsonb_build_object('plan_id',d));
 begin
  insert into public.bnf_plan_extensions(decision_id,admission_hash,ext_seq,prev_outlook_ms,new_outlook_ms,as_of_ms,continuation_hash,continuation_text,horizon)
  values(d,h,3,300,390,294,pg_temp.digest_trace(294,390),pg_temp.trace(294,390),'60m');
  raise exception 'accepted after exit';
 exception when raise_exception then if sqlerrm!='EXIT_ALREADY_RECORDED' then raise; end if; end;
end $$;
set local request.jwt.claim.sub='00000000-0000-4000-a000-000000000012';
do $$ begin
 if exists(select 1 from public.bnf_plan_extensions) then raise exception 'cross-owner read'; end if;
end $$;
rollback;
