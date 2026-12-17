-- Review schema for Paper monitor experiments. Apply to a disposable DB for validation.
create table if not exists public.bnf_plan_extensions (
    owner_id uuid not null default auth.uid(),
    decision_id text not null,
    admission_kind text not null default 'admission' check (admission_kind='admission'),
    admission_hash text not null check (admission_hash ~ '^[0-9a-f]{64}$'),
    ext_seq integer not null check (ext_seq > 0),
    prev_outlook_ms bigint not null,
    new_outlook_ms bigint not null check (new_outlook_ms > prev_outlook_ms),
    as_of_ms bigint not null check (as_of_ms > 0 and as_of_ms <= prev_outlook_ms),
    continuation_hash text not null check (continuation_hash ~ '^[0-9a-f]{64}$'),
    continuation_text text not null check (octet_length(continuation_text) between 2 and 16384),
    check (continuation_hash=encode(sha256(convert_to(continuation_text,'UTF8')),'hex')),
    check (jsonb_typeof(continuation_text::jsonb)='object'
       and (continuation_text::jsonb->>'as_of_ms')::bigint is not distinct from as_of_ms
       and (continuation_text::jsonb->>'horizon_end_ms')::bigint is not distinct from new_outlook_ms),
    horizon text not null check (length(horizon) between 1 and 40),
    primary key (owner_id,decision_id,ext_seq),
    foreign key (owner_id,decision_id,admission_kind)
        references public.bnf_paper_events(owner_id,decision_id,kind) on delete cascade
);
alter table public.bnf_plan_extensions enable row level security;
alter table public.bnf_plan_extensions force row level security;
revoke all on public.bnf_plan_extensions from public,anon,authenticated;
grant select,insert on public.bnf_plan_extensions to authenticated;
drop policy if exists bnf_extensions_read on public.bnf_plan_extensions;
create policy bnf_extensions_read on public.bnf_plan_extensions for select to authenticated using(owner_id=(select auth.uid()));
drop policy if exists bnf_extensions_append on public.bnf_plan_extensions;
create policy bnf_extensions_append on public.bnf_plan_extensions for insert to authenticated with check(owner_id=(select auth.uid()));

create or replace function public.bnf_verify_extension() returns trigger language plpgsql
set search_path = pg_catalog, public as $$
declare
    admission jsonb;
    prev public.bnf_plan_extensions;
    duplicate public.bnf_plan_extensions;
    expected bigint;
    earliest bigint;
    deadline bigint;
begin
    if new.owner_id is distinct from auth.uid() then raise exception 'OWNER_MISMATCH'; end if;
    perform pg_advisory_xact_lock(hashtextextended(new.owner_id::text || '/' || new.decision_id,0));
    select * into duplicate from public.bnf_plan_extensions
        where (owner_id,decision_id,ext_seq)=(new.owner_id,new.decision_id,new.ext_seq);
    if found then
        if duplicate is distinct from new then raise exception 'EXTENSION_CONFLICT'; end if;
        return null;
    end if;
    select payload->'admission' into strict admission from public.bnf_paper_events
      where (owner_id,decision_id,kind)=(new.owner_id,new.decision_id,'admission');
    if admission->>'admission_hash' is distinct from new.admission_hash then raise exception 'ADMISSION_MISMATCH'; end if;
    if exists(select 1 from public.bnf_paper_events where owner_id=new.owner_id and decision_id=new.decision_id
              and kind in ('exit_intent','settlement','close')) then raise exception 'EXIT_ALREADY_RECORDED'; end if;
    deadline=(admission#>>'{exit_contract,deadline_ms}')::bigint;
    earliest=(admission->>'admitted_ms')::bigint;
    expected=(admission#>>'{exit_contract,initial_outlook_ms}')::bigint;
    if new.ext_seq>1 then
        select * into strict prev from public.bnf_plan_extensions where owner_id=new.owner_id and
            decision_id=new.decision_id and ext_seq=new.ext_seq-1;
        expected=prev.new_outlook_ms;
        earliest=prev.as_of_ms+1;
    end if;
    if expected is distinct from new.prev_outlook_ms or deadline is null or earliest is null
       or new.new_outlook_ms>deadline or new.as_of_ms<earliest then raise exception 'EXTENSION_CHAIN_INVALID'; end if;
    return new;
end $$;
revoke all on function public.bnf_verify_extension() from public,anon,authenticated;
drop trigger if exists bnf_verify_extension on public.bnf_plan_extensions;
create trigger bnf_verify_extension before insert on public.bnf_plan_extensions
for each row execute function public.bnf_verify_extension();
