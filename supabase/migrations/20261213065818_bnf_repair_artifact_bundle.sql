-- The publisher verifies the old row with the phone installer before calling
-- this RPC. Only replace the exact invalid value it observed.
create or replace function public.bnf_repair_artifact_bundle(
    p_session date,
    p_previous_value jsonb,
    p_bundle jsonb
)
returns boolean
language plpgsql
security invoker
set search_path = ''
as $$
declare
    session_key text := to_char(p_session, 'YYYY-MM-DD');
begin
    if p_session is null
       or (p_bundle ->> 'session_date') is distinct from session_key
       or (p_bundle ->> 'format') is distinct from 'bnf_artifact_bundle_v2'
       or jsonb_typeof(p_bundle -> 'payload') is distinct from 'string'
       or (p_bundle ->> 'payload_sha256') is distinct from
           encode(sha256(convert_to(p_bundle ->> 'payload', 'UTF8')), 'hex') then
        return false;
    end if;
    update public.app_config
       set value = p_bundle, updated_at = statement_timestamp()
     where key = 'bnf_artifacts_' || session_key
       and coalesce(value, 'null'::jsonb) = coalesce(p_previous_value, 'null'::jsonb)
       and value is distinct from p_bundle;
    return found;
end
$$;

revoke all on function public.bnf_repair_artifact_bundle(date, jsonb, jsonb)
    from public, anon, authenticated;
grant execute on function public.bnf_repair_artifact_bundle(date, jsonb, jsonb)
    to service_role;
