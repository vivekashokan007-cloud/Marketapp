-- REVIEW ONLY, isolated fixture rehearsal. Not a migration or a rollout.
-- Intentionally denies legacy direct client RPC and export access; a verified
-- compatible relay and owner export retrieval must be proven before adoption.
-- Run atomically, with rollback available, in an isolated schema clone.
do $$
declare
    sig text;
    fn regprocedure;
    expected text[] := array[
        'capture_event_record(text,jsonb)',
        'ev_submit_decision(text,text)',
        'ev_submit_outcome(text,text,text)',
        'paper_decision_menu_collector_status(text)',
        'paper_decision_menu_finalize(text,text,text)',
        'paper_decision_menu_ingest_candidates(text,text,text,jsonb)',
        'paper_decision_menu_ingest_manifest(text,jsonb)',
        'pc2_ingest_compact_batch(text,jsonb,jsonb)',
        'pc2_ingest_device_status(text)'
    ];
begin
    if current_setting('market_radar.review_cutover', true) is distinct from 'isolated_fixture' then
        raise exception 'ISOLATED_FIXTURE_REQUIRED';
    end if;
    if not exists(select 1 from storage.buckets where id='EXPORTS') then
        raise exception 'EXPORTS_BUCKET_MISSING';
    end if;
    -- Fail before any changes for signature drift or extra overloads.
    foreach sig in array expected loop
        fn := to_regprocedure('public.' || sig);
        if fn is null or not exists(select 1 from pg_proc where oid=fn and prosecdef)
           or (select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace
               where n.nspname='public' and p.proname=split_part(sig,'(',1)) <> 1 then
            raise exception 'RPC_SIGNATURE_DRIFT: %',sig;
        end if;
    end loop;
    foreach sig in array expected loop
        execute 'revoke execute on function public.' || sig || ' from public, anon, authenticated';
        execute 'grant execute on function public.' || sig || ' to service_role';
        fn := to_regprocedure('public.' || sig);
        if has_function_privilege('anon',fn,'EXECUTE') or has_function_privilege('authenticated',fn,'EXECUTE')
           or not has_function_privilege('service_role',fn,'EXECUTE') then
            raise exception 'RPC_INHERITED_PERMISSION_DRIFT: %',sig;
        end if;
    end loop;
end
$$;
update storage.buckets set public=false where id='EXPORTS';
-- Restrictive, not just a replacement permissive policy: other pre-existing
-- policies cannot re-enable direct access. Other buckets are unchanged.
alter table storage.objects enable row level security;
drop policy if exists mr_legacy_exports_review_deny on storage.objects;
create policy mr_legacy_exports_review_deny on storage.objects as restrictive
    for all to anon, authenticated
    using (bucket_id <> 'EXPORTS') with check (bucket_id <> 'EXPORTS');
