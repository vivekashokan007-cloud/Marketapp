-- Prepared isolated review. Never applied automatically to production.
-- SHA256 is integrity only; restrict the separate namespace to service_role.
drop policy if exists bnf_research_no_client_insert on public.app_config;
drop policy if exists bnf_research_no_client_update on public.app_config;
drop policy if exists bnf_research_no_client_delete on public.app_config;
create policy bnf_research_no_client_insert on public.app_config as restrictive for insert to anon, authenticated
  with check (key not like 'bnf\_research\_projection\_%' escape '\');
create policy bnf_research_no_client_update on public.app_config as restrictive for update to anon, authenticated
  using (key not like 'bnf\_research\_projection\_%' escape '\')
  with check (key not like 'bnf\_research\_projection\_%' escape '\');
create policy bnf_research_no_client_delete on public.app_config as restrictive for delete to anon, authenticated
  using (key not like 'bnf\_research\_projection\_%' escape '\');

-- Atomic compare-and-set: prevents tardy retried/concurrent publications from
-- overwriting newer observations. Only the host publisher gets EXECUTE.
create or replace function public.bnf_publish_research_projection_v1(p_packet jsonb)
returns jsonb language plpgsql security invoker set search_path = pg_catalog, public as $$
declare
  k text;
  previous jsonb;
  origin_ms bigint;
  issue_ms bigint;
  cutoff_ms bigint;
  now_ms bigint := floor(extract(epoch from clock_timestamp())*1000)::bigint;
  session_text text;
begin
  if p_packet is null or jsonb_typeof(p_packet) <> 'object'
    or p_packet->>'format' is distinct from 'bnf_rolling_projection_v1'
    or p_packet->>'scope' is distinct from 'RESEARCH_ONLY'
    or p_packet->>'issue_basis' is distinct from 'CURRENT_ISSUANCE'
    or coalesce(p_packet->>'sha256','') !~ '^[0-9a-f]{64}$'
    or coalesce(p_packet->>'input_sha256','') !~ '^[0-9a-f]{64}$'
    or coalesce(p_packet->>'model_sha256','') !~ '^[0-9a-f]{64}$'
    or octet_length(p_packet::text)>1258291
    or jsonb_typeof(p_packet->'pairs') is distinct from 'array'
    or jsonb_typeof(p_packet->'clocks') is distinct from 'array'
    or coalesce(p_packet->>'origin_ms','') !~ '^[0-9]{13}$'
    or coalesce(p_packet->>'input_cutoff_ms','') !~ '^[0-9]{13}$'
    or coalesce(p_packet->>'issued_ms','') !~ '^[0-9]{13}$'
    then raise exception 'INVALID_RESEARCH_PACKET'; end if;
  if jsonb_array_length(p_packet->'pairs') not between 1 and 64
    or jsonb_array_length(p_packet->'clocks') not between 1 and 1024
    then raise exception 'INVALID_RESEARCH_DIMENSIONS'; end if;
  origin_ms := (p_packet->>'origin_ms')::bigint;
  issue_ms := (p_packet->>'issued_ms')::bigint;
  cutoff_ms := (p_packet->>'input_cutoff_ms')::bigint;
  session_text := p_packet->>'session';
  if session_text is distinct from to_char(clock_timestamp() at time zone 'Asia/Kolkata','YYYY-MM-DD')
    or session_text is distinct from to_char(to_timestamp(origin_ms/1000.0) at time zone 'Asia/Kolkata','YYYY-MM-DD')
    or origin_ms > cutoff_ms or cutoff_ms > issue_ms or issue_ms > now_ms
    or issue_ms-origin_ms>120000
    then raise exception 'INVALID_RESEARCH_CHRONOLOGY'; end if;
  k := 'bnf_research_projection_' || session_text;
  -- Serialize publishers for this exact session, including first insert.
  perform pg_advisory_xact_lock(hashtextextended(k,0));
  select value into previous from public.app_config where key=k for update;
  if found then
    if previous=p_packet then return jsonb_build_object('status','ALREADY_PUBLISHED','sha256',p_packet->>'sha256'); end if;
    if coalesce(previous->>'origin_ms','') !~ '^[0-9]{13}$'
      or coalesce(previous->>'issued_ms','') !~ '^[0-9]{13}$'
      then raise exception 'INVALID_EXISTING_PROJECTION_REQUIRES_REPAIR'; end if;
    if (previous->>'origin_ms')::bigint>origin_ms or (previous->>'issued_ms')::bigint>issue_ms
      then return jsonb_build_object('status','SUPERSEDED','sha256',previous->>'sha256'); end if;
    if (previous->>'issued_ms')::bigint=issue_ms
      then raise exception 'CONFLICTING_RESEARCH_ISSUE'; end if;
  end if;
  if now_ms-issue_ms>120000 or floor(extract(epoch from clock_timestamp())*1000)::bigint-issue_ms>120000
    then raise exception 'STALE_RESEARCH_PUBLICATION'; end if;
  insert into public.app_config(key,value,updated_at) values(k,p_packet,clock_timestamp())
    on conflict(key) do update set value=excluded.value,updated_at=excluded.updated_at;
  return jsonb_build_object('status','PUBLISHED','sha256',p_packet->>'sha256');
end $$;
revoke all on function public.bnf_publish_research_projection_v1(jsonb) from public, anon, authenticated;
grant execute on function public.bnf_publish_research_projection_v1(jsonb) to service_role;

-- Read-only, bounded source adapter for the approved host. Current session
-- only, receipt cutoff applies to every returned market and option record.
create or replace function public.bnf_research_projection_inputs_v1(p_cutoff_ms bigint)
returns jsonb language plpgsql security invoker set search_path=pg_catalog,public as $$
declare
  cut timestamptz:=to_timestamp(p_cutoff_ms/1000.0);
  d date:=(cut at time zone 'Asia/Kolkata')::date;
  result jsonb;
begin
  if p_cutoff_ms is null or cut>clock_timestamp() or cut<clock_timestamp()-interval '2 minutes'
    then raise exception 'RESEARCH_SOURCE_CUTOFF'; end if;
  with raw as (
    select id,session_date,poll_ts,created_at,context_json::jsonb c,context_json::jsonb->'snapshot_latest_poll' p,
           (extract(hour from poll_ts at time zone 'Asia/Kolkata')*60+extract(minute from poll_ts at time zone 'Asia/Kolkata'))::int m
      from public.ml_brain_snapshots
     where session_date::date=d
       and (poll_ts at time zone 'Asia/Kolkata')::time between '09:15:00' and '15:30:59'
       and created_at between poll_ts and poll_ts+interval '2 minutes' and created_at<=cut
  ), q as (
    select distinct on(m) * from raw where m%5=0
      and p->>'bnfAtmIv' ~ '^[0-9]+([.][0-9]+)?$' and (p->>'bnfAtmIv')::numeric between 1 and 150
      and p->>'bnfSpot' ~ '^[0-9]+([.][0-9]+)?$' and (p->>'bnfSpot')::numeric>0
    order by m,poll_ts,created_at,id
  ), origin as (
    select poll_ts,created_at,c->'bnfDteMeta'->>'raw_expiry' expiry from q order by created_at desc limit 1
  ), chain as (
    select a.expiry,a.poll_ts,strike,option_type,instrument_key,bid,ask,(option_greeks_json->>'iv')::numeric iv,source_received_at sr
      from public.ml_option_chain_snapshots a,origin o
     where session_date::date=d and a.expiry::text=o.expiry
       and a.poll_ts between o.poll_ts-interval '2 minutes' and o.poll_ts+interval '2 minutes' and a.poll_ts<=cut
       and source_received_at between a.poll_ts-interval '2 minutes' and a.poll_ts+interval '2 minutes' and source_received_at<=cut
       and instrument_key is not null and bid>0 and ask>=bid and option_greeks_json->>'iv' ~ '^[0-9]+([.][0-9]+)?$'
  ), paired as (
    select expiry,poll_ts,strike,max(instrument_key) filter(where option_type='CE') ck,
      max(instrument_key) filter(where option_type='PE') pk,max(bid) filter(where option_type='CE') cb,
      max(ask) filter(where option_type='CE') ca,max(bid) filter(where option_type='PE') pb,
      max(ask) filter(where option_type='PE') pa,max(iv) filter(where option_type='CE') ci,
      max(iv) filter(where option_type='PE') pi,max(sr) filter(where option_type='CE') cr,
      max(sr) filter(where option_type='PE') pr
    from chain group by 1,2,3
    having count(*) filter(where option_type='CE')=1 and count(*) filter(where option_type='PE')=1
  ), ranked as (
    select *,row_number() over(partition by expiry,poll_ts order by abs((cb+ca-pb-pa)/2),strike) rn
    from paired where ci between 1 and 150 and pi between 1 and 150
  ), groups as (
    select expiry,jsonb_agg(jsonb_build_array((extract(epoch from poll_ts)*1000)::bigint,strike,ck,pk,cb,ca,pb,pa,ci,pi,
          (extract(epoch from cr)*1000)::bigint,(extract(epoch from pr)*1000)::bigint) order by poll_ts,strike) pairs
    from ranked where rn<=15 group by expiry
  ) select jsonb_build_object('session',d,'cutoff_ms',p_cutoff_ms,
       'context',jsonb_build_object('columns',jsonb_build_array('id','session','poll_ms','known_ms','expiry','spot','vix','atm_iv',
           'pcr','ce_oi','pe_oi','ce_wall_dist','pe_wall_dist','maxpain_dist','fut_basis_pct','iv_skew','delta','gamma',
           'theta','vega','call_wall_oi_change','put_wall_oi_change','gap_sigma','dte','oi_velocity'),
         'rows',coalesce((select jsonb_agg(jsonb_build_array(id,session_date::text,
           (extract(epoch from poll_ts)*1000)::bigint,(extract(epoch from created_at)*1000)::bigint,
           c->'bnfDteMeta'->>'raw_expiry',p->'bnfSpot',p->'vix',p->'bnfAtmIv',p->'pcr',p->'bnfCOI',p->'bnfPOI',
           null,null,null,p->'futuresPremBnf',null,null,null,null,null,null,null,p->'gapSigma',c->'bnfDTE',null) order by poll_ts) from q),'[]'::jsonb)),
       'chain',coalesce((select jsonb_agg(to_jsonb(g)) from groups g),'[]'::jsonb))
    into result;
  return result;
end $$;
revoke all on function public.bnf_research_projection_inputs_v1(bigint) from public,anon,authenticated;
grant execute on function public.bnf_research_projection_inputs_v1(bigint) to service_role;
